"""Read the state LiDAR answer for a list of points ahead of time.

A live score waits 5 s for a state service. NSW often takes longer on a first
read, so a point can stay on the 30 m DEM for several requests before its
answer is stored. This asks for the same answers with a long timeout, slowly,
and stores them through lidar_store: same file, same rules, same key.

    DATA_DIR=/var/www/property-scores/data \\
        python scripts/prewarm_lidar_store.py points.csv [--dry-run]

points.csv has columns lat,lng and must hold the coordinate that gets scored:
the store key is the point at 5 decimals, so a parcel centroid warms nothing.

Safe to stop and run again: points with a current answer are skipped. --dry-run
sends nothing and writes nothing.

Exit code: 0 every point has an answer, 1 some still time out (run again),
2 the run is not usable (no baked grid, or an answer did not reach the disk).
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from property_scores.common import lidar_local
from property_scores.flood import lidar, lidar_store
from property_scores.flood.score import _detect_state, _hand_from_elev


def on_disk(lat: float, lng: float, state: str) -> dict | None:
    """The stored row, read without creating the file or using process memory."""
    if not os.path.exists(lidar_store.STORE_DB):
        return None
    c = sqlite3.connect(f"file:{lidar_store.STORE_DB}?mode=ro", uri=True,
                        timeout=lidar_store._BUSY_S)
    try:
        return lidar_store._select(c, lidar_store.key_for(lat, lng, state))
    except sqlite3.OperationalError as e:
        if "no such table" in str(e):
            return None
        raise
    finally:
        c.close()


def current(point) -> dict | None:
    row = on_disk(*point)
    return row if row and lidar_store.is_fresh(row) else None


def sort_points(rows) -> tuple[list, Counter]:
    """Points that need a remote read, and why the others do not."""
    todo, skipped, seen = [], Counter(), set()
    for lat, lng in rows:
        state = _detect_state(lat, lng)
        key = lidar_store.key_for(lat, lng, state)
        if key in seen:
            skipped["duplicate"] += 1
            continue
        seen.add(key)
        if not lidar.covered(state):
            skipped["no state service"] += 1
        elif _hand_from_elev(lat, lng, lidar_local.elevation,
                             "lidar_5m_local", 1.0) is not None:
            skipped["in the baked grid"] += 1
        elif current((lat, lng, state)):
            skipped["already stored"] += 1
        else:
            todo.append((lat, lng, state))
    return todo, skipped


def slow_http(gap: float):
    """lidar._http with at least `gap` seconds between requests."""
    inner, last = lidar._http, [0.0]

    def http(url):
        time.sleep(max(0.0, last[0] + gap - time.monotonic()))
        try:
            return inner(url)
        finally:
            last[0] = time.monotonic()
    return http


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("points", help="CSV with columns lat,lng")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--timeout", type=float, default=35.0)
    ap.add_argument("--gap", type=float, default=2.0,
                    help="seconds between requests")
    ap.add_argument("--passes", type=int, default=2,
                    help="how often to ask for a point that times out")
    ap.add_argument("--max-minutes", type=float, default=60.0)
    a = ap.parse_args(argv)

    if not lidar_local.available():
        print("baked grid not found, is DATA_DIR right?", file=sys.stderr)
        return 2
    with open(a.points, newline="") as f:
        rows = [(float(r["lat"]), float(r["lng"])) for r in csv.DictReader(f)]
    todo, skipped = sort_points(rows)
    # One window per cell; QLD also asks its catalogue at every point.
    requests = len({(s,) + lidar._cell(la, ln) for la, ln, s in todo}) \
        + sum(s == "QLD" for *_, s in todo)
    print(json.dumps({
        "code": lidar_store.__file__, "store": lidar_store.STORE_DB,
        "points": len(rows), "skipped": dict(skipped),
        "to_read": len(todo),
        "by_state": dict(Counter(s for *_, s in todo)),
        "requests_at_least": requests,
        "minutes_if_all_fast": round(requests * (a.gap + 1) / 60, 1),
        "minutes_if_all_time_out":
            round(requests * (a.gap + a.timeout) * a.passes / 60, 1),
    }), flush=True)
    if a.dry_run:
        return 0

    saved = lidar._TIMEOUT, lidar._http
    lidar._TIMEOUT, lidar._http = a.timeout, slow_http(a.gap)
    stop_at = time.monotonic() + a.max_minutes * 60
    result: dict[tuple, str] = {}
    try:
        for n in range(1, a.passes + 1):
            # Failures are remembered per cell for a while; a new pass asks again.
            for k, (payload, _) in list(lidar_store._READS.items()):
                if isinstance(payload, lidar_store.RemoteFailed):
                    del lidar_store._READS[k]
            for i, p in enumerate(todo, 1):
                if result.get(p, "timed out") != "timed out":
                    continue
                if time.monotonic() > stop_at:
                    result.setdefault(p, "not asked")
                    continue
                lidar_store.hand(*p, _hand_from_elev)
                row = current(p)
                if row:
                    result[p] = row["status"]
                elif lidar_store._MEM.get(lidar_store.key_for(*p)) and \
                        lidar_store.is_fresh(
                            lidar_store._MEM[lidar_store.key_for(*p)]):
                    result[p] = "not written"
                else:
                    result[p] = "timed out"
                if i % 25 == 0:
                    print(f"pass {n}: {i}/{len(todo)} "
                          f"{dict(Counter(result.values()))}", flush=True)
    finally:
        lidar._TIMEOUT, lidar._http = saved
    got = Counter(result.values())
    print(json.dumps({"success": got["hand"], "no_data": got["no_data"],
                      "still_timing_out": got["timed out"],
                      "not_asked": got["not asked"],
                      "not_written": got["not written"]}))
    for p, r in result.items():
        if r in ("timed out", "not asked", "not written"):
            print(f"{r}: {p[2]} {p[0]:.5f},{p[1]:.5f}")
    if got["not written"]:
        return 2
    return 1 if got["timed out"] or got["not asked"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
