"""Tests run on small synthetic rasters, so they need no thesis data."""

import re
import sys
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import morecantile
import numpy as np
import pytest
import rasterio
from fastapi.testclient import TestClient
from rasterio.transform import from_origin
from rasterio.warp import transform
from rasterio.windows import Window
from rio_cogeo.cogeo import cog_validate

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import api  # noqa: E402
import convert  # noqa: E402

CRS, X0, Y0, RES, SIZE = "EPSG:32630", 650000.0, 745000.0, 30.0, 100


def lonlat(col, row):
    """WGS84 position of a pixel-grid location (fractions allowed)."""
    lon, lat = transform(CRS, "EPSG:4326", [X0 + col * RES], [Y0 - row * RES])
    return lon[0], lat[0]


def box(col0, row0, col1, row1):
    ring = [lonlat(col0, row0), lonlat(col1, row0), lonlat(col1, row1), lonlat(col0, row1), lonlat(col0, row0)]
    return {"type": "Polygon", "coordinates": [ring]}


def write(path, array):
    path.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(
        path, "w", driver="GTiff", height=array.shape[0], width=array.shape[1], count=1,
        dtype="float32", crs=CRS, transform=from_origin(X0, Y0, RES, RES), nodata=np.nan,
    ) as dst:
        dst.write(array.astype("float32"), 1)


def make_source(root, years):
    """value = base + column. Columns >= 80 are nodata. Rows 0-9 are gap-filled."""
    columns = np.tile(np.arange(SIZE, dtype="float32"), (SIZE, 1))
    for i, year in enumerate(years):
        for meta in convert.VARIABLES.values():
            filled = 20 + i + columns
            filled[:, 80:] = np.nan
            raw = filled.copy()
            raw[:10, :] = np.nan
            write(root / "indices_filled" / f"{meta['file']}_{year}.tif", filled)
            write(root / "indices" / f"{meta['file']}_{year}.tif", raw)


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    source = tmp_path_factory.mktemp("source")
    out = tmp_path_factory.mktemp("out")
    make_source(source, [2014, 2015])
    return source, out, convert.convert(source, out, years=[2014, 2015])


@pytest.fixture()
def client(built, monkeypatch):
    monkeypatch.setenv("GKMA_CATALOG", str(built[2]))
    api.catalogue.cache_clear()
    yield TestClient(api.app)
    api.catalogue.cache_clear()


def test_outputs_are_valid_cogs_with_same_values(built):
    source, out, _ = built
    cogs = sorted((out / "cog").glob("*.tif"))
    assert len(cogs) == 12  # 5 variables + 1 mask, 2 years
    assert all(cog_validate(p, quiet=True)[0] for p in cogs)
    with rasterio.open(out / "cog" / "lst_2014.tif") as a, rasterio.open(source / "indices_filled" / "LST_2014.tif") as b:
        np.testing.assert_array_equal(a.read(1), b.read(1))
        assert a.transform == b.transform and a.crs == b.crs


def test_refuses_to_write_inside_source(built):
    source = built[0]
    with pytest.raises(ValueError):
        convert.convert(source, source / "out", years=[2014])


def test_layers(client):
    body = client.get("/layers").json()
    assert [y["year"] for y in body["years"]] == [2014, 2015]
    assert body["years"][0]["date"] == "2014-01-08"
    assert body["years"][0]["gap_filled_percent"] == 10.0
    assert set(body["variables"]) == set(convert.VARIABLES)


def test_point_values_and_source_flag(client):
    lon, lat = lonlat(5.5, 50.5)
    body = client.get("/point", params={"lon": lon, "lat": lat}).json()
    assert [(r["value"], r["source"]) for r in body["results"]] == [(25.0, "observed"), (26.0, "observed")]
    lon, lat = lonlat(5.5, 2.5)
    body = client.get("/point", params={"lon": lon, "lat": lat, "year": 2015}).json()
    assert body["results"] == [{"year": 2015, "value": 26.0, "source": "gap-filled", "scene_median": 60.5}]


def test_point_errors(client):
    lon, lat = lonlat(90.5, 50.5)  # inside the grid, no data
    assert client.get("/point", params={"lon": lon, "lat": lat}).status_code == 404
    assert client.get("/point", params={"lon": 0, "lat": 0}).status_code == 404
    assert client.get("/point", params={"lon": 500, "lat": 0}).status_code == 422
    assert client.get("/point", params={"lon": lon, "lat": lat, "variable": "x"}).status_code == 404
    assert client.get("/point", params={"lon": lon, "lat": lat, "year": 2017}).status_code == 404


def test_stats(client):
    # Pixel columns 10-19 and rows 5-14: values 30..39, half the rows gap-filled.
    r = client.post("/stats", json={"geometry": box(10, 5, 20, 15), "years": [2014]})
    assert r.status_code == 200
    s = r.json()["results"][0]
    assert s["pixels"] == 100
    assert (s["min"], s["mean"], s["median"], s["max"]) == (30.0, 34.5, 34.5, 39.0)
    assert s["gap_filled_percent"] == 50.0
    assert s["data_coverage"] == pytest.approx(1.0, abs=0.01)


def test_stats_partial_coverage_and_tiny_polygon(client):
    half = client.post("/stats", json={"geometry": box(70, 20, 90, 30), "years": [2014]}).json()["results"][0]
    assert half["pixels"] == 100 and half["data_coverage"] == pytest.approx(0.5, abs=0.01)
    tiny = client.post("/stats", json={"geometry": box(10.1, 20.1, 10.3, 20.3), "years": [2014]}).json()["results"][0]
    assert tiny["smaller_than_pixel"] is True and tiny["mean"] == 30.0 and tiny["data_coverage"] is None


def test_stats_rejects_bad_geometry(client):
    bowtie = {"type": "Polygon", "coordinates": [[lonlat(0, 0), lonlat(10, 10), lonlat(10, 0), lonlat(0, 10), lonlat(0, 0)]]}
    assert client.post("/stats", json={"geometry": bowtie}).status_code == 422
    assert client.post("/stats", json={"geometry": {"type": "Point", "coordinates": [0, 0]}}).status_code == 422
    assert client.post("/stats", json={"geometry": {"type": "Polygon", "coordinates": "x"}}).status_code == 422
    far = {"type": "Polygon", "coordinates": [[[0, 0], [0.1, 0], [0.1, 0.1], [0, 0]]]}
    assert client.post("/stats", json={"geometry": far}).status_code == 404
    assert client.post("/stats", json={"geometry": box(85, 20, 95, 30)}).status_code == 404


def test_tiles_legend_and_index(client):
    t = morecantile.tms.get("WebMercatorQuad").tile(*lonlat(40, 50), 14)
    r = client.get(f"/tiles/lst/2014/{t.z}/{t.x}/{t.y}.png")
    assert r.status_code == 200 and r.content.startswith(b"\x89PNG")
    assert client.get("/tiles/lst/2014/14/0/0.png").status_code == 204
    assert client.get("/tiles/lst/2014/2/9/0.png").status_code == 404
    assert len(client.get("/legend/lst").json()["colours"]) == 6
    assert client.get("/").status_code == 200
    assert client.get("/vendor/leaflet.js").status_code == 200


def test_relative_to_scene_median(client):
    # Data columns are 0-79, so the 2014 median is 20 + 39.5.
    lon, lat = lonlat(5.5, 50.5)
    point = client.get("/point", params={"lon": lon, "lat": lat, "year": 2014}).json()["results"][0]
    assert point["scene_median"] == 59.5
    area = client.post("/stats", json={"geometry": box(10, 5, 20, 15), "years": [2015]}).json()["results"][0]
    assert area["scene_median"] == 60.5

    legend = client.get("/legend/lst", params={"relative": True}).json()
    low, high = legend["range"]
    assert low == -high and high > 0
    assert legend["colours"] != client.get("/legend/lst").json()["colours"]

    t = morecantile.tms.get("WebMercatorQuad").tile(*lonlat(40, 50), 14)
    url = f"/tiles/lst/2014/{t.z}/{t.x}/{t.y}.png"
    relative = client.get(url, params={"relative": True})
    assert relative.status_code == 200 and relative.content != client.get(url).content


def test_summary_filters(client):
    # 2014: columns 0-79 hold 20-99; rows 0-9 of 100 are gap-filled.
    base = client.get("/summary/lst/2014").json()
    assert (base["pixels"], base["percent"], base["km2"]) == (8000, 100.0, 7.2)
    assert client.get("/summary/lst/2014", params={"min": 30, "max": 39}).json()["percent"] == 12.5
    assert client.get("/summary/lst/2014", params={"observed": True}).json()["percent"] == 90.0
    # Relative limits are measured from the median, 59.5.
    assert client.get("/summary/lst/2014", params={"min": 0, "relative": True}).json()["percent"] == 50.0
    assert client.get("/summary/lst/2017").status_code == 404


def test_observed_only_stats_and_filtered_tiles(client):
    body = {"geometry": box(10, 5, 20, 15), "years": [2014], "observed_only": True}
    s = client.post("/stats", json=body).json()["results"][0]
    assert s["pixels"] == 50 and s["gap_filled_percent"] == 0.0
    only_filled = {"geometry": box(10, 0, 20, 8), "observed_only": True}
    assert client.post("/stats", json=only_filled).status_code == 404

    t = morecantile.tms.get("WebMercatorQuad").tile(*lonlat(40, 50), 14)
    url = f"/tiles/lst/2014/{t.z}/{t.x}/{t.y}.png"
    plain = client.get(url).content
    for params in ({"min": 60}, {"max": 60}):
        response = client.get(url, params=params)
        assert response.status_code == 200 and response.content != plain
    assert client.get(url, params={"observed": True}).status_code == 200


class RangeHandler(SimpleHTTPRequestHandler):
    """Static server with Range support, as object storage provides."""

    served: list[int] = []

    def log_message(self, *args):
        pass

    def do_HEAD(self):
        self._send(body=False)

    def do_GET(self):
        self._send(body=True)

    def _send(self, body):
        path = Path(self.translate_path(self.path))
        if path.is_dir():
            path = path / "index.html"
        if not path.is_file():
            self.send_error(404)
            return
        data = path.read_bytes()
        match = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        if match:
            start = int(match[1])
            end = min(int(match[2] or len(data) - 1), len(data) - 1)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
            data = data[start : end + 1]
        else:
            self.send_response(200)
        self.send_header("Content-Type", self.guess_type(str(path)))
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if body:
            self.served.append(len(data))
            self.wfile.write(data)


def test_remote_window_read_fetches_only_part_of_the_file(tmp_path):
    noise = np.random.default_rng(0).random((2048, 2048)).astype("float32")  # does not compress away
    profile = {"crs": CRS, "transform": from_origin(X0, Y0, RES, RES)}
    convert.write_cog(noise, profile, tmp_path / "big.tif")
    size = (tmp_path / "big.tif").stat().st_size

    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(RangeHandler, directory=str(tmp_path)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        RangeHandler.served.clear()
        with rasterio.Env(**api.GDAL_OPTIONS, GDAL_HTTP_PROXY=""):
            with rasterio.open(f"http://127.0.0.1:{server.server_port}/big.tif") as src:
                value = src.read(1, window=Window(1000, 1000, 1, 1))[0, 0]
    finally:
        server.shutdown()
    assert value == noise[1000, 1000]
    assert 0 < sum(RangeHandler.served) < size / 5
