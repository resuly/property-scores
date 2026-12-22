"""Score model v2: remember the state LiDAR answer for each scored point.

`lidar.py` reads state elevation services live, and a point falls back to the
30 m DEM-H whenever the service is slow or down. The same address then moved
between two elevation sources from one request to the next (flood score 5 <-> 7,
hand_m by up to 55 m). Here the first real answer is kept on disk, and later
requests use it whether or not the service is up.

Every remote read ends in exactly one of three outcomes:

  hand     the service gave a usable elevation: stored with source and date
  no_data  the service answered, and it has nothing usable here (nodata, SRTM
           fill, contours too sparse or too coarse): stored, shorter refresh
  failed   timeout, HTTP error, ArcGIS error body, unreadable payload: NEVER
           stored, because it says nothing about the point

Refresh: a stored answer is used without a remote call until it is
HAND_REFRESH_S / NO_DATA_REFRESH_S old. After that the next request asks again;
a real answer replaces the row, a failure keeps the old one in use. To force a
refresh, delete the row (or the file: it only holds re-readable answers).

The key is the scored coordinate at 5 decimals (about 1 m), not a lot id: HAND
is a height at a point, so on a sloping lot one point's value is wrong for
another. An address resolves to the same coordinate each time.

The file is a result_cache SQLite file, shared by the workers and kept across
restarts. v1 never opens it.
"""
from __future__ import annotations

import json
import logging
import time
from collections import OrderedDict
from datetime import datetime, timezone

from property_scores.common import result_cache
from property_scores.common.config import data_path
from property_scores.flood import lidar

logger = logging.getLogger(__name__)

STORE_DB = str(data_path("lidar_hand_store.sqlite"))

# Bump when _hand_from_elev, the ring or a service in lidar.py changes meaning:
# stored heights were computed with the old rule.
_KEY_VERSION = "h1"

_DAY = 86400.0
HAND_REFRESH_S = 180 * _DAY    # terrain surveys are republished rarely
NO_DATA_REFRESH_S = 30 * _DAY  # new captures do get added

# One fetch per ~500 m cell feeds neighbouring points, as in lidar.py.
_READ_TTL = _DAY
_READS: OrderedDict[tuple, tuple] = OrderedDict()  # key -> (payload, ts)


class RemoteFailed(Exception):
    """The service did not give an answer we can read."""


def _fetch(url: str) -> bytes:
    raw = lidar._http(url)
    if not raw:
        raise RemoteFailed("no response")
    return raw


def _fetch_json(url: str) -> dict:
    """ArcGIS reports errors as HTTP 200 with an `error` body."""
    try:
        d = json.loads(_fetch(url))
    except ValueError as e:
        raise RemoteFailed(f"not JSON: {e}") from e
    if not isinstance(d, dict) or "error" in d:
        raise RemoteFailed("service returned an error body")
    return d


def _once(key: tuple, load):
    """load() once per key; a failure is remembered for lidar._NEG_TTL so an
    outage costs one timeout per key, not one per request."""
    now = time.time()
    with lidar._LOCK:
        hit = _READS.get(key)
    if hit is not None:
        payload, ts = hit
        failed = isinstance(payload, RemoteFailed)
        if now - ts < (lidar._NEG_TTL if failed else _READ_TTL):
            if failed:
                raise RemoteFailed(str(payload))
            return payload
    try:
        payload = load()
    except RemoteFailed as e:
        lidar._lru_put(_READS, key, (RemoteFailed(str(e)), now))
        raise
    lidar._lru_put(_READS, key, (payload, now))
    return payload


def _load_qld_is_lidar(lat: float, lng: float) -> bool:
    d = _fetch_json(lidar._qld_identify_url(lat, lng))
    if "value" not in d:
        raise RemoteFailed("identify answer has no value")
    if d["value"] in (None, "", "NoData"):
        return False
    try:
        names = [str(a.get("Name") or a.get("name") or "") for a in
                 ((f.get("attributes") or {})
                  for f in d["catalogItems"]["features"])]
    except (KeyError, TypeError, AttributeError) as e:
        raise RemoteFailed(f"identify answer has no catalog: {e}") from e
    if not any(names):
        # A height with no named capture behind it: cannot tell LiDAR from fill.
        raise RemoteFailed("identify answer names no capture")
    return any(n and not lidar._SRTM_RE.search(n) for n in names)


def _load_window(lat: float, lng: float, state: str) -> bytes:
    raw = _fetch(lidar._window_url(lat, lng, state))
    try:
        win = lidar.Window(raw)
        try:
            # Window.elev() turns a read error into None, which would look like
            # nodata. Decode everything once so a cut-off file fails here.
            win.src.read(1)
        finally:
            win.close()
    except Exception as e:
        raise RemoteFailed(f"unreadable raster: {e}") from e
    return raw


def _load_verts(lat: float, lng: float, state: str) -> list:
    d = _fetch_json(lidar._contour_url(lat, lng, state))
    field = lidar._CONTOUR[state]["field"]
    try:
        return [(y, x, float(f["attributes"][field]))
                for f in d["features"]
                if (f.get("attributes") or {}).get(field) is not None
                for path in (f.get("geometry") or {}).get("paths", [])
                for x, y in path]
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise RemoteFailed(f"unreadable contours: {e}") from e


def _open(lat: float, lng: float, state: str):
    """A window, or None when the service answered that it has nothing usable.
    Same acceptance rules as lidar.open_window; raises RemoteFailed."""
    cell = (state,) + lidar._cell(lat, lng)
    if state in lidar._RASTER:
        # Asked per point, not per cell: a capture edge can cross a cell, and
        # this answer is kept for months.
        if state == "QLD" and not _once(
                ("qld_catalog", lat, lng),
                lambda: _load_qld_is_lidar(lat, lng)):
            return None
        return lidar.Window(_once(("window",) + cell,
                                  lambda: _load_window(lat, lng, state)))
    verts = _once(("contour",) + cell, lambda: _load_verts(lat, lng, state))
    if len(verts) < 20 or len({v[2] for v in verts}) < 2:
        return None
    win = lidar.ContourWindow(verts)
    if win.step is None or win.step > lidar._CONTOUR_MAX_STEP:
        return None
    return win


def _ask_remote(lat: float, lng: float, state: str, hand_from_elev) -> dict | None:
    win = _open(lat, lng, state)
    if win is None:
        return None
    try:
        return hand_from_elev(lat, lng, win.elev, win.source,
                              win.uncertain_thresh)
    finally:
        win.close()


def _service(state: str) -> str:
    return lidar._RASTER[state] if state in lidar._RASTER \
        else lidar._CONTOUR[state]["url"]


def hand(lat: float, lng: float, state: str, hand_from_elev) -> dict | None:
    """HAND from the state's open LiDAR, or None to fall back to DEM-H."""
    if not lidar.covered(state):
        return None
    key = f"{_KEY_VERSION}:{state}:{lat:.5f},{lng:.5f}"
    row = result_cache.get(STORE_DB, key, ttl=float("inf"))
    if row is not None:
        limit = HAND_REFRESH_S if row["status"] == "hand" else NO_DATA_REFRESH_S
        if time.time() - row["fetched_ts"] < limit:
            return row["hand"]
    try:
        h = _ask_remote(lat, lng, state, hand_from_elev)
    except Exception as e:  # RemoteFailed, or a bug: neither is "no data"
        logger.warning("LiDAR read failed for %s, %s: %s", state,
                       "using stored answer" if row else "nothing stored", e)
        return row["hand"] if row else None
    now = time.time()
    result_cache.put(STORE_DB, key, {
        "status": "no_data" if h is None else "hand",
        "hand": h,
        "source": h["source"] if h else None,
        "service": _service(state),
        "fetched_ts": now,
        "fetched_at": datetime.fromtimestamp(now, timezone.utc).isoformat(
            timespec="seconds"),
    })
    return h
