"""下载澳洲夏季 MODIS 11A2 LST(Day+Night)建本地 mosaic, 供 heat_island 本地采样。

对每个覆盖澳洲的 MODIS sinusoidal tile, 取多个夏季 8-day composite 的
LST_Day_1km / LST_Night_1km, mask 无效像元, 跨 composite 求中位数转 °C。
期数不全不出图: 目录缺期、或某期重试后仍读不下来, 整次构建报错停下, 不发布;
每块 tile 用了几期写进 manifest 的 tiles 字段。(2026-07-02 的首版读失败只打印
一行就跳过, 墨尔本/阿德莱德那块只用了 26 期里的 21 期, 珀斯只用了 13 期。)
每次刷新都在独立 generation 目录构建完整 day/night tiles、VRT 与 manifest，
验证后只原子切换 data/global/modis_lst_current 这一个 symlink。

采样端复用 property_scores.common.landcover.sampler(= noise.raster_sample):
sample() 会自动把 lat/lng 重投影到栅格的 sinusoidal CRS, 所以无需 warp,
和 DEM(dem.vrt)/ WorldCover(lc.vrt)完全一致的本地 tile + VRT 模式。

用法:
  python scripts/download_modis_lst.py --dry-run                       # 只搜索统计, 不下载
  python scripts/download_modis_lst.py --tiles 29,12 --max-composites 3 # 单 tile 小测
  python scripts/download_modis_lst.py                                 # 全澳最近三个完整夏季
  python scripts/download_modis_lst.py --seasons 2022,2023,2024        # 多夏季均值(更稳)
"""
import argparse
import calendar
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
import warnings
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

import numpy as np
import rasterio
import requests

PC_STAC = "https://planetarycomputer.microsoft.com/api/stac/v1"
COLLECTION = "modis-11A2-061"
PC_TOKEN = "https://planetarycomputer.microsoft.com/api/sas/v1/token"
RELEASES_DIR = "data/global/modis_lst_releases"
ACTIVE_LINK = "data/global/modis_lst_current"
TILES_DIRNAME = "tiles"
DAY_VRT_NAME = "modis_lst_day.vrt"
NIGHT_VRT_NAME = "modis_lst_night.vrt"
METADATA_NAME = "modis_lst_metadata.json"
AU_BBOX = [112, -44, 154, -9]
# The 24 sinusoidal tiles the production mosaic covers. STAC's bbox test also
# returns the odd sub-Antarctic tile (h23v15 in 2024-25, Aqua only); those are
# ignored, while a missing member of this set stops the build.
AU_TILES = frozenset(
    [(27, 11), (27, 12)]
    + [(28, v) for v in (10, 11, 12, 13)]
    + [(29, v) for v in (9, 10, 11, 12, 13)]
    + [(30, v) for v in (9, 10, 11, 12)]
    + [(31, v) for v in (9, 10, 11, 12)]
    + [(32, v) for v in (9, 10, 11)]
    + [(33, v) for v in (9, 10)])
READ_ATTEMPTS = 6
# Without these a stalled connection blocks the build for ever instead of
# failing into the retry (seen 2026-12-22 on h30v12).
GDAL_HTTP = {"GDAL_HTTP_TIMEOUT": "60", "GDAL_HTTP_CONNECTTIMEOUT": "15"}


def _gdal_env(url):
    """GDAL remembers a failed URL and answers retries from that memory;
    switching its cache off for this host makes every retry a real request."""
    m = re.match(r"https?://[^/]+/", url)
    return {**GDAL_HTTP,
            **({"CPL_VSIL_CURL_NON_CACHED": f"/vsicurl/{m[0]}"} if m else {})}


VALID_DN_MIN = 7500   # MODIS LST 有效 DN 下限(< 此为 fill / 无效低值)
SCALE = 0.02          # DN -> Kelvin
NODATA = -9999.0

# Sea pixels have no reading in any composite. Module level, because
# warnings.catch_warnings is not safe across the tile threads.
warnings.filterwarnings("ignore", "All-NaN slice|Mean of empty slice", RuntimeWarning)

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "limon-heat-local/1.0"})
_token_lock = threading.Lock()
_tokens: dict[str, tuple[str, float]] = {}  # "account/container" -> (SAS, time)


class IncompleteCompositesError(RuntimeError):
    """A tile would have been aggregated from fewer composites than it should."""


def season_datetime_range(year: int) -> str:
    """Return a valid Dec-Feb STAC interval for leap and common years."""
    february_last_day = calendar.monthrange(year + 1, 2)[1]
    return f"{year}-12-01/{year + 1}-02-{february_last_day:02d}"


def period_key(item_id: str) -> str:
    """'MOD11A2.A2023329.h29v12.061.…' -> 'MOD11A2.A2023329'."""
    return ".".join(item_id.split(".")[:2])


def expected_periods(seasons) -> set[str]:
    """Every Terra and Aqua 8-day composite that overlaps the given summers.

    Composites start on day-of-year 1, 9, ... 361. Worked out from the calendar
    rather than from what the catalogue returned, so a composite the catalogue
    drops for every tile at once is still noticed. 26 per summer.
    """
    out = set()
    for year in seasons:
        start = date(year, 12, 1)
        end = date(year + 1, 2, calendar.monthrange(year + 1, 2)[1])
        for y in (year, year + 1):
            for doy in range(1, 362, 8):
                first = date(y, 1, 1) + timedelta(days=doy - 1)
                last = min(first + timedelta(days=7), date(y, 12, 31))
                if first <= end and last >= start:
                    out |= {f"{p}.A{y}{doy:03d}" for p in ("MOD11A2", "MYD11A2")}
    return out


def select_composites(items, periods, tag):
    """One item per expected period, in period order; raise if any is absent."""
    by_period = {}
    for it in sorted(items, key=lambda i: i["id"]):  # reprocessed: newest wins
        by_period[period_key(it["id"])] = it
    missing = sorted(set(periods) - set(by_period))
    if missing:
        raise IncompleteCompositesError(
            f"{tag}: catalogue has {len(periods) - len(missing)} of "
            f"{len(periods)} composites, missing {missing}")
    return [by_period[p] for p in sorted(periods)]


def asset_hrefs(items, asset, tag):
    """Href of `asset` for every item; an item without it is a missing period."""
    missing = [period_key(it["id"]) for it in items
               if not it.get("assets", {}).get(asset, {}).get("href")]
    if missing:
        raise IncompleteCompositesError(f"{tag}: no {asset} asset for {missing}")
    return [it["assets"][asset]["href"] for it in items]


def stac_search_all(seasons):
    """搜索所有夏季 composite(POST 分页), 按 (h,v) tile 分组返回。"""
    by_tile = defaultdict(list)
    for yr in seasons:
        dt = season_datetime_range(yr)
        body = {"collections": [COLLECTION], "bbox": AU_BBOX,
                "datetime": dt, "limit": 500}
        url = f"{PC_STAC}/search"
        page = 0
        while True:
            r = SESSION.post(url, json=body, timeout=60)
            r.raise_for_status()
            js = r.json()
            for it in js.get("features", []):
                p = it.get("properties", {})
                h = p.get("modis:horizontal-tile")
                v = p.get("modis:vertical-tile")
                if h is None or v is None:
                    continue
                by_tile[(h, v)].append(it)
            page += 1
            nxt = next((l for l in js.get("links", []) if l.get("rel") == "next"), None)
            if not nxt:
                break
            url = nxt.get("href", url)
            body = nxt.get("body") or body
        print(f"  season {yr}-{yr + 1}: {page} page(s)")
    return by_tile


def sign(href, *, refresh=False):
    """Append the storage container's SAS token (shared, renewed at 30 min).

    One token covers every file in the container. Signing hrefs one at a time
    meant 1,248 calls for a single summer, and a refused call silently dropped
    that composite. The per-collection token endpoint is not usable here: it
    signs a different container and the reads come back 403 (2026-12-22).
    """
    parts = urlsplit(href)
    store = f"{parts.netloc.split('.')[0]}/{parts.path.split('/')[1]}"
    with _token_lock:
        token, at = _tokens.get(store, ("", 0.0))
        if not token or time.time() - at > (60 if refresh else 1800):
            r = SESSION.get(f"{PC_TOKEN}/{store}", timeout=20)
            r.raise_for_status()
            token = r.json()["token"]
            _tokens[store] = (token, time.time())
        return f"{href}?{token}"


def read_lst_c(href):
    """COG -> °C float32 array(无效为 nan)及 meta(crs, transform, w, h)。

    签名或读取失败会退避重试; 用完次数就抛错, 绝不返回空值让调用方跳过该期。
    """
    name = href.rsplit("/", 1)[-1]
    last = ""
    for attempt in range(READ_ATTEMPTS):
        if attempt:
            time.sleep(min(2 ** attempt, 30))
        try:
            url = sign(href, refresh=attempt > 1)
            with rasterio.Env(**_gdal_env(url)), rasterio.open(url) as ds:
                raw = ds.read(1)
                meta = (ds.crs, ds.transform, ds.width, ds.height)
        except Exception as e:
            # Drop the query string: rasterio quotes the signed URL in errors.
            last = re.sub(r"\?\S+", "", str(e))[:120]
            print(f"    read fail {name} ({attempt + 1}/{READ_ATTEMPTS}): {last}",
                  flush=True)
            continue
        arr = raw.astype("float32")
        arr[raw < VALID_DN_MIN] = np.nan
        return arr * SCALE - 273.15, meta
    raise IncompleteCompositesError(
        f"{name}: unreadable after {READ_ATTEMPTS} attempts ({last})")


def agg_stack(hrefs, max_comp, workers=8, stat="median"):
    """多期 href 逐像元聚合(忽略 nan)-> array + meta。

    stat="median"(默认): 逐像元中位数, 抗热带雨季云污染。MODIS 8-day LST 在
    热带(Darwin/Cairns)Dec-Feb 有大量云污染的低估期, 均值被拉低(Darwin 点
    11 期 mean 33.5 vs median 35.7 ≈ 远程晴天 35.3); QC mandatory-good 在这些
    点 N=0 不可用, median 是最鲁棒的修法, 对温带点(云少、分布紧凑)≈均值。
    stat="mean": 逐像元均值(旧行为)。

    并行拉取: 每期是独立 sign + 远程 COG open + read(纯网络 IO); ThreadPoolExecutor
    开 workers 路, 单 tile 从 ~250s 压到 ~50s。

    返回 (array, meta, 实际用了几期)。任何一期读不下来, read_lst_c 抛错, 这里不接。
    """
    use = hrefs[:max_comp] if max_comp else hrefs
    with ThreadPoolExecutor(max_workers=workers) as ex:
        got = list(ex.map(read_lst_c, use))
    stack = [arr for arr, _ in got]
    grids = {m[1:] for _, m in got}
    if len(grids) != 1:
        raise RuntimeError(f"composites do not share one grid: {grids}")
    meta = got[0][1]
    agg = np.nanmedian(stack, axis=0) if stat == "median" else np.nanmean(stack, axis=0)
    agg = np.where(np.isnan(agg), NODATA, agg).astype("float32")
    return agg, meta, len(stack)


def write_tile(path, arr, meta):
    crs, transform, w, h = meta
    prof = {
        "driver": "GTiff", "height": h, "width": w, "count": 1,
        "dtype": "float32", "crs": crs, "transform": transform,
        "nodata": NODATA, "compress": "deflate", "tiled": True,
    }
    with rasterio.open(path, "w", **prof) as dst:
        dst.write(arr, 1)


def build_vrt(vrt_path, tile_paths, *, cwd=None):
    if not tile_paths:
        print(f"skip vrt {vrt_path}: no tiles")
        return False
    try:
        subprocess.run(["gdalbuildvrt", "-srcnodata", str(NODATA),
                        "-vrtnodata", str(NODATA), vrt_path] + tile_paths,
                       check=True, capture_output=True, cwd=cwd)
        print(f"built {vrt_path} ({len(tile_paths)} tiles)")
        return True
    except Exception as e:
        print(f"vrt fail {vrt_path}: {e}")
        return False


def default_seasons(today=None):
    """The three most recent *completed* southern-hemisphere summers."""
    today = today or date.today()
    last_start = today.year - 1 if today.month >= 3 else today.year - 2
    return [last_start - 2, last_start - 1, last_start]


def sha256_file(path):
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def write_metadata(path, *, release_id, seasons, stat, tile_count,
                   composite_count, periods, tiles):
    """Publish vintage only after both VRTs completed, using atomic replace."""
    payload = {
        "collection": COLLECTION,
        "seasons": seasons,
        "period_start": f"{min(seasons)}-12-01",
        "period_end": (
            f"{max(seasons) + 1}-02-"
            f"{calendar.monthrange(max(seasons) + 1, 2)[1]:02d}"),
        "stat": stat,
        "native_grid_step_m": 926.625,
        "tile_count": tile_count,
        "composite_count": composite_count,
        "expected_composites_per_tile": len(periods),
        "periods": sorted(periods),
        # Per tile: composites actually aggregated, and the file hashes.
        "tiles": tiles,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "release_id": release_id,
    }
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    print(f"wrote {path}")


def validate_composite_counts(tiles, expected):
    """Every tile, day and night, must have used every expected composite."""
    short = {tag: (t["day_composites"], t["night_composites"])
             for tag, t in sorted(tiles.items())
             if t["day_composites"] != expected
             or t["night_composites"] != expected}
    if not tiles or short:
        raise IncompleteCompositesError(
            f"expected {expected} composites per tile, short: {short}; "
            "active generation was not changed")


def validate_tile_sets(expected_tags, day_tags, night_tags):
    """Require the same complete tile identity set on both sides."""
    expected = set(expected_tags)
    day = set(day_tags)
    night = set(night_tags)
    if not expected or day != expected or night != expected:
        raise RuntimeError(
            "day/night mosaic incomplete; active generation was not changed "
            f"(expected={sorted(expected)}, day={sorted(day)}, "
            f"night={sorted(night)})")


def publish_release(stage_dir, release_id, activate=True):
    """Rename a verified generation, then atomically switch one symlink.

    activate=False keeps the generation on disk without serving it (test runs
    that cover only some tiles or composites).
    """
    os.makedirs(RELEASES_DIR, exist_ok=True)
    final_dir = os.path.join(RELEASES_DIR, release_id)
    if os.path.exists(final_dir):
        raise RuntimeError(f"release already exists: {final_dir}")
    if os.path.lexists(ACTIVE_LINK) and not os.path.islink(ACTIVE_LINK):
        raise RuntimeError(
            f"refusing to replace non-symlink active path: {ACTIVE_LINK}")

    # mkdtemp makes 0700; the service may run as another user, and an
    # unreadable mosaic reads as "no coverage" for the whole country.
    os.chmod(stage_dir, 0o755)
    os.replace(stage_dir, final_dir)
    if not activate:
        print(f"built {final_dir}, not activated (partial run)")
        return final_dir
    active_parent = os.path.dirname(ACTIVE_LINK) or "."
    os.makedirs(active_parent, exist_ok=True)
    temp_link = (
        f"{ACTIVE_LINK}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    target = os.path.relpath(final_dir, active_parent)
    try:
        os.symlink(target, temp_link)
        os.replace(temp_link, ACTIVE_LINK)
    finally:
        if os.path.lexists(temp_link):
            os.unlink(temp_link)
    print(f"activated {ACTIVE_LINK} -> {target}")
    return final_dir


def build_parser():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seasons", default="",
                    help=("逗号分隔的南半球夏季起始年;"
                          "默认自动取最近三个完整夏季"))
    ap.add_argument("--tiles", default="",
                    help="限定 tile, 如 '29,12' 或 '29,12;30,11'(测试用, 不会启用)")
    ap.add_argument("--max-composites", type=int, default=0,
                    help="每 tile 最多用几期 composite(0=全部; 测试用, 不会启用)")
    ap.add_argument("--tile-workers", type=int, default=2,
                    help="同时处理几块 tile(每块约占 1GB 内存)")
    ap.add_argument("--stat", choices=["median", "mean"], default="median",
                    help="逐像元聚合方式(默认 median, 抗热带云污染)")
    ap.add_argument("--dry-run", action="store_true", help="只搜索统计不下载")
    return ap


def main():
    args = build_parser().parse_args()

    seasons = ([int(s) for s in args.seasons.split(",") if s.strip()]
               if args.seasons.strip() else default_seasons())
    only = set()
    if args.tiles:
        for t in args.tiles.replace(";", " ").split():
            h, v = t.split(",")
            only.add((int(h), int(v)))

    print(f"STAC 搜索 seasons={seasons} ...")
    by_tile = stac_search_all(seasons)
    print(f"覆盖 {len(by_tile)} 个 tile, 共 {sum(len(v) for v in by_tile.values())} composites")

    wanted = only or AU_TILES
    ignored = sorted(set(by_tile) - wanted)
    if ignored:
        print(f"忽略范围外的 tile: {ignored}")
    periods = expected_periods(seasons)
    by_tile = {k: select_composites(by_tile.get(k, []), periods,
                                    f"h{k[0]:02d}v{k[1]:02d}")
               for k in sorted(wanted)}

    if args.dry_run:
        for (h, v), its in by_tile.items():
            print(f"  h{h:02d}v{v:02d}: {len(its)}/{len(periods)} composites")
        return

    # The VRT step comes last; find out now, not after downloading everything.
    subprocess.run(["gdalbuildvrt", "--version"], check=True, capture_output=True)

    os.makedirs(RELEASES_DIR, exist_ok=True)
    stage_dir = tempfile.mkdtemp(prefix=".staging-", dir=RELEASES_DIR)
    tiles_dir = os.path.join(stage_dir, TILES_DIRNAME)
    os.makedirs(tiles_dir)
    t0 = time.time()
    release_id = (
        f"summer-{'-'.join(str(year) for year in seasons)}-{args.stat}-"
        f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-"
        f"{uuid.uuid4().hex[:8]}")
    try:
        def build_tile(key):
            its = by_tile[key]
            tag = f"h{key[0]:02d}v{key[1]:02d}"
            info = {}
            for period in ("day", "night"):
                hrefs = asset_hrefs(its, f"LST_{period.title()}_1km", tag)
                arr, meta, used = agg_stack(
                    hrefs, args.max_composites, stat=args.stat)
                rel = f"{TILES_DIRNAME}/modis_{period}_{tag}.tif"
                write_tile(os.path.join(stage_dir, rel), arr, meta)
                info[f"{period}_composites"] = used
                info[f"{period}_sha256"] = sha256_file(
                    os.path.join(stage_dir, rel))
            print(f"  {tag} done: day {info['day_composites']}/{len(periods)}, "
                  f"night {info['night_composites']}/{len(periods)} "
                  f"({time.time() - t0:.0f}s)", flush=True)
            return tag, info

        ex = ThreadPoolExecutor(max_workers=max(1, args.tile_workers))
        try:
            tiles = dict(ex.map(build_tile, by_tile))
        finally:
            # First failure stops the build: do not start the queued tiles.
            ex.shutdown(wait=True, cancel_futures=True)
        day_tiles = {t: f"{TILES_DIRNAME}/modis_day_{t}.tif" for t in tiles}
        night_tiles = {t: f"{TILES_DIRNAME}/modis_night_{t}.tif" for t in tiles}

        expected_tags = {
            f"h{h:02d}v{v:02d}" for h, v in by_tile
        }
        validate_tile_sets(expected_tags, day_tiles, night_tiles)
        validate_composite_counts(tiles, args.max_composites or len(periods))
        day_ok = build_vrt(
            DAY_VRT_NAME, sorted(day_tiles.values()), cwd=stage_dir)
        night_ok = build_vrt(
            NIGHT_VRT_NAME, sorted(night_tiles.values()), cwd=stage_dir)
        if not (day_ok and night_ok):
            raise RuntimeError(
                "day/night VRT build failed; active generation was not changed")
        write_metadata(
            os.path.join(stage_dir, METADATA_NAME),
            release_id=release_id,
            seasons=seasons,
            stat=args.stat,
            tile_count=len(day_tiles),
            composite_count=sum(t["day_composites"] for t in tiles.values()),
            periods=periods,
            tiles=tiles,
        )
        publish_release(stage_dir, release_id,
                        activate=not (only or args.max_composites))
        stage_dir = None
        print(f"\n完成, 总耗时 {time.time() - t0:.0f}s")
    finally:
        # A failed generation was created by this invocation and was never
        # activated. Removing only that exact mkdtemp path cannot touch the
        # live pointer or a prior verified release.
        if stage_dir and os.path.isdir(stage_dir):
            shutil.rmtree(stage_dir)


if __name__ == "__main__":
    main()
