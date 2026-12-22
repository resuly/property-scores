"""State LiDAR answers are kept on disk, in score models v1 and v2 alike.

Fixtures in fixtures/lidar_store are real response bodies fetched once on
2026-12-22 through the URLs lidar.py builds (public city-centre points). The
two *_error.json bodies are what ArcGIS sends for a failed request: HTTP 200.

`v1_golden.json` is the v1 output of origin/master cd5c067, before the store
existed, and is not re-recorded: it says what v1 answers when a point has no
stored answer. What the store changes is written out in
test_only_the_outage_steps_differ_from_the_code_before_the_store.
"""
from __future__ import annotations

import fcntl
import gzip
import json
import multiprocessing
import os
import sqlite3
import threading
from pathlib import Path

import numpy as np
import pytest

rasterio = pytest.importorskip("rasterio")

from property_scores.common import lidar_local, model_version, terrain
from property_scores.flood import lidar, local_overlays, study_depth
from property_scores.flood import score as fs

from property_scores.flood import lidar_store as store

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
    store._READS.clear()
    store._MEM.clear()


@pytest.fixture
def remote(monkeypatch, tmp_path):
    r = Remote()
    monkeypatch.setattr(lidar, "_http", r.http)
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


@pytest.fixture(params=["v1", "v2"])
def model(monkeypatch, remote, request):
    monkeypatch.setenv(model_version.ENV_VAR, request.param)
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
        return [json.loads(v) for (v,) in c.execute("SELECT v FROM answers")]


def _age(days):
    """Make every stored answer `days` old."""
    with sqlite3.connect(store.STORE_DB) as c:
        for k, v in c.execute("SELECT k, v FROM answers").fetchall():
            row = json.loads(v)
            row["fetched_ts"] -= days * 86400
            c.execute("UPDATE answers SET v = ? WHERE k = ?", (json.dumps(row), k))


# --- v1 against the code before the store -----------------------------------

GOLD = json.loads(GOLDEN.read_text())


def _walk(remote, forget):
    """The golden's steps: full payloads and the exact URLs asked. With
    `forget`, a restart also empties the store, as if the point were new."""
    urls, inner = [], lidar._http

    def spy(url):
        urls.append(url)
        return inner(url)

    def step_restart():
        restart()
        if forget and os.path.exists(store.STORE_DB):
            os.remove(store.STORE_DB)

    lidar._http = spy
    out = {}
    try:
        for name, p in POINTS.items():
            steps = {}
            remote.healthy()
            step_restart()
            steps["up"] = _score(p)
            remote.down()
            steps["down_same_process"] = _score(p)
            step_restart()
            steps["down_after_restart"] = _score(p)
            remote.all_answer(VIC_ERROR if name == "VIC" else NSW_ERROR)
            step_restart()
            steps["error_body"] = _score(p)
            out[name] = steps
        remote.healthy()
        remote.body(lidar._RASTER["QLD"] + "/identify", QLD_SRTM)
        step_restart()
        out["QLD"]["srtm"] = _score(QLD)
    finally:
        lidar._http = inner
    out["urls"] = urls
    return out


@pytest.mark.parametrize("env", [None, "v1"])
def test_a_point_never_seen_scores_as_before_the_store(remote, monkeypatch, env):
    """Every field, its name and order, and every request, byte for byte."""
    if env is None:
        monkeypatch.delenv(model_version.ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(model_version.ENV_VAR, env)
    assert json.dumps(_walk(remote, forget=True), indent=1) == GOLDEN.read_text()


def test_only_the_outage_steps_differ_from_the_code_before_the_store(
        remote, monkeypatch):
    monkeypatch.setenv(model_version.ENV_VAR, "v1")
    got = _walk(remote, forget=False)
    want = json.loads(GOLDEN.read_text())
    for name in POINTS:
        up = want[name]["up"]
        # Service down after a restart: was DEM-H, now the answer already read.
        want[name]["down_after_restart"] = up
        # Error page sent as HTTP 200: same.
        want[name]["error_body"] = up
    # QLD catalogue stops naming a LiDAR capture for a point already read.
    want["QLD"]["srtm"] = want["QLD"]["up"]
    # One read per point, then nothing is asked again.
    want["urls"] = list(dict.fromkeys(want["urls"]))
    assert got == want


def test_v1_golden_really_reads_lidar_and_really_flips():
    """Guards the golden itself: were every step dem_relief, a broken v1 LiDAR
    path would still match it."""
    g = GOLD
    want = {"NSW": "lidar_5m", "VIC": "lidar_contour_1m", "QLD": "lidar_5m"}
    for name, src in want.items():
        assert g[name]["up"]["hand"]["source"] == src
        assert g[name]["down_after_restart"]["hand"]["source"] == "dem_relief"
        assert g[name]["up"]["hand"]["hand_m"] != \
            g[name]["down_after_restart"]["hand"]["hand_m"]


# --- both models --------------------------------------------------------------------

@pytest.mark.parametrize("name", list(POINTS))
def test_same_payload_after_the_service_goes_down(model, name):
    p = POINTS[name]
    model.healthy()
    first = _score(p)
    assert first["hand"]["source"].startswith("lidar_")
    # The value kept is the one the live reader gives.
    assert first["hand"] == GOLD[name]["up"]["hand"]
    model.down()
    restart()
    model.calls = 0
    assert _score(p) == first
    assert model.calls == 0  # a fresh stored answer needs no request


def test_records_source_service_and_date(model):
    model.healthy()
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
def test_failure_is_not_stored_and_recovers(model, monkeypatch, case):
    p, raw = FAILURES[case]
    model.all_answer(raw)
    assert _score(p)["hand"]["source"] == "dem_relief"
    assert _rows() == []
    # Within the short memory of the failure the service is not hammered.
    model.calls = 0
    _score(p)
    assert model.calls == 0
    # After it, the next request gets and keeps the real answer.
    monkeypatch.setattr(lidar, "_NEG_TTL", 0.0)
    model.healthy()
    assert _score(p)["hand"]["source"].startswith("lidar_")
    assert [r["status"] for r in _rows()] == ["hand"]


NO_DATA = {
    "nodata_raster": (NSW, lidar._RASTER["NSW"], NODATA_TIF),
    "no_contours": (VIC, lidar._CONTOUR["VIC"]["url"], b'{"features": []}'),
    "srtm_fill": (QLD, lidar._RASTER["QLD"] + "/identify", QLD_SRTM),
    "outside_mosaic": (QLD, lidar._RASTER["QLD"] + "/identify", b'{"value": "NoData"}'),
}


@pytest.mark.parametrize("case", list(NO_DATA))
def test_explicit_no_data_is_stored_and_rechecked_after_a_day(model, case):
    p, prefix, raw = NO_DATA[case]
    model.healthy()
    model.body(prefix, raw)
    first = _score(p)
    assert first["hand"]["source"] == "dem_relief"
    assert [r["status"] for r in _rows()] == ["no_data"]
    model.healthy()
    restart()
    model.calls = 0
    _age(0.9)
    assert _score(p) == first and model.calls == 0
    _age(0.2)
    assert _score(p)["hand"]["source"].startswith("lidar_")
    assert [r["status"] for r in _rows()] == ["hand"]


def test_no_data_seen_three_times_is_kept_30_days(model):
    def ask_after(days):
        _age(days)
        restart()
        model.calls = 0
        assert _score(NSW)["hand"]["source"] == "dem_relief"
        return model.calls

    model.body(lidar._RASTER["NSW"], NODATA_TIF)
    _score(NSW)
    assert ask_after(1.1) == 1
    # An outage confirms nothing and does not count.
    model.down()
    assert ask_after(1.1) == 1
    assert [r["reads"] for r in _rows()] == [2]
    model.body(lidar._RASTER["NSW"], NODATA_TIF)
    assert ask_after(0) == 1
    assert [r["reads"] for r in _rows()] == [3]
    assert ask_after(29) == 0
    assert ask_after(2) == 1
    # Once there is an elevation it is kept as long as any other.
    model.healthy()
    _age(31)
    restart()
    assert _score(NSW)["hand"]["source"] == "lidar_5m"
    model.down()
    restart()
    _age(170)
    assert _score(NSW)["hand"]["source"] == "lidar_5m"


def test_workers_asking_at_the_same_moment_count_as_one_no_data(model, monkeypatch):
    model.body(lidar._RASTER["NSW"], NODATA_TIF)
    _score(NSW)
    _age(1.1)
    restart()
    inner = lidar._http

    def other_worker_first(url):
        monkeypatch.setattr(lidar, "_http", inner)
        _score(NSW)
        store._READS.clear()
        return inner(url)

    monkeypatch.setattr(lidar, "_http", other_worker_first)
    _score(NSW)
    assert [r["reads"] for r in _rows()] == [2]


# --- what a stored value stands for --------------------------------------------

def _contours(alts, more=None):
    d = {"features": [
        {"attributes": {"altitude": a},
         "geometry": {"paths": [[[VIC[2] + dx / 1e4, VIC[1] + (a - 20) / 1e4]
                                 for dx in range(-5, 6)]]}} for a in alts]}
    if more is not None:
        d["exceededTransferLimit"] = more
    return json.dumps(d).encode()


def _pages(monkeypatch, *pages):
    """Answers by resultOffset, one feature list after the other."""
    asked = []

    def http(url):
        offset = int(url.partition("&resultOffset=")[2] or 0)
        asked.append(offset)
        at = 0
        for raw in pages:
            if at == offset:
                return raw
            at += len(json.loads(raw)["features"]) if raw else 0
        raise AssertionError(f"offset {offset} is not a page start")

    monkeypatch.setattr(lidar, "_http", http)
    return asked


def test_a_cut_off_contour_list_is_read_to_the_end(model, monkeypatch):
    # The low ground, and so the drainage level, is only on the last page.
    asked = _pages(monkeypatch, _contours([20, 21, 22], True),
                   _contours([19, 18], True), _contours([17, 16, 15], False))
    got = _score(VIC)["hand"]
    assert asked == [0, 3, 5]
    whole = lidar.ContourWindow(json_verts([20, 21, 22, 19, 18, 17, 16, 15]))
    want = fs._hand_from_elev(VIC[1], VIC[2], whole.elev, whole.source,
                              whole.uncertain_thresh)
    assert got == want
    first_page = lidar.ContourWindow(json_verts([20, 21, 22]))
    assert got["hand_m"] != fs._hand_from_elev(
        VIC[1], VIC[2], first_page.elev, first_page.source,
        first_page.uncertain_thresh)["hand_m"]


def json_verts(alts):
    return [(y, x, float(f["attributes"]["altitude"]))
            for f in json.loads(_contours(alts))["features"]
            for path in f["geometry"]["paths"] for x, y in path]


@pytest.mark.parametrize("last", [None, VIC_ERROR, b'{"features": [], '
                                  b'"exceededTransferLimit": true}'])
def test_part_of_a_contour_list_is_not_an_answer(model, monkeypatch, last):
    if last is not None and b"features" not in last:
        inner = {0: _contours([20, 21, 22], True), 3: last}
        monkeypatch.setattr(lidar, "_http", lambda url: inner[
            int(url.partition("&resultOffset=")[2] or 0)])
    else:
        _pages(monkeypatch, _contours([20, 21, 22], True), last)
    assert _score(VIC)["hand"]["source"] == "dem_relief"
    assert _rows() == []


def test_a_service_that_never_stops_paging_is_given_up_on(model, monkeypatch):
    calls = []

    def http(url):
        calls.append(url)
        return _contours([20, 21, 22], True)

    monkeypatch.setattr(lidar, "_http", http)
    assert _score(VIC)["hand"]["source"] == "dem_relief"
    assert len(calls) == store._MAX_PAGES and _rows() == []


def test_slow_pages_do_not_add_up_past_one_timeout(model, monkeypatch):
    # Each page arrives just inside the timeout, and there is always another.
    clock, asked = [0.0], []

    def slow(url):
        asked.append(url)
        clock[0] += lidar._TIMEOUT * 0.6
        return _contours([20, 21, 22], True)

    monkeypatch.setattr(lidar, "_http", slow)
    monkeypatch.setattr(store.time, "monotonic", lambda: clock[0])
    with pytest.raises(store.RemoteFailed):
        store._load_verts(VIC[1], VIC[2], "VIC")
    assert len(asked) == 2


def test_points_ten_metres_apart_keep_their_own_values(model):
    """Same cell, one shared window, two heights and two rows."""
    a, b = QLD, (QLD[0], QLD[1], QLD[2] + 0.0001)
    model.healthy()
    first, second = _score(a)["hand"], _score(b)["hand"]
    assert first["point_elev_m"] != second["point_elev_m"]
    assert len(_rows()) == 2
    model.down()
    restart()
    assert (_score(a)["hand"], _score(b)["hand"]) == (first, second)


def test_qld_catalogue_is_asked_at_every_point(model, monkeypatch):
    """A capture edge crosses the cell: LiDAR on one side, SRTM on the other."""
    a, b = QLD, (QLD[0], QLD[1], QLD[2] + 0.0001)
    model.healthy()
    inner, east = lidar._http, lidar._qld_identify_url(b[1], b[2])
    asked = []

    def http(url):
        asked.append(url)
        return QLD_SRTM if url == east else inner(url)

    monkeypatch.setattr(lidar, "_http", http)
    assert _score(a)["hand"]["source"] == "lidar_5m"
    assert _score(b)["hand"]["source"] == "dem_relief"
    assert sum("/identify?" in u for u in asked) == 2
    assert sorted(r["status"] for r in _rows()) == ["hand", "no_data"]


# --- clearing a wrong value ----------------------------------------------------

def test_an_updated_row_reaches_a_process_that_used_the_old_value(model):
    model.healthy()
    first = _score(NSW)["hand"]
    with sqlite3.connect(store.STORE_DB) as c:
        c.execute("UPDATE answers SET v = json_set(v, '$.hand.hand_m', 42.0)")
    assert _score(NSW)["hand"] == {**first, "hand_m": 42.0}


def test_a_deleted_row_comes_back_unless_every_process_stopped(model):
    """Why the documented way is: stop both services, delete, start both."""
    model.healthy()
    _score(NSW)
    for all_stopped in (False, True):
        with sqlite3.connect(store.STORE_DB) as c:
            c.execute("DELETE FROM answers")
        if all_stopped:
            restart()
        model.down()
        store._READS.clear()
        _score(NSW)
        assert bool(_rows()) is not all_stopped


def test_refresh_after_180_days(model):
    model.healthy()
    first = _score(QLD)
    model.body(lidar._RASTER["QLD"] + "/exportImage",
            _tif(QLD[1], QLD[2], lambda r, c: 10.0 + 0.2 * c))
    restart()
    _age(179)
    assert _score(QLD) == first
    # Due, but the service is down: the old answer stays, and stays due.
    _age(2)
    model.down()
    restart()
    assert _score(QLD) == first
    # Due and the service answers: the new survey replaces it.
    model.healthy()
    model.body(lidar._RASTER["QLD"] + "/exportImage",
            _tif(QLD[1], QLD[2], lambda r, c: 10.0 + 0.2 * c))
    restart()
    assert _score(QLD)["hand"]["hand_m"] > first["hand"]["hand_m"]


def test_still_scores_when_the_store_cannot_be_opened(model, monkeypatch, tmp_path):
    monkeypatch.setattr(store, "STORE_DB", str(tmp_path / "absent" / "x.sqlite"))
    model.healthy()
    assert _score(NSW)["hand"]["source"] == "lidar_5m"


def test_baked_grid_still_comes_first(model, monkeypatch):
    monkeypatch.setattr(lidar_local, "available", lambda: True)
    monkeypatch.setattr(lidar_local, "elevation", lambda la, ln: 12.0)
    model.healthy()
    assert _score(NSW)["hand"]["source"] == "lidar_5m_local"
    assert model.calls == 0 and _rows() == []


# --- one store for two services ----------------------------------------------

def test_v1_and_v2_use_the_same_stored_answer(remote, monkeypatch):
    remote.healthy()
    for first, second, p in (("v1", "v2", NSW), ("v2", "v1", VIC)):
        remote.healthy()
        monkeypatch.setenv(model_version.ENV_VAR, first)
        a = _score(p)["hand"]
        remote.down()
        restart()
        monkeypatch.setenv(model_version.ENV_VAR, second)
        assert _score(p)["hand"] == a
        assert a["source"].startswith("lidar_")
    assert len(_rows()) == 2


def _row(status="hand", hand_m=3.0, ts=None):
    return {"status": status, "source": None, "service": "x",
            "hand": {"hand_m": hand_m, "source": "lidar_5m"}
            if status == "hand" else None,
            "fetched_ts": 1.0 if ts is None else ts}


def _writer(db, who, n, start):
    store.STORE_DB = db
    store._BUSY_S *= 15  # a loaded test machine must not run out of patience
    start.wait()
    for i in range(n):
        store._save(f"{who}:{i}", _row(hand_m=i))
        store._save("shared", _row(hand_m=7.0))
        assert store._stored("shared")["hand"]["hand_m"] == 7.0


def test_processes_writing_at_once_lose_nothing(remote):
    ctx = multiprocessing.get_context("spawn")
    start = ctx.Event()
    ps = [ctx.Process(target=_writer, args=(store.STORE_DB, w, 60, start))
          for w in range(4)]
    for p in ps:
        p.start()
    start.set()
    for p in ps:
        p.join(120)
    assert [p.exitcode for p in ps] == [0] * 4
    assert len(_rows()) == 4 * 60 + 1


def test_no_data_from_one_worker_does_not_replace_another_workers_elevation(remote):
    store._save("k", _row())
    assert store._save("k", _row("no_data"))["status"] == "hand"
    assert [r["status"] for r in _rows()] == ["hand"]


def test_a_worker_whose_read_fails_uses_what_another_stored_meanwhile(
        model, monkeypatch):
    model.healthy()
    _score(NSW)
    (row,), key = _rows(), f"h1:NSW:{NSW[1]:.5f},{NSW[2]:.5f}"
    os.remove(store.STORE_DB)
    restart()

    def slow_failure(url):
        store._save(key, row)
        store._MEM.clear()  # and None: a timeout

    monkeypatch.setattr(lidar, "_http", slow_failure)
    assert _score(NSW)["hand"] == row["hand"]


# --- expiry, corruption, full disk ---------------------------------------------

def test_expired_elevation_survives_an_empty_answer(model):
    """A half-working service answers with an empty list, not an error."""
    model.healthy()
    first = _score(VIC)
    _age(400)
    model.body(lidar._CONTOUR["VIC"]["url"], b'{"features": []}')
    restart()
    assert _score(VIC) == first
    assert [r["status"] for r in _rows()] == ["hand"]


def _garbage(path):
    path.write_bytes(b"this is not a database" * 500)


def _cut(path):
    path.write_bytes(path.read_bytes()[:5000])


def _scramble(path):
    raw = bytearray(path.read_bytes())
    raw[4096:] = b"\xa5" * (len(raw) - 4096)
    path.write_bytes(bytes(raw))


@pytest.mark.parametrize("damage", [_garbage, _cut, _scramble])
def test_corrupt_file_is_replaced_and_used_answers_return(model, damage):
    model.healthy()
    first = _score(NSW)
    path = Path(store.STORE_DB)
    damage(path)
    # Same process, service down: its own copy answers and is written back.
    model.down()
    assert _score(NSW) == first
    assert [r["status"] for r in _rows()] == ["hand"]
    assert Path(store.STORE_DB + ".corrupt").exists()
    # New process, service up: read again and stored in the new file.
    damage(path)
    restart()
    model.healthy()
    assert _score(NSW) == first
    assert [r["status"] for r in _rows()] == ["hand"]


def test_a_locked_file_is_not_taken_for_a_corrupt_one(model, monkeypatch):
    monkeypatch.setattr(store, "_BUSY_S", 0.05)
    model.healthy()
    first = _score(NSW)
    with sqlite3.connect(store.STORE_DB, isolation_level=None) as c:
        c.execute("BEGIN EXCLUSIVE")
        model.down()
        assert _score(NSW) == first
        c.execute("ROLLBACK")
    assert not Path(store.STORE_DB + ".corrupt").exists()
    assert len(_rows()) == 1


def test_a_stuck_repair_lock_does_not_hold_up_a_score(model, monkeypatch):
    model.healthy()
    first = _score(NSW)
    _garbage(Path(store.STORE_DB))
    monkeypatch.setattr(store, "_BUSY_S", 0.2)
    other = open(store.STORE_DB + ".lock", "w")
    fcntl.flock(other, fcntl.LOCK_EX)
    # Lets go in the end, so that waiting for it fails the test, not hangs it.
    release = threading.Timer(20, other.close)
    release.start()
    try:
        model.down()
        assert _score(NSW) == first
        restart()
        assert _score(NSW)["hand"]["source"] == "dem_relief"
        assert not other.closed
        assert not Path(store.STORE_DB + ".corrupt").exists()
    finally:
        release.cancel()
        other.close()
    # The holder is gone: the next request repairs the file.
    restart()
    model.healthy()
    assert _score(NSW) == first
    assert Path(store.STORE_DB + ".corrupt").exists()


def test_unreadable_row_is_read_again(model):
    model.healthy()
    first = _score(NSW)
    for bad in ("{", "[]", '{"status": "hand", "hand": null, "fetched_ts": 9e12}'):
        with sqlite3.connect(store.STORE_DB) as c:
            c.execute("UPDATE answers SET v = ?", (bad,))
        restart()
        assert _score(NSW) == first
        assert _rows()[0]["hand"] == first["hand"]


def test_full_disk_keeps_the_answer_and_writes_it_later(model, monkeypatch):
    real = sqlite3.connect
    monkeypatch.setattr(store, "_BUSY_S", 0.05)

    def full(*a, **k):
        c = real(*a, **k)
        c.execute("PRAGMA max_page_count = 1")  # SQLITE_FULL from SQLite itself
        return c

    monkeypatch.setattr(store.sqlite3, "connect", full)
    model.healthy()
    first = _score(NSW)
    assert first["hand"]["source"] == "lidar_5m"
    model.down()
    store._READS.clear()
    assert _score(NSW) == first
    monkeypatch.setattr(store.sqlite3, "connect", real)
    assert _score(NSW) == first
    assert [r["status"] for r in _rows()] == ["hand"]
