"""Runtime spatial cache for the surroundings a bushfire score reads.

Vegetation fuel (200 m window of 10 m WorldCover), slope (250 m ring) and fire
history (about 2 km box) barely move within a ~330 m cell, so neighbours share
them. The official zone check does NOT belong in here: a mapped boundary runs
between two houses, and until 2026-12-23 this cache held the whole result, so
the first address asked about in a cell decided in_zone / outside for every
neighbour. bushfire_score() now runs that check, and everything built on it
(score, category, indicative BAL), for the address itself on every call.
"""

import threading
from collections import OrderedDict

_lock = threading.Lock()
_cache: OrderedDict[tuple[int, int, str], tuple] = OrderedDict()
_CACHE_MAX = 5000
_GRID = 0.003  # ~330m grid cells (WorldCover 10m, DEM 30m -- safe margin)


def _key(lat: float, lng: float, state: str) -> tuple[int, int, str]:
    # The state is in the key because fire history comes from a state service,
    # and a cell can sit across a border.
    return (round(lat / _GRID), round(lng / _GRID), state)


def get(lat: float, lng: float, state: str) -> tuple | None:
    """(vegetation, slope, fire history) read earlier in this cell, or None."""
    k = _key(lat, lng, state)
    with _lock:
        cached = _cache.get(k)
        if cached is not None:
            _cache.move_to_end(k)
    return cached


def put(lat: float, lng: float, state: str, surroundings: tuple) -> None:
    if not any(surroundings):
        return
    with _lock:
        _cache[_key(lat, lng, state)] = surroundings
        if len(_cache) > _CACHE_MAX:
            _cache.popitem(last=False)
