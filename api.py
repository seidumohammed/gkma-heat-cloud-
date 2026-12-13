"""Small read-only API over the COGs listed in the STAC catalogue.

GKMA_CATALOG may be a local path or an https URL. Rasters are read by window,
so a remote COG is fetched in parts through HTTP range requests.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np
import pystac
import rasterio
from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from rasterio.errors import RasterioIOError, WindowError
from rasterio.features import geometry_mask
from rasterio.warp import transform, transform_geom
from rasterio.windows import Window, from_bounds
from rio_tiler.colormap import cmap
from rio_tiler.errors import TileOutsideBounds
from rio_tiler.io import Reader
from shapely.geometry import mapping, shape

ROOT = Path(__file__).parent
GDAL_OPTIONS = {"GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR", "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif"}
COLORMAPS = {"lst": "inferno", "ndvi": "rdylgn", "ndbi": "rdylbu_r", "ndbai": "ylorbr", "albedo": "gray"}
MAX_VERTICES = 2000
RELATIVE_COLORMAP = "rdbu_r"

CAVEATS = [
    "Land surface temperature, not air temperature.",
    "One dry-season scene per year on different dates; differences between years are not a trend.",
    "Cloud gaps are filled from other years.",
    "No field validation.",
]

app = FastAPI(title="GKMA surface heat API", version="0.1.0")
app.mount("/vendor", StaticFiles(directory=ROOT / "static" / "vendor"), name="vendor")


@lru_cache(maxsize=1)
def catalogue() -> dict[str, Any]:
    href = os.environ.get("GKMA_CATALOG") or str(ROOT / "data" / "stac" / "catalog.json")
    if "://" not in href:
        href = str(Path(href).resolve())
        if not Path(href).exists():
            raise HTTPException(503, "Catalogue not found. Run convert.py or set GKMA_CATALOG.")
    collection = next(pystac.Catalog.from_file(href).get_children())
    years = {}
    for item in collection.get_items():
        years[item.properties["gkma:year"]] = {
            "item": item,
            "assets": {k: a.get_absolute_href() for k, a in item.assets.items()},
        }
    return {
        "variables": collection.extra_fields["gkma:variables"],
        "years": dict(sorted(years.items())),
        "bbox": collection.extent.spatial.bboxes[0],
    }


def check_variable(variable: str) -> None:
    if variable not in catalogue()["variables"]:
        raise HTTPException(404, f"Unknown variable '{variable}'. Use one of {list(catalogue()['variables'])}.")


def check_years(years: list[int] | None) -> list[int]:
    available = catalogue()["years"]
    if not years:
        return list(available)
    missing = [y for y in years if y not in available]
    if missing:
        raise HTTPException(404, f"No data for {missing}. Available: {list(available)}.")
    return sorted(set(years))


def open_raster(href: str) -> rasterio.DatasetReader:
    try:
        return rasterio.open(href)
    except RasterioIOError as exc:
        raise HTTPException(502, "A raster could not be opened.") from exc


@lru_cache(maxsize=256)
def scene_median(href: str) -> float:
    """Median of every pixel with data in one raster (one variable on one date)."""
    with rasterio.Env(**GDAL_OPTIONS), open_raster(href) as src:
        data = src.read(1)
    return float(np.median(data[np.isfinite(data)].astype("float64")))


def relative_half_range(variable: str) -> float:
    low, high = catalogue()["variables"][variable]["display_range"]
    return round((high - low) / 2, 4)


OBSERVED = 1  # value of the source mask for pixels that were not gap-filled


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/layers")
def layers() -> dict[str, Any]:
    cat = catalogue()
    return {
        "variables": cat["variables"],
        "years": [
            {
                "year": year,
                "date": entry["item"].datetime.date().isoformat(),
                "scene": entry["item"].properties["gkma:scene"],
                "gap_filled_percent": entry["item"].properties["gkma:gap_filled_percent"],
            }
            for year, entry in cat["years"].items()
        ],
        "bbox": cat["bbox"],
        "caveats": CAVEATS,
    }


@app.get("/point")
def point(
    lon: float = Query(ge=-180, le=180),
    lat: float = Query(ge=-90, le=90),
    variable: str = "lst",
    year: list[int] | None = Query(default=None),
) -> dict[str, Any]:
    check_variable(variable)
    results = []
    with rasterio.Env(**GDAL_OPTIONS):
        for y in check_years(year):
            assets = catalogue()["years"][y]["assets"]
            with open_raster(assets[variable]) as src:
                xs, ys = transform("EPSG:4326", src.crs, [lon], [lat])
                row, col = src.index(xs[0], ys[0])
                if not (0 <= row < src.height and 0 <= col < src.width):
                    raise HTTPException(404, "Point is outside the raster extent.")
                window = Window(col, row, 1, 1)
                value = float(src.read(1, window=window)[0, 0])
            with open_raster(assets["source"]) as src:
                code = int(src.read(1, window=window)[0, 0])
            results.append(
                {
                    "year": y,
                    "value": round(value, 4) if np.isfinite(value) else None,
                    "source": {0: None, 1: "observed", 2: "gap-filled"}[code],
                    "scene_median": round(scene_median(assets[variable]), 4),
                }
            )
    if all(r["value"] is None for r in results):
        raise HTTPException(404, "No data at this point (outside the study area).")
    return {
        "lon": lon,
        "lat": lat,
        "variable": variable,
        "unit": catalogue()["variables"][variable]["unit"],
        "results": results,
        "caveats": CAVEATS,
    }


class StatsRequest(BaseModel):
    geometry: dict[str, Any] = Field(description="GeoJSON Polygon or MultiPolygon in WGS84 (lon, lat).")
    variable: str = "lst"
    years: list[int] | None = None
    observed_only: bool = False


def parse_polygon(geometry: dict[str, Any]):
    if geometry.get("type") not in ("Polygon", "MultiPolygon"):
        raise HTTPException(422, "geometry must be a GeoJSON Polygon or MultiPolygon.")
    try:
        geom = shape(geometry)
        coords = np.array(
            [xy for poly in getattr(geom, "geoms", [geom]) for ring in [poly.exterior, *poly.interiors] for xy in ring.coords],
            dtype="float64",
        )
    except Exception as exc:
        raise HTTPException(422, "geometry could not be parsed.") from exc
    if geom.is_empty or not geom.is_valid:
        raise HTTPException(422, "geometry is empty or invalid (for example self-intersecting).")
    if len(coords) > MAX_VERTICES:
        raise HTTPException(422, f"geometry has more than {MAX_VERTICES} vertices.")
    if not np.isfinite(coords).all() or (np.abs(coords[:, 0]) > 180).any() or (np.abs(coords[:, 1]) > 90).any():
        raise HTTPException(422, "coordinates must be longitude and latitude in degrees.")
    return geom


@app.post("/stats")
def stats(request: StatsRequest) -> dict[str, Any]:
    check_variable(request.variable)
    geom = parse_polygon(request.geometry)
    results = []
    with rasterio.Env(**GDAL_OPTIONS):
        for y in check_years(request.years):
            assets = catalogue()["years"][y]["assets"]
            with open_raster(assets[request.variable]) as src:
                projected = shape(transform_geom("EPSG:4326", src.crs, mapping(geom)))
                try:
                    window = (
                        from_bounds(*projected.bounds, transform=src.transform)
                        .round_offsets(op="floor")
                    )
                    # Pad by a pixel so rounding cannot clip the polygon edge.
                    exact = from_bounds(*projected.bounds, transform=src.transform)
                    window = Window(
                        window.col_off,
                        window.row_off,
                        int(np.ceil(exact.col_off + exact.width) - window.col_off),
                        int(np.ceil(exact.row_off + exact.height) - window.row_off),
                    ).intersection(Window(0, 0, src.width, src.height))
                except WindowError as exc:
                    raise HTTPException(404, "Polygon is outside the raster extent.") from exc
                data = src.read(1, window=window)
                affine = src.window_transform(window)
                pixel_area = abs(src.transform.a * src.transform.e)

            inside = geometry_mask([mapping(projected)], data.shape, affine, invert=True)
            small = not inside.any()
            if small:  # no pixel centre falls inside: use every pixel the polygon touches
                inside = geometry_mask([mapping(projected)], data.shape, affine, invert=True, all_touched=True)
            keep = inside & np.isfinite(data)
            if not keep.any():
                raise HTTPException(404, "No data inside this polygon (outside the study area).")

            with open_raster(assets["source"]) as src:
                codes = src.read(1, window=window)
            if request.observed_only:
                keep &= codes == OBSERVED
                if not keep.any():
                    continue

            values = data[keep].astype("float64")
            p10, median, p90 = np.percentile(values, [10, 50, 90])
            results.append(
                {
                    "year": y,
                    "scene_median": round(scene_median(assets[request.variable]), 4),
                    "pixels": int(keep.sum()),
                    "mean": round(float(values.mean()), 4),
                    "std": round(float(values.std()), 4),
                    "min": round(float(values.min()), 4),
                    "p10": round(float(p10), 4),
                    "median": round(float(median), 4),
                    "p90": round(float(p90), 4),
                    "max": round(float(values.max()), 4),
                    "gap_filled_percent": round(100 * float((codes[keep] == 2).mean()), 2),
                    # Share of the drawn polygon that has data; below 1 means it extends past the study area.
                    "data_coverage": None if small else round(min(1.0, keep.sum() * pixel_area / projected.area), 3),
                    "smaller_than_pixel": small,
                }
            )
    if not results:
        raise HTTPException(404, "No observed pixels inside this polygon.")
    return {
        "variable": request.variable,
        "unit": catalogue()["variables"][request.variable]["unit"],
        "results": results,
        "caveats": CAVEATS,
    }


@app.get("/summary/{variable}/{year}")
def summary(
    variable: str,
    year: int,
    minimum: float | None = Query(default=None, alias="min"),
    maximum: float | None = Query(default=None, alias="max"),
    relative: bool = False,
    observed: bool = False,
) -> dict[str, Any]:
    """How much of the study area passes the filters on one date."""
    check_variable(variable)
    check_years([year])
    assets = catalogue()["years"][year]["assets"]
    with rasterio.Env(**GDAL_OPTIONS):
        with open_raster(assets[variable]) as src:
            data = src.read(1)
            pixel_area = abs(src.transform.a * src.transform.e)
        with open_raster(assets["source"]) as src:
            codes = src.read(1)
    median = scene_median(assets[variable])
    offset = median if relative else 0.0  # limits are given in the units on screen
    usable = np.isfinite(data)
    total = int(usable.sum())
    if observed:
        usable &= codes == OBSERVED
    values = data[usable].astype("float64")
    shown = np.ones(values.shape, dtype=bool)
    if minimum is not None:
        shown &= values >= minimum + offset
    if maximum is not None:
        shown &= values <= maximum + offset
    p10, p90 = np.percentile(values, [10, 90]) - offset
    return {
        "pixels": int(shown.sum()),
        "percent": round(100 * float(shown.sum()) / total, 2),
        "km2": round(float(shown.sum()) * pixel_area / 1e6, 3),
        "p10": round(float(p10), 4),
        "p90": round(float(p90), 4),
        "scene_median": round(median, 4),
    }


@app.get("/legend/{variable}")
def legend(variable: str, relative: bool = False) -> dict[str, Any]:
    check_variable(variable)
    colours = cmap.get(RELATIVE_COLORMAP if relative else COLORMAPS.get(variable, "viridis"))
    half = relative_half_range(variable)
    return {
        "range": [-half, half] if relative else catalogue()["variables"][variable]["display_range"],
        "unit": catalogue()["variables"][variable]["unit"],
        "colours": ["#%02x%02x%02x" % colours[i][:3] for i in (0, 51, 102, 153, 204, 255)],
    }


@app.get("/tiles/{variable}/{year}/{z}/{x}/{y}.png")
def tile(
    variable: str,
    year: int,
    z: int,
    x: int,
    y: int,
    relative: bool = False,
    minimum: float | None = Query(default=None, alias="min"),
    maximum: float | None = Query(default=None, alias="max"),
    observed: bool = False,
) -> Response:
    check_variable(variable)
    check_years([year])
    if not (0 <= z <= 18 and 0 <= x < 2**z and 0 <= y < 2**z):
        raise HTTPException(404, "Tile index out of range.")
    assets = catalogue()["years"][year]["assets"]
    href = assets[variable]
    low, high = catalogue()["variables"][variable]["display_range"]
    colormap = COLORMAPS.get(variable, "viridis")
    offset = scene_median(href) if relative else 0.0
    if relative:  # centre the colours on that date's median
        median, half = scene_median(href), relative_half_range(variable)
        low, high, colormap = median - half, median + half, RELATIVE_COLORMAP
    try:
        with rasterio.Env(**GDAL_OPTIONS):
            with Reader(href) as reader:
                image = reader.tile(x, y, z)
            hidden = np.zeros(image.array.shape, dtype=bool)
            if minimum is not None:
                hidden |= image.array.data < minimum + offset
            if maximum is not None:
                hidden |= image.array.data > maximum + offset
            if observed:
                with Reader(assets["source"]) as reader:
                    hidden |= reader.tile(x, y, z).array.data != OBSERVED
    except TileOutsideBounds:
        return Response(status_code=204)
    image.array = np.ma.array(image.array.data, mask=np.ma.getmaskarray(image.array) | hidden)
    image.rescale(in_range=((low, high),))
    png = image.render(img_format="PNG", colormap=cmap.get(colormap))
    return Response(png, media_type="image/png", headers={"Cache-Control": "public, max-age=3600"})


@app.get("/")
def index() -> FileResponse:
    return FileResponse(ROOT / "static" / "index.html")
