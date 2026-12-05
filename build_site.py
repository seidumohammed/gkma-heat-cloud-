"""Build the static GitHub Pages site in docs/ from the converted data.

    python build_site.py

Everything written to docs/ is public once pushed. Run convert.py first.
"""

import json
import shutil
from pathlib import Path

from rio_tiler.colormap import cmap

import api

ROOT = Path(__file__).parent
DOCS = ROOT / "docs"
MARKER = '<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>'
SCRIPTS = """
<script src="https://cdn.jsdelivr.net/npm/geotiff@2.1.3/dist-browser/geotiff.js"></script>
<script src="https://cdn.jsdelivr.net/npm/proj4@2.11.0/dist/proj4.js"></script>
<script src="backend.js"></script>"""


def main() -> None:
    if not (ROOT / "data" / "stac" / "catalog.json").exists():
        raise SystemExit("data/ is missing. Run convert.py first.")
    if DOCS.exists():
        shutil.rmtree(DOCS)
    for sub in ("cog", "stac"):
        shutil.copytree(ROOT / "data" / sub, DOCS / "data" / sub)

    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    if html.count(MARKER) != 1:
        raise SystemExit("Leaflet script tag not found in static/index.html.")
    (DOCS / "index.html").write_text(html.replace(MARKER, MARKER + SCRIPTS), encoding="utf-8", newline="\n")
    shutil.copy(ROOT / "static" / "backend.js", DOCS / "backend.js")

    # Same colours and caveats as the Python API.
    config = {
        "caveats": api.CAVEATS,
        "colormaps": {
            key: [[int(c) for c in cmap.get(name)[i][:3]] for i in range(256)]
            for key, name in {**api.COLORMAPS, "relative": api.RELATIVE_COLORMAP}.items()
        },
    }
    (DOCS / "data" / "site.json").write_text(json.dumps(config, separators=(",", ":")), encoding="utf-8")
    (DOCS / ".nojekyll").write_text("")
    size = sum(p.stat().st_size for p in DOCS.rglob("*") if p.is_file())
    print(f"docs/ built: {size / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
