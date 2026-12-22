"""State LiDAR answers are kept on disk in score model v2, and v1 is unchanged.

Fixtures in fixtures/lidar_store are real response bodies fetched once on
2026-12-22 through the URLs lidar.py builds (public city-centre points). The
two *_error.json bodies are what ArcGIS sends for a failed request: HTTP 200.
`v1_golden.json` was recorded by running this file against origin/master
cd5c067, before the store existed: LIDAR_V1_RECORD=<path> pytest <this file>.
"""
from __future__ import annotations

import gzip
import json
import os
import sqlite3
from pathlib import Path

import numpy as np
import pytest

rasterio = pytest.importorskip("rasterio")

from property_scores.common import lidar_local, model_version, terrain
from property_scores.flood import lidar, local_overlays, study_depth
from property_scores.flood import score as fs

try:
    from property_scores.flood import lidar_store as store
except ImportError:  # recording the golden on the code before the store
    store = None

FIX = Path(__file__).parent / "fixtures" / "lidar_store"
GOLDEN = FIX / "v1_golden.json"

NSW = ("NSW", -33.8150, 151.0011)
VIC = ("VIC", -37.8136, 144.9631)
QLD = ("QLD", -27.4690, 153.0235)
POINTS = {"NSW": NSW, "VIC": VIC, "QLD": QLD}

NSW_TIF = gzip.decompress((FIX / "nsw_window.tif.gz").read_bytes())
VIC_JSON = gzip.decompress((FIX / "vic_contours.json.gz").read_bytes())
QLD_LIDAR = (FIX / "qld_identify_lidar.json").read_bytes()
QLD_SRTM = (FIX / "qld_identify_srtm.json").read_bytes()
VIC_ERROR = (FIX / "vic_error.json").read_bytes()
NSW_ERROR = (FIX / "nsw_error.json").read_bytes()


def _tif(lat, lng, value_at):
    """A small F32 window centred on the point, like exportImage returns."""
    px, n = 0.0001, 100
    arr = np.array([[value_at(r, c) for c in range(n)] for r in range(n)],
                   dtype="float32")
    with rasterio.MemoryFile() as mf:
        with mf.open(driver="GTiff", width=n, height=n, count=1, dtype="float32",
                     crs="EPSG:4326", nodata=-9999.0,
                     transform=rasterio.transform.from_origin(
                         lng - px * n / 2, lat + px * n / 2, px, px)) as dst:
            dst.write(arr, 1)
        return mf.read()


QLD_TIF = _tif(QLD[1], QLD[2], lambda r, c: 10.0 + 0.05 * c)
NODATA_TIF = _tif(NSW[1], NSW[2], lambda r, c: -9999.0)


class Remote:
    """The state services: url prefix -> body. No match means a timeout."""

    def __init__(self):
        self.calls = 0
        self.routes = {}

    def http(self, url):
        self.calls += 1
        for prefix in sorted(self.routes, key=len, reverse=True):
            if url.startswith(prefix):
                return self.routes[prefix]
        return None

    def healthy(self):
        self.routes = {
            lidar._RASTER["NSW"]: NSW_TIF,
            lidar._CONTOUR["VIC"]["url"]: VIC_JSON,
            lidar._RASTER["QLD"] + "/identify": QLD_LIDAR,
            lidar._RASTER["QLD"] + "/exportImage": QLD_TIF}

    def body(self, prefix, raw):
        self.routes[prefix] = raw

    def all_answer(self, raw):
        self.routes = {} if raw is None else {"https://": raw}

    def down(self):
        self.all_answer(None)


def restart():
    """What a worker restart does: every in-memory cache is gone."""
    for name in ("_WIN_CACHE", "_CAT_CACHE", "_CTR_CACHE"):
        getattr(lidar, name).clear()
    if store:
        store._READS.clear()


@pytest.fixture
def remote(monkeypatch, tmp_path):
    r = Remote()
    monkeypatch.setattr(lidar, "_http", r.http)
    if store:
        monkeypatch.setattr(store, "STORE_DB", str(tmp_path / "store.sqlite"))
    restart()
    monkeypatch.setattr(lidar_local, "available", lambda: False)
    # DEM-H reads a sloped 30 m surface that disagrees with every LiDAR read.
    monkeypatch.setattr(terrain, "available", lambda: True)
    monkeypatch.setattr(terrain, "elevation",
                        lambda la, ln: 100.0 + (la + 40) * 3000 + (ln - 140) * 100)
    # The rest of the score is held fixed, with water evidence so HAND matters.
    monkeypatch.setattr(local_overlays, "check", lambda s, la, ln: {
        "worst": None, "hit_zones": [], "trust": "full", "warnings": []})
    monkeypatch.setattr(fs, "_water_proximity_local", lambda la, ln: {
        "max_occurrence_pct": 60, "wet_cells": 5, "flood_cells": 5,
        "total_cells": 100, "nearest_water_m": 40, "mean_occurrence_pct": 36})
    monkeypatch.setattr(fs, "_query_ifd", lambda la, ln: None)
    monkeypatch.setattr(study_depth, "depth_at", lambda la, ln: None)
    yield r
    restart()


@pytest.fixture
def v2(monkeypatch, remote):
    monkeypatch.setenv(model_version.ENV_VAR, "v2")
    return remote


def _score(point):
    state, lat, lng = point
    out = fs.flood_score(lat, lng)
    assert out["state"] == state
    return out


def _rows():
    if not os.path.exists(store.STORE_DB):
        return []
    with sqlite3.connect(store.STORE_DB) as c:
        return [json.loads(v) for (v,) in c.execute("SELECT v FROM cache")]


def _age(days):
    """Make every stored answer `days` old."""
    with sqlite3.connect(store.STORE_DB) as c:
        for k, v in c.execute("SELECT k, v FROM cache").fetchall():
            row = json.loads(v)
            row["fetched_ts"] -= days * 86400
            c.execute("UPDATE cache SET v = ? WHERE k = ?", (json.dumps(row), k))


# --- v1 ---------------------------------------------------------------------

def _v1_run(remote):
    """Full v1 payloads, and the exact URLs asked, through up / down / errors."""
    urls, inner = [], lidar._http

    def spy(url):
        urls.append(url)
        return inner(url)

    lidar._http = spy
    out = {}
    try:
        for name, p in POINTS.items():
            steps = {}
            remote.healthy()
            restart()
            steps["up"] = _score(p)
            remote.down()
            steps["down_same_process"] = _score(p)
            restart()
            steps["down_after_restart"] = _score(p)
            remote.all_answer(VIC_ERROR if name == "VIC" else NSW_ERROR)
            restart()
            steps["error_body"] = _score(p)
            out[name] = steps
        remote.healthy()
        remote.body(lidar._RASTER["QLD"] + "/identify", QLD_SRTM)
        restart()
        out["QLD"]["srtm"] = _score(QLD)
    finally:
        lidar._http = inner
    out["urls"] = urls
    return out


@pytest.mark.parametrize("env", [None, "v1"])
def test_v1_payload_and_requests_equal_the_code_before_the_store(
        remote, monkeypatch, env):
    if env is None:
        monkeypatch.delenv(model_version.ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(model_version.ENV_VAR, env)
    got = json.dumps(_v1_run(remote), indent=1)
    if os.environ.get("LIDAR_V1_RECORD"):
        Path(os.environ["LIDAR_V1_RECORD"]).write_text(got)
        return
    assert got == GOLDEN.read_text()
    assert not os.path.exists(store.STORE_DB), "v1 must not open the store"


def test_v1_golden_really_reads_lidar_and_really_flips():
    """Guards the golden itself: were every step dem_relief, a broken v1 LiDAR
    path would still match it."""
    g = json.loads(GOLDEN.read_text())
    want = {"NSW": "lidar_5m", "VIC": "lidar_contour_1m", "QLD": "lidar_5m"}
    for name, src in want.items():
        assert g[name]["up"]["hand"]["source"] == src
        assert g[name]["down_after_restart"]["hand"]["source"] == "dem_relief"
        assert g[name]["up"]["hand"]["hand_m"] != \
            g[name]["down_after_restart"]["hand"]["hand_m"]


# --- v2 ---------------------------------------------------------------------

@pytest.mark.parametrize("name", list(POINTS))
def test_v2_same_payload_after_the_service_goes_down(v2, name):
    p = POINTS[name]
    v2.healthy()
    first = _score(p)
    assert first["hand"]["source"].startswith("lidar_")
    # The value kept is the one the live reader gives.
    assert first["hand"] == json.loads(GOLDEN.read_text())[name]["up"]["hand"]
    v2.down()
    restart()
    v2.calls = 0
    assert _score(p) == first
    assert v2.calls == 0  # a fresh stored answer needs no request


def test_v2_records_source_service_and_date(v2):
    v2.healthy()
    _score(VIC)
    (row,) = _rows()
    assert row["status"] == "hand"
    assert row["source"] == "lidar_contour_1m"
    assert row["service"] == lidar._CONTOUR["VIC"]["url"]
    assert row["fetched_at"].endswith("+00:00")


FAILURES = {
    "timeout_nsw": (NSW, None), "error_body_nsw": (NSW, NSW_ERROR),
    "cut_off_raster": (NSW, NSW_TIF[:len(NSW_TIF) // 2]),
    "timeout_vic": (VIC, None), "error_body_vic": (VIC, VIC_ERROR),
    "html_vic": (VIC, b"<html>Service Unavailable</html>"),
    "cut_off_json": (VIC, VIC_JSON[:5000]),
    "no_features_key": (VIC, b"{}"),
    "timeout_qld": (QLD, None), "error_body_qld": (QLD, NSW_ERROR),
    "no_catalog_qld": (QLD, b'{"value": "9.8"}'),
}


@pytest.mark.parametrize("case", list(FAILURES))
def test_v2_failure_is_not_stored_and_recovers(v2, monkeypatch, case):
    p, raw = FAILURES[case]
    v2.all_answer(raw)
    assert _score(p)["hand"]["source"] == "dem_relief"
    assert _rows() == []
    # Within the short memory of the failure the service is not hammered.
    v2.calls = 0
    _score(p)
    assert v2.calls == 0
    # After it, the next request gets and keeps the real answer.
    monkeypatch.setattr(lidar, "_NEG_TTL", 0.0)
    v2.healthy()
    assert _score(p)["hand"]["source"].startswith("lidar_")
    assert [r["status"] for r in _rows()] == ["hand"]


NO_DATA = {
    "nodata_raster": (NSW, lidar._RASTER["NSW"], NODATA_TIF),
    "no_contours": (VIC, lidar._CONTOUR["VIC"]["url"], b'{"features": []}'),
    "srtm_fill": (QLD, lidar._RASTER["QLD"] + "/identify", QLD_SRTM),
    "outside_mosaic": (QLD, lidar._RASTER["QLD"] + "/identify", b'{"value": "NoData"}'),
}


@pytest.mark.parametrize("case", list(NO_DATA))
def test_v2_explicit_no_data_is_stored_and_rechecked_sooner(v2, case):
    p, prefix, raw = NO_DATA[case]
    v2.healthy()
    v2.body(prefix, raw)
    first = _score(p)
    assert first["hand"]["source"] == "dem_relief"
    assert [r["status"] for r in _rows()] == ["no_data"]
    v2.healthy()
    restart()
    v2.calls = 0
    assert _score(p) == first and v2.calls == 0
    _age(31)
    assert _score(p)["hand"]["source"].startswith("lidar_")
    assert [r["status"] for r in _rows()] == ["hand"]


def test_v2_refresh_after_180_days(v2):
    v2.healthy()
    first = _score(QLD)
    v2.body(lidar._RASTER["QLD"] + "/exportImage",
            _tif(QLD[1], QLD[2], lambda r, c: 10.0 + 0.2 * c))
    restart()
    _age(179)
    assert _score(QLD) == first
    # Due, but the service is down: the old answer stays, and stays due.
    _age(2)
    v2.down()
    restart()
    assert _score(QLD) == first
    # Due and the service answers: the new survey replaces it.
    v2.healthy()
    v2.body(lidar._RASTER["QLD"] + "/exportImage",
            _tif(QLD[1], QLD[2], lambda r, c: 10.0 + 0.2 * c))
    restart()
    assert _score(QLD)["hand"]["hand_m"] > first["hand"]["hand_m"]


def test_v2_still_scores_when_the_store_cannot_be_opened(v2, monkeypatch, tmp_path):
    monkeypatch.setattr(store, "STORE_DB", str(tmp_path / "absent" / "x.sqlite"))
    v2.healthy()
    assert _score(NSW)["hand"]["source"] == "lidar_5m"


def test_v2_baked_grid_still_comes_first(v2, monkeypatch):
    monkeypatch.setattr(lidar_local, "available", lambda: True)
    monkeypatch.setattr(lidar_local, "elevation", lambda la, ln: 12.0)
    v2.healthy()
    assert _score(NSW)["hand"]["source"] == "lidar_5m_local"
    assert v2.calls == 0 and _rows() == []
