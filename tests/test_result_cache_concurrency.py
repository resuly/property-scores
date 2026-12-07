"""Concurrent reads on the shared result-cache connection must stay per-key.

noise/surface.py fans a 7x7 grid out over 6 threads, and every node calls
noise_score -> result_cache.get on ONE sqlite3 connection opened with
check_same_thread=False. get() used to read without the per-file lock that put()
holds. On prod (Python 3.12.3, SQLite 3.45.1) that returned another node's row
or raised (treated as a miss), so a surface cell showed its neighbour's value and
a contract-suspended source's row could land in a grid that must not carry it.

Python 3.10 did not reproduce it, so to see this test fail without the lock run
it under Python 3.12+.
"""
from __future__ import annotations

import threading

from property_scores.common import result_cache as rc

THREADS = 6
KEYS = 49
ROUNDS = 200


def _fresh(db: str) -> None:
    conn = rc._conns.pop(db, None)
    if conn is not None:
        conn.close()
    rc._locks.pop(db, None)


def _hammer(db: str, keys: list[str], write_every: int = 0) -> list[str]:
    errors: list[str] = []
    start = threading.Barrier(THREADS)

    def worker(tid: int) -> None:
        start.wait()
        for r in range(ROUNDS):
            for i in range(KEYS):
                k = keys[(i + tid * 7 + r) % KEYS]
                if write_every and (r * KEYS + i) % write_every == tid:
                    rc.put(db, k, {"k": k, "pad": "x" * (i * 13)})
                    continue
                got = rc.get(db, k)
                if got is None:
                    errors.append(f"miss:{k}")
                elif got.get("k") != k:
                    errors.append(f"cross:{k}<-{got.get('k')}")

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return errors


def _seed(db: str) -> list[str]:
    keys = [f"noise:-33.9{i:02d}:151.1{i:02d}:node{i}" for i in range(KEYS)]
    for i, k in enumerate(keys):
        # Different payload sizes per key, like real noise results.
        rc.put(db, k, {"k": k, "pad": "x" * (i * 13)})
    return keys


def test_concurrent_reads_only_ever_return_own_key(tmp_path):
    db = str(tmp_path / "rc.sqlite")
    _fresh(db)
    try:
        keys = _seed(db)
        errors = _hammer(db, keys)
        assert not errors, (
            f"{len(errors)} of {THREADS * KEYS * ROUNDS} reads wrong, "
            f"e.g. {errors[:5]}")
    finally:
        _fresh(db)


def test_concurrent_reads_with_interleaved_writes_stay_per_key(tmp_path):
    db = str(tmp_path / "rc.sqlite")
    _fresh(db)
    try:
        keys = _seed(db)
        errors = _hammer(db, keys, write_every=97)
        assert not errors, f"{len(errors)} wrong, e.g. {errors[:5]}"
    finally:
        _fresh(db)


class _LockCheckingConn:
    """Wraps the cached connection and fails any execute made without the lock."""

    def __init__(self, conn, lock):
        self._conn, self._lock = conn, lock

    def execute(self, *args, **kwargs):
        assert self._lock.locked(), "result_cache touched the shared connection without its lock"
        return self._conn.execute(*args, **kwargs)

    def commit(self):
        assert self._lock.locked(), "commit without the lock"
        return self._conn.commit()

    def close(self):
        return self._conn.close()


def test_every_statement_on_the_shared_connection_holds_the_lock(tmp_path):
    """Deterministic version of the race tests above: red on any Python.

    The threaded tests only go red on 3.12+ (3.10 hides the race), so this one
    pins the contract itself. The assertion inside get() is swallowed by its
    except and shows up as a miss.
    """
    db = str(tmp_path / "rc.sqlite")
    _fresh(db)
    try:
        rc.put(db, "seed", {"k": "seed"})
        real = rc._conns[db]
        rc._conns[db] = _LockCheckingConn(real, rc._locks[db])
        rc.put(db, "a", {"v": 2})
        rc.put(db, "a", {"v": 3}, keep_fresh_ttl=3600)
        assert rc.get(db, "a") == {"v": 2}
        assert rc.get(db, "seed") == {"k": "seed"}
        rc._conns[db] = real
    finally:
        _fresh(db)
