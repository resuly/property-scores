"""Shared, persistent result cache backed by SQLite.

Why not a per-process dict: prod runs the API under 2 uvicorn workers, so an
in-memory cache only caught ~half the repeat requests (the other half hit the
other worker's cold cache), and every restart threw the cache away. The slow
live score paths (noise especially: a ~1s road/rail/aircraft/ML stack that
misses the pre-baked regional cache) therefore kept recomputing.

One SQLite file, opened in WAL mode, is shared across both workers and survives
restarts, so it self-populates: the first visit to a point pays the cost, every
later visit — any worker, after any restart — is a ~sub-ms lookup. Across the
two worker PROCESSES, WAL lets reads run alongside a writer and writes are
serialised behind a short busy-timeout. Every operation degrades gracefully to
"no cache" on any error, so a cache problem can never break scoring.

Within one process every thread shares ONE connection (check_same_thread=False),
and a Python sqlite3 Connection is not safe to drive from several threads at
once: its statement cache and cursors are per-connection state. So reads take
the same per-file lock as writes. Without it, noise/surface.py's 6-thread grid
fan-out read OTHER keys' rows on Python 3.12.3 / SQLite 3.45.1 (prod, 2026-12-07:
1500 wrong rows and 757 exceptions in 9800 synthetic reads; a Sydenham surface
showed a neighbouring node's value, and a contract-suspended source's row leaked
into a grid that must not carry it). Python 3.10 happened not to show it. A
lookup is sub-ms, so serialising it costs nothing measurable. A per-thread
connection was rejected: the surface fan-out builds a fresh thread pool per
call, so it would reopen connections (and rerun the PRAGMAs) on every request.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time

_DEFAULT_TTL = 86400.0  # 24h — road/satellite/terrain inputs change very slowly

_conns: dict[str, sqlite3.Connection] = {}
_locks: dict[str, threading.Lock] = {}
_setup_lock = threading.Lock()


def _conn(db_path: str) -> sqlite3.Connection | None:
    c = _conns.get(db_path)
    if c is not None:
        return c
    try:
        with _setup_lock:
            c = _conns.get(db_path)
            if c is not None:
                return c
            c = sqlite3.connect(db_path, timeout=5, check_same_thread=False)
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA busy_timeout=3000")
            c.execute("PRAGMA synchronous=NORMAL")
            c.execute(
                "CREATE TABLE IF NOT EXISTS cache "
                "(k TEXT PRIMARY KEY, v TEXT NOT NULL, ts REAL NOT NULL)"
            )
            c.commit()
            # Lock first: a thread that sees the connection must also find its
            # lock, or get()/put() would fall back to unguarded use.
            _locks[db_path] = threading.Lock()
            _conns[db_path] = c
            return c
    except Exception:
        return None


def get(db_path: str, key: str, ttl: float = _DEFAULT_TTL) -> dict | None:
    """Return the cached payload for key if present and fresher than ttl."""
    try:
        c = _conn(db_path)
        if c is None:
            return None
        lock = _locks.get(db_path)
        if lock is None:
            return None
        with lock:
            row = c.execute(
                "SELECT v, ts FROM cache WHERE k = ?", (key,)
            ).fetchone()
        if row is not None and (time.time() - row[1]) < ttl:
            return json.loads(row[0])
    except Exception:
        pass
    return None


def put(db_path: str, key: str, value: dict,
        keep_fresh_ttl: float | None = None) -> None:
    """Store payload for key. Never raises.

    keep_fresh_ttl: when set, an existing row younger than this many seconds is
    kept (first writer wins), so concurrent cold misses on several workers all
    converge on one stored payload. Default None keeps last-writer-wins.
    """
    try:
        c = _conn(db_path)
        if c is None:
            return
        lock = _locks.get(db_path)
        if lock is None:
            return
        payload = json.dumps(value)
        with lock:
            now = time.time()
            if keep_fresh_ttl is None:
                c.execute(
                    "INSERT OR REPLACE INTO cache (k, v, ts) VALUES (?, ?, ?)",
                    (key, payload, now),
                )
            else:
                c.execute(
                    "INSERT INTO cache (k, v, ts) VALUES (?, ?, ?) "
                    "ON CONFLICT(k) DO UPDATE SET v = excluded.v, ts = excluded.ts "
                    "WHERE cache.ts < ?",
                    (key, payload, now, now - keep_fresh_ttl),
                )
            c.commit()
    except Exception:
        pass
