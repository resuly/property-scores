"""Remember the state LiDAR answer for each scored point, in both score models.

`lidar.py` describes state elevation services that are read live, and a point
falls back to the 30 m DEM-H whenever the service is slow or down. The same
address then moved between two elevation sources from one request to the next
(flood score 5 <-> 7, hand_m by up to 55 m). Here the first real answer is kept
on disk, and later requests use it whether or not the service is up.

Every remote read ends in exactly one of three outcomes:

  hand     the service gave a usable elevation: stored with source and date
  no_data  the service answered, and it has nothing usable here (nodata, SRTM
           fill, contours too sparse or too coarse): stored, asked again after
           a day until NO_DATA_CONFIRMED reads agree, then every 30 days
  failed   timeout, HTTP error, ArcGIS error body, unreadable payload: NEVER
           stored, because it says nothing about the point

Refresh: a stored answer is used without a remote call until it is too old
(`_refresh_after`). After that the next request asks again; a new elevation
replaces the row. A failure keeps the old one in use, and so does a no_data: a
survey does not un-measure a point, while a half-working service does answer
with an empty list.

To clear a wrong value: stop BOTH services, delete the row (or the file: it only
holds re-readable answers), start both. Deleting under a running service does
not work, nor does restarting them one at a time: a process that has used the
answer writes it back. When the right value is known, UPDATE the row's `v`
instead: that takes effect at once and needs no restart.

The key is the scored coordinate at 5 decimals (about 1 m), not a lot id: HAND
is a height at a point, so on a sloping lot one point's value is wrong for
another. An address resolves to the same coordinate each time. The key carries
no model version: the v1 and v2 services share DATA_DIR, so both read one row.

Storage faults never fail a score and never invent a value:

  concurrent writers  SQLite locks. Each call opens its own connection, so no
                      process holds a stale snapshot, a stuck transaction or a
                      handle on a file that has been replaced.
  corrupt file        moved to `<file>.corrupt` under a lock, and a new one is
                      started. Answers this process has used are written
                      back; the rest are read again on demand.
  disk full, locked,  the answer is kept in this process and written on its
  read-only           next use. Logged as an error.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import sqlite3
import time
from collections import OrderedDict
from datetime import datetime, timezone

from property_scores.common.config import data_path
from property_scores.flood import lidar

logger = logging.getLogger(__name__)

STORE_DB = str(data_path("lidar_hand_store.sqlite"))
_BUSY_S = 2.0

# Bump when _hand_from_elev, the ring or a service in lidar.py changes meaning:
# stored heights were computed with the old rule.
_KEY_VERSION = "h1"

_DAY = 86400.0
HAND_REFRESH_S = 180 * _DAY    # terrain surveys are republished rarely
# One empty answer may be a service having a bad day, so it is checked soon.
NO_DATA_FIRST_S = _DAY
NO_DATA_CONFIRMED = 3          # reads, each a refresh apart, that all found nothing
NO_DATA_REFRESH_S = 30 * _DAY  # new captures do get added

# Pages of one contour query. The densest cell seen needs 2.
_MAX_PAGES = 20

# One fetch per ~500 m cell feeds neighbouring points.
_READ_TTL = _DAY
_READS: OrderedDict[tuple, tuple] = OrderedDict()  # key -> (payload, ts)

# The last answers this process used, for when the disk has lost them.
_MEM: OrderedDict[str, dict] = OrderedDict()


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
    """Every contour in the cell. The service cuts a long list off and says so
    in `exceededTransferLimit`; a list with a missing part is not an answer."""
    url = lidar._contour_url(lat, lng, state)
    field = lidar._CONTOUR[state]["field"]
    features = []
    started = time.monotonic()
    for _ in range(_MAX_PAGES):
        # The timeout is per request. Without this, a slow service would hold
        # one score for a timeout per page.
        if features and time.monotonic() - started >= lidar._TIMEOUT:
            raise RemoteFailed(f"contours not complete after "
                               f"{lidar._TIMEOUT} s")
        d = _fetch_json(f"{url}&resultOffset={len(features)}" if features
                        else url)
        page = d.get("features")
        if not isinstance(page, list):
            raise RemoteFailed("contour answer has no feature list")
        features += page
        if not d.get("exceededTransferLimit"):
            break
        if not page:
            raise RemoteFailed("service says there is more but sends nothing")
    else:
        raise RemoteFailed(f"contours not complete after {_MAX_PAGES} pages")
    try:
        return [(y, x, float(f["attributes"][field]))
                for f in features
                if (f.get("attributes") or {}).get(field) is not None
                for path in (f.get("geometry") or {}).get("paths", [])
                for x, y in path]
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise RemoteFailed(f"unreadable contours: {e}") from e


def _open(lat: float, lng: float, state: str):
    """A window, or None when the service answered that it has nothing usable.
    Raises RemoteFailed."""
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


def _lock(f) -> None:
    """Exclusive lock, or TimeoutError after _BUSY_S: a stuck holder must not
    hold up a score."""
    deadline = time.monotonic() + _BUSY_S
    while True:
        try:
            return fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise TimeoutError("another process holds the repair lock") from None
            time.sleep(0.05)


def _replace_corrupt_file(reason: Exception) -> None:
    with open(STORE_DB + ".lock", "w") as lock:
        _lock(lock)
        try:
            c = sqlite3.connect(STORE_DB, timeout=_BUSY_S)
            try:
                if c.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok":
                    return  # another process has already replaced it
            finally:
                c.close()
        except sqlite3.OperationalError:
            raise  # locked or unreadable is not proof of corruption
        except sqlite3.DatabaseError:
            pass
        logger.error("LiDAR store is corrupt (%s): moved to %s.corrupt, "
                     "starting a new one", reason, STORE_DB)
        # A leftover rollback journal would be replayed into the new file.
        if os.path.exists(STORE_DB + "-journal"):
            os.replace(STORE_DB + "-journal", STORE_DB + ".corrupt-journal")
        os.replace(STORE_DB, STORE_DB + ".corrupt")


def _db(work):
    """work(connection) in one transaction on a connection of its own."""
    for last_try in (False, True):
        try:
            c = sqlite3.connect(STORE_DB, timeout=_BUSY_S)
            try:
                with c:
                    c.execute(
                        "CREATE TABLE IF NOT EXISTS answers (k TEXT PRIMARY KEY, "
                        "status TEXT NOT NULL, v TEXT NOT NULL)")
                    return work(c)
            finally:
                c.close()
        except sqlite3.OperationalError:
            raise
        except sqlite3.DatabaseError as e:
            if last_try:
                raise
            _replace_corrupt_file(e)


def _select(c, key: str) -> dict | None:
    got = c.execute("SELECT v FROM answers WHERE k = ?", (key,)).fetchone()
    if got is None:
        return None
    try:
        row = json.loads(got[0])
        float(row["fetched_ts"])
        if row["status"] == "hand":
            float(row["hand"]["hand_m"])
        elif row["hand"] is not None:
            return None
        return row
    except (ValueError, KeyError, TypeError):
        return None


def _save(key: str, row: dict) -> dict:
    """Write the row and return what is stored now. A no_data never overwrites
    an elevation, whether an expired one or one another worker just wrote."""
    def work(c):
        c.execute(
            "INSERT INTO answers (k, status, v) VALUES (?, ?, ?) "
            "ON CONFLICT(k) DO UPDATE SET status = excluded.status, "
            "v = excluded.v WHERE excluded.status = 'hand' "
            "OR answers.status = 'no_data'", (key, row["status"], json.dumps(row)))
        return _select(c, key)
    try:
        row = _db(work) or row
    except (sqlite3.Error, OSError) as e:
        logger.error("LiDAR store write failed, answer kept in memory: %s", e)
    lidar._lru_put(_MEM, key, row)
    return row


def _stored(key: str) -> dict | None:
    with lidar._LOCK:
        kept = _MEM.get(key)
    try:
        row = _db(lambda c: _select(c, key))
    except (sqlite3.Error, OSError) as e:
        logger.error("LiDAR store read failed: %s", e)
        return kept
    if row is None:
        return _save(key, kept) if kept else None
    lidar._lru_put(_MEM, key, row)
    return row


def key_for(lat: float, lng: float, state: str) -> str:
    return f"{_KEY_VERSION}:{state}:{lat:.5f},{lng:.5f}"


def _refresh_after(row: dict) -> float:
    if row["status"] == "hand":
        return HAND_REFRESH_S
    return NO_DATA_REFRESH_S if row.get("reads", 1) >= NO_DATA_CONFIRMED \
        else NO_DATA_FIRST_S


def is_fresh(row: dict) -> bool:
    return time.time() - row["fetched_ts"] < _refresh_after(row)


def hand(lat: float, lng: float, state: str, hand_from_elev) -> dict | None:
    """HAND from the state's open LiDAR, or None to fall back to DEM-H."""
    if not lidar.covered(state):
        return None
    key = key_for(lat, lng, state)
    row = _stored(key)
    if row is not None and is_fresh(row):
        return row["hand"]
    try:
        h = _ask_remote(lat, lng, state, hand_from_elev)
    except Exception as e:  # RemoteFailed, or a bug: neither is "no data"
        # Another worker may have got through while this one was waiting.
        row = row or _stored(key)
        logger.warning("LiDAR read failed for %s, %s: %s", state,
                       "using stored answer" if row else "nothing stored", e)
        return row["hand"] if row else None
    now = time.time()
    # Counted from the row this request started with, so workers that ask at the
    # same moment count as one read.
    reads = row.get("reads", 1) + 1 if h is None and row else 1
    return _save(key, {
        "status": "no_data" if h is None else "hand",
        "hand": h,
        "reads": reads,
        "source": h["source"] if h else None,
        "service": _service(state),
        "fetched_ts": now,
        "fetched_at": datetime.fromtimestamp(now, timezone.utc).isoformat(
            timespec="seconds"),
    })["hand"]
