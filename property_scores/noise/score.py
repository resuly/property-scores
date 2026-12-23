"""
Multi-source noise score (v2) — AADT-calibrated.

Data hierarchy:
1. VicRoads AADT (ground truth, 14k+ monitored segments in VIC)
2. Overture speed_limit → calibrated AADT estimate
3. Overture road class → fallback AADT estimate

Sources: road traffic, rail/tram (from Overture rail subtype), aircraft (VicPlan overlays).
Propagation: CRTN L10 + duty-cycle correction + urban excess attenuation.

Score 0-100 where 100 = quietest.
"""

import hashlib
import logging
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor

from property_scores.common.overture import get_db, roads_near, rail_near, aadt_near, nfdh_near, gtfs_rail_near
from property_scores.common.au_state import detect_state
from property_scores.common.config import data_path
from property_scores.common.result_cache import get as _cache_get, put as _cache_put
from property_scores.noise.buildings import buildings_in_radius, barrier_attenuation, buildings_to_arrays
from property_scores.noise.aircraft import aircraft_noise_penalty
from property_scores.noise.terrain import terrain_attenuation

logger = logging.getLogger(__name__)

# Bump whenever the score formula, calibration, or any Lden-affecting logic
# changes. precompute_noise.py stamps this into every cached grid row and
# cache.py refuses to serve a cache built by a different version — so a stale
# precompute fails safe to live-compute instead of silently shadowing the live
# model (the overlay choropleth reads cached `score`). Keep it human-dated.
# AADT volume adjustment is opt-in. The transfer RF has road CLASS but no traffic
# VOLUME, so it over-reads suburban arterials whose measured AADT sits below their
# class implies (validated on 199 EIS measured points: residual vs log(actual/
# class-expected AADT) r=-0.42). When on, we pull the transfer road Lden DOWN
# (only) by K*log(measured_AADT / class_expected_AADT) where the road is quieter
# than its class — targeted, protects the genuine-loud end, leaves well-calibrated
# states untouched. K=4 chosen on the measured set (5-fold held-out MAE 7.93->7.43).
_AADT_ADJUST_ENABLED = os.environ.get("NOISE_AADT_ADJUST", "0") == "1"
_AADT_ADJUST_K = float(os.environ.get("NOISE_AADT_ADJUST_K", "4.0"))
_AADT_ADJUST_MAX_DB = 12.0   # clamp the pull-down so a tiny class-expected can't explode
_AADT_DOM_RADIUS_M = 150     # dominant source = max AADT within this radius

# Quiet-end recalibration is opt-in (NOISE_QUIET_RECAL=1). NSW's affine (fit on
# SoundPLAN urban facades) over-reads set-back suburban homes by ~+11 dB against
# clean Class-1 LAeq truth (NorthConnex 2026-06-10). transfer.quiet_relief pulls
# the affine back toward the RF raw at dwelling receptors, context-gated so the
# loud/kerbside anchor (Lake Macquarie ±1) is untouched. Read here only for the
# cache-version suffix; the relief itself lives on the transfer path.
_QUIET_RECAL_ENABLED = os.environ.get("NOISE_QUIET_RECAL", "0") == "1"

# Rail recalibration is opt-in (NOISE_RAIL_RECAL=1). The GTFS SEL rail model
# assumes flat-ground propagation, but Sydney's suburban heavy-rail corridors
# run in cuttings / behind noise barriers the model cannot see (and building
# screening is scaled down for rail, so close receptors get ~none). Against
# Class-1 LAeq truth (NorthConnex ONAR, 2026-06-11 analysis) the rail COMPONENT
# alone exceeds the measured TOTAL at cutting-adjacent homes — a hard physical
# bound on the over-read: 6 Duffy Ave (69 m) >= +12.9 dB, 18 Woniora Ave
# (116 m) >= +15.4 dB. The relief subtracts a flat, capped pull-down from the
# GTFS heavy-rail (train/vline) component in NSW only: spatially smooth (a
# constant on one component cannot flip overlay cells), pull-down only, trams
# and the no-GTFS fallback untouched. Default 8 dB sits well below both hard
# bounds — deliberately conservative because the corpus has no exposed
# at-grade/viaduct rail-side truth point to anchor the loud-rail end.
_RAIL_RECAL_ENABLED = os.environ.get("NOISE_RAIL_RECAL", "0") == "1"
_RAIL_RECAL_MAX_DB = 12.0  # never pull more than this, whatever the env says
_RAIL_RECAL_DB = max(0.0, min(_RAIL_RECAL_MAX_DB,
                              float(os.environ.get("NOISE_RAIL_RECAL_DB", "8.0"))))
_RAIL_RECAL_STATES = {"NSW"}
_RAIL_RECAL_TYPES = ("train", "vline")

# ML residual correction is opt-in (see noise_score). The shipped model was
# trained on the pre-fix physics and regresses/inverts against the corrected
# physics, so it stays off until retrained.
_ML_CORRECTION_ENABLED = os.environ.get("NOISE_ML_CORRECTION", "0") == "1"

# EU->AU transfer RF + per-state affine calibration is opt-in. When enabled it
# replaces the physics Lden with the transfer prediction (aircraft re-mixed in,
# since the RF is road/geometry only) and skips the ML residual block. Falls back
# to physics on any failure or when DEM/landcover coverage is missing.
_TRANSFER_ENABLED = os.environ.get("NOISE_TRANSFER", "0") == "1"

# Observed aircraft overflights (adsb.lol ADS-B grids, AIRCRAFT_ACTIVITY_DIR;
# property_scores/aircraft_activity). Off by default, and OFF means this module
# behaves byte-for-byte as before: no block, no estimate, no change to either
# cache signature (tests/test_aircraft_activity_noise.py asserts all three).
#   show      adds the `aircraft_activity` counts block; no dB or score moves.
#   estimate  (or 1) also fills the aircraft term from fixed-wing counts
#             (coverage ok, Lden >= 45 dB) where NO official ANEF contour
#             applies; official contours win wherever the caller may use
#             them. With exclude_aircraft (the caller may not use them) the
#             official sources are not read at all and the estimate decides
#             from overflight data alone, identically inside and outside any
#             contour. Which contours are withheld, and on which surface, is
#             DA Leads' call (web/aircraft_noise_rights.py): Sydney Kingsford
#             Smith and Perth Airport everywhere (both also absent from this
#             engine: SYD since 2026-10-22, Perth since 2026-11-30), Brisbane City Council
#             (Brisbane + Archerfield) on the paid API only. This engine holds
#             no city list for that; it only obeys the parameter.
_AA_MODE = {"1": "estimate", "estimate": "estimate", "show": "show"}.get(
    os.environ.get("NOISE_AIRCRAFT_ACTIVITY", "0").strip().lower(), "off")


def _transfer_model_token() -> str:
    """Grid-stamp token for WHICH transfer model this process will load.

    Empty when transfer is off: the physics path never touches the RF, so
    folding an id there would invalidate physics grids for a change they cannot
    see (and would break the byte-identical default string built below).

    Registry-resolved rather than read straight off NOISE_MODEL_ID, because
    `noise_model.py activate` swaps the model by editing registry.json with no
    env change; an env-only token would miss exactly that. Resolution failure
    (a typo'd NOISE_MODEL_ID raises here by design) gets its own token instead
    of an exception: this is a cache key, and a process that cannot resolve its
    model is about to fall back to physics anyway. It must not share a stamp
    with a healthy transfer process, which "-mdlerr" ensures.
    """
    if not _TRANSFER_ENABLED:
        return ""
    try:
        from property_scores.noise import model_registry
        model_id = str(model_registry.resolve()["id"])
    except Exception:
        logger.warning("noise model id unresolved for the grid stamp",
                       exc_info=True)
        return "-mdlerr"
    # The suffix scheme is dash-delimited, so dashes inside the id have to go;
    # everything else is kept. Stripping punctuation outright would map
    # "eu-transfer-v1" and "eutransferv1" onto the same stamp, and the live
    # production id is the former. The short digest of the RAW id makes the
    # token injective regardless: two ids can look alike after sanitising, but
    # they cannot also hash alike.
    safe = model_id.replace("-", ".")
    digest = hashlib.blake2s(model_id.encode("utf-8"), digest_size=3).hexdigest()
    return f"-{safe}.{digest}"


# ---------------------------------------------------------------------------
# PROCESS RULE. Read before changing anything that moves the numbers.
#
# Any change to this module's output values must EITHER bump the date token in
# NOISE_MODEL_VERSION, OR be followed immediately by a full re-bake of every
# precomputed grid (scripts/precompute_noise.py, per region). There is no third
# option and no "we will re-bake later": between the change and the re-bake,
# cache.py keeps serving grid rows that carry the same version string and
# different numbers, and nothing anywhere reports it.
#
# The cost of the rule is real and is the point. 2026-08-04 found the
# melbourne-inner grid baked on 06-12 still being served after the 07-26 model
# improvements, because those improvements changed no env and bumped no
# version: six weeks of the overlay showing scores up to 3 points off the live
# model, with every health check green.
#
# That rule covers CODE. Configuration is handled mechanically below: every env
# in this module that moves the numbers is folded into the version string
# itself. (DATA_DIR is not: it relocates the inputs AND the grids together, so
# a stamp cannot separate them.)
#
# The date token lives in _MODEL_DATE, ONE constant shared by the grid stamp
# and the result-cache signature. Bumping it therefore invalidates both, and
# "bump one and forget the other" is not expressible. An earlier version of
# this change had the date written out twice with a comment asking the next
# person to keep them in step, which is the same kind of promise that produced
# the 2026-08-04 incident in the first place.
# ---------------------------------------------------------------------------
_MODEL_DATE = "2026-06-09-quincunx"
#
# Bump on any scoring change. precompute_noise.py stamps this into every cached
# grid row and cache.py refuses to serve a cache built by a different version — so
# a stale precompute fails safe to live-compute instead of silently shadowing the
# live model (the overlay choropleth reads cached `score`).
#
# The suffixes carry every env that changes the numbers, so a grid baked under
# one configuration can never be served by a process running another (the
# 2026-08-04 shadow had exactly this shape one layer up). Each suffix is empty
# when its flag is OFF, so the all-default string is byte-identical to the
# pre-2026-08-18 one and a default-OFF deployment keeps its existing grids
# valid. A deployment running any of these flags gets its grids invalidated
# once, at deploy, and fails safe to live-compute until re-baked.
#
# Value tunables fold as VALUES, not as a bare on/off token (`-nswrail8`,
# `-aadt4`): NOISE_RAIL_RECAL_DB=8 and =5 give different scores from the same
# flag state, so a boolean suffix would let one shadow the other. Same reason
# _CONFIG_SIG has carried them for the result cache since 2026-08-03.
#
# The transfer suffix carries the RESOLVED model id, not just the on/off state
# (`-transfer-eutransferv2`). Swapping the RF changes every transfer number, and
# the swap can happen with no env change at all (`noise_model.py activate` edits
# registry.json), which is the one number-moving change no environment variable
# can see. Resolving it here means the id is read from the same place the model
# is loaded from, so a rollback invalidates the grids it invalidates.
#
# NOT bumped for the 2026-07-25 geodistance fix, deliberately. Every noise call
# site passes `legacy_distance=True`, so noise output is bit-identical to what
# these grids were baked with (asserted by scripts/verify_noise_frozen.py).
# Bumping would invalidate every precomputed grid and force a full re-bake for a
# change noise does not see. Bump it if legacy_distance is ever removed.
#
# NOT bumped for the 2026-10-22 removal of the Sydney Kingsford Smith ANEF
# source (syd_masterplan_2033, no redistribution licence, superseded by the
# 2045 ANEF), deliberately and on the same reasoning. The removal only changes
# aircraft output inside aircraft._SYD_BBOX (lat -34.1..-33.8, lng
# 151.0..151.3). Production's only precomputed grid is melbourne-inner, which
# does not intersect that box, so every grid cell is bit-identical and a bump
# would force a full re-bake for nothing. Asserted by
# tests/test_aircraft_anef.py::test_melbourne_inner_grid_does_not_touch_the_sydney_gate
# and test_melbourne_inner_cells_score_identically_without_syd. Live results
# inside the box are flushed by the "air2" token (now "air3") in _CONFIG_SIG instead. Bump
# the date if a grid covering Sydney is ever baked before this ships.
NOISE_MODEL_VERSION = (_MODEL_DATE
                       + (f"-aadt{_AADT_ADJUST_K:g}" if _AADT_ADJUST_ENABLED else "")
                       + ("-nswquiet" if _QUIET_RECAL_ENABLED else "")
                       + (f"-nswrail{_RAIL_RECAL_DB:g}" if _RAIL_RECAL_ENABLED else "")
                       + ("-transfer" if _TRANSFER_ENABLED else "")
                       + _transfer_model_token()
                       + ("-ml" if _ML_CORRECTION_ENABLED else "")
                       # Only the estimate moves numbers; `show` adds a block the
                       # overlay grids do not carry, so it leaves them valid.
                       + ("-aa1" if _AA_MODE == "estimate" else ""))

# The version string as it was composed before the 2026-08-18 fold, used ONLY
# as the first field of _CONFIG_SIG below. Deliberate, and the reason is blast
# radius: the fold changes NO numbers, it only tightens which grids a process
# will accept. Feeding the folded string into _CONFIG_SIG would change the
# result-cache key and, through api/stamp.py, the model stamp DA Leads keys its
# per-parcel score cache on, flushing both across the estate and forcing a
# full recompute to arrive at identical values. _CONFIG_SIG loses nothing by
# using the old composition: it carries the same flags and tunables in its own
# t/m/r/k tokens, which is what has actually been guarding the result cache
# since 2026-08-03. The DATE is shared with the grid stamp via _MODEL_DATE, so
# a real scoring change flushes the downstream caches with the grids; only the
# fold's extra suffixes are held back from here.
_CONFIG_SIG_VERSION = (_MODEL_DATE
                       + ("-aadt" if _AADT_ADJUST_ENABLED else "")
                       + ("-nswquiet" if _QUIET_RECAL_ENABLED else "")
                       + ("-nswrail" if _RAIL_RECAL_ENABLED else ""))

# Everything that changes noise numbers without changing code, baked into the
# result-cache key so a call under one configuration can never serve a later
# call under another. 2026-08-03: one env-less CLI probe on the server wrote a
# physics row into the shared cache; a transfer-configured export then read it
# back and shipped it, and the probe itself made the export "verify" clean.
# The t/m/r/k tokens are what actually guards this key; the first field is the
# pre-fold version string (see _CONFIG_SIG_VERSION), so this signature is
# byte-identical to what it was before 2026-08-18 for every configuration.
# NOISE_MODEL_ID covers the env override only — a registry `activate` with no
# env change is invisible here and rides out inside the 24h result TTL. The
# GRID stamp does resolve the registry (a grid outlives any TTL), which is why
# only that one carries the model id.
#
# The payload-shape tag is not a tunable: it is bumped whenever the cached
# dict's SHAPE or LABELS change without its numbers changing, which the rest of
# this signature cannot see. "src2" = road sources carry the real publisher and
# a geographic source_state (2026-08-05). There was no "src1" token in the
# signature before this — the tag is new, and the numbering starts at 2 only so
# that pre-tag entries (which had every measured AADT row stamped "vicroads")
# cannot collide with it. Measured on the production cache the day of the
# change: 16,628 rows, of which 15,712 were still inside the 24h TTL and 8,037
# carried a "vicroads" label. Without the bump every one of those would have
# kept serving its old label until it aged out.
#
# The aircraft-data tag is the same idea one layer over: it is bumped when the
# set of aircraft ANEF sources changes in a way that moves numbers only inside
# a bounded area that no precomputed grid covers, so the date stays put (see
# the PROCESS RULE note on 2026-10-22) but cached results inside that area must
# not outlive the change. "air2" = Sydney Kingsford Smith digitised contour
# removed, Sydney basin reports not_assessed, and noise_score now carries
# aircraft_assessment plus a confidence_note sentence wherever aircraft is
# not_assessed, SA/TAS/ACT/NT included (2026-10-22). As with "src2" there
# was no "air1" token; starting at 2 keeps pre-tag entries from colliding.
# "air3" = Perth Airport SPP 5.1 ANEF (SLIP layer 77, source "wa_slip")
# removed 2026-11-30 after WA DPLH confirmed in writing it is under the DPLH
# licence agreement, not CC BY. WA leaves aircraft._CIVILIAN_ANEF_STATES, so
# a WA point with no Defence hit is now not_assessed instead of a Perth hit
# or no_overlay. Only WA moves and no precomputed grid covers WA (production
# bakes melbourne-inner only), so the date stays put; cached WA results must
# not keep serving the old wa_slip zone or a confident no_overlay.
# Changing this signature also changes the api/stamp.py model stamp, so DA
# Leads' per-parcel score cache flushes once on deploy. That is intended here:
# Sydney parcels scored with the removed contour must be recomputed.
_CONFIG_SIG = ":".join((
    _CONFIG_SIG_VERSION,
    "src2",
    "air3",
    "t1" if _TRANSFER_ENABLED else "t0",
    "m1" if _ML_CORRECTION_ENABLED else "m0",
    f"r{_RAIL_RECAL_DB:g}" if _RAIL_RECAL_ENABLED else "r-",
    f"k{_AADT_ADJUST_K:g}" if _AADT_ADJUST_ENABLED else "k-",
    os.environ.get("NOISE_MODEL_ID", ""),
))
# Appended only when the aircraft-activity flag is on, so the default signature
# (and through api/stamp.py the DA Leads per-parcel cache key) is unchanged.
# Carries the mode, the estimate method and the data release, so a new 12-month
# drop or a method change cannot be answered from a cached result. Turning
# `estimate` on therefore changes the api/stamp.py model stamp and DA Leads
# recomputes every cached parcel score once; that is intended, since estimate
# moves numbers. `show` moves none but is in here too, because it changes the
# cached dict's shape (the block) and an off-result must never be served to a
# show process or the other way round.
if _AA_MODE != "off":
    from property_scores.aircraft_activity import noise as _aa_noise
    _CONFIG_SIG += (f":aa-{_AA_MODE}-{_aa_noise.METHOD}"
                    f"@{_aa_noise.data_token()}")

# Quiet-end physics anchor: the per-state affine is fit on urban facade samples
# (~46-78 dB Lden) and extrapolates badly below that support, lifting genuinely
# quiet low-traffic areas by ~10 dB. Where the motor-road network is sparse AND
# transfer reads louder than physics, blend toward physics. road_count gates out
# dense inner-city false-quiet (occlusion-suppressed but road-dense -> no trigger).
# Quiet-end physics anchor. The per-state affine is fit on urban facade samples
# (~46-78 dB) and over-predicts below that support. The correction weights physics
# in by how far the RF's OWN raw (EU-scale, pre-affine) sits into its quiet range
# — a smooth, geometry-averaged signal, so neighbouring overlay cells transition
# smoothly instead of flipping on an integer road count. road_count is only a
# binary veto, excluding road-dense occlusion-suppressed false-quiet (which must
# keep the transfer lift, e.g. Southbank). City raw ~60-66, rural raw ~47-49.
_QUIET_RAW_FLOOR = 58.0    # RF raw below which it is in its quiet, extrapolation-prone range
_QUIET_RAW_RANGE = 14.0    # ramp width from floor to full weight
_QUIET_W_MAX = 0.7         # max physics weight (deepest into the quiet range)
_QUIET_VETO_ROAD = 150     # road-dense => occlusion false-quiet, veto the correction
_NON_MOTOR = ("footway", "path", "steps", "cycleway", "pedestrian", "track")
_MAJOR_CLASSES = ("motorway", "trunk", "primary", "secondary", "tertiary")

# Human-friendly labels for dominant_source so the frontend never shows a bare
# Overture class ("tertiary") or a leaked numeric AADT station id ("05610").
_ROAD_CLASS_LABEL = {
    "motorway": "motorway", "trunk": "highway", "primary": "main road",
    "secondary": "main road", "tertiary": "local road",
    "residential": "residential street", "living_street": "residential street",
    "service": "minor road", "unclassified": "minor road", "track": "minor road",
    "pedestrian": "pedestrian way",
}
_RAIL_TYPE_LABEL = {"train": "railway", "tram": "tram", "vline": "regional railway", "rail": "railway"}


def _road_label(info: dict) -> str:
    """Real street name if present, else a readable class label. Suppresses
    numeric station ids that leak from some state AADT parquets into road_name."""
    name = info.get("road_name")
    if name and not str(name).strip().isdigit():
        return str(name)
    return _ROAD_CLASS_LABEL.get(info.get("class"), "road")


class _MLDisabled(Exception):
    """Internal sentinel to skip the ML block without logging a warning."""


# --- Calibrated AADT mappings (from VicRoads 2019 ground truth) ---
# VicRoads monitors arterials/highways, so these are MEDIAN values for
# monitored roads. True quiet residential streets are NOT in the dataset.
SPEED_TO_AADT: dict[int, int] = {
    110: 70_000,
    100: 53_000,  # VicRoads median
    90:  35_000,
    80:  16_000,  # VicRoads median 15,880
    70:  12_000,  # VicRoads median 12,411
    60:  8_000,   # VicRoads median 8,291
    50:  6_000,   # VicRoads median 5,982
    40:  7_000,   # VicRoads median 6,933
    30:  4_000,
    20:  2_000,
    10:  500,
    5:   100,
}

# For roads without speed limit AND without VicRoads match.
# Conservative: assumes these are the quieter roads VicRoads doesn't monitor.
CLASS_TO_AADT: dict[str, int] = {
    "motorway":     50_000,
    "trunk":        19_000,
    "primary":      11_000,
    "secondary":    6_000,
    "tertiary":     3_000,
    "residential":  400,    # true quiet back street, not VicRoads-monitored
    "unclassified": 300,
    "living_street": 100,
    "service":      150,
}

# Rail noise — SEL-based with actual frequency (PTV GTFS)
# (L_peak at ref_dist, ref_dist_m, pass_by_duration_s)
RAIL_EMISSION: dict[str, tuple[float, float, float]] = {
    "train":  (90.0, 25.0, 15.0),
    "vline":  (92.0, 25.0, 30.0),
    "tram":   (80.0, 7.5, 10.0),
}
# Fallback for Overture rail (no PTV match)
RAIL_NOISE_FALLBACK: dict[str, tuple[float, float]] = {
    "standard_gauge": (72.0, 25.0),
    "narrow_gauge":   (68.0, 25.0),
    "tram":           (65.0, 7.5),
}

GROUND_ABSORPTION_DB = 3.0
MIN_DISTANCE_M = 10.0
AMBIENT_DB = 35.0
EXCESS_ATTENUATION_DB_PER_M = 0.06
CONTINUOUS_FLOW_AADT = 15_000

ADAPTIVE_THRESHOLD_DB = 6  # include sources within 6 dB of loudest (>25% energy)
MAX_ROAD_SOURCES = 8
MAX_RAIL_SOURCES = 4
DEFAULT_SPEED_KMH = 60
NUM_FACADE_SECTORS = 8  # 45° each

# L10 → Leq: CRTN predicts L10(18h); Lden and validation use Leq
L10_TO_LEQ_DB = 3.0

# Austroads standard temporal traffic profile (urban arterial)
TRAFFIC_DAY_FRAC = 0.80    # 07:00-19:00 (12h)
TRAFFIC_EVE_FRAC = 0.12    # 19:00-23:00 (4h)
TRAFFIC_NIGHT_FRAC = 0.08  # 23:00-07:00 (8h)
_DAY_ADJ = 10 * math.log10(TRAFFIC_DAY_FRAC * 24 / 12)    # +2.04 dB
_EVE_ADJ = 10 * math.log10(TRAFFIC_EVE_FRAC * 24 / 4)     # -1.43 dB
_NIGHT_ADJ = 10 * math.log10(TRAFFIC_NIGHT_FRAC * 24 / 8)  # -6.20 dB


_CLASS_SPEED_AADT: dict[tuple[str, int], int] = {
    # (class, speed_bucket) → AADT — joint estimation
    ("motorway", 100): 70_000, ("motorway", 80): 50_000, ("motorway", 60): 30_000,
    ("trunk", 80): 30_000, ("trunk", 70): 20_000, ("trunk", 60): 15_000,
    ("primary", 70): 18_000, ("primary", 60): 13_000, ("primary", 50): 9_000,
    ("secondary", 70): 14_000, ("secondary", 60): 10_000, ("secondary", 50): 7_000,
    ("tertiary", 60): 5_000, ("tertiary", 50): 3_500, ("tertiary", 40): 2_500,
    ("residential", 50): 800, ("residential", 40): 500, ("residential", 30): 300,
}


def _estimate_aadt(road_class: str, speed_kmh: float | None) -> int:
    if speed_kmh is not None and speed_kmh > 0:
        bucket = int(round(speed_kmh / 10) * 10)
        joint = _CLASS_SPEED_AADT.get((road_class, bucket))
        if joint:
            return joint
        best_key = min(SPEED_TO_AADT.keys(), key=lambda k: abs(k - speed_kmh))
        return SPEED_TO_AADT[best_key]
    return CLASS_TO_AADT.get(road_class, 400)


def _crtn_noise(aadt: int, distance_m: float,
                hv_pct: float = 0.0, speed_kmh: float = 0.0) -> float:
    if aadt <= 0:
        return 0.0
    l10_ref = 42.2 + 10 * math.log10(aadt)
    if hv_pct > 0 and speed_kmh > 0:
        l10_ref += 10 * math.log10(1 + 5 * hv_pct / speed_kmh)
    if distance_m < MIN_DISTANCE_M:
        distance_m = MIN_DISTANCE_M
    geometric = 10 * math.log10(distance_m / 13.5)
    excess = max(0, (distance_m - 50)) * EXCESS_ATTENUATION_DB_PER_M
    duty_cycle = min(1.0, aadt / CONTINUOUS_FLOW_AADT)
    duty_correction = 10 * math.log10(duty_cycle) if duty_cycle > 0 else -30
    return max(l10_ref - geometric - GROUND_ABSORPTION_DB - excess + duty_correction, 0.0)


def _adaptive_select(levels: list[tuple[float, dict]],
                     max_n: int = MAX_ROAD_SOURCES) -> list[tuple[float, dict]]:
    if not levels:
        return []
    sorted_levels = sorted(levels, key=lambda x: x[0], reverse=True)
    peak = sorted_levels[0][0]
    filtered = [(l, d) for l, d in sorted_levels if l >= peak - ADAPTIVE_THRESHOLD_DB]
    return filtered[:max_n]


RAIL_EXCESS_ATTEN_DB_PER_M = 0.04  # ground/atmospheric beyond 50m

_RAIL_SCREEN_RAMP_M = 500.0
_RAIL_SCREEN_MAX_FACTOR = 0.6


def _rail_screening_factor(distance_m: float) -> float:
    """How much of the raw building-screening estimate to credit a rail
    source with: 0 at 0m, ramping linearly as distance_m / _RAIL_SCREEN_RAMP_M
    until it hits the _RAIL_SCREEN_MAX_FACTOR cap (at 300m, i.e.
    0.6 * _RAIL_SCREEN_RAMP_M -- not at _RAIL_SCREEN_RAMP_M itself), then flat.
    Close to the tracks the barrier estimate is unreliable (rail corridors
    are often cuttings/embankments the building layer doesn't model), so we
    discount it near the source and trust it more with distance.

    debug.py (the /map + Inspector sources feed) must call this too --
    until 2026-08 it hardcoded a flat 0.6 instead, which disagreed with
    this ramp by up to ~7dB for rail sources 70-100m away with tall
    building screening between them and the receiver (measured against
    Glenferrie/Richmond/Malvern/Hawthorn test points). Keeping one
    function is the fix: don't let the two paths re-diverge.
    """
    return min(distance_m / _RAIL_SCREEN_RAMP_M, _RAIL_SCREEN_MAX_FACTOR)


def _rail_noise_freq(rail_type: str, distance_m: float,
                     services_per_hour: float) -> float:
    """SEL-based rail noise using actual service frequency."""
    if rail_type not in RAIL_EMISSION or services_per_hour <= 0:
        return 0.0
    l_peak, ref_dist, duration = RAIL_EMISSION[rail_type]
    if distance_m < MIN_DISTANCE_M:
        distance_m = MIN_DISTANCE_M
    sel = l_peak + 10 * math.log10(duration)
    leq = sel + 10 * math.log10(services_per_hour / 3600)
    dist_atten = 10 * math.log10(distance_m / ref_dist)
    excess = max(0, (distance_m - 50)) * RAIL_EXCESS_ATTEN_DB_PER_M
    return max(leq - dist_atten - GROUND_ABSORPTION_DB - excess, 0.0)


def _rail_noise_fallback(rail_class: str, distance_m: float) -> float:
    """Fallback for Overture rail segments without PTV frequency data."""
    if rail_class not in RAIL_NOISE_FALLBACK:
        return 0.0
    l_ref, ref_dist = RAIL_NOISE_FALLBACK[rail_class]
    if distance_m < MIN_DISTANCE_M:
        distance_m = MIN_DISTANCE_M
    excess = max(0, (distance_m - 50)) * RAIL_EXCESS_ATTEN_DB_PER_M
    return max(l_ref - 10 * math.log10(distance_m / ref_dist) - GROUND_ABSORPTION_DB - excess, 0.0)


def _energy_sum(*levels: float) -> float:
    e = sum(10 ** (l / 10) for l in levels if l > 0)
    return 10 * math.log10(e) if e > 0 else 0.0


def _bearing(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    dx = (lng2 - lng1) * math.cos(math.radians((lat1 + lat2) / 2))
    dy = lat2 - lat1
    return math.atan2(dx, dy) % (2 * math.pi)


def _true_metres(lat: float, lng: float, src_lat: float, src_lng: float) -> float:
    """Ground metres to a source's closest-approach point, measured per axis.

    REPORTING ONLY. The noise model itself runs on `legacy_distance=True` (see
    the module comment in common/overture.py): its distances scale a mixed-axis
    degree distance by the longitude factor and so run short by up to cos(lat)
    -- 21% north-south at Melbourne, 27% at Hobart. That ruler must not change,
    because the transfer RF was fitted on it and retraining measured worse.

    But `distance_m` in the payload is a MEASUREMENT a customer can check
    against a map, not a model input, so it is reported honestly. The source
    coordinates come from ST_ClosestPoint and are identical in both modes, so
    this recovers the exact distance the corrected helper would have returned.

    Note the two are then intentionally inconsistent: the dB attributed to a
    source was computed from the legacy distance. That is the deliberate trade
    -- a checkable number is right, an unverifiable modelled one is unchanged.
    """
    return math.sqrt(((src_lng - lng) * 111_320 * math.cos(math.radians(lat))) ** 2
                     + ((src_lat - lat) * 111_320) ** 2)


def _facade_lden(sources: list[tuple[float, float]], aircraft_db: float,
                 aircraft_periods: tuple[float, float, float] | None = None) -> dict:
    """Compute Lden per facade sector from directional sources.

    sources: list of (l10_db, bearing_rad) for road sources, or (leq_db, bearing_rad) for rail.
    Returns dict with lden_max, lden_min, and per-sector values.
    """
    sector_width = 2 * math.pi / NUM_FACADE_SECTORS
    sector_road: list[list[float]] = [[] for _ in range(NUM_FACADE_SECTORS)]
    sector_rail: list[list[float]] = [[] for _ in range(NUM_FACADE_SECTORS)]

    for db_val, bearing, is_rail in sources:
        if db_val <= 0:
            continue
        idx = int(bearing / sector_width) % NUM_FACADE_SECTORS
        if is_rail:
            sector_rail[idx].append(db_val)
        else:
            sector_road[idx].append(db_val)

    # Raw energy per sector (road + rail separately for temporal weighting)
    sector_road_e = []
    sector_rail_e = []
    for i in range(NUM_FACADE_SECTORS):
        sector_road_e.append(sum(10 ** (l / 10) for l in sector_road[i]))
        sector_rail_e.append(sum(10 ** (l / 10) for l in sector_rail[i]))

    # Diffraction spillover: each sector bleeds 10% energy to each neighbor
    SPILL = 0.10
    KEEP = 1.0 - 2 * SPILL  # 0.80
    n_sec = NUM_FACADE_SECTORS
    road_e_smooth = [
        KEEP * sector_road_e[i]
        + SPILL * sector_road_e[(i - 1) % n_sec]
        + SPILL * sector_road_e[(i + 1) % n_sec]
        for i in range(n_sec)
    ]
    rail_e_smooth = [
        KEEP * sector_rail_e[i]
        + SPILL * sector_rail_e[(i - 1) % n_sec]
        + SPILL * sector_rail_e[(i + 1) % n_sec]
        for i in range(n_sec)
    ]

    sector_ldens = []
    for i in range(n_sec):
        road_db = 10 * math.log10(road_e_smooth[i]) if road_e_smooth[i] > 0 else 0.0
        rail_db = 10 * math.log10(rail_e_smooth[i]) if rail_e_smooth[i] > 0 else 0.0

        road_leq = (road_db - L10_TO_LEQ_DB) if road_db > 0 else 0.0
        rail_leq = rail_db
        # One aircraft Leq in all three periods (the ANEF term), unless the
        # caller passes the overflight estimate's own day/evening/night split.
        air_d, air_e, air_n = aircraft_periods or (aircraft_db, aircraft_db, aircraft_db)

        leq_d = max(_energy_sum(
            road_leq + _DAY_ADJ if road_leq > 0 else 0,
            rail_leq, air_d), AMBIENT_DB)
        leq_e = max(_energy_sum(
            road_leq + _EVE_ADJ if road_leq > 0 else 0,
            max(rail_leq - 5, 0) if rail_leq > 0 else 0,
            air_e), AMBIENT_DB)
        leq_n = max(_energy_sum(
            road_leq + _NIGHT_ADJ if road_leq > 0 else 0,
            max(rail_leq - 10, 0) if rail_leq > 0 else 0, air_n), AMBIENT_DB)

        sector_ldens.append(round(_lden(leq_d, leq_e, leq_n), 1))

    if not sector_ldens or max(sector_ldens) <= AMBIENT_DB:
        return {}

    labels = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
    max_idx = sector_ldens.index(max(sector_ldens))
    min_idx = sector_ldens.index(min(sector_ldens))

    return {
        "lden_max_facade": max(sector_ldens),
        "lden_min_facade": min(sector_ldens),
        "max_facade_dir": labels[max_idx],
        "min_facade_dir": labels[min_idx],
        "facade_range_db": round(max(sector_ldens) - min(sector_ldens), 1),
        "facade_sectors": dict(zip(labels, sector_ldens)),
    }


def _lden(leq_day: float, leq_eve: float, leq_night: float) -> float:
    """EU/AU Lden from period Leq values."""
    return 10 * math.log10(
        (12 * 10 ** (leq_day / 10)
         + 4 * 10 ** ((leq_eve + 5) / 10)
         + 8 * 10 ** ((leq_night + 10) / 10)) / 24
    )


def _lden_to_score(lden: float) -> int:
    """Map an Lden (dB) to the 0-100 quiet score with the loud-end re-anchor.
    Keeps the calibrated 40-70 dB mapping exactly (where the property mass sits)
    but spreads the >70 dB tail so 75 vs 88 dB rank-order instead of all
    collapsing to 0. Continuous at 70 dB (both branches = 14). Single source of
    truth for the score curve — used by noise_score, physics_score, and the
    quincunx cell aggregator."""
    if lden <= 70:
        return max(0, min(100, round((75 - lden) / 35 * 100)))
    return max(0, min(14, round(14 * (88 - lden) / 18)))


def _score_label(score: int) -> str:
    """Quiet-score band label. Single source of truth so the overlay cell
    aggregator and the live score never disagree (a cell must not show
    score=31 with label='Quiet')."""
    if score >= 80:
        return "Very Quiet"
    if score >= 60:
        return "Quiet"
    if score >= 40:
        return "Moderate"
    if score >= 20:
        return "Loud"
    return "Very Loud"


_QUIET_AREA_NOTE = (
    "Quiet, low-density area below the model's calibrated range; this "
    "estimate is extrapolated. Verify on site.")
_ROAD_EXTRAPOLATED_NOTE = (
    "The road part of this estimate is below the model's calibrated range "
    "and is extrapolated. Verify on site.")


def _quiet_note_v2() -> bool:
    from property_scores.common import model_version
    return model_version.at_least("v2")


def _quiet_end_note(label: str) -> str:
    """The note for a quiet-end extrapolation of the ROAD term.

    The trigger only reads the road model's raw output, so it also fires
    beside a railway or under a flight path, where the total is loud. The
    note may call the area quiet only when the published label does. v1 keeps
    its single sentence: confidence_note is a contract field and the keys
    pinned to v1 (Foundit) get no wording change from a deploy.
    """
    if _quiet_note_v2() and label not in ("Very Quiet", "Quiet"):
        return _ROAD_EXTRAPOLATED_NOTE
    return _QUIET_AREA_NOTE


def _rail_recal_db(rail_type: str, state: str | None) -> float:
    """Bounded pull-down (dB) for one GTFS rail source. 0 unless the flag is on,
    the state is covered (NSW) and the type is heavy rail (train/vline). Flat in
    space (smooth by construction), pull-down only, capped at _RAIL_RECAL_MAX_DB."""
    if not _RAIL_RECAL_ENABLED or state not in _RAIL_RECAL_STATES:
        return 0.0
    if rail_type not in _RAIL_RECAL_TYPES:
        return 0.0
    return _RAIL_RECAL_DB


def _aadt_adjustment(dom_aadt: float, exp_aadt: float,
                     k: float | None = None, max_db: float | None = None) -> float:
    """Pull-down (<=0) dB for the transfer road Lden when the dominant nearby
    road's MEASURED AADT is below what its OSM class implies. The transfer RF
    sees road class but no traffic volume, so it over-reads quiet suburban
    arterials; this corrects only that. Returns 0 for roads at/above class
    expectation (the RF is not over-reading those, e.g. genuine freeways), and is
    clamped to [-max_db, 0] so a tiny class-expected AADT can't explode. Validated
    on 199 EIS measured points (K=4, 5-fold held-out MAE 7.93->7.43)."""
    k = _AADT_ADJUST_K if k is None else k
    max_db = _AADT_ADJUST_MAX_DB if max_db is None else max_db
    if dom_aadt <= 0:
        return 0.0
    lr = math.log(dom_aadt / max(exp_aadt, 1.0))
    return max(-max_db, min(0.0, k * lr))


def cell_score(lat: float, lng: float, cell_m: float = 220.0,
               *, source: str | None = None) -> dict:
    """Overlay-cell score via a quincunx (centre + 4 corners) energy-mean.

    A 220 m choropleth cell coloured by a single centre point flips colour on
    whether that one point landed on or off a road. Sampling 5 points spread
    across the cell and energy-averaging their Lden makes the cell reflect its
    whole area. This is 5x noise_score so it is for the PRECOMPUTE only
    (scripts/precompute_noise.py); the live overlay path stays single-point
    noise_score() because 5x ~543 ms/cell is too slow interactively.

    Returns the centre point's full dict with `estimated_db`/`score` replaced by
    the quincunx energy-mean, plus `cell_quincunx`/`cell_n`.
    """
    off = cell_m * 0.354  # cell_m/(2√2) per axis -> sample corners at cell_m/2 diagonal (interior, ~70% toward each corner)
    dlat = off / 111_320.0
    dlng = off / (111_320.0 * max(math.cos(math.radians(lat)), 1e-6))
    offsets = [(0.0, 0.0), (dlat, dlng), (dlat, -dlng), (-dlat, dlng), (-dlat, -dlng)]
    center = None
    ldens = []
    for i, (oa, ob) in enumerate(offsets):
        r = noise_score(lat + oa, lng + ob, source=source)
        if i == 0:
            center = r
        ld = r.get("lden_db")
        if ld is None:
            ld = r.get("estimated_db")
        if ld is not None:
            ldens.append(ld)
    if center is None:
        return {}
    if not ldens:
        return center
    mean_lden = 10 * math.log10(sum(10 ** (l / 10) for l in ldens) / len(ldens))
    out = dict(center)
    out["estimated_db"] = round(mean_lden, 1)
    out["lden_db"] = round(mean_lden, 1)
    out["score"] = _lden_to_score(mean_lden)
    # Re-derive every band/CI field from the quincunx mean so the cached cell is
    # self-consistent. Without this the row keeps the CENTRE point's label/CI
    # (e.g. score=31 'Loud' with label='Quiet'). dominant_source/road_db stay the
    # centre point's — they describe the representative point, not the area mean.
    out["label"] = _score_label(out["score"])
    ci = center.get("confidence_range_db", 5.0)
    out["estimated_db_low"] = round(max(mean_lden - ci, AMBIENT_DB), 1)
    out["estimated_db_high"] = round(mean_lden + ci, 1)
    out["cell_quincunx"] = True
    out["cell_n"] = len(ldens)
    return out


# Persistent, cross-worker result cache (see common/result_cache). An uncached
# live noise_score is a ~1s road/rail/aircraft/ML stack that missed the pre-baked
# regional cache, and prod runs 2 uvicorn workers, so a per-process dict only
# caught ~half the repeats and died on every restart. One shared SQLite file
# catches every repeat — any worker, across restarts — and self-populates, so a
# revisited point goes from ~1s to sub-ms (Bo, 2026-07-15). The pre-baked cache
# still serves the points it covers; this backstops the live path.
_CACHE_DB = str(data_path("noise_result_cache.sqlite"))
_RESULT_CACHE_TTL = 86400.0


def _source_state(src_lat, src_lng):
    """Which state a traffic counter/segment physically sits in.

    Deliberately computed from the source's own coordinates, never read from an
    upstream `state` column. The NFDH national file labels a counter with the
    JURISDICTION OF THE REPORTING AGENCY, not its location. Measured over all
    8,142 NFDH rows on 2026-08-05, 37 disagree with their own geometry:

        NSW->ACT 15   (Majura Pkwy / Federal Hwy; clientid nswwim 13, nswrms 2)
        NSW->QLD  8   NSW->VIC 6   VIC->NSW 4   QLD->NSW 2   VIC->SA 2

    The 15 ACT rows are the unambiguous ones — Canberra is tens of km from the
    border, so publishing that column would tell a Canberra customer their
    nearest counter is in New South Wales. The other 22 sit on border lines
    where the disagreement is as likely to be our own boundary precision.

    Returns None outside Australia rather than guessing.
    """
    if src_lat is None or src_lng is None:
        return None
    return detect_state(src_lat, src_lng)


def _apply_measured_disclosure(state, measured, ci_db, low_confidence,
                               confidence_note, state_note_from_transfer):
    """把州级实测校验折进置信披露。抽成纯函数是为了可测(noise_score 全函数要地理数据)。

    三条规则, 原样来自 2026-07 的收口 + 2026-08-02 的口径修:
      ① interval 下限抬到该州实测 MAE(模拟语料自评的置信不许窄过真误差)
      ② 实测 bias 达材料级 → 置信降级 + note 换实测表述
      ③ bias 不到材料级但挂着 transfer 侧的悲观 note("limited local calibration
         data") → note 换成两句都说的版本(校准样本小 + 实测反证), 否则与同一响应里
         的 measured_validation 自相矛盾(NSW: 55 仪器点 bias -0.9)。low_confidence
         与 ci_db 不动 —— 只治口径, 不改模型行为。
    """
    from property_scores.noise import measured_validation as _mv
    if measured["mae_db"] > ci_db:
        ci_db = measured["mae_db"]
    if abs(measured["bias_db"]) >= _mv.MATERIAL_BIAS_DB:
        low_confidence = True
        confidence_note = measured["note"]
    elif state_note_from_transfer:
        confidence_note = (
            f"Calibrated on a limited {state} sample; measured checks "
            f"against {measured['instrument_points']} noise-logger readings "
            f"show {measured['bias_db']:+.1f} dB average bias, within the "
            "stated interval. Verify on site for critical decisions.")
    return ci_db, low_confidence, confidence_note


_AIRCRAFT_NOT_ASSESSED_NOTE = (
    "Aircraft noise is not included here: civilian aircraft-noise contours are "
    "not available for this area, so the score may understate noise near an "
    "airport.")


# Stand-in for aircraft_noise_penalty when the caller asks for the level
# WITHOUT the aircraft term (noise_score(exclude_aircraft=True)). Same keys as
# the real result so every downstream use (penalty, zone, facade, dominant
# source) reads it unchanged and contributes nothing.
_AIRCRAFT_EXCLUDED = {
    "penalty_db": 0.0,
    "assessment": "not_assessed",
    "zone_code": None,
    "zone_desc": None,
    "anef_min": None,
    "anef_max": None,
    "lga": None,
    "impact": None,
    "source": None,
    "airport_type": None,
}

_AIRCRAFT_ESTIMATED_NOTE = (
    "No official aircraft-noise contour is available for this area; the "
    "aircraft part of this level is estimated from observed overflights "
    "(adsb.lol ADS-B, ODbL) and is more likely to understate than overstate.")

_AIRCRAFT_ESTIMATED_OUTSIDE_NOTE = (
    "This location is outside the official aircraft-noise contours; the "
    "aircraft part of this level is estimated from observed overflights "
    "(adsb.lol ADS-B, ODbL) and is more likely to understate than overstate.")

_AIRCRAFT_EXCLUDED_NOTE = (
    "Aircraft noise is not included in this level: it was computed from road "
    "and rail sources only.")

# exclude_aircraft with the overflight estimate applied. Deliberately says
# nothing about whether an official contour covers the point: this request
# never read one, and the sentence must read the same on both sides of an edge.
_AIRCRAFT_EXCLUDED_ESTIMATED_NOTE = (
    "Official aircraft-noise contours are not used for this level; its "
    "aircraft part is estimated from observed overflights (adsb.lol ADS-B, "
    "ODbL) and is more likely to understate than overstate.")


def noise_score(lat: float, lng: float, radius_m: int = 500,
                *, source: str | None = None,
                exclude_aircraft: bool = False,
                aircraft_estimate: bool = True,
                syd_anef_2045: bool = False) -> dict:
    """Modelled noise at a point.

    `syd_anef_2045=True` lets the aircraft term read the Sydney Airport
    ANEF 2045 bands inside the Sydney box (aircraft._query_syd_2045), so a
    point there is treated like one near any airport with an official
    contour: inside a band the contour penalty is the aircraft term, outside
    every band the overflight estimate may fill it. Asked for per request by
    DA Leads only where it may use that source; absent, the call, its cache
    key and its result are exactly the pre-existing ones. Ignored under
    exclude_aircraft (no official source is read at all).

    `aircraft_estimate=False` switches the overflight feature off for this
    request only: the result is exactly what NOISE_AIRCRAFT_ACTIVITY=0 gives
    for the same request (no counts block, no estimate, no aircraft_db from
    it, the same notes). Independent of exclude_aircraft. For a caller that
    must not let the estimate appear in an area, without moving the numbers
    it already serves there (DA Leads in WA, where the Perth contour is
    withheld: Bo 2026-11-29). The engine does no area test of its own.

    `exclude_aircraft=True` computes the level with no OFFICIAL aircraft
    term: no ANEF source is queried and the result carries
    aircraft_assessment "not_assessed" plus aircraft_excluded True. With the
    flag off (NOISE_AIRCRAFT_ACTIVITY unset) that means no aircraft term at
    all. In estimate mode the overflight estimate may still fill it, decided
    from overflight data only, so nothing in the result depends on whether
    the point lies inside a contour the caller may not use. Used by DA Leads
    where it may not redistribute anything shaped by an airport's contours
    (the paid API noise surface in the Brisbane and Perth airport boxes, Bo
    2026-11-24). The default path is unchanged, and so is its cache key: the
    flag only adds a suffix when set.
    """
    # This request's aircraft-activity mode: the process flag, unless the
    # caller turned the feature off for it.
    _aa_mode = _AA_MODE if aircraft_estimate else "off"
    _ck = f"{round(lat, 5)}:{round(lng, 5)}:{radius_m}:{source or ''}:{_CONFIG_SIG}"
    # v1 and v2 processes share this cache file and their noise results differ
    # in the quiet-end note's wording and the airport contour lookup. The v2 slot keeps a v1 sentence out
    # of v2 and retires every v2 result cached before the change; the v1 key is
    # untouched.
    # ax5: v2 reads the airport contours at the address itself. Results cached
    # while it read them at a ~110 m grid point must not be served again.
    if _quiet_note_v2():
        _ck += ":qn2:ax5"
    if exclude_aircraft:
        _ck += ":noair"
    # Its own slot whenever it changes anything (the flag is on), so a result
    # with the estimate can never answer a request without it, or the other
    # way round. With the flag off the key is the pre-existing one.
    if _aa_mode != _AA_MODE:
        _ck += ":noaa"
    # Its own slot, carrying the band file's hash, so a result computed
    # without the 2045 bands (or on an older file) never answers this one.
    _syd45 = bool(syd_anef_2045) and not exclude_aircraft
    if _syd45:
        from property_scores.noise.aircraft import syd_2045_signature
        _ck += f":syd45-{syd_2045_signature()}"
    _hit = _cache_get(_CACHE_DB, _ck, _RESULT_CACHE_TTL)
    if _hit is not None:
        return {**_hit, "cached": True}


    # Aircraft noise is two external API round-trips (~half the cold time) and
    # depends only on lat/lng, so run it in a thread while the DuckDB road/rail
    # queries below execute — the external latency hides behind that work
    # instead of adding to it (Bo, 2026-07-15). Joined at its use site (~L760).
    _air_pool = None
    if not exclude_aircraft:
        _air_pool = ThreadPoolExecutor(max_workers=1)
        if _syd45:
            _air_future = _air_pool.submit(aircraft_noise_penalty, lat, lng,
                                           syd_anef_2045=True)
        else:
            _air_future = _air_pool.submit(aircraft_noise_penalty, lat, lng)

    db = get_db()
    state = detect_state(lat, lng)

    # --- Pre-fetch buildings once for screening calculations ---
    nearby_buildings = buildings_in_radius(db, lat, lng, radius_m)
    _bldg_arrays = buildings_to_arrays(nearby_buildings)

    # Collect all sources with bearing for facade analysis: (db, bearing, is_rail)
    _all_directional_sources: list[tuple[float, float, bool]] = []

    # --- Measured AADT: per-state aadt_*.parquet ---
    aadt_segments_raw = aadt_near(db, lat, lng, radius_m, legacy_distance=True)
    # Collapse to ONE source per road, keeping the NEAREST point. A road must
    # contribute once (from its closest approach), not once per sample point —
    # otherwise dense point datasets (e.g. QLD has a point every ~10 m along the
    # same road) get summed as many independent sources and inflate the level by
    # 10-20 dB. Roads without a name fall back to a coarse location bucket.
    _seen: dict[tuple, tuple] = {}
    for row in aadt_segments_raw:
        aadt_val, _, road_name, dist_m, near_lng, near_lat, _src = row
        if road_name:
            key = ("name", road_name)
        else:
            key = ("loc", round(near_lng, 3), round(near_lat, 3))
        cur = _seen.get(key)
        if cur is None or dist_m < cur[3]:  # keep nearest approach of this road
            _seen[key] = row
    aadt_segments = list(_seen.values())

    aadt_levels: list[tuple[float, dict]] = []
    building_screening_total = 0.0
    for aadt, hv_pct, road_name, dist_m, src_lng, src_lat, src_name in aadt_segments:
        hv_val = (hv_pct * 100) if hv_pct else 0.0
        l_db = _crtn_noise(int(aadt), dist_m, hv_pct=hv_val, speed_kmh=DEFAULT_SPEED_KMH)
        if l_db > 0:
            screening = barrier_attenuation(nearby_buildings, src_lng, src_lat, lng, lat, dist_m, _arrays=_bldg_arrays)
            l_db_screened = max(l_db - screening, 0.0)
            if screening > building_screening_total:
                building_screening_total = screening
            aadt_levels.append((l_db_screened, {
                # Whichever state parquet this row came from — never assumed.
                "source": src_name,
                "source_state": _source_state(src_lat, src_lng),
                "road_name": road_name,
                "aadt": int(aadt),
                "hv_pct": round(hv_val),
                # Reported honestly; the dB above used the legacy distance.
                "distance_m": round(_true_metres(lat, lng, src_lat, src_lng), 0),
                "db": round(l_db_screened, 1),
                "screening_db": round(screening, 1),
                "src_lng": src_lng,
                "src_lat": src_lat,
            }))
            _all_directional_sources.append((l_db_screened, _bearing(lat, lng, src_lat, src_lng), False))

    # NFDH national traffic counts (complements the state AADT files, which do
    # not cover every state — ACT and NT have no aadt_*.parquet at all).
    nfdh_stations = nfdh_near(db, lat, lng, radius_m)
    for aadt, hv_pct, road_name, dist_m, src_lng, src_lat in nfdh_stations:
        if any(abs(dist_m - d) < 80 for _, _, _, d, _, _, _ in aadt_segments):
            continue
        hv_val = max(hv_pct or 0, 0)
        l_db = _crtn_noise(int(aadt), dist_m, hv_pct=hv_val, speed_kmh=DEFAULT_SPEED_KMH)
        if l_db > 0:
            screening = barrier_attenuation(nearby_buildings, src_lng, src_lat, lng, lat, dist_m, _arrays=_bldg_arrays)
            l_db_screened = max(l_db - screening, 0.0)
            if screening > building_screening_total:
                building_screening_total = screening
            aadt_levels.append((l_db_screened, {
                "source": "nfdh",
                "source_state": _source_state(src_lat, src_lng),
                "road_name": road_name,
                "aadt": int(aadt),
                "hv_pct": round(hv_val),
                "distance_m": round(dist_m, 0),
                "db": round(l_db_screened, 1),
                "screening_db": round(screening, 1),
                "src_lng": src_lng,
                "src_lat": src_lat,
            }))
            _all_directional_sources.append((l_db_screened, _bearing(lat, lng, src_lat, src_lng), False))

    # --- Overture roads (fill gaps: residential streets not in measured AADT) ---
    # Dedup: skip Overture major roads within 80m of any measured AADT source
    measured_distances = ([d for _, _, _, d, _, _, _ in aadt_segments]
                         + [d for _, _, _, d, _, _ in nfdh_stations])
    roads = roads_near(db, lat, lng, radius_m, source=source, legacy_distance=True)
    overture_levels: list[tuple[float, dict]] = []
    roads_with_speed = 0

    for road_class, dist_m, speed_kmh, src_lng, src_lat in roads:
        if road_class in ("footway", "path", "steps", "cycleway", "pedestrian", "track"):
            continue
        if speed_kmh:
            roads_with_speed += 1
        if road_class in ("motorway", "trunk", "primary", "secondary"):
            if any(abs(dist_m - vd) < 80 for vd in measured_distances):
                continue
        aadt_est = CLASS_TO_AADT.get(road_class, 400)
        l_db = _crtn_noise(aadt_est, dist_m)
        if l_db > 0:
            screening = barrier_attenuation(nearby_buildings, src_lng, src_lat, lng, lat, dist_m, _arrays=_bldg_arrays)
            l_db = max(l_db - screening, 0.0)
            if screening > building_screening_total:
                building_screening_total = screening
            if l_db <= 0:
                continue
            overture_levels.append((l_db, {
                "source": "overture",
                # Present on every road source, so a consumer never has to guess
                # whether a missing key means "unknown" or "not that kind of row".
                "source_state": _source_state(src_lat, src_lng),
                "class": road_class,
                "speed_kmh": speed_kmh,
                "aadt_est": aadt_est,
                # Reported honestly; the dB above used the legacy distance.
                "distance_m": round(_true_metres(lat, lng, src_lat, src_lng), 0),
                "db": round(l_db, 1),
                "src_lng": src_lng,
                "src_lat": src_lat,
            }))
            _all_directional_sources.append((l_db, _bearing(lat, lng, src_lat, src_lng), False))

    # Merge: prefer measured AADT for loud sources, add Overture for minor roads
    all_road_levels = aadt_levels + overture_levels
    top_roads = _adaptive_select(all_road_levels)
    road_energy = sum(10 ** (l / 10) for l, _ in top_roads)
    road_db = 10 * math.log10(road_energy) if road_energy > 0 else 0.0

    # --- Rail/tram (PTV GTFS with real frequencies) ---
    gtfs_routes = gtfs_rail_near(db, lat, lng, radius_m)
    gtfs_found = len(gtfs_routes) > 0
    # Aggregate GTFS fragments by physical route before classifying/summing.
    # GTFS splits one line into many sub-shapes (express, short-workings); each
    # carries only a fraction of the true frequency, so a per-fragment peak_svc
    # would (a) mis-classify a busy line as low-frequency 'vline' off one quiet
    # fragment and (b) double-count the same line when rail sources are energy-
    # summed. Collapse to one entry per (route_name, route_type): nearest fragment
    # for distance/geometry, max frequency across fragments for classification.
    _agg: dict = {}
    for route_type, route_name, dist_m, peak_svc, offpeak_svc, src_lng, src_lat in gtfs_routes:
        key = (route_name, route_type)
        cur = _agg.get(key)
        if cur is None:
            _agg[key] = {"route_type": route_type, "route_name": route_name,
                         "dist_m": dist_m, "src_lng": src_lng, "src_lat": src_lat,
                         "peak": peak_svc, "offpeak": offpeak_svc}
        else:
            if dist_m < cur["dist_m"]:
                cur["dist_m"], cur["src_lng"], cur["src_lat"] = dist_m, src_lng, src_lat
            cur["peak"] = max(cur["peak"], peak_svc)
            cur["offpeak"] = max(cur["offpeak"], offpeak_svc)

    rail_levels: list[tuple[float, dict]] = []
    nearest_tram_m = None
    nearest_train_m = None

    for r in _agg.values():
        route_type, route_name, dist_m = r["route_type"], r["route_name"], r["dist_m"]
        peak_svc, offpeak_svc = r["peak"], r["offpeak"]
        src_lng, src_lat = r["src_lng"], r["src_lat"]
        if route_type == 0:
            rail_type = "tram"
            if nearest_tram_m is None or dist_m < nearest_tram_m:
                nearest_tram_m = dist_m
        else:
            rail_type = "vline" if peak_svc < 4 else "train"
            if nearest_train_m is None or dist_m < nearest_train_m:
                nearest_train_m = dist_m
        svc_per_hr = peak_svc * 0.4 + offpeak_svc * 0.6
        l_db = _rail_noise_freq(rail_type, dist_m, svc_per_hr)
        if l_db > 0:
            raw_screening = barrier_attenuation(nearby_buildings, src_lng, src_lat, lng, lat, dist_m, _arrays=_bldg_arrays)
            screening = raw_screening * _rail_screening_factor(dist_m)
            l_db_screened = max(l_db - screening, 0.0)
            # NSW heavy-rail recalibration (opt-in): subtract the bounded
            # cutting/barrier pull-down at the SOURCE level so everything
            # downstream (Lden mix, night level, facade sectors, dominant
            # source, reported rail_db) stays self-consistent.
            _recal = _rail_recal_db(rail_type, state)
            if _recal > 0:
                l_db_screened = max(l_db_screened - _recal, 0.0)
            if raw_screening > building_screening_total:
                building_screening_total = raw_screening
            if l_db_screened <= 0:
                continue
            rail_levels.append((l_db_screened, {
                "source": "gtfs",
                "type": rail_type,
                "route": route_name,
                "distance_m": round(dist_m, 0),
                "peak_svc_hr": round(peak_svc, 1),
                "offpeak_svc_hr": round(offpeak_svc, 1),
                "db": round(l_db_screened, 1),
                "screening_db": round(screening, 1),
                # The closest approach on the route. dominant_road has always
                # carried one and dominant_rail never did, which a customer
                # noticed and asked about (Foundit, 2026-07-24: "the dominant
                # rail source also comes without a coordinate"). Both values
                # were already in scope here, used two lines down for the
                # facade bearing. gtfs_rail_near pre-scales longitude by
                # cos(lat), so its distance_m is already true metres and needs
                # no correction, unlike the road paths.
                "src_lng": src_lng,
                "src_lat": src_lat,
            }))
            _all_directional_sources.append((l_db_screened, _bearing(lat, lng, src_lat, src_lng), True))

    if not gtfs_found:
        rails = rail_near(db, lat, lng, radius_m, source=source, legacy_distance=True)
        for rail_class, dist_m in rails:
            l_db = _rail_noise_fallback(rail_class, dist_m)
            if l_db > 0:
                rail_levels.append((l_db, {
                    "source": "overture",
                    "class": rail_class,
                    "distance_m": round(dist_m, 0),
                    "db": round(l_db, 1),
                }))
            if rail_class == "tram" and (nearest_tram_m is None or dist_m < nearest_tram_m):
                nearest_tram_m = dist_m
            if rail_class in ("standard_gauge", "narrow_gauge") and (nearest_train_m is None or dist_m < nearest_train_m):
                nearest_train_m = dist_m

    top_rails = _adaptive_select(rail_levels, max_n=MAX_RAIL_SOURCES)
    rail_energy = sum(10 ** (l / 10) for l, _ in top_rails)
    rail_db = 10 * math.log10(rail_energy) if rail_energy > 0 else 0.0

    # --- Aircraft noise ---
    if exclude_aircraft:
        aircraft = dict(_AIRCRAFT_EXCLUDED)
    else:
        aircraft = _air_future.result()
        _air_pool.shutdown(wait=False)
    aircraft_db = 0.0
    if aircraft["penalty_db"] > 0:
        aircraft_db = AMBIENT_DB + aircraft["penalty_db"]

    # Observed overflights (flag-gated, see _AA_MODE). The counts block never
    # moves a number. Whether the estimate may enter a level at all is
    # estimate_for_level (coverage ok, Lden >= APPLY_FLOOR_DB: overflight data
    # only). Where it may, it fills the aircraft term when either
    #   * the caller excluded the official contours (exclude_aircraft): then
    #     no official source was read, and the estimate applies identically
    #     inside and outside every contour, so a withheld contour cannot be
    #     traced from whether it appears or from its size; or
    #   * the official contours were read and none hit (zone_code None:
    #     no_overlay or not_assessed). A hit always keeps the official term.
    _aa_block = _aa_estimate = _aa_periods = None
    if _aa_mode != "off":
        from property_scores.aircraft_activity import noise as _aa_noise
        _aa_block, _aa_est = _aa_noise.activity_at(lat, lng)
        _aa_use = (_aa_noise.estimate_for_level(_aa_block, _aa_est)
                   if _aa_mode == "estimate" else None)
        _official_read = not exclude_aircraft
        if _aa_use and (not _official_read or not aircraft.get("zone_code")):
            # The counts block is NOT marked here on purpose: it must be built
            # from the overflight data alone, so nothing in it changes at an
            # official contour edge (a field that flips at the edge would
            # trace a contour DA Leads withholds). Whether the level used the
            # estimate is aircraft_estimate.
            aircraft_db = _aa_est["leq_24h_db"]
            _aa_periods = (_aa_est["leq_day_db"], _aa_est["leq_evening_db"],
                           _aa_est["leq_night_db"])
            _aa_estimate = {
                "lden_db": _aa_est["lden_db"],
                "leq_db": round(aircraft_db, 1),
                "leq_day_db": round(_aa_periods[0], 1),
                "leq_evening_db": round(_aa_periods[1], 1),
                "leq_night_db": round(_aa_periods[2], 1),
                "classes": _aa_est["classes"],
                "method": _aa_est["method"],
                "basis": ("observed fixed-wing overflights; used because no "
                          "official aircraft-noise contour applies here"
                          if _official_read else
                          "observed fixed-wing overflights; official "
                          "aircraft-noise contours are not used for this "
                          "request"),
                "source": _aa_block["source"],
                "licence": _aa_block["licence"],
                "licence_url": _aa_block["licence_url"],
                "attribution": _aa_block["attribution"],
            }

    # --- Terrain screening (DEM-based, for dominant source >200m) ---
    terrain_screening = 0.0
    dominant_all = sorted(
        [(l, d) for l, d in all_road_levels + rail_levels],
        key=lambda x: x[0], reverse=True,
    )
    if dominant_all:
        dom_db, dom_info = dominant_all[0]
        dom_dist = dom_info.get("distance_m", 0)
        if dom_dist > 200:
            dom_src_lng = dom_info.get("near_lng") or dom_info.get("src_lng")
            dom_src_lat = dom_info.get("near_lat") or dom_info.get("src_lat")
            if dom_src_lng and dom_src_lat:
                terrain_screening = terrain_attenuation(
                    dom_src_lat, dom_src_lng, lat, lng, dom_dist,
                )

    if terrain_screening > 0:
        road_db = max(0, road_db - terrain_screening * 0.7)
        rail_db = max(0, rail_db - terrain_screening)

    # --- L10 → Leq + Lden (time-of-day) ---
    road_leq = (road_db - L10_TO_LEQ_DB) if road_db > 0 else 0.0
    rail_leq = rail_db
    aircraft_leq = aircraft_db
    # Per-period aircraft Leq. The ANEF term is one Leq used in every period;
    # the overflight estimate carries its own day/evening/night split, so a
    # daytime training airfield does not show up in leq_night_db.
    air_leq_d = air_leq_e = air_leq_n = aircraft_leq
    if _aa_estimate:
        air_leq_d, air_leq_e, air_leq_n = _aa_periods
    # Night rail level by type: train/vline carry overnight freight (-10 dB);
    # trams largely stop overnight (-20 dB), so a tram-only facade isn't
    # over-credited at night. Built per source from the selected rail levels.
    _rn_e = sum(10 ** ((_l - (20 if _i.get("type") == "tram" else 10)) / 10)
                for _l, _i in top_rails)
    rail_night_leq = 10 * math.log10(_rn_e) if _rn_e > 0 else 0.0

    leq_24h = max(_energy_sum(road_leq, rail_leq, aircraft_leq), AMBIENT_DB)

    # Period Leq — road: Austroads temporal profile; rail: day+evening only
    leq_day_val = max(_energy_sum(
        road_leq + _DAY_ADJ if road_leq > 0 else 0,
        rail_leq,
        air_leq_d), AMBIENT_DB)
    leq_eve_val = max(_energy_sum(
        road_leq + _EVE_ADJ if road_leq > 0 else 0,
        max(rail_leq - 5, 0) if rail_leq > 0 else 0,
        air_leq_e), AMBIENT_DB)
    # Rail night uses rail_night_leq (per-type: train/vline freight-active,
    # trams mostly stop); Lden then applies its +10 dB night penalty.
    leq_night_val = max(_energy_sum(
        road_leq + _NIGHT_ADJ if road_leq > 0 else 0,
        rail_night_leq,
        air_leq_n), AMBIENT_DB)

    lden = _lden(leq_day_val, leq_eve_val, leq_night_val)
    # Physics over-call guard: the CRTN energy-sum fallback can produce
    # implausible Lden in dense multi-arterial cells (>84 dB); real free-field
    # road Lden plateaus ~80-82. Cap so the saturated tail can't drive an absurd
    # fallback estimate (clips only clear artefacts; the loud truth decile <=78
    # is untouched). Mainly the NOISE_TRANSFER=0 / raster-miss path.
    lden = min(lden, 82.0)


    # --- EU->AU transfer RF + per-state affine calibration (opt-in) ---
    # Replaces the physics Lden with the geometry-trained transfer prediction.
    # The RF is road/geometry only (no aircraft), so any aircraft penalty is
    # re-mixed on top. Falls back to physics if the model is unavailable, the
    # point is outside DEM/landcover coverage, or anything raises.
    physics_lden = lden
    lden_source = "physics"
    transfer_raw = None
    _quiet_w = 0.0  # >0 when the quiet-end out-of-support correction is active
    if _TRANSFER_ENABLED:
        try:
            from property_scores.noise.transfer import transfer_lden
            # The RF predicts road-only Lden. Replace ONLY the road contribution and
            # keep rail/tram + aircraft on their exact physics time-of-day mix, so a
            # point near a railway/tram (or under a flight path) is not under-counted.
            t_road_lden, t_raw, raster_ok = transfer_lden(db, lat, lng, state)
            if not raster_ok:
                raise ValueError("raster miss -> physics")
            # Road-only physics Lden (blend anchor + transfer delta basis).
            # NOTE this cancels out of the final road term by arithmetic --
            # road_leq_t = road_leq + (t_road_lden - rd_only_lden) and
            # rd_only_lden = road_leq + const -- so the physics road level, and
            # every barrier-screening dB inside it, does NOT reach the score
            # whenever the transfer path is active. Measured 2026-07-25: zeroing
            # all 15 dB of building screening moves the score by 0 dB on 5 of 8
            # test points. Known and deliberate; see the SSOT before "fixing" it.
            rd_only_lden = _lden(
                road_leq + _DAY_ADJ, road_leq + _EVE_ADJ, road_leq + _NIGHT_ADJ,
            ) if road_leq > 0 else 0.0
            # Quiet-end physics anchor (smooth, out-of-support correction). Weight
            # physics in by how far the RF's own raw sits into its quiet range
            # (_QUIET_RAW_FLOOR/RANGE) — a continuous geometry-averaged signal, so
            # adjacent overlay cells transition smoothly. road_count is only a binary
            # veto excluding road-dense occlusion-suppressed false-quiet. Compared
            # road-vs-road so rail/aircraft are untouched. quiet_w>0 marks an
            # out-of-support extrapolation => low confidence (surfaced below).
            n_motor = sum(1 for r in roads if r[0] not in _NON_MOTOR)
            quiet_w = 0.0
            if n_motor < _QUIET_VETO_ROAD and t_road_lden > rd_only_lden:
                below = _QUIET_RAW_FLOOR - t_raw
                quiet_w = _QUIET_W_MAX * max(0.0, min(1.0, below / _QUIET_RAW_RANGE))
                if quiet_w > 0:
                    t_road_lden = (1.0 - quiet_w) * t_road_lden + quiet_w * rd_only_lden
            # AADT volume adjustment (opt-in): pull the road Lden DOWN where the
            # nearby road's MEASURED AADT is below what its OSM class implies (the
            # RF only sees class, so it over-reads quiet suburban arterials). Only
            # the road contribution is touched (rail/aircraft re-mixed below);
            # pull-down only, so genuine-loud roads (high AADT) are never lifted.
            if _AADT_ADJUST_ENABLED and aadt_segments and t_road_lden > 0:
                dom_aadt = max((seg[0] for seg in aadt_segments
                                if seg[3] <= _AADT_DOM_RADIUS_M), default=0)
                majors = [r for r in roads if r[0] in _MAJOR_CLASSES]
                if dom_aadt > 0 and majors:
                    nearest_major = min(majors, key=lambda r: r[1])[0]
                    adj = _aadt_adjustment(dom_aadt, _estimate_aadt(nearest_major, None))
                    if adj < 0:
                        t_road_lden = max(t_road_lden + adj, 0.0)
            if road_leq > 0:
                # Shift the road time-of-day Leqs by the transfer adjustment, then
                # recombine with the exact rail + aircraft mix (same period logic as
                # physics above), so rail/tram and aircraft are fully preserved.
                road_leq_t = road_leq + (t_road_lden - rd_only_lden)
                leq_day_t = max(_energy_sum(
                    road_leq_t + _DAY_ADJ, rail_leq, air_leq_d), AMBIENT_DB)
                leq_eve_t = max(_energy_sum(
                    road_leq_t + _EVE_ADJ,
                    max(rail_leq - 5, 0) if rail_leq > 0 else 0,
                    air_leq_e), AMBIENT_DB)
                leq_night_t = max(_energy_sum(
                    road_leq_t + _NIGHT_ADJ,
                    rail_night_leq,
                    air_leq_n), AMBIENT_DB)
                lden = _lden(leq_day_t, leq_eve_t, leq_night_t)
                # Return the same chain lden was built from. These _t values
                # used to be folded into lden and discarded while the response
                # carried the physics-chain leq_*_db beside a transfer lden_db,
                # so the shipped columns could not reconstruct the Lden next to
                # them (62% of a 317-point export off by >3 dB, 2026-08-03).
                leq_day_val, leq_eve_val, leq_night_val = (
                    leq_day_t, leq_eve_t, leq_night_t)
                leq_24h = max(
                    _energy_sum(road_leq_t, rail_leq, aircraft_leq), AMBIENT_DB)
            else:
                # No road contribution: rail + aircraft (+ ambient) only; the RF's
                # road prediction is moot, so keep the physics rail/aircraft mix.
                lden = physics_lden
            transfer_raw = round(t_raw, 1)
            _quiet_w = quiet_w
            lden_source = "transfer"
        except Exception:
            logger.warning("transfer fallback to physics", exc_info=True)
            lden = physics_lden  # explicit: keep physics value


    # --- ML residual correction ---
    # Disabled by default. The XGBoost residual model (noise_ml_model_la50.pkl)
    # was trained on the OLD physics outputs (no VicRoads AADT, 25 dB screening
    # cap). Against the corrected physics its residual is miscalibrated: it
    # regresses every location toward ~52-57 dB Lden, which flattens and even
    # inverts the city-vs-country ordering (validated 2026-06-06: separation gap
    # 30 -> ~0 with ML on). Production was already running raw physics (the live
    # service returned lden == physics_lden), so this keeps current behaviour and
    # blocks the broken correction from activating on restart. Re-enable with
    # NOISE_ML_CORRECTION=1 only after retraining the model on the corrected
    # physics + fresh field measurements.
    # Build feature dict from already-computed physics values for XGBoost
    ml_lden = lden  # raw physics Lden unless ML correction is enabled
    try:
        # Transfer and ML are mutually exclusive: if the transfer RF already
        # produced lden, skip the ML residual block entirely.
        if lden_source == "transfer" or not _ML_CORRECTION_ENABLED:
            raise _MLDisabled
        from property_scores.noise.ml_model import predict_correction
        import numpy as np

        motor_roads_ml = [r for r in roads if r[0] not in
                          ("footway", "path", "steps", "cycleway", "pedestrian", "track")]
        m_per_deg = 111_320 * math.cos(math.radians(lat))

        # Building features
        heights = [h for h, _, _ in nearby_buildings] if nearby_buildings else [0]
        inner_bldgs = [h for h, clng, clat in nearby_buildings
                       if math.sqrt(((clng - lng) * m_per_deg) ** 2 +
                                    ((clat - lat) * 111_320) ** 2) < 100]

        # Road energy features (unscreened + screened)
        road_energies_ml, screened_energies_ml = [], []
        max_screening_ml = 0
        for cls, dist_m, speed, slng, slat in motor_roads_ml:
            aadt_est = CLASS_TO_AADT.get(cls, 400)
            db_val = _crtn_noise(aadt_est, dist_m)
            if db_val > 0:
                road_energies_ml.append(db_val)
                scr = barrier_attenuation(nearby_buildings, slng, slat, lng, lat, dist_m, _arrays=_bldg_arrays)
                s_val = max(db_val - scr, 0)
                if s_val > 0:
                    screened_energies_ml.append(s_val)
                max_screening_ml = max(max_screening_ml, scr)

        # Directional sector features
        sector_energy = [0.0] * NUM_FACADE_SECTORS
        sector_width = 2 * math.pi / NUM_FACADE_SECTORS
        for cls, dist_m, speed, slng, slat in motor_roads_ml:
            aadt_est = CLASS_TO_AADT.get(cls, 400)
            db_val = _crtn_noise(aadt_est, dist_m)
            if db_val > 0:
                bearing = _bearing(lat, lng, slat, slng)
                sector_energy[int(bearing / sector_width) % NUM_FACADE_SECTORS] += 10 ** (db_val / 10)
        sector_db = [10 * math.log10(e) if e > 0 else 0 for e in sector_energy]
        active_sectors = [s for s in sector_db if s > 0]

        # Rail features
        rail_raw_ml = max((l for l, _ in rail_levels), default=0) if rail_levels else 0
        rail_scr_ml = max((l for l, _ in top_rails), default=0) if top_rails else 0

        # POI features
        poi_noise_count, poi_noise_min_dist, poi_total_count = 0, 500, 0
        try:
            from property_scores.common.overture import pois_near
            pois = pois_near(db, lat, lng, 500, legacy_distance=True)
            poi_total_count = len(pois)
            noise_cats = {"bar", "nightclub", "pub", "restaurant", "cafe",
                          "construction", "factory", "industrial"}
            noise_pois = [p for p in pois if p[0] and any(c in p[0].lower() for c in noise_cats)]
            poi_noise_count = len(noise_pois)
            poi_noise_min_dist = min((p[1] for p in noise_pois), default=500)
        except Exception:
            pass

        # Major road distance
        major = ("motorway", "trunk", "primary", "secondary", "tertiary")
        nearest_major_dist = min((r[1] for r in motor_roads_ml if r[0] in major), default=radius_m)

        ml_features = {
            "building_count": len(nearby_buildings),
            "building_count_100m": len(inner_bldgs),
            "building_height_100m_mean": float(np.mean(inner_bldgs)) if inner_bldgs else 0,
            "building_height_max": max(heights),
            "building_height_mean": float(np.mean(heights)),
            "building_height_p75": float(np.percentile(heights, 75)) if len(heights) > 1 else heights[0],
            "canyon_ratio": (float(np.mean(inner_bldgs)) if inner_bldgs else float(np.mean(heights))) / max(nearest_major_dist, 5),
            "density_ratio": len(inner_bldgs) / max(len(nearby_buildings), 1),
            "max_screening_db": max_screening_ml,
            "nearest_major_dist": nearest_major_dist,
            "nfdh_count": len(nfdh_stations),
            "nfdh_max_aadt": max((n[0] for n in nfdh_stations), default=0),
            "nfdh_nearest_dist": min((n[3] for n in nfdh_stations), default=radius_m),
            "physics_lden": round(lden, 1),
            "physics_max_facade": round(lden, 1),
            "physics_min_facade": round(max(lden - (max(sector_db) - min(active_sectors) if active_sectors else 0), AMBIENT_DB), 1),
            "physics_rail_db": round(rail_db, 1),
            "physics_road_db": round(road_db, 1),
            "physics_score": _lden_to_score(lden),
            "poi_noise_count": poi_noise_count,
            "poi_noise_min_dist": poi_noise_min_dist,
            "poi_total_count": poi_total_count,
            "rail_raw_db_max": rail_raw_ml,
            "rail_route_count": len(gtfs_routes),
            "rail_screened_db_max": rail_scr_ml,
            "rail_screening_delta": rail_raw_ml - rail_scr_ml,
            "road_count": len(motor_roads_ml),
            "road_db_max": max(road_energies_ml) if road_energies_ml else 0,
            "road_db_mean": float(np.mean(road_energies_ml)) if road_energies_ml else 0,
            "road_db_sum_energy": 10 * math.log10(sum(10 ** (e / 10) for e in road_energies_ml)) if road_energies_ml else 0,
            "road_screened_max": max(screened_energies_ml) if screened_energies_ml else 0,
            "road_screened_sum": 10 * math.log10(sum(10 ** (e / 10) for e in sorted(screened_energies_ml, reverse=True)[:8])) if screened_energies_ml else 0,
            "roads_with_speed_pct": roads_with_speed / max(len(motor_roads_ml), 1),
            "sector_max_db": max(sector_db) if sector_db else 0,
            "sector_min_db": min(active_sectors) if active_sectors else 0,
            "sector_range_db": (max(sector_db) - min(active_sectors)) if active_sectors else 0,
            "sector_std_db": float(np.std(active_sectors)) if active_sectors else 0,
            "sectors_active": len(active_sectors),
            "tram_count": sum(1 for r in gtfs_routes if r[0] == 0),
            "tram_min_dist": nearest_tram_m if nearest_tram_m is not None else radius_m,
            "train_count": sum(1 for r in gtfs_routes if r[0] != 0),
            "train_max_peak_svc": max((r[3] for r in gtfs_routes if r[0] != 0), default=0),
            "train_min_dist": nearest_train_m if nearest_train_m is not None else radius_m,
        }
        # Per-class road features
        for cls in ["motorway", "trunk", "primary", "secondary", "tertiary", "residential", "service"]:
            cls_roads = [r for r in motor_roads_ml if r[0] == cls]
            ml_features[f"road_{cls}_count"] = len(cls_roads)
            ml_features[f"road_{cls}_min_dist"] = min((r[1] for r in cls_roads), default=radius_m)

        correction = predict_correction(ml_features)
        if correction is not None:
            ml_lden = lden + correction
    except _MLDisabled:
        pass
    except Exception:
        logger.warning("ML correction failed, falling back to raw physics", exc_info=True)

    # Score from the ML-corrected Lden (loud-end-re-anchored; see _lden_to_score).
    score = _lden_to_score(ml_lden)

    label = _score_label(score)

    # Confidence interval — tighter with ML model
    if ml_lden != lden:
        ci_db = 5.0  # ML model CV MAE ~4.85
    elif ml_lden < 50:
        ci_db = 8.0
    elif ml_lden < 60:
        ci_db = 5.0
    else:
        ci_db = 4.0
    if len(aadt_segments) == 0 and len(nfdh_stations) == 0 and ml_lden == lden:
        ci_db += 3.0

    # Low-confidence flags. NSW's per-state affine compresses dynamic range
    # (worst in-sample fit); the quiet-end correction means the model is
    # extrapolating below its calibrated urban support. Either widens the
    # interval and surfaces a note so the estimate is not presented as precise.
    low_confidence = False
    confidence_note = None
    try:
        from property_scores.noise.transfer import state_low_confidence as _slc
    except Exception:
        _slc = lambda s: False
    state_note_from_transfer = False
    if lden_source == "transfer" and _slc(state):
        low_confidence = True
        confidence_note = (f"Lower model confidence in {state} (limited local "
                           "calibration data). Verify on site before relying on this estimate.")
        ci_db += 2.0
        state_note_from_transfer = True
    if _quiet_w > 0:
        low_confidence = True
        confidence_note = _quiet_end_note(label)
        ci_db += round(_quiet_w * 4.0, 1)
        state_note_from_transfer = False

    # The stacked worst case (quiet + no count station + NSW) reached +-14 dB,
    # which a critic fairly read back as "a 28dB error range". The stack
    # predates measured validation: with the quiet-end recalibration active,
    # exactly this profile is held against Class 1 LAeq receivers
    # (residential anchor MAE 3.78 dB, max residual 7.1), so NSW caps at
    # +-10 dB. States without measured validation keep the full stack.
    if _QUIET_RECAL_ENABLED and state == "NSW" and lden_source == "transfer":
        ci_db = min(ci_db, 10.0)

    # Everything above derives the interval from the SoundPLAN corpus, which is
    # itself a model. That is how the interval came to look confident exactly
    # where the model is worst: Victoria has the largest SoundPLAN sample so it
    # was never flagged, while against real noise loggers it reads +9.4 dB. A
    # ±4 dB interval around a 9.4 dB error does not contain the answer, and it
    # shipped with low_confidence False. Floor the interval at the measured
    # error for the state, and let a material measured bias set the flag.
    from property_scores.noise import measured_validation as _mv
    measured = _mv.for_state(state)
    if measured:
        ci_db, low_confidence, confidence_note = _apply_measured_disclosure(
            state, measured, ci_db, low_confidence, confidence_note,
            state_note_from_transfer)
    elif state:
        measured = {"instrument_points": 0, "corpus": _mv.CORPUS,
                    "as_at": _mv.AS_AT, "note": _mv.unvalidated_note(state)}

    motor_roads = [r for r in roads if r[0] not in ("footway", "path", "steps", "cycleway", "pedestrian", "track")]

    result = {
        "score": score,
        "estimated_db": round(ml_lden, 1),
        "disclaimer": "Modelled estimate based on road/rail/aircraft data. Not a professional noise assessment. Actual noise varies with traffic, weather, and time of day.",
        "confidence_range_db": round(ci_db, 1),
        "estimated_db_low": round(max(ml_lden - ci_db, AMBIENT_DB), 1),
        "estimated_db_high": round(ml_lden + ci_db, 1),
        "leq_db": round(leq_24h, 1),
        "lden_db": round(ml_lden, 1),
        "physics_lden_db": round(physics_lden, 1),
        "lden_source": lden_source,
        "low_confidence": low_confidence,
        "confidence_note": confidence_note,
        # What this model actually scored against instruments in this state.
        # Published rather than kept internal: a reader who knows the direction
        # of the error can act on it, and every other confidence signal here is
        # derived from a modelled corpus. None where no state resolved.
        "measured_validation": measured,
        "leq_day_db": round(leq_day_val, 1),
        "leq_night_db": round(leq_night_val, 1),
        "label": label,
        "state": state,
        "road_count": len(motor_roads),
        "aadt_segments": len(aadt_segments),
        "nfdh_stations": len(nfdh_stations),
        "roads_with_speed_limit": roads_with_speed,
        "road_db": round(road_db, 1),
        # EVERY measured-traffic publisher that fed this point's level, not just
        # whichever happened to be loudest. `dominant_road` is only the top
        # source, so crediting from it under-credits: on a Brisbane CBD sample,
        # 8 of 9 points had a measured counter contributing while 7 of those had
        # dominant_road.source == "overture". Attribution has to follow use.
        "measured_traffic_sources": sorted(
            {d["source"] for _, d in aadt_levels if d.get("source")}),
    }

    # Aircraft not assessed (no licensed civilian contour here: SA/TAS/ACT/NT,
    # since 2026-10-22 the Sydney Kingsford Smith box, since 2026-11-30 WA). The level above
    # then carries no aircraft term at all, which must not read as "no aircraft
    # noise". Flag it and say so in the note, appending to any existing note.
    # Deliberately no zone detail: there is none to give. Shape change is
    # flushed from the result cache by the "air2"/"air3" token in _CONFIG_SIG.
    if aircraft.get("assessment") == "not_assessed":
        result["aircraft_assessment"] = "not_assessed"
        if exclude_aircraft:
            _air_note = (_AIRCRAFT_EXCLUDED_ESTIMATED_NOTE if _aa_estimate
                         else _AIRCRAFT_EXCLUDED_NOTE)
        else:
            _air_note = (_AIRCRAFT_ESTIMATED_NOTE if _aa_estimate
                         else _AIRCRAFT_NOT_ASSESSED_NOTE)
        if exclude_aircraft:
            result["aircraft_excluded"] = True
        result["confidence_note"] = (f"{confidence_note} {_air_note}"
                                     if confidence_note else _air_note)
    elif _aa_estimate:
        # Outside every official contour (no_overlay): say where the aircraft
        # part of the level came from.
        _air_note = _AIRCRAFT_ESTIMATED_OUTSIDE_NOTE
        result["confidence_note"] = (f"{confidence_note} {_air_note}"
                                     if confidence_note else _air_note)

    if transfer_raw is not None:
        result["transfer_raw"] = transfer_raw

    if rail_db > 0:
        result["rail_db"] = round(rail_db, 1)
    if nearest_tram_m is not None:
        result["nearest_tram_m"] = round(nearest_tram_m, 0)
    if nearest_train_m is not None:
        result["nearest_train_m"] = round(nearest_train_m, 0)

    if gtfs_found:
        result["rail_source"] = "gtfs"
    if top_roads:
        result["dominant_road"] = top_roads[0][1]
    if top_rails:
        result["dominant_rail"] = top_rails[0][1]
    # dominant_source = the loudest of road / rail / aircraft, not always the road,
    # rendered as a human-friendly label (never a bare class or numeric station id).
    _dom = []
    if top_roads and road_db > 0:
        # Compare in one acoustic domain: road_db is a CRTN L10 level (~3 dB above
        # its Leq); rail_db / aircraft_db are Leq. Subtract L10_TO_LEQ_DB so a road
        # doesn't out-rank a louder aircraft/rail purely from the L10-vs-Leq gap.
        _dom.append((road_db - L10_TO_LEQ_DB, _road_label(top_roads[0][1])))
    if top_rails and rail_db > 0:
        _dom.append((rail_db, _RAIL_TYPE_LABEL.get(top_rails[0][1].get("type"), "railway")))
    if aircraft_db > 0:
        _dom.append((aircraft_db, "aircraft"))
    result["dominant_source"] = max(_dom, key=lambda x: x[0])[1] if _dom else None
    if building_screening_total > 0:
        result["max_building_screening_db"] = round(building_screening_total, 1)
    if terrain_screening > 0:
        result["terrain_screening_db"] = round(terrain_screening, 1)

    # Facade analysis: per-sector Lden
    facade = _facade_lden(_all_directional_sources, aircraft_db,
                          _aa_periods if _aa_estimate else None)
    if facade:
        result.update(facade)

    # Aircraft noise overlay
    if aircraft["zone_code"]:
        result["aircraft"] = {
            "zone_code": aircraft["zone_code"],
            "anef_min": aircraft["anef_min"],
            "anef_max": aircraft["anef_max"],
            "penalty_db": aircraft["penalty_db"],
            "impact": aircraft["impact"],
            "airport_type": aircraft["airport_type"],
            "lga": aircraft["lga"],
        }
        # The compact copy names its dataset only for the Sydney 2045 bands
        # (reachable only under syd_anef_2045), so the consumer can attach
        # SACL's credit and disclaimer; every other copy keeps its shape.
        if aircraft.get("source") == "syd_anef_2045":
            result["aircraft"]["source"] = "syd_anef_2045"
        result["aircraft_db"] = round(aircraft_db, 1)
    elif _aa_estimate:
        result["aircraft_db"] = round(aircraft_db, 1)
        result["aircraft_estimate"] = _aa_estimate
    if _aa_block is not None:
        result["aircraft_activity"] = _aa_block

    # Ocean proximity (informational, does not affect score)
    try:
        from property_scores.common.overture import water_near
        ocean_classes = {"ocean", "sea", "bay"}
        ocean_hits = [w for w in water_near(db, lat, lng, radius_m=2000,
                                            legacy_distance=True)
                      if w[0] in ocean_classes]
        if ocean_hits:
            nearest_ocean = ocean_hits[0][2]
            result["ocean_proximity_m"] = round(nearest_ocean)
            if nearest_ocean < 200:
                result["ocean_noise"] = "Surf noise likely dominant"
            elif nearest_ocean < 500:
                result["ocean_noise"] = "Surf noise audible"
            elif nearest_ocean < 1000:
                result["ocean_noise"] = "Surf noise faint"
    except Exception:
        pass

    _cache_put(_CACHE_DB, _ck, result)
    return result


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Compute multi-source noise score")
    parser.add_argument("--lat", type=float, required=True)
    parser.add_argument("--lng", type=float, required=True)
    parser.add_argument("--radius", type=int, default=500)
    parser.add_argument("--source", type=str, default=None)
    args = parser.parse_args()

    result = noise_score(args.lat, args.lng, args.radius, source=args.source)
    print(f"Noise Score: {result['score']}/100 ({result['label']}) — {result.get('state', '?')}")
    print(f"Lden: {result['lden_db']} dB | Leq24h: {result['leq_db']} dB | Day: {result['leq_day_db']} | Night: {result['leq_night_db']}")
    print(f"Road: {result['road_db']} dB (L10)", end="")
    if result.get("rail_db"):
        print(f" | Rail: {result['rail_db']} dB", end="")
    if result.get("aircraft_db"):
        print(f" | Aircraft: {result['aircraft_db']} dB", end="")
    print(f"\nAADT: {result['aadt_segments']} state road authority + {result['nfdh_stations']} NFDH | Overture roads: {result['road_count']}")
    if result.get("dominant_road"):
        d = result["dominant_road"]
        src = d.get("road_name", d.get("class", "?"))
        print(f"Dominant: {src} @ {d['distance_m']}m, AADT={d.get('aadt', d.get('aadt_est', '?'))}, {d['db']} dB")
    if result.get("aircraft"):
        a = result["aircraft"]
        print(f"Aircraft: {a['zone_code']} (ANEF {a['anef_min']}"
              + (f"-{a['anef_max']}" if a['anef_max'] else "+")
              + f") +{a['penalty_db']} dB — {a['impact']}")
