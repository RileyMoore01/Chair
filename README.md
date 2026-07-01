# Bellami shade scraper

Pulls Bellami's real extension shades and swatch colors, then writes a
paste-ready shade table for the Chair app — replacing the hand-approximated
hex values with Bellami's actual colors.

## Why it works

Bellami runs on **Shopify**. Their pages are JavaScript-rendered (a plain HTML
fetch looks empty), but Shopify exposes product data as JSON:

- `https://www.bellamihair.com/products.json`
- `https://www.bellamihair.com/collections/<handle>/products.json`

No headless browser needed. The scraper reads that JSON, finds each shade's
swatch image, downloads it, and samples a representative color.

## Setup

```bash
cd bellami-scraper
python -m venv .venv && .venv\Scripts\activate      # Windows PowerShell
# or: source .venv/bin/activate                      # macOS/Linux
pip install -r requirements.txt
```

## Use it

**1. Look before you leap.** See Bellami's real JSON structure first:

```bash
python bellami_scraper.py --inspect
```

This prints the first product — its `options`, a few `variants`, and `images`.
Check which option holds the color (usually named "Color"). If it's named
something else, add that name to `COLOR_OPTION_NAMES` at the top of
`bellami_scraper.py`.

**2. Scrape.** Either the whole catalog or a single collection:

```bash
python bellami_scraper.py                       # all products
python bellami_scraper.py --collection the-colors   # one collection (faster, cleaner)
```

Tip: a collection focused on shades/swatches gives cleaner results than the
full catalog, because the swatch imagery is closer to actual hair color and
less likely to be a model photo. Find the handle in the collection page URL
(`/collections/<handle>`).

**3. Verify.** Look in `output/`:

- `raw_products.json` — everything fetched (for offline reruns / debugging)
- `shades_discovered.json` — the shades + image URLs it found
- `swatches/*.png` — a thumbnail of each sampled image (eyeball these!)
- `bellami_shades.json` — merged table with hex, level, tone
- `shades.js` — **paste-ready** `BELLAMI_SHADES` array for the app

Open the `swatches/*.png` thumbnails next to `shades.js` and sanity-check that
each hex matches the hair. Model-photo shades (where hair is a small part of
the frame) are the ones most likely to be off.

**4. Drop into the app.** Copy the array from `shades.js` over the existing
`const BELLAMI_SHADES=[...]` block in the Chair HTML file. New shades that
weren't in the original table get `TODO` markers on `level`/`tone` — fill those
in (level 1=black … 10=lightest blonde; tone warm/cool/neutral/red).

## If /products.json is blocked

Open `https://www.bellamihair.com/products.json?limit=250` in a browser, save
it, and run:

```bash
python bellami_scraper.py --from-file products.json
```

## Options

| Flag | Purpose |
|------|---------|
| `--inspect` | Print first product structure and exit |
| `--collection <handle>` | Scrape one collection instead of all products |
| `--from-file <path>` | Use a saved products.json (offline) |
| `--no-sample` | Discover shades but skip image download/color sampling |
| `--delay <sec>` | Seconds between requests (default 1.0; be polite) |
| `--out <dir>` | Output directory (default `output`) |

## Accuracy notes

- The sampler rejects near-white background and takes the dominant color
  cluster, so clean swatch close-ups work best. Model photos are less reliable.
- Bellami's swatch photos are shot under **their** studio lighting, not your
  salon's. This gets you Bellami's *true* reference colors — the remaining gap
  is the client-photo side, which the app's white-balance step (next feature)
  handles.

## Be a good citizen

This hits a live store. Keep the delay reasonable, don't loop it, and check
Bellami's Terms of Service. The scraped color data is for your own
color-matching use, not redistribution.