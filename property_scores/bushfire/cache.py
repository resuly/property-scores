"""Runtime spatial cache for bushfire satellite data.

WorldCover is 10m, DEM is 30m, so results within ~200m are nearly identical.
Cache full score results keyed by rounded coordinates and by the stamp of the
overlay shards they were computed from (local_overlays.score_shards_token):
entries never expire, so without it a score from an index outage, or from a
shard since rebuilt, would be returned under the current model stamp.
"""

import math
import threading
from collections import OrderedDict

_lock = threading.Lock()
_cache: OrderedDict[tuple[int, int, str], dict] = OrderedDict()
_CACHE_MAX = 5000
_GRID = 0.003  # ~330m grid cells (WorldCover 10m, DEM 30m -- safe margin)


def _key(lat: float, lng: float, shards: str) -> tuple[int, int, str]:
    return (round(lat / _GRID), round(lng / _GRID), shards)


def get(lat: float, lng: float, shards: str) -> dict | None:
    k = _key(lat, lng, shards)
    with _lock:
        cached = _cache.get(k)
        if cached is not None:
            _cache.move_to_end(k)
    if cached is None:
        return None
    result = dict(cached)
    result["cached"] = True
    return result


def put(lat: float, lng: float, shards: str, result: dict):
    if result.get("score") is None:
        return
    k = _key(lat, lng, shards)
    with _lock:
        _cache[k] = dict(result)
        if len(_cache) > _CACHE_MAX:
            _cache.popitem(last=False)
