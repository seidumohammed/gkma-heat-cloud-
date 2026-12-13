"""Build the static GitHub Pages site in docs/ from the converted data.

    python build_site.py

Everything written to docs/ is public once pushed. Run convert.py first.
"""

import hashlib
import json
import shutil
from pathlib import Path

from rio_tiler.colormap import cmap

import api

ROOT = Path(__file__).parent
DOCS = ROOT / "docs"
STYLE = '<link rel="stylesheet" href="vendor/leaflet.css">'
LEAFLET = '<script src="vendor/leaflet.js"></script>'
# Start the two largest downloads before the libraries arrive. The file name follows the shared link, if any.
EARLY = """<script>
(() => {
  const state = new URLSearchParams(location.hash.slice(1));
  const pick = (key, pattern, other) => (pattern.test(state.get(key)) ? state.get(key) : other);
  const layer = `${pick('v', /^(LAYERS)$/, 'lst')}_${pick('y', /^(YEARS)$/, 'LATEST')}`;
  for (const href of ['data/catalogue.json', `data/cog/${layer}.tif`]) {
    document.head.append(Object.assign(document.createElement('link'), { rel: 'preload', as: 'fetch', crossOrigin: 'anonymous', href }));
  }
})();
</script>
"""
SCRIPTS = """
<script src="vendor/geotiff.js"></script>
<script src="vendor/proj4.js"></script>
<script src="backend.js?v=VERSION"></script>"""


def web_catalogue() -> dict:
    """Everything the page asks for before it can draw, in one file. The colours and caveats are the API's own."""
    body = api.layers()
    for entry in body["years"]:
        assets = api.catalogue()["years"][entry["year"]]["assets"]
        entry["assets"] = {key: f"data/cog/{Path(href).name}" for key, href in assets.items()}
        entry["medians"] = {key: api.scene_median(assets[key]) for key in body["variables"]}
    body["colormaps"] = {
        key: [[int(c) for c in cmap.get(name)[i][:3]] for i in range(256)]
        for key, name in {**api.COLORMAPS, "relative": api.RELATIVE_COLORMAP}.items()
    }
    return body


def main() -> None:
    if not (ROOT / "data" / "stac" / "catalog.json").exists():
        raise SystemExit("data/ is missing. Run convert.py first.")
    if DOCS.exists():
        shutil.rmtree(DOCS)
    for sub in ("cog", "stac"):
        shutil.copytree(ROOT / "data" / sub, DOCS / "data" / sub)

    shutil.copytree(ROOT / "static" / "vendor", DOCS / "vendor")

    body = web_catalogue()
    (DOCS / "data" / "catalogue.json").write_text(json.dumps(body, separators=(",", ":")), encoding="utf-8")

    backend = (ROOT / "static" / "backend.js").read_bytes()
    (DOCS / "backend.js").write_bytes(backend)
    years = [str(entry["year"]) for entry in body["years"]]
    early = EARLY.replace("LAYERS", "|".join(body["variables"])).replace("YEARS", "|".join(years)).replace("LATEST", years[-1])
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    for marker, text in ((STYLE, early + STYLE), (LEAFLET, LEAFLET + SCRIPTS.replace("VERSION", hashlib.sha256(backend).hexdigest()[:8]))):
        if html.count(marker) != 1:
            raise SystemExit(f"Not found once in static/index.html: {marker}")
        html = html.replace(marker, text)
    (DOCS / "index.html").write_text(html, encoding="utf-8", newline="\n")
    (DOCS / ".nojekyll").write_text("")
    size = sum(p.stat().st_size for p in DOCS.rglob("*") if p.is_file())
    print(f"docs/ built: {size / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
