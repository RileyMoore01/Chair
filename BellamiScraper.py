#!/usr/bin/env python3
"""
Bellami shade scraper
=====================

Pulls Bellami's real extension shades and swatch colors so you can replace the
hand-approximated hex values in the Chair app's BELLAMI_SHADES table with the
brand's actual colors.

Why this works:
  Bellami runs on Shopify. Their pages are JavaScript-rendered (so a plain HTML
  fetch looks empty), but Shopify exposes product data as JSON at
  /products.json and /collections/<handle>/products.json. No headless browser
  needed. We read that JSON, find each shade's swatch image, download it, and
  sample a representative color.

Pipeline:
  1. discover  -> fetch product JSON (all products or one collection), save raw
  2. map       -> extract each shade (variant) + its swatch image URL
  3. sample    -> download images, compute a representative hex per shade
  4. emit      -> write bellami_shades.json + a paste-ready shades.js array,
                  merged against the app's current table (keeps level/tone)

Usage (typical):
  python bellami_scraper.py --inspect                 # see their real JSON first
  python bellami_scraper.py --collection the-colors   # scrape one collection
  python bellami_scraper.py                            # scrape all products

If /products.json is ever blocked, save it manually in a browser and run:
  python bellami_scraper.py --from-file raw_products.json

Be a good citizen: this hits a real store. Keep the delay reasonable, don't run
it on a loop, and check Bellami's Terms of Service — scraped color data is for
your own color-matching use, not redistribution.
"""

import argparse
import io
import json
import os
import re
import sys
import time
from urllib.parse import urljoin

import requests
from PIL import Image
import numpy as np

# --------------------------------------------------------------------------
# CONFIG  — tweak here after you run --inspect and see the real structure
# --------------------------------------------------------------------------
BASE_URL = "https://www.bellamihair.com"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
)
# Option names Shopify products use for the shade dimension. First match wins;
# falls back to option1 if none of these are found.
COLOR_OPTION_NAMES = {"color", "colour", "shade", "hair color", "hair colour"}
REQUEST_DELAY = 1.0          # seconds between HTTP requests (politeness)
REQUEST_TIMEOUT = 25
PAGE_LIMIT = 250             # Shopify max per page

# The app's current shade table. Discovered shades are merged onto this so the
# output keeps level/tone metadata where the code matches. Update freely.
KNOWN_SHADES = [
    {"name": "Jet Black", "code": "#1", "hex": "#1b1613", "level": 1, "tone": "neutral"},
    {"name": "Off Black", "code": "#1B", "hex": "#241d19", "level": 2, "tone": "neutral"},
    {"name": "Mochachino Brown", "code": "#1C", "hex": "#3b2b22", "level": 3, "tone": "warm"},
    {"name": "Dark Brown", "code": "#2", "hex": "#34251b", "level": 3, "tone": "neutral"},
    {"name": "Walnut Brown", "code": "#3", "hex": "#4a3627", "level": 4, "tone": "neutral"},
    {"name": "Chocolate Brown", "code": "#4", "hex": "#553b2a", "level": 4, "tone": "warm"},
    {"name": "Chestnut Brown", "code": "#6", "hex": "#6b4a31", "level": 5, "tone": "warm"},
    {"name": "Almond Brown", "code": "#8", "hex": "#7d5c3e", "level": 6, "tone": "neutral"},
    {"name": "Ash Brown", "code": "#8A", "hex": "#6f5a48", "level": 6, "tone": "cool"},
    {"name": "Dirty Blonde", "code": "#18", "hex": "#98784e", "level": 7, "tone": "neutral"},
    {"name": "Strawberry Blonde", "code": "#27", "hex": "#a97240", "level": 7, "tone": "warm"},
    {"name": "Butter Blonde", "code": "#24", "hex": "#c8a060", "level": 8, "tone": "warm"},
    {"name": "Beach Blonde", "code": "#613", "hex": "#d9bd81", "level": 9, "tone": "warm"},
    {"name": "Ash Blonde", "code": "#60A", "hex": "#c9bfa2", "level": 9, "tone": "cool"},
    {"name": "Platinum Blonde", "code": "#60", "hex": "#e7ddc2", "level": 10, "tone": "cool"},
    {"name": "Auburn", "code": "#30", "hex": "#6f3c29", "level": 5, "tone": "red"},
    {"name": "Copper", "code": "#130", "hex": "#9d4c2b", "level": 6, "tone": "red"},
    {"name": "Burgundy", "code": "#99J", "hex": "#4b2026", "level": 3, "tone": "red"},
]
KNOWN_BY_CODE = {s["code"].lower(): s for s in KNOWN_SHADES}

CODE_RE = re.compile(r"#\s?\d+[A-Za-z]?(?:\s?/\s?\d+[A-Za-z]?)*")


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
def make_session():
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
    return s


def fetch_products(session, base, collection=None, from_file=None, log=print):
    """Return a list of Shopify product dicts."""
    if from_file:
        log(f"Loading products from file: {from_file}")
        with open(from_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get("products", data) if isinstance(data, dict) else data

    if collection:
        path = f"/collections/{collection}/products.json"
    else:
        path = "/products.json"

    products = []
    page = 1
    while True:
        url = urljoin(base, f"{path}?limit={PAGE_LIMIT}&page={page}")
        log(f"GET {url}")
        r = session.get(url, timeout=REQUEST_TIMEOUT)
        if r.status_code != 200:
            log(f"  -> HTTP {r.status_code}; stopping pagination.")
            break
        try:
            batch = r.json().get("products", [])
        except ValueError:
            log("  -> response was not JSON (site may be blocking); stopping.")
            break
        if not batch:
            break
        products.extend(batch)
        log(f"  -> {len(batch)} products (total {len(products)})")
        if len(batch) < PAGE_LIMIT:
            break
        page += 1
        time.sleep(REQUEST_DELAY)
    return products


# --------------------------------------------------------------------------
# Shade extraction
# --------------------------------------------------------------------------
def color_option_index(product):
    """Which option (1-based) holds the shade? Default to 1."""
    for opt in product.get("options", []):
        if str(opt.get("name", "")).strip().lower() in COLOR_OPTION_NAMES:
            return opt.get("position", 1)
    return 1


def build_image_map(product):
    """variant_id -> best image src for that variant."""
    m = {}
    for img in product.get("images", []):
        for vid in img.get("variant_ids", []):
            m.setdefault(vid, img.get("src"))
    return m


def parse_code(name):
    match = CODE_RE.search(name or "")
    if not match:
        return None
    return "#" + re.sub(r"\s+", "", match.group(0).replace("#", ""))


def clean_shade_name(name):
    """'Off Black #1B' -> 'Off Black'; strip trailing code and length noise."""
    n = CODE_RE.sub("", name or "").strip(" -–—")
    n = re.sub(r'\d{1,2}\s?(?:in\b|inch\b|inches\b|")', "", n, flags=re.I).strip(" -–—")
    return re.sub(r"\s{2,}", " ", n).strip()


def extract_shades(products, log=print):
    """
    Yield one record per distinct shade:
      {name, code, raw, image_url, product}
    De-duplicated by (code or lowered name).
    """
    seen = {}
    for p in products:
        idx = color_option_index(p)
        imgmap = build_image_map(p)
        default_img = (p.get("images") or [{}])[0].get("src")
        for v in p.get("variants", []):
            raw = v.get(f"option{idx}") or v.get("option1") or v.get("title") or ""
            raw = raw.strip()
            if not raw or raw.lower() in ("default title", "default"):
                continue
            code = parse_code(raw)
            key = (code or clean_shade_name(raw)).lower()
            if not key or key in seen:
                continue
            # image: variant featured -> variant_ids map -> product default
            vimg = None
            fi = v.get("featured_image")
            if isinstance(fi, dict):
                vimg = fi.get("src")
            vimg = vimg or imgmap.get(v.get("id")) or default_img
            rec = {
                "name": clean_shade_name(raw) or raw,
                "code": code,
                "raw": raw,
                "image_url": vimg,
                "product_title": p.get("title"),
            }
            seen[key] = rec
    log(f"Extracted {len(seen)} distinct shades.")
    return list(seen.values())


# --------------------------------------------------------------------------
# Color sampling
# --------------------------------------------------------------------------
def _kmeans_dominant(pixels, k=3, iters=12, seed=0):
    """Tiny numpy k-means; returns centroid of the most populated cluster."""
    rng = np.random.default_rng(seed)
    if len(pixels) <= k:
        return pixels.mean(axis=0)
    centers = pixels[rng.choice(len(pixels), k, replace=False)].astype(float)
    labels = np.zeros(len(pixels), dtype=int)
    for _ in range(iters):
        d = np.linalg.norm(pixels[:, None, :] - centers[None, :, :], axis=2)
        new = d.argmin(axis=1)
        if np.array_equal(new, labels):
            break
        labels = new
        for i in range(k):
            pts = pixels[labels == i]
            if len(pts):
                centers[i] = pts.mean(axis=0)
    counts = np.bincount(labels, minlength=k)
    return centers[counts.argmax()]


def dominant_hair_color(img, center_crop=0.7):
    """
    Representative hex for a swatch/hair image.
    Rejects near-white background and pure-black borders, then takes the
    dominant color cluster of what remains.
    """
    im = img.convert("RGB")
    # center crop to bias toward the swatch, away from framing/background
    if 0 < center_crop < 1:
        w, h = im.size
        cw, ch = int(w * center_crop), int(h * center_crop)
        left, top = (w - cw) // 2, (h - ch) // 2
        im = im.crop((left, top, left + cw, top + ch))
    im.thumbnail((160, 160))
    arr = np.asarray(im).reshape(-1, 3).astype(float)

    mx = arr.max(axis=1)
    mn = arr.min(axis=1)
    sat = np.where(mx > 0, (mx - mn) / np.maximum(mx, 1.0), 0.0)
    # drop near-white low-saturation background and near-black borders
    keep = ~((mx > 232) & (sat < 0.18))
    keep &= mx > 14
    filtered = arr[keep]
    if len(filtered) < 40:
        filtered = arr  # image was mostly background; use everything

    c = _kmeans_dominant(filtered, k=3)
    r, g, b = (int(round(x)) for x in c)
    return f"#{r:02x}{g:02x}{b:02x}"


def download_image(session, url, cache_path=None, log=print):
    if cache_path and os.path.exists(cache_path):
        return Image.open(cache_path)
    if url.startswith("//"):
        url = "https:" + url
    r = session.get(url, timeout=REQUEST_TIMEOUT)
    r.raise_for_status()
    data = r.content
    if cache_path:
        with open(cache_path, "wb") as f:
            f.write(data)
    return Image.open(io.BytesIO(data))


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------
def merge_and_emit(shades, outdir, log=print):
    """Merge discovered shades onto KNOWN_SHADES and write output files."""
    merged = {}
    # start from known table so unmatched known shades survive
    for s in KNOWN_SHADES:
        merged[s["code"].lower()] = dict(s, source="default")

    for s in shades:
        if not s.get("hex"):
            continue
        code = s.get("code")
        key = code.lower() if code else s["name"].lower()
        known = KNOWN_BY_CODE.get(key, {})
        merged[key] = {
            "name": s["name"] or known.get("name", ""),
            "code": code or known.get("code", ""),
            "hex": s["hex"],
            "level": known.get("level"),
            "tone": known.get("tone"),
            "source": "scraped",
            "raw": s.get("raw"),
            "image_url": s.get("image_url"),
        }

    rows = list(merged.values())
    rows.sort(key=lambda r: (r.get("level") or 99, r.get("name") or ""))

    json_path = os.path.join(outdir, "bellami_shades.json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=2)
    log(f"Wrote {json_path}")

    # paste-ready JS array matching the app's BELLAMI_SHADES shape
    js_path = os.path.join(outdir, "shades.js")
    with open(js_path, "w", encoding="utf-8") as f:
        f.write("// Generated by bellami_scraper.py — paste into the app's BELLAMI_SHADES.\n")
        f.write("// Review any TODO level/tone fields (new shades not in the original table).\n")
        f.write("const BELLAMI_SHADES=[\n")
        for r in rows:
            lvl = r["level"] if r.get("level") is not None else "/*TODO*/0"
            tone = f"'{r['tone']}'" if r.get("tone") else "'/*TODO*/neutral'"
            code = (r.get("code") or "").replace("'", "")
            name = (r.get("name") or "").replace("'", "\\'")
            f.write(
                f"  {{name:'{name}',code:'{code}',hex:'{r['hex']}',"
                f"level:{lvl},tone:{tone}}},\n"
            )
        f.write("];\n")
    log(f"Wrote {js_path}")

    scraped = [r for r in rows if r.get("source") == "scraped"]
    log(f"\nSummary: {len(scraped)} shades updated from Bellami, "
        f"{len(rows) - len(scraped)} kept from defaults, {len(rows)} total.")
    return rows


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main():
    global REQUEST_DELAY
    ap = argparse.ArgumentParser(description="Scrape Bellami shades + swatch colors.")
    ap.add_argument("--base", default=BASE_URL, help="Store base URL")
    ap.add_argument("--collection", help="Scrape one collection handle (e.g. the-colors)")
    ap.add_argument("--from-file", help="Load products from a saved products.json")
    ap.add_argument("--out", default="output", help="Output directory")
    ap.add_argument("--inspect", action="store_true",
                    help="Fetch and pretty-print the first product, then exit")
    ap.add_argument("--no-sample", action="store_true",
                    help="Discover + map shades but skip image download/color sampling")
    ap.add_argument("--delay", type=float, default=REQUEST_DELAY,
                    help="Seconds between image downloads")
    args = ap.parse_args()

    REQUEST_DELAY = args.delay
    os.makedirs(args.out, exist_ok=True)
    session = make_session()

    products = fetch_products(session, args.base, args.collection, args.from_file)
    if not products:
        print("No products returned. Try --inspect, or save products.json in a "
              "browser and use --from-file. Check --collection handle too.")
        sys.exit(1)

    # Always save raw for inspection / offline reruns
    raw_path = os.path.join(args.out, "raw_products.json")
    with open(raw_path, "w", encoding="utf-8") as f:
        json.dump({"products": products}, f)
    print(f"Saved raw product JSON -> {raw_path} ({len(products)} products)")

    if args.inspect:
        print("\n--- FIRST PRODUCT (structure preview) ---")
        p = products[0]
        preview = {
            "title": p.get("title"),
            "handle": p.get("handle"),
            "options": p.get("options"),
            "variants_sample": [
                {k: v.get(k) for k in ("id", "title", "option1", "option2", "featured_image")}
                for v in p.get("variants", [])[:3]
            ],
            "images_sample": [
                {"src": i.get("src"), "variant_ids": i.get("variant_ids")}
                for i in p.get("images", [])[:3]
            ],
        }
        print(json.dumps(preview, indent=2)[:4000])
        print("\nAdjust COLOR_OPTION_NAMES / mapping in CONFIG if needed, then rerun.")
        return

    shades = extract_shades(products)
    map_path = os.path.join(args.out, "shades_discovered.json")
    with open(map_path, "w", encoding="utf-8") as f:
        json.dump(shades, f, indent=2)
    print(f"Wrote {map_path}")

    if args.no_sample:
        print("Skipping color sampling (--no-sample). Inspect shades_discovered.json.")
        return

    swatch_dir = os.path.join(args.out, "swatches")
    os.makedirs(swatch_dir, exist_ok=True)
    ok = 0
    for i, s in enumerate(shades, 1):
        url = s.get("image_url")
        if not url:
            print(f"[{i}/{len(shades)}] {s['name']}: no image, skipping")
            continue
        safe = re.sub(r"[^A-Za-z0-9]+", "_", (s.get("code") or s["name"])).strip("_")
        cache = os.path.join(swatch_dir, f"{safe}.img")
        try:
            img = download_image(session, url, cache)
            s["hex"] = dominant_hair_color(img)
            # save a small verification thumbnail
            thumb = img.convert("RGB")
            thumb.thumbnail((120, 120))
            thumb.save(os.path.join(swatch_dir, f"{safe}.png"))
            ok += 1
            print(f"[{i}/{len(shades)}] {s['name']} ({s.get('code')}): {s['hex']}")
        except Exception as e:
            print(f"[{i}/{len(shades)}] {s['name']}: FAILED ({e})")
        time.sleep(REQUEST_DELAY)

    print(f"\nSampled {ok}/{len(shades)} images.")
    merge_and_emit(shades, args.out)
    print("\nDone. Review output/swatches/*.png against output/shades.js, then "
          "paste the array into the app.")


if __name__ == "__main__":
    main()