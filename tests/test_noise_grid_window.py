"""A noise grid reads the big map files once, and every node answers the same.

The fixture is a small synthetic suburb written as real GeoParquet-style files
(bbox STRUCT, GEOMETRY column, speed_limits list), so the point queries run
their real SQL. Only the aircraft services, rasters and the forest are stubbed.
"""
import json
import random
import threading

import pytest

duckdb = pytest.importorskip("duckdb")

from property_scores.common import grid_window as gw
from property_scores.common import overture as ov

LAT, LNG = -33.79, 151.12
BIG = ("overture_roads.parquet", "overture_buildings.parquet",
       "overture_pois.parquet", "overture_water.parquet")


def _write(db, path, rows, columns):
    db.execute("DROP TABLE IF EXISTS t")
    db.execute(f"CREATE TABLE t ({columns}, wkt VARCHAR)")
    db.executemany(f"INSERT INTO t VALUES ({', '.join('?' * len(rows[0]))})", rows)
    db.execute(f"""COPY (
        SELECT * EXCLUDE (wkt), ST_GeomFromText(wkt) AS geometry,
               {{'xmin': ST_XMin(ST_GeomFromText(wkt)), 'xmax': ST_XMax(ST_GeomFromText(wkt)),
                 'ymin': ST_YMin(ST_GeomFromText(wkt)), 'ymax': ST_YMax(ST_GeomFromText(wkt))}} AS bbox
        FROM t) TO '{path}' (FORMAT parquet)""")


@pytest.fixture(scope="module")
def data_dir(tmp_path_factory):
    out = tmp_path_factory.mktemp("overture")
    try:
        db = duckdb.connect()
        db.install_extension("spatial")
        db.load_extension("spatial")
    except Exception as exc:
        pytest.skip(f"duckdb spatial extension unavailable: {exc}")
    rng = random.Random(7)

    def at(spread):
        return LNG + rng.uniform(-spread, spread), LAT + rng.uniform(-spread, spread)

    roads = []
    for _ in range(1500):
        x, y = at(0.06)
        a, b = rng.uniform(-.003, .003), rng.uniform(-.003, .003)
        roads.append((rng.choice(["residential", "primary", "secondary", "service"]),
                      "road", rng.choice([50, 60, None]), f"LINESTRING({x} {y}, {x+a} {y+b})"))
    for _ in range(60):
        x, y = at(0.06)
        roads.append(("standard_gauge", "rail", None, f"LINESTRING({x} {y}, {x+.004} {y+.002})"))
    _write(db, out / "raw.parquet", roads, "class VARCHAR, subtype VARCHAR, kmh INTEGER")
    db.execute(f"""COPY (SELECT * EXCLUDE (kmh), CASE WHEN kmh IS NULL THEN NULL
            ELSE [{{'max_speed': {{'value': kmh}}}}] END AS speed_limits
        FROM read_parquet('{out}/raw.parquet')) TO '{out}/overture_roads.parquet' (FORMAT parquet)""")
    s = 0.0001
    _write(db, out / "overture_buildings.parquet",
           [(rng.choice([None, 4.0, 9.0, 30.0]),
             f"POLYGON(({x} {y}, {x+s} {y}, {x+s} {y+s}, {x} {y+s}, {x} {y}))")
            for x, y in (at(0.04) for _ in range(6000))], "height DOUBLE")
    _write(db, out / "overture_pois.parquet",
           [("p", f"POINT({x} {y})") for x, y in (at(0.04) for _ in range(2000))],
           "name VARCHAR")
    # One bay whose bbox starts far west of the grid and spans it.
    _write(db, out / "overture_water.parquet",
           [("bay", "ocean", f"POLYGON(({LNG-1} {LAT-1}, {LNG+1} {LAT-1}, {LNG+1} {LAT-.005},"
                             f" {LNG-1} {LAT-.005}, {LNG-1} {LAT-1}))"),
            ("pond", "lake", f"POLYGON(({LNG} {LAT+.01}, {LNG+s} {LAT+.01}, {LNG+s} {LAT+.0101},"
                             f" {LNG} {LAT+.01}))")],
           "class VARCHAR, subtype VARCHAR")
    return out


@pytest.fixture
def real_nodes(data_dir, monkeypatch):
    """noise_score with its real map queries on the fixture, transfer path."""
    pytest.importorskip("rasterio")
    from property_scores.common import config
    from property_scores.noise import buildings, score, surface, transfer
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(transfer, "_DATA_DIR", data_dir)
    monkeypatch.setattr(score, "_cache_get", lambda *a, **k: None)
    monkeypatch.setattr(score, "_cache_put", lambda *a, **k: None)
    monkeypatch.setattr(score, "_TRANSFER_ENABLED", True)
    monkeypatch.setattr(score, "aircraft_noise_penalty", lambda *a, **k: {
        "penalty_db": 0.0, "zone_code": None, "assessment": "no_overlay",
        "source": "national"})
    monkeypatch.setattr(score, "terrain_attenuation", lambda *a, **k: 0.0)
    monkeypatch.setattr(transfer, "raster_feats", lambda lat, lng: ({}, True))

    # Stands in for the forest: a level that moves with every map feature, so
    # a row lost or added anywhere shows in the node's result.
    def lden(db, lat, lng, state):
        f, ok = transfer.transfer_feats(db, lat, lng)
        raw = 55 + sum(v * (i % 7 + 1) for i, (_, v) in enumerate(sorted(f.items()))) % 17
        return raw, raw, ok
    monkeypatch.setattr(transfer, "transfer_lden", lden)
    monkeypatch.setattr(surface, "transfer_inputs_ok", lambda: True)
    seen = {}
    lock = threading.Lock()

    def record(lat, lng, **kw):
        got = score.noise_score(lat, lng, **kw)
        with lock:
            seen[(lat, lng)] = json.dumps(got, sort_keys=True, default=str)
        return got
    monkeypatch.setattr(surface, "noise_score", record)
    return surface, seen


def _spy_sources(monkeypatch):
    """Every FROM expression handed to a big-file query, and every copy."""
    from property_scores.noise import buildings, transfer
    used, copies = [], []
    real_table, real_copy = gw.parquet_table, gw.GridWindow._copy

    def table(path, *box):
        out = real_table(path, *box)
        used.append((str(path).rsplit("/", 1)[-1], out))
        return out

    def copy(self, path, name):
        copies.append(name)
        return real_copy(self, path, name)
    for module in (ov, buildings, transfer):
        monkeypatch.setattr(module, "parquet_table", table)
    monkeypatch.setattr(gw.GridWindow, "_copy", copy)
    return used, copies


@pytest.mark.parametrize("radius,cells", [(200, 5), (1500, 5), (2000, 5)])
def test_grid_reads_each_big_file_once_and_every_node_matches_a_lone_call(
        real_nodes, monkeypatch, radius, cells):
    surface, seen = real_nodes
    used, copies = _spy_sources(monkeypatch)
    grid = surface.noise_surface(LAT, LNG, radius, cells, require_path="transfer",
                                 deadline_s=120)
    assert grid["cells_missing"] == 0 and grid["model_path"] == {"transfer": cells ** 2}
    # One read per file for the whole grid, and no node fell back to the file:
    # that also holds the margins to the widest box a node really asks for.
    assert sorted(copies) == sorted(BIG)
    assert {name for name, _ in used} == set(BIG)
    assert [u for u in used if "read_parquet" in u[1]] == []

    shared = dict(seen)
    assert len(shared) == cells ** 2
    assert len({json.loads(v)["lden_db"] for v in shared.values()}) > 3
    used.clear()
    from property_scores.noise import score
    for (lat, lng), got in shared.items():
        alone = json.dumps(score.noise_score(lat, lng), sort_keys=True, default=str)
        assert got == alone
    assert used and all("read_parquet" in src for _, src in used)


def test_a_box_past_the_window_reads_the_file(data_dir):
    """Never answer a query from a table that may lack some of its rows."""
    path = str(data_dir / "overture_roads.parquet")
    window = gw.GridWindow(LNG - .002, LAT - .002, LNG + .002, LAT + .002)
    with window.active():
        assert gw.active_cursor() is not None
        assert "read_parquet" not in gw.parquet_table(
            path, LNG - .01, LAT - .01, LNG + .01, LAT + .01)
        for west, south, east, north in ((-.05, -.01, .01, .01), (-.01, -.05, .01, .01),
                                         (-.01, -.01, .05, .01), (-.01, -.01, .01, .05)):
            assert gw.parquet_table(path, LNG + west, LAT + south, LNG + east,
                                    LAT + north) == f"read_parquet('{path}')"


def test_window_stays_on_its_own_thread(data_dir):
    path = str(data_dir / "overture_roads.parquet")
    box = (LNG - .01, LAT - .01, LNG + .01, LAT + .01)
    window = gw.GridWindow(LNG, LAT, LNG, LAT)
    seen = []
    with window.active():
        assert gw.active_cursor() is not None
        t = threading.Thread(target=lambda: seen.append(
            (gw.active_cursor(), gw.parquet_table(path, *box))))
        t.start(); t.join()
    assert seen == [(None, f"read_parquet('{path}')")]
    assert gw.active_cursor() is None


def test_a_file_that_cannot_be_copied_is_still_read_directly(data_dir, tmp_path):
    window = gw.GridWindow(LNG, LAT, LNG, LAT)
    missing = str(tmp_path / "overture_pois.parquet")
    with window.active():
        gw.active_cursor()
        assert gw.parquet_table(missing, LNG, LAT, LNG, LAT) == f"read_parquet('{missing}')"


def test_forest_predicts_on_one_thread(monkeypatch, tmp_path):
    """One row over the training-time thread pool was 3x slower on the server."""
    import pickle
    pytest.importorskip("rasterio")
    from property_scores.noise import transfer
    (tmp_path / "rf.pkl").write_bytes(pickle.dumps(_Forest()))
    (tmp_path / "cal.json").write_text('{"_feature_keys": ["a"]}')
    monkeypatch.setattr(transfer, "RF_PATH", tmp_path / "rf.pkl")
    monkeypatch.setattr(transfer, "CALIB_PATH", tmp_path / "cal.json")
    for name in ("_RF", "_CALIB", "_FEATURE_KEYS"):
        monkeypatch.setattr(transfer, name, None)
    assert transfer._load() and transfer._RF.n_jobs == 1


class _Forest:
    n_jobs = -1
