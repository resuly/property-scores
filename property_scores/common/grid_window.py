"""One read of the big Overture parquet files, shared by every node of a grid.

`noise_score` reads roads, rail, buildings, POIs and water around its point. The
files are 0.3 to 2 GB, so for ONE address those reads are most of the cold
time, and a noise grid used to repeat them at every node: 81 nodes over a few
hundred metres scanned the same row groups 81 times. Measured on the server
2026-12-23 at Ryde (radius 200 m, 9 x 9): 29.6 s, past the caller's timeout.

`GridWindow` copies the rows around the whole grid into an in-memory DuckDB
once, and `parquet_table` hands the point queries that table instead of the
file. The point queries themselves (filters, distances, column expressions) are
unchanged and still run per node, so the results are the same rows in the same
order. Two things keep that true rather than hoped for:

  * a query names the bbox it is about to read, and gets the shared table only
    when that bbox lies inside what was copied; otherwise it reads the file;
  * the copy keeps every row whose bbox overlaps the window, which is a
    superset of both filter styles in use (min corner inside, and overlap).

The window is active per THREAD and only inside `with window.active():`, so a
point request on another thread never sees it. It has its own DuckDB instance:
a node still running after the grid gave up on it keeps reading a complete
table, and the memory goes when the last cursor does. Dropping tables from the
shared connection instead would let a late node read "no buildings" (that
helper swallows errors) and cache a wrong level for 24 hours.
"""

from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager

import duckdb

logger = logging.getLogger(__name__)

_ACTIVE = threading.local()

# Overture file -> the columns the noise queries read.
_COLUMNS = {
    "overture_roads.parquet": "class, subtype, bbox, geometry, speed_limits",
    "overture_buildings.parquet": "height, bbox, geometry",
    "overture_pois.parquet": "bbox, geometry",
    "overture_water.parquet": "class, subtype, bbox, geometry",
}
# Degrees added around the outermost nodes. At least the widest box any noise
# query asks for on that file (a wider one still answers, from the file):
# roads transfer_feats 0.013; buildings and POIs 0.0068 and 0.006; water
# 2000 m * 1.5 / 111,000 = 0.0271.
_MARGIN = {
    "overture_roads.parquet": 0.0135,
    "overture_buildings.parquet": 0.0070,
    "overture_pois.parquet": 0.0065,
    "overture_water.parquet": 0.0275,
}


class GridWindow:
    """Rows around a grid's bbox (west, south, east, north), read on first use.

    Lazy, so a grid whose nodes are all in the result cache reads nothing.
    """

    def __init__(self, west: float, south: float, east: float, north: float):
        self._bbox = (west, south, east, north)
        self._lock = threading.Lock()
        self._db = None
        self._failed = False
        # real path -> (table name, (west, south, east, north)) or None when
        # that file could not be copied (its queries read the file).
        self._tables: dict[str, tuple | None] = {}

    def cursor(self):
        """A cursor on this window's database, or None if it cannot be made."""
        with self._lock:
            if self._db is None and not self._failed:
                try:
                    db = duckdb.connect()
                    db.install_extension("spatial")
                    db.load_extension("spatial")
                    self._db = db
                except Exception:
                    self._failed = True
                    logger.warning("grid window unavailable", exc_info=True)
            return None if self._db is None else self._db.cursor()

    def table_for(self, path: str, box: tuple) -> str | None:
        name = os.path.basename(path)
        if name not in _COLUMNS:
            return None
        key = os.path.realpath(path)
        with self._lock:
            if self._db is None:
                return None
            if key not in self._tables:
                self._tables[key] = self._copy(path, name)
            entry = self._tables[key]
        if entry is None:
            return None
        table, (w, s, e, n) = entry
        west, south, east, north = box
        if west < w or south < s or east > e or north > n:
            return None
        return table

    def _copy(self, path: str, name: str) -> tuple | None:
        m = _MARGIN[name]
        w, s, e, n = self._bbox
        w, s, e, n = w - m, s - m, e + m, n + m
        table = f"w{len(self._tables)}"
        try:
            self._db.execute(f"""
                CREATE TABLE {table} AS SELECT {_COLUMNS[name]}
                FROM read_parquet('{path}')
                WHERE bbox.xmin <= {e} AND bbox.xmax >= {w}
                  AND bbox.ymin <= {n} AND bbox.ymax >= {s}
            """)
        except Exception:
            logger.warning("grid window could not copy %s", path, exc_info=True)
            return None
        return table, (w, s, e, n)

    @contextmanager
    def active(self):
        """Point queries on THIS thread read this window until exit."""
        previous = getattr(_ACTIVE, "window", None)
        _ACTIVE.window = self
        try:
            yield self
        finally:
            _ACTIVE.window = previous


def active_cursor():
    """The active window's cursor, or None (no window: use the shared one)."""
    window = getattr(_ACTIVE, "window", None)
    return None if window is None else window.cursor()


def parquet_table(path, west: float, south: float, east: float,
                  north: float) -> str:
    """FROM expression for `path`, for a query that reads only this bbox."""
    window = getattr(_ACTIVE, "window", None)
    if window is not None:
        table = window.table_for(str(path), (west, south, east, north))
        if table is not None:
            return table
    return f"read_parquet('{path}')"
