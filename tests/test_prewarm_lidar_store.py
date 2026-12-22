"""scripts/prewarm_lidar_store.py, against the canned services of
test_lidar_store."""
from __future__ import annotations

import json
import os

import pytest

pytest.importorskip("rasterio")

from property_scores.common import lidar_local
from property_scores.flood import lidar
from property_scores.flood import lidar_store as store
from scripts import prewarm_lidar_store as prewarm
from tests.test_lidar_store import (NODATA_TIF, NSW, QLD, VIC, _rows, _score,
                                    remote, restart)  # noqa: F401

SA = ("SA", -34.9285, 138.6007)
BAKED = ("NSW", -33.0, 149.0)


@pytest.fixture
def run(remote, monkeypatch, tmp_path, capsys):  # noqa: F811
    monkeypatch.setattr(lidar_local, "available", lambda: True)
    monkeypatch.setattr(lidar_local, "elevation", lambda la, ln:
                        12.0 if abs(la - BAKED[1]) < 0.1 else None)
    remote.healthy()

    def go(points, *flags):
        f = tmp_path / "points.csv"
        f.write_text("lat,lng\n" + "".join(f"{p[1]},{p[2]}\n" for p in points))
        remote.calls = 0
        code = prewarm.main([str(f), "--gap", "0", *flags])
        lines = [json.loads(x) for x in capsys.readouterr().out.splitlines()
                 if x.startswith("{")]
        return code, lines[0], lines[-1]
    go.remote = remote
    return go


def test_dry_run_counts_and_touches_nothing(run):
    code, plan, _ = run([NSW, NSW, VIC, QLD, SA, BAKED], "--dry-run")
    assert code == 0
    assert plan["to_read"] == 3
    assert plan["by_state"] == {"NSW": 1, "VIC": 1, "QLD": 1}
    assert plan["skipped"] == {"duplicate": 1, "no state service": 1,
                               "in the baked grid": 1}
    assert plan["requests_at_least"] == 4  # QLD: catalogue and window
    assert run.remote.calls == 0
    assert not os.path.exists(store.STORE_DB)


def test_scores_use_what_it_stored(run):
    code, _, done = run([NSW, VIC, QLD])
    assert (code, done["success"]) == (0, 3)
    run.remote.down()
    restart()
    assert [_score(p)["hand"]["source"] for p in (NSW, VIC, QLD)] == [
        "lidar_5m", "lidar_contour_1m", "lidar_5m"]


def test_counts_each_outcome_and_a_second_run_asks_only_what_is_missing(run):
    run.remote.body(lidar._RASTER["NSW"], NODATA_TIF)
    del run.remote.routes[lidar._CONTOUR["VIC"]["url"]]
    code, _, done = run([NSW, VIC, QLD])
    assert code == 1
    assert (done["success"], done["no_data"], done["still_timing_out"]) == (1, 1, 1)
    assert run.remote.calls == 5  # NSW 1, QLD 2, VIC once per pass
    run.remote.healthy()
    restart()
    code, plan, done = run([NSW, VIC, QLD])
    assert plan["skipped"] == {"already stored": 2}
    assert (code, done["success"], run.remote.calls) == (0, 1, 1)


def test_waits_long_and_slowly_then_puts_the_live_timeout_back(run, monkeypatch):
    seen, slept, inner = [], [], run.remote.http
    monkeypatch.setattr(lidar, "_http", lambda url: seen.append(lidar._TIMEOUT)
                        or inner(url))
    monkeypatch.setattr(prewarm.time, "sleep", slept.append)
    run([NSW, VIC], "--timeout", "40", "--gap", "3")
    assert seen == [40.0, 40.0]
    assert slept[-1] == pytest.approx(3, abs=0.5)
    assert lidar._TIMEOUT == 5.0


def test_an_answer_that_did_not_reach_the_disk_is_an_error(run, monkeypatch, tmp_path):
    monkeypatch.setattr(store, "STORE_DB", str(tmp_path / "absent" / "x.sqlite"))
    code, _, done = run([NSW])
    assert (code, done["not_written"], done["success"]) == (2, 1, 0)


def test_time_limit_leaves_the_rest_for_the_next_run(run):
    code, _, done = run([NSW, VIC], "--max-minutes", "-1")
    assert (code, done["not_asked"], run.remote.calls) == (1, 2, 0)
    assert _rows() == []


def test_refuses_to_run_without_the_baked_grid(run, monkeypatch):
    monkeypatch.setattr(lidar_local, "available", lambda: False)
    f = os.path.join(os.path.dirname(store.STORE_DB), "p.csv")
    open(f, "w").write("lat,lng\n-33.8,151.0\n")
    assert prewarm.main([f]) == 2
