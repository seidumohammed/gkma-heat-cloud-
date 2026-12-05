"""Convert the annual GKMA rasters to Cloud-Optimised GeoTIFFs and a static STAC catalogue.

The source folder is only ever read. All output goes to --out (default: ./data).

    python convert.py --source "<path to GKMA_Project>"

Expected source layout:
    <source>/indices/{VAR}_{year}.tif          values before gap-filling
    <source>/indices_filled/{VAR}_{year}.tif   values after gap-filling
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import shutil
from pathlib import Path

import numpy as np
import pystac
import rasterio
from rasterio.features import shapes
from rasterio.io import MemoryFile
from rasterio.warp import transform_geom
from rio_cogeo.cogeo import cog_translate, cog_validate
from rio_cogeo.profiles import cog_profiles
from shapely.geometry import mapping, shape
from shapely.ops import unary_union

# Scene used for each retained year. 2017 and 2018 were excluded for low valid coverage.
SCENES = {
    2014: "LC08_194055_20140108",
    2015: "LC08_194055_20151229",
    2016: "LC08_194055_20160130",
    2019: "LC08_194055_20190122",
    2020: "LC08_194055_20200125",
    2021: "LC09_194055_20211221",
    2022: "LC09_194055_20220122",
    2023: "LC09_194055_20230210",
    2024: "LC09_194055_20240128",
    2025: "LC09_194055_20250114",
}

VARIABLES = {
    "lst": {
        "file": "LST",
        "title": "Land surface temperature",
        "unit": "degC",
        "description": "Landsat Collection 2 Level 2 surface temperature (ST_B10), scaled to degrees Celsius.",
    },
    "ndvi": {
        "file": "NDVI",
        "title": "NDVI",
        "unit": "1",
        "description": "(NIR - Red) / (NIR + Red).",
    },
    "ndbi": {
        "file": "NDBI",
        "title": "NDBI (built-up index)",
        "unit": "1",
        "description": "(SWIR1 - NIR) / (SWIR1 + NIR).",
    },
    "ndbai": {
        "file": "NDBaI",
        "title": "NDBaI (bareness index)",
        "unit": "1",
        "description": "(SWIR1 - TIR) / (SWIR1 + TIR), computed on Collection 2 digital-number equivalents.",
    },
    "albedo": {
        "file": "Albedo",
        "title": "Broadband albedo",
        "unit": "1",
        "description": "Weighted sum of surface reflectance bands 2-7 (weights after Silva et al., 2016).",
    },
}

# Values of the per-year source mask.
MASK_NODATA, MASK_OBSERVED, MASK_FILLED = 0, 1, 2


def write_cog(array: np.ndarray, profile: dict, path: Path, *, categorical: bool = False) -> None:
    """Write a single-band array as a COG, keeping the source grid (no resampling of values)."""
    src_profile = {
        "driver": "GTiff",
        "height": array.shape[0],
        "width": array.shape[1],
        "count": 1,
        "dtype": array.dtype.name,
        "crs": profile["crs"],
        "transform": profile["transform"],
        "nodata": MASK_NODATA if categorical else np.nan,
    }
    out_profile = cog_profiles.get("deflate")
    out_profile.update(blockxsize=256, blockysize=256, predictor=2 if categorical else 3)
    path.parent.mkdir(parents=True, exist_ok=True)
    with MemoryFile() as mem:
        with mem.open(**src_profile) as tmp:
            tmp.write(array, 1)
        with mem.open() as tmp:
            cog_translate(
                tmp,
                path,
                out_profile,
                overview_level=2,
                overview_resampling="nearest" if categorical else "average",
                quiet=True,
            )
    valid, errors, _ = cog_validate(path, quiet=True)
    if not valid:
        raise RuntimeError(f"{path} is not a valid COG: {errors}")


def read_band(path: Path) -> tuple[np.ndarray, dict]:
    with rasterio.open(path) as src:
        data = src.read(1).astype("float32")
        if src.nodata is not None and not np.isnan(src.nodata):
            data[data == src.nodata] = np.nan
        return data, src.profile.copy()


def footprint(mask: np.ndarray, profile: dict) -> tuple[dict, list[float]]:
    """Outline of the pixels that hold data, in WGS84."""
    data = (mask != MASK_NODATA).astype("uint8")
    parts = [shape(g) for g, v in shapes(data, mask=data.astype(bool), transform=profile["transform"]) if v == 1]
    outline = unary_union(parts).simplify(60)
    geom = transform_geom(profile["crs"], "EPSG:4326", mapping(outline), precision=6)
    return geom, [round(v, 6) for v in shape(geom).bounds]


def convert(source: Path, out: Path, years: list[int] | None = None) -> Path:
    source, out = Path(source).resolve(), Path(out).resolve()
    if out == source or source in out.parents:
        raise ValueError("Output must not be inside the source folder.")
    years = years or list(SCENES)

    # Remove only what this script generates.
    for sub in ("cog", "stac"):
        if (out / sub).exists():
            shutil.rmtree(out / sub)

    items: list[pystac.Item] = []
    samples: dict[str, list[np.ndarray]] = {v: [] for v in VARIABLES}
    bboxes: list[list[float]] = []
    grid = None

    for year in years:
        scene = SCENES[year]
        acquired = dt.datetime.strptime(scene.split("_")[-1], "%Y%m%d").replace(tzinfo=dt.timezone.utc)
        assets: dict[str, pystac.Asset] = {}
        year_mask = None
        profile = None

        for key, meta in VARIABLES.items():
            name = f"{meta['file']}_{year}.tif"
            filled, profile = read_band(source / "indices_filled" / name)
            raw, raw_profile = read_band(source / "indices" / name)

            this_grid = (profile["crs"], tuple(profile["transform"]), filled.shape)
            grid = grid or this_grid
            if this_grid != grid or (raw_profile["crs"], tuple(raw_profile["transform"]), raw.shape) != grid:
                raise ValueError(f"{name}: grid differs from the other rasters.")

            mask = np.full(filled.shape, MASK_NODATA, dtype="uint8")
            mask[np.isfinite(filled)] = MASK_FILLED
            mask[np.isfinite(filled) & np.isfinite(raw)] = MASK_OBSERVED
            if year_mask is None:
                year_mask = mask
            elif not np.array_equal(year_mask, mask):
                raise ValueError(f"{name}: gap-fill mask differs between variables in {year}.")

            write_cog(filled, profile, out / "cog" / f"{key}_{year}.tif")
            samples[key].append(filled[np.isfinite(filled)])
            assets[key] = pystac.Asset(
                href=f"../../../cog/{key}_{year}.tif",
                media_type=pystac.MediaType.COG,
                title=meta["title"],
                roles=["data"],
                extra_fields={"raster:bands": [{"data_type": "float32", "nodata": "nan", "unit": meta["unit"]}]},
            )

        write_cog(year_mask, profile, out / "cog" / f"source_{year}.tif", categorical=True)
        assets["source"] = pystac.Asset(
            href=f"../../../cog/source_{year}.tif",
            media_type=pystac.MediaType.COG,
            title="Observed / gap-filled mask (0 none, 1 observed, 2 gap-filled)",
            roles=["metadata"],
        )

        valid = year_mask != MASK_NODATA
        geometry, bbox = footprint(year_mask, profile)
        bboxes.append(bbox)
        item = pystac.Item(
            id=f"gkma-{year}",
            geometry=geometry,
            bbox=bbox,
            datetime=acquired,
            properties={
                "gkma:year": year,
                "gkma:scene": scene,
                "gkma:gap_filled_percent": round(100 * float((year_mask[valid] == MASK_FILLED).mean()), 2),
                "proj:code": profile["crs"].to_string(),
                "proj:shape": list(year_mask.shape),
                "proj:transform": list(profile["transform"])[:6],
            },
            stac_extensions=[
                "https://stac-extensions.github.io/projection/v2.0.0/schema.json",
                "https://stac-extensions.github.io/raster/v1.1.0/schema.json",
            ],
        )
        for k, asset in assets.items():
            item.add_asset(k, asset)
        items.append(item)
        print(f"{year}: {len(VARIABLES)} variables, {item.properties['gkma:gap_filled_percent']}% gap-filled")

    # One display range per variable across all years, so map colours are comparable.
    display = {}
    for key, arrays in samples.items():
        lo, hi = np.percentile(np.concatenate(arrays), [2, 98])
        display[key] = [round(float(lo), 4), round(float(hi), 4)]

    union = [
        min(b[0] for b in bboxes), min(b[1] for b in bboxes),
        max(b[2] for b in bboxes), max(b[3] for b in bboxes),
    ]
    collection = pystac.Collection(
        id="gkma-surface-heat",
        title="Greater Kumasi dry-season surface temperature and indices",
        description=(
            "One dry-season Landsat 8/9 scene per year at 30 m. Cloud gaps are filled from other years. "
            "Surface temperature, not air temperature. No field validation."
        ),
        extent=pystac.Extent(
            pystac.SpatialExtent([union]),
            pystac.TemporalExtent([[items[0].datetime, items[-1].datetime]]),
        ),
        # Not licensed for reuse until the author decides otherwise.
        license="other",
        extra_fields={
            "gkma:variables": {
                k: {"title": m["title"], "unit": m["unit"], "description": m["description"], "display_range": display[k]}
                for k, m in VARIABLES.items()
            }
        },
    )
    collection.add_items(items)

    catalog = pystac.Catalog(id="gkma", description="Static STAC catalogue for the GKMA surface heat rasters.")
    catalog.add_child(collection)
    catalog.normalize_hrefs(str(out / "stac"))
    catalog.save(catalog_type=pystac.CatalogType.SELF_CONTAINED)
    print(f"Catalogue written to {out / 'stac' / 'catalog.json'}")
    return out / "stac" / "catalog.json"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", default=os.environ.get("GKMA_SOURCE"), help="GKMA_Project folder (or GKMA_SOURCE)")
    parser.add_argument("--out", default=str(Path(__file__).parent / "data"))
    args = parser.parse_args()
    if not args.source:
        parser.error("give --source or set GKMA_SOURCE")
    convert(Path(args.source), Path(args.out))


if __name__ == "__main__":
    main()
