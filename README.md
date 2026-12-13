# Greater Kumasi surface heat, cloud-native

Annual dry-season land surface temperature (LST) and four surface indices for the Greater Kumasi Metropolitan Area, served as Cloud-Optimised GeoTIFFs (COGs) with a STAC catalogue, a small read-only API and a web map. It grew out of my MPhil work on surface urban heat.

**Live map:** https://seidumohammed.github.io/gkma-heat-cloud-/

**Preliminary data.** The thesis has not yet been examined or published. The rasters may change, and no licence to reuse them is granted.

## What is in it

| Part | File | What it does |
|---|---|---|
| Conversion | `convert.py` | Writes COGs and a static STAC catalogue from the thesis rasters. Reads the source folder only. |
| API | `api.py` | Point values, polygon statistics and map tiles, using windowed reads. |
| Web map | `static/index.html` | Layer and year selection, point and area queries, chart, GeoJSON upload, downloads, shareable links. |
| Browser backend | `static/backend.js` | Does the API's work in the browser, for static hosting. |
| Site build | `build_site.py` | Writes the GitHub Pages site and the published data to `docs/`. |
| Tests | `tests/test_pipeline.py` | Run on synthetic rasters, so no thesis data is needed. |

Layers: LST (°C), NDVI, NDBI, NDBaI and broadband albedo for 2014-2016 and 2019-2025, plus one mask per year marking each pixel as observed or gap-filled. All are 30 m, UTM zone 30N (EPSG:32630), on one 746 x 573 grid. The output is about 50 MB. Values are copied without resampling.

The thesis model, its SHAP rasters and the hotspot layers are deliberately left out.

## Run it

Python 3.12, from this folder:

```powershell
python -m venv .venv
```

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

```powershell
.\.venv\Scripts\python.exe convert.py --source "<path to the thesis GKMA_Project folder>"
```

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

```powershell
.\.venv\Scripts\python.exe -m uvicorn api:app --port 5650
```

Then open http://localhost:5650. Interactive API documentation is at `/docs`. The map needs an internet connection for the OpenStreetMap basemap.

## Using the map

- **Point or area:** click the map, press **Draw area**, or press **Load GeoJSON** (WGS84, first Polygon or MultiPolygon, up to 2 MB and 2000 vertices). A loaded file stays in your browser on the Pages site; with `api.py` its geometry is sent to the server.
- **Filters:** show only pixels within a value range (typed, or the top or bottom 10% of that date), and optionally hide gap-filled pixels. The share of the study area on screen is reported. The value range changes the map only; **Observed pixels only** also applies to point and area results.
- **Year buttons:** leave years out of the chart, table and CSV. **Previous**, **Play** and **Next** step the map through the years. Play holds each year for 2 to 6 seconds, depending on the speed chosen, after it has drawn.
- **Map buttons:** return to the whole area, hide the basemap, or reset everything.
- **Chart:** one mark for each date. The dates are deliberately not joined.
- **Relative to that date's median:** subtracts the median of all study-area pixels (gap-filled ones included) on the same date. It removes the overall warmth or coolness of a scene, so places can be compared across dates. It does not make the record a trend.
- **Download CSV / Download area:** the full values behind the table, and the polygon as GeoJSON. CSV values are not made relative; `scene_median` is included.
- **Copy link:** keeps the layer, year, view mode, filters, and a point or a polygon of up to 40 corners.

## API

| Request | Returns |
|---|---|
| `GET /layers` | Variables, years, scene dates, share of gap-filled pixels |
| `GET /point?lon=-1.62&lat=6.69&variable=lst` | Value in each year, marked observed or gap-filled (`&year=2020` to filter) |
| `POST /stats` | Count, mean, std, min, p10, median, p90, max, gap-filled share and data coverage inside a polygon |
| `GET /tiles/{variable}/{year}/{z}/{x}/{y}.png` | Map tile |
| `GET /summary/{variable}/{year}` | Pixels, percent and km² passing `min`, `max`, `relative` and `observed`, with that date's p10 and p90 |
| `GET /legend/{variable}` | Colour range, fixed across years |

Point and area results include `scene_median`. Add `relative=true` to the tile and legend requests for median-centred colours. Tiles also take `min`, `max` and `observed`. `/stats` takes `"observed_only": true` and leaves out years with no observed pixel in the polygon.

Body for `/stats` (`years` is optional):

```json
{"variable": "lst", "years": [2020], "geometry": {"type": "Polygon", "coordinates": [[[-1.63, 6.70], [-1.61, 6.70], [-1.61, 6.68], [-1.63, 6.68], [-1.63, 6.70]]]}}
```

A pixel counts when its centre is inside the polygon. For a polygon too small to contain a centre, every touched pixel is used and the response says so.

Set `GKMA_CATALOG` to a local path or an `https://` URL of `catalog.json`. With a URL, GDAL fetches only the parts of each COG it needs through HTTP range requests.

## How the source rasters were made

From the thesis processing notebook:

- One Landsat 8 or 9 Collection 2 Level 2 scene per year (path 194, row 055), taken in January-February or November-December. Scene identifiers are in `convert.py` and in each STAC item.
- Cloud, dilated cloud, cirrus and cloud shadow removed using `QA_PIXEL`.
- 2017 and 2018 excluded because too little of the area remained after masking.
- Remaining gaps filled with a temporal median from other years.
- NDBaI is computed on digital-number equivalents of the SWIR1 and thermal bands, so its values are not comparable with NDBaI computed another way.

This repository starts from those rasters. It does not rebuild them from the Landsat archive, so the conversion can only be rerun by someone who holds them. The converted outputs are in `docs/data`.

## Limits

- **Surface temperature, not air temperature.** It is not what a person feels, and it is not a health or heat-risk measure.
- **Mid-morning only.** Landsat passes at about 10:00 local time. Night-time and afternoon heat are not shown.
- **Not a trend.** Each year is a single scene on a different date, with different weather. A warmer year here does not show that the city warmed.
- **Gap-filled pixels are estimates** from other years. The share is under 4% in every year except 2021, where it is about 20%.
- **No field validation.** Neither temperature nor indices were checked against ground measurements.
- **Thermal detail is coarser than 30 m.** The Landsat thermal sensor has a native resolution of 100 m; the product is resampled to 30 m.
- **Area statistics describe pixels,** not people, buildings or administrative averages, and carry no uncertainty estimate.
- **Not built for load.** No authentication, rate limiting or response cache. Large polygons read every year in turn.
- **Tested** on Windows with synthetic data. One point and one polygon were checked against the source rasters, and the browser version against the Python API, for all years. The browser version has no automated tests.

## Static site on GitHub Pages

GitHub Pages serves files only, so the published map does not run `api.py`. `static/backend.js` reads the same COGs with [geotiff.js](https://geotiffjs.github.io/), using HTTP range requests for point and area queries. Map display loads each selected layer whole (about 1 MB) and draws its half-size overview first, while the rest arrives. `build_site.py` writes `data/catalogue.json`, which gathers what the page needs from the STAC catalogue into one request. The libraries are in `static/vendor`, so the page does not wait for another server.

```powershell
.\.venv\Scripts\python.exe build_site.py
```

```powershell
.\.venv\Scripts\python.exe serve_docs.py
```

Pages is set to publish the `docs` folder of the `main` branch. The catalogue is at `data/stac/catalog.json` under the site address, so the Python API can also read the published data by setting `GKMA_CATALOG` to that URL.

## Credits and terms

- Landsat data are courtesy of the U.S. Geological Survey.
- The albedo weights follow Silva et al. (2016).
- The rasters are clipped to a study-area boundary, which is not included here.
- Basemap © OpenStreetMap contributors. Their tile server is for light use only.
- The STAC catalogue lists the data licence as `other`: no reuse is granted.
