"""EU->AU transfer noise model (RandomForest + per-state affine calibration).

A geometry-only Random Forest trained on EU (Netherlands + UK) Lden ground truth,
transferred to Australia and re-anchored per state with an affine fit against the
VIC/NSW/SA/WA/TAS/ACT/NT SoundPLAN samples (QLD falls back to the global affine).

The RF predicts a raw EU-scale Lden from 75 geometry/terrain/landcover features
(no measured AADT, no Mapbox — geometry suffices, see the calibration JSON note).
Production schema differs from the POC training tables, so the feature SQL here is
adapted:
  * roads: `overture_roads.parquet` bbox is a STRUCT -> bbox.xmin / bbox.ymin
  * buildings: no clng/clat columns -> ST_X/ST_Y(ST_Centroid(geometry)),
    COALESCE(height, 6.0), bbox bbox.xmin/ymin for the crop
  * pois: ST_X/ST_Y(geometry)
  * DEM / land cover via raster_sample against data/global/{dem,lc}.vrt

Lazy module-level singletons keep the 190 MB RF and the calibration JSON loaded
once per process (load ~3 s), mirroring noise/ml_model.py.
"""

import json
import logging
import math
import os
import pickle
from pathlib import Path

import numpy as np

from property_scores.common.grid_window import parquet_table
from property_scores.noise import model_registry as _registry
from property_scores.noise import raster_sample as rs

logger = logging.getLogger(__name__)

_DATA_DIR = Path(__file__).parent.parent.parent / "data"

# Resolved through the registry (property_scores/noise/model_registry.py) so
# "which model is live?" has an answer and rollback is one env var, not a file
# copy. Falls back to the historical flat paths when no registry is present, so
# an unmigrated box keeps serving its model instead of dropping to physics.
# Module-level for backwards compatibility: several scripts import RF_PATH.
_MODEL = _registry.resolve()
RF_PATH = _MODEL["rf"]
CALIB_PATH = _MODEL["calibration"]
MODEL_ID = _MODEL["id"]

# Feature geometry (must match the POC that produced the model)
CLASSES = ["motorway", "trunk", "primary", "secondary", "tertiary",
           "residential", "service", "unclassified"]
RINGS = [50, 100, 200, 400, 800]
LC_CLASSES = {10: "tree", 30: "grass", 40: "crop", 50: "built", 80: "water"}
DEM = str(_DATA_DIR / "global" / "dem.vrt")
LC = str(_DATA_DIR / "global" / "lc.vrt")

MIN_LDEN = 30.0

# --- Quiet-end recalibration (opt-in, NOISE_QUIET_RECAL=1; NSW only) ---
# The per-state affine was fit on SoundPLAN urban FACADE samples. Against clean
# Class-1 LAeq truth (NorthConnex residential, 2026-06-10) it over-reads
# set-back suburban homes by ~+11 dB, while kerbside / activity-centre sensors
# (Lake Macquarie) genuinely need the affine's full lift: the RF raw is
# near-unbiased at set-back homes (mean meas-raw = -1.0, n=9) but ~-8 low at
# kerbs. One raw value cannot serve both receptor contexts, so the relief
# removes the affine's add (back toward raw) only where every gate below says
# "ordinary suburban dwelling", and keeps the affine elsewhere:
#   w_band   raw <= 66 full, 0 at >= 70 -- the loud anchor (Pacific Hwy raws
#            70.4/71.0, measured 77-79) stays exactly on the affine
#   w_built  lc_built_300 <= 0.70 full, 0 at >= 0.80 -- dense built-up keeps
#            the urban-facade calibration (Charlestown piazzas 0.84/0.91;
#            NorthConnex homes are 0.21-0.61)
#   w_poi    poi_n100 <= 25 full, 0 at >= 45 -- activity centres keep it
#   w_dwell  bldg_n100 >= 8 full, 0 at 0 -- relief is for dwelling receptors;
#            open-ground sensors (junction interiors, reserves: Five Islands
#            roundabout has 0 buildings in 100m) keep the facade calibration.
#            This is a domain constraint, not a fitted constant.
# Every gate is a smooth ramp so adjacent overlay cells cannot flip.
QUIET_RECAL_ENABLED = os.environ.get("NOISE_QUIET_RECAL", "0") == "1"
# Extended to VIC and WA on 2026-07-26. Not a new correction: the same relief,
# with the same NSW-validated constants, applied where the measured gate says
# the same defect exists. VIC's 79 instrument points are dominated by North
# East Link residential receivers set back from the corridor (Watsonia,
# Greensborough; measured 53-62 dB day), which is the NorthConnex situation
# that this function was written for, and the model read them +9.4 dB high.
# The LA10 conversion is exonerated: within VIC, LA10 biases +9.5 and LAeq
# +8.8, a 0.7 dB gap.
#
# scripts/eval_quiet_recal_states.py, on the measured gate:
#
#   config           NSW   QLD   TAS/ACT/NT   VIC    WA
#   {NSW}           5.58  4.30      5.63     9.97   8.08
#   +VIC            5.58  4.30      5.63     6.68   8.06
#   +VIC+WA         5.58  4.30      5.63     6.68   7.46
#   all states      5.72  3.82      4.89     6.68   7.44
#
# Stopping at VIC+WA because a state that does not need the relief must not get
# worse: turning it on everywhere costs NSW 5.58 -> 5.72. TAS/ACT/NT and QLD
# would improve, but not at the expense of the one state that is already
# unbiased against instruments.
#
# Honest cost, checked per band rather than assumed. Against VIC's measured
# levels the relief moves the 65-70 dB band from +0.34 to -3.27 (n=7) while
# removing +13.24 from the under-60 band (n=41). The truly loud band improves
# (+3.14 -> -0.93) because w_band already zeroes the relief at raw >= 70, so
# the loud end is protected by construction rather than by tuning. The
# constants were NOT retuned to protect the 65-70 band: choosing gate
# parameters against this corpus would be fitting the gate to its own test.
QUIET_RECAL_STATES = {"NSW", "VIC", "WA"}
_RECAL_RAW_FULL = 66.0
_RECAL_RAW_ZERO = 70.0
_RECAL_BUILT_FULL = 0.70
_RECAL_BUILT_ZERO = 0.80
_RECAL_POI_FULL = 25.0
_RECAL_POI_ZERO = 45.0
_RECAL_DWELL_FULL = 8.0

_RF = None
_CALIB = None
_FEATURE_KEYS = None


def _ramp_down(x: float, full: float, zero: float) -> float:
    """1.0 at/below `full`, 0.0 at/above `zero`, linear between."""
    return max(0.0, min(1.0, (zero - x) / (zero - full)))


def quiet_relief(raw: float, affine_lden: float, built300: float, poi100: float,
                 bldg100: float, state: str | None) -> float:
    """dB to subtract from the affine lden for set-back dwelling receptors.

    0.0 when the flag is off, the state is not covered, or any context gate
    (loud band / dense built-up / activity centre / open ground) vetoes.
    Smooth in every input. Never lifts (affine below raw -> no relief).
    """
    if not QUIET_RECAL_ENABLED or state not in QUIET_RECAL_STATES:
        return 0.0
    add = affine_lden - raw
    if add <= 0:
        return 0.0
    w = (_ramp_down(raw, _RECAL_RAW_FULL, _RECAL_RAW_ZERO)
         * _ramp_down(built300, _RECAL_BUILT_FULL, _RECAL_BUILT_ZERO)
         * _ramp_down(poi100, _RECAL_POI_FULL, _RECAL_POI_ZERO)
         * max(0.0, min(1.0, bldg100 / _RECAL_DWELL_FULL)))
    return add * w


def _load() -> bool:
    """Lazy-load the RF + calibration once. Returns True on success."""
    global _RF, _CALIB, _FEATURE_KEYS
    if _RF is not None:
        return True
    if not RF_PATH.exists() or not CALIB_PATH.exists():
        logger.warning("Transfer model files missing: %s / %s", RF_PATH, CALIB_PATH)
        return False
    try:
        with open(RF_PATH, "rb") as f:
            rf = pickle.load(f)
        # The model was saved with n_jobs=-1 for training. Every call here is
        # one row, where handing 300 small trees to a thread pool costs more
        # than walking them: on the server 44 ms against 13 ms alone, and
        # 2.9 s against 0.9 s for 60 rows from a grid's 6 threads
        # (2026-12-23). Same trees, same sum to 1e-14.
        rf.n_jobs = 1
        _RF = rf
        with open(CALIB_PATH) as f:
            _CALIB = json.load(f)
        _FEATURE_KEYS = list(_CALIB["_feature_keys"])
        logger.info("Loaded noise transfer model %s via %s (%d features, %d trees)",
                    MODEL_ID, _MODEL["source"], len(_FEATURE_KEYS),
                    getattr(_RF, "n_estimators", -1))
        return True
    except Exception as e:
        logger.exception("Failed to load transfer model: %s", e)
        _RF = None
        return False


def transfer_feats(db, lat: float, lng: float) -> tuple[dict, bool]:
    """Compute the 75 transfer features for a point against the production parquet.

    Returns (feature_dict, raster_ok). raster_ok is False when DEM or land cover
    sampling falls outside coverage (sentinel defaults), so the caller can fall
    back to physics rather than trust an out-of-domain prediction.
    """
    deg = 0.013
    mpd = 111_320 * math.cos(math.radians(lat))

    def table(name, dx, dy):
        return parquet_table(_DATA_DIR / name, lng - dx, lat - dy,
                             lng + dx, lat + dy)

    table_roads = table("overture_roads.parquet", deg, deg)
    table_buildings = table("overture_buildings.parquet", 0.004, 0.003)
    table_pois = table("overture_pois.parquet", 0.006, 0.0045)

    # --- Roads (bbox STRUCT in production) ---
    # ST_Distance on linestrings is the cold-path hotspot in dense areas
    # (thousands of segments in the bbox). Compute it ONCE in a subquery and
    # filter on the alias, instead of calling ST_Distance in both SELECT and
    # WHERE — same rows, same distances, half the geometry math (Bo, 2026-07-15).
    rows = db.execute(f"""
        SELECT class, d FROM (
            SELECT class,
                   ST_Distance(geometry, ST_Point({lng},{lat})) * {mpd} AS d
            FROM {table_roads}
            WHERE bbox.xmin BETWEEN {lng-deg} AND {lng+deg}
              AND bbox.ymin BETWEEN {lat-deg} AND {lat+deg}
              AND subtype = 'road'
        ) WHERE d < 1000
    """).fetchall()

    f: dict = {}
    for c in CLASSES:
        ds = [d for cls, d in rows if cls == c]
        f[f"{c}_invd"] = sum(1.0 / max(d, 10) for d in ds)
        f[f"{c}_near"] = min(ds) if ds else 1000.0
        for r in RINGS:
            f[f"{c}_n{r}"] = sum(1 for d in ds if d <= r)
    major = ("motorway", "trunk", "primary", "secondary", "tertiary")
    nm = min((d for cls, d in rows if cls in major), default=1000.0)
    f["nearest_major"] = nm
    f["n_roads_200"] = sum(1 for cls, d in rows if d <= 200)
    f["n_roads_500"] = sum(1 for cls, d in rows if d <= 500)

    # --- Buildings (no clng/clat; centroid + COALESCE height) ---
    b = db.execute(f"""
        SELECT COALESCE(height, 6.0) AS h,
               ST_X(ST_Centroid(geometry)) AS clng,
               ST_Y(ST_Centroid(geometry)) AS clat
        FROM {table_buildings}
        WHERE bbox.xmin BETWEEN {lng-0.004} AND {lng+0.004}
          AND bbox.ymin BETWEEN {lat-0.003} AND {lat+0.003}
    """).fetchall()
    bd = [(h, math.sqrt(((clng - lng) * mpd) ** 2 + ((clat - lat) * 111_320) ** 2))
          for h, clng, clat in b]
    h100 = [h for h, d in bd if d <= 100]
    f["bldg_n100"] = len(h100)
    f["bldg_n200"] = sum(1 for h, d in bd if d <= 200)
    f["bldg_h_mean100"] = float(np.mean(h100)) if h100 else 0.0
    f["bldg_h_max200"] = max((h for h, d in bd if d <= 200), default=0.0)
    f["canyon"] = (f["bldg_h_mean100"] / max(nm, 5)) if h100 else 0.0

    # --- POIs (ST_X/ST_Y of geometry) ---
    p = db.execute(f"""
        SELECT ST_X(geometry) AS plng, ST_Y(geometry) AS plat
        FROM {table_pois}
        WHERE bbox.xmin BETWEEN {lng-0.006} AND {lng+0.006}
          AND bbox.ymin BETWEEN {lat-0.0045} AND {lat+0.0045}
    """).fetchall()
    pd = [math.sqrt(((plng - lng) * mpd) ** 2 + ((plat - lat) * 111_320) ** 2)
          for plng, plat in p]
    f["poi_n100"] = sum(1 for d in pd if d <= 100)
    f["poi_n300"] = sum(1 for d in pd if d <= 300)
    f["poi_n500"] = sum(1 for d in pd if d <= 500)

    rf, raster_ok = raster_feats(lat, lng)
    f.update(rf)
    return f, raster_ok


def raster_feats(lat: float, lng: float) -> tuple[dict, bool]:
    """The DEM and land-cover features, and whether both rasters cover the point.

    Split out of transfer_feats (2026-11-06) so the noise surface can ask WHY a
    node came back on the physics chain without re-implementing the coverage
    rule: a node whose window falls outside data/global/{dem,lc}.vrt is a
    coverage gap of the transfer model, not a misconfigured process. The
    production lc.vrt holds 47 ESA WorldCover tiles, which leave regional WA
    (Geraldton/Dongara), SA (Port Augusta) and most of the NT outside it
    (checked on the server 2026-11-06). The values are unchanged from the
    inline code they replace.
    """
    f: dict = {}
    # --- DEM (single value + window range) ---
    raster_ok = True
    elev = rs.sample(DEM, lat, lng, default=float("nan"))
    if math.isnan(elev):
        raster_ok = False
        elev = 0.0
    f["elev"] = elev
    er = rs.window_stats(DEM, lat, lng, 300)
    if er:
        f["elev_range300"] = (er.get("max", 0) - er.get("mean", 0)) * 2
    else:
        raster_ok = False
        f["elev_range300"] = 0.0

    # --- Land cover fractions ---
    lc = rs.window_stats(LC, lat, lng, 300, categorical=True, classes=list(LC_CLASSES.keys()))
    if not lc:
        raster_ok = False
    for code, name in LC_CLASSES.items():
        f[f"lc_{name}_300"] = lc.get(f"frac_{code}", 0.0)
    lc100 = rs.window_stats(LC, lat, lng, 100, categorical=True, classes=[50])
    f["lc_built_100"] = lc100.get("frac_50", 0.0)

    return f, raster_ok


def rasters_readable() -> bool:
    """Can the DEM and land-cover mosaics be opened, sources included?

    raster_sample swallows a missing or unreadable file and answers NaN / {},
    which is indistinguishable from "this point is outside the mosaic". So a
    deployment that lost dem.vrt or lc.vrt (or a tile a VRT points at) would
    otherwise turn every node into a coverage gap and hide the incident. Opened
    fresh with rasterio, not through raster_sample's per-thread handle cache,
    and every file the dataset names (the VRT plus its sources) must exist.
    """
    import os
    import rasterio
    for path in (DEM, LC):
        try:
            with rasterio.open(path) as src:
                files = list(src.files or [path])
        except Exception:
            logger.warning("transfer raster %s cannot be opened", path, exc_info=True)
            return False
        missing = [f for f in files if not os.path.exists(f)]
        if missing:
            logger.warning("transfer raster %s names %d missing source file(s), "
                           "first %s", path, len(missing), missing[0])
            return False
    return True


def raster_coverage_ok(lat: float, lng: float) -> bool:
    """True when the DEM and land cover both cover this point's window.

    Raises when either raster cannot be opened at all: an unreadable file is
    an incident, never "outside coverage" (raster_feats alone cannot tell).
    """
    if rs._src(DEM) is None or rs._src(LC) is None:
        raise OSError("transfer DEM or land-cover raster cannot be opened")
    return raster_feats(lat, lng)[1]


def transfer_lden(db, lat: float, lng: float, state: str | None) -> tuple[float, float, bool]:
    """Predict calibrated Lden for a point via the EU transfer RF.

    Returns (lden, raw, raster_ok):
      raw  = RF prediction on the EU scale
      lden = per-state (or global) affine recalibration, floored at MIN_LDEN
      raster_ok = whether DEM/LC sampling was inside coverage
    Raises if the model is unavailable (caller falls back to physics).

    A multi-variable ("schema 2") calibration that folded the PHYSICS road Lden
    into this blend was built and REJECTED on 2026-07-25: it improved agreement
    with SoundPLAN (the modelled target) and made agreement with real
    instruments markedly worse (measured MAE 7.73 -> 10.32 on the 199-point EIS
    corpus). The reader was removed with it. See the SSOT
    (limon-ops logs/da-leads/noise-model.md) sections 9.1/9.3 -- the standing
    direction is RECALIBRATION against measurements, not adding physics here.
    """
    if not _load():
        raise RuntimeError("transfer model unavailable")
    f, raster_ok = transfer_feats(db, lat, lng)
    X = [[f[k] for k in _FEATURE_KEYS]]
    raw = float(_RF.predict(X)[0])
    cal = (_CALIB["states"].get(state) if state else None) or _CALIB["global_affine"]
    lden = cal["slope"] * raw + cal["intercept"]
    lden -= quiet_relief(raw, lden, f["lc_built_300"], f["poi_n100"],
                         f["bldg_n100"], state)
    return max(lden, MIN_LDEN), raw, raster_ok


def state_low_confidence(state: str | None) -> bool:
    """True when the per-state calibration is flagged low-confidence (weak or no
    SoundPLAN sample: NSW/NT/WA/QLD under the unified constrained-slope scheme).
    Reads only the calibration JSON (no RF load), so it is safe on the physics
    fallback path too."""
    if not state:
        return False
    cal = _CALIB
    if cal is None:
        try:
            cal = json.loads(CALIB_PATH.read_text())
        except Exception:
            return False
    return bool(cal.get("states", {}).get(state, {}).get("low_confidence", False))
