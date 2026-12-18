"""Local flood overlay source: the feature layer library baked by the da_leads
tiles pipeline (one DuckDB shard per source, indexed by manifest.json).

Why: the flood score used to query live state ArcGIS services while the
customer-visible hazards block was served from this library — two sources
that could (and did) contradict each other in one API response (Rocklea:
official 1% AEP polygon under hazards.flood, official_layer "none" in the
score). Reading the SAME library makes disagreement structurally impossible
and drops the flaky live-service dependency for covered states.

Whitelist discipline: only sources whose severity semantics were verified
feed the score. Council "Flood Assessment Area" / development-constraint
trigger layers stay visible in the hazards block but do not move the number.

Trust classes: 'full' states (statewide statutory overlays) may vouch a
clean no-hit; 'hit_only' states have partial library coverage, so a miss
says nothing and the satellite/terrain evidence carries the estimate.
"""
from __future__ import annotations

import json
import logging
import os
import time
from threading import Lock

from property_scores.common import model_version
from property_scores.flood.shards import (ManifestError, ShardReader,
                                          has_shard_layout, load_manifest,
                                          manifest_stamp, missing_index_error,
                                          missing_shard_returned,
                                          resolve_manifest_path, select_sources)

log = logging.getLogger(__name__)

# The single-file library predates the shards. Production deleted its copy on
# 2026-12-17; it is read only where there is no shard layout at all (dev boxes,
# test fixtures), never as a fallback for a sharded library that lost its index.
FEATURES_DB = os.environ.get("FEATURES_DB", "/data/features/features.duckdb")
FEATURES_MANIFEST = os.environ.get("FEATURES_MANIFEST", "/data/features/manifest.json")

# The feature categories the two score paths below query. Named once because
# the score stamp (score_shards_token) must follow exactly the shards check()
# and check_bushfire() read; a second hand-kept list would drift from them.
_FLOOD_CATEGORY = "flood"
_BUSHFIRE_CATEGORY = "bushfire"

_SEVERITY_RANK = {"floodway": 0, "flood": 1, "moderate": 2}

# For each 'full' trust state, the statewide flood sources its clean miss
# rests on (names as _classify scores them): every group must be in the shard
# manifest or check() hands the point to the remote endpoints.
_FLOOD_REQUIRED: dict[str, tuple[tuple[str, ...], ...]] = {
    "vic": (("vic_hazard_flood", "vic_hazard_flood_lsio"), ("vic_hazard_flood_fo",)),
    "act": (("act_hazard_flood",),),
}

# state -> trust class. Absent state = library cannot answer, fall back to
# the remote endpoints.
TRUST: dict[str, str] = {
    "vic": "full",       # statewide VicPlan LSIO/FO/RFO
    "act": "full",       # statewide 1% AEP extent (same dataset as remote)
    "nsw": "hit_only",   # SEPP precinct extents + council mosaic: partial
    "qld": "hit_only",   # Brisbane FAM + council mosaic: partial
    # "wa" is deliberately absent. The only WA flood source held is the DWER
    # floodplain mapping (DWER-014/020, wa_hazard_flood), whose licence does
    # not allow commercial use or onward supply, so it must not move a score.
    # score.ENDPOINTS has no WA entry either, so nothing is queried remotely:
    # WA is scored on terrain, water record and rainfall, and the payload says
    # the official mapping was not assessed (tests/test_wa_flood_not_assessed.py).
}

# NSW statewide SEPP layer: category -> severity. PMF is far beyond the 1%
# AEP standard, so it must not read as a hard flood hit.
_NSW_CATEGORY_KIND = {
    "Flood Planning Area": "flood",
    "1 in 100 AEP Flood Extent": "flood",
    "Probable Maximum Flood Line": "moderate",
    "Flood Prone and Major Creeks Land": "moderate",
}

# Not flood controls at all, so the row is display-only (no hit, no zone).
# BOTH model versions (Bo, 2026-12-18; v1 since the customer notice): the
# default ("moderate") read them as an official flood hit, a wrong value.
#   Transitional Land                SEPP (Precincts - Western Parkland City)
#                                    2021 s 3.2: growth-centre land not yet
#                                    fully planned
#   Cultural Heritage Landscape Area SEPP (Precincts - Central River City) 2021
#                                    Part 3.7 s 3.32: Rouse Hill House setting
_NSW_NOT_FLOOD = frozenset({"Transitional Land", "Cultural Heritage Landscape Area"})

# Score model v2 only (Bo, 2026-12-18); v1 keeps the table and default above.
#   Area 1                           Forbes LEP 2013 cl 7.9 (Amendment 14 renamed
#                                    "Area A"): high flood risk land where no
#                                    dwelling may be built. "flood", the 1% AEP /
#                                    FPA class, not floodway: the map is a
#                                    subdivision control, not a hydraulic
#                                    floodway, and every Area 1 point found also
#                                    sits in a Flood Planning Area polygon.
# Other categories (e.g. "Land Identified in Section 3.27") are unchanged.
_NSW_CATEGORY_KIND_V2: dict[str, str] = {
    "Area 1": "flood",
}


# --- reg-09: graded flood hazard (ARR/AIDR combined depth x velocity) -------
# Council flood studies classify the 1% AEP floodplain into H1..H6 by combined
# depth x velocity hazard, not a single binary "in the flood zone". H1 is
# shallow/slow nuisance water; H6 is life-threatening to people and all
# building types. Baking that class lets the score separate a 0.1 m ponding
# hit from a 2 m floodway hit instead of flagging both the same (the Skirving
# St over-report class). Dormant until the da_leads library is re-baked with a
# hazard class in props; existing extent-only sources are untouched.
_HAZARD_CLASS_KIND = {
    "H1": "moderate",   # generally safe for people, vehicles and buildings
    "H2": "flood",      # unsafe for small vehicles
    "H3": "flood",      # unsafe for vehicles, children and the elderly
    "H4": "floodway",   # unsafe for people and vehicles
    "H5": "floodway",   # unsafe for vehicles and people; buildings vulnerable
    "H6": "floodway",   # unsafe for all; all building types vulnerable
}
_HAZARD_CLASS_DESC = {
    "H1": "H1 - shallow/slow, generally safe",
    "H2": "H2 - unsafe for small vehicles",
    "H3": "H3 - unsafe for vehicles, children, elderly",
    "H4": "H4 - unsafe for people and vehicles",
    "H5": "H5 - dangerous; buildings vulnerable",
    "H6": "H6 - extreme; all buildings vulnerable",
}
# Coarse low/medium/high hazard maps (councils that publish 3 classes, not 6).
_COARSE_HAZARD = {"low": "H1", "medium": "H3", "med": "H3", "high": "H5"}
_RESTRICTED_GRADED_HAZARD_SOURCES = {
    "nsw_hazard_flood_newcastle",
    "nsw_newcastle_flood_hazard",
}

def _is_graded_hazard_source(source: str) -> bool:
    # Only the generic contract is accepted here. Newcastle's production ID
    # is intentionally excluded: its source terms do not permit commercial
    # redistribution, so it must not influence the commercial score payload.
    return (source not in _RESTRICTED_GRADED_HAZARD_SOURCES
            and source.endswith("_flood_hazard"))


def _hazard_class(props: dict) -> str | None:
    """Normalise a baked hazard attribute to H1..H6, else None.

    Accepts the encodings councils actually publish: an explicit H-class
    ('H3'/'h3'), an ARR gridcode 1..6, or a coarse low/medium/high band.
    Reads a normalised `hazard_class` first (set at bake time), then falls
    back to raw source fields so the classifier is robust to bake naming."""
    raw = props.get("hazard_class")
    if raw is None:
        # 'severity' is the da_leads bake canonical key the Newcastle Hazard
        # field (1..6) maps onto via states.yaml `fields: {severity: Hazard}`.
        for key in ("severity", "gridcode", "HAZARD", "Hazard", "hazard",
                    "OVL2_DESC", "class", "category", "desc"):
            if props.get(key) not in (None, ""):
                raw = props[key]
                break
    if raw is None:
        return None
    s = str(raw).strip().lower()
    if s.startswith("h") and s[1:2].isdigit():
        return f"H{s[1]}" if s[1] in "123456" else None
    if s in ("1", "2", "3", "4", "5", "6"):
        return f"H{s}"
    for word, hcls in _COARSE_HAZARD.items():
        if word in s:
            return hcls
    return None


# --- score model v2: council / statutory layers with verified semantics ------
# Gated on model_version.at_least("v2"): v1 (Foundit's pinned model) never
# sees these. Every entry is (a) on the da_leads hazard geometry allowlist
# (web/property_intel_routes._HAZARD_GEOMETRY_SOURCES, item-level CC BY from
# the 2026-08-04/05 rights audit) AND (b) checked against the publisher's own
# record for what the polygon means. Mapping follows the existing scale:
# a 1% AEP extent or flood planning area is "flood" (same as NSW EPI "Flood
# Planning Area" and VIC LSIO); overland-flow planning areas and statutory
# inundation areas that publish no severity are "moderate" (same as the
# remote VIC SBO entry). Matching is on the exact baked category string, so a
# re-bake that renames a category drops out of the score instead of being
# guessed at.
#
# Deliberately NOT here (still display-only), with the reason:
#   nsw_hazard_flood_ses          content is the Hornsby FRMSP depth extent
#                                 (SES dataset licence "3rd"), not the Northern
#                                 Lakes study the audit cleared; rights finding
#   qld_hazard_flood_gold_coast   "Flood assessment required": a code trigger
#                                 with no published extent definition
#   qld_hazard_flood_logan_city   "Flood assessment area": TLPI trigger area
#   qld_hazard_flood_redland_city CC BY-SA 4.0; a score derived from it is a
#                                 share-alike question for Bo, not a mapping
#   qld_hazard_flood_floodplain   SPP floodplain assessment overlay: whole
#                                 sub-basins (Phase 1/2/3), not an extent
#   qld QFMP basin extents        not yet rights-audited
#   nsw_hazard_flood_georges_river 1% AEP extent, but the baked multipolygon
#                                 is self-intersecting: point-in-polygon on it
#                                 disagrees with ST_MakeValid on 14 of 42 hits
#                                 (2026-11-05 G-NAF sample). Repair at ingest
#                                 first, then add it here as "flood".
_V2_KRG_MAINSTREAM = {
    "Lovers Jump Creek - Mainstream Flow", "Blackbutt Creek - Mainstream Flow",
    "Middle Harbour South - Mainstream Flow",
    "Middle Harbour North - Mainstream Flow",
}
_V2_KRG_OVERLAND = {
    "Lovers Jump Creek - Overland FPA", "Blackbutt Creek - Overland FPA",
    "Middle Harbour South - Overland FPA", "Middle Harbour North - Overland FPA",
}
# source -> {baked category: (kind, label)}
_V2_COUNCIL_LAYERS: dict[str, dict[str, tuple[str, str]]] = {
    # Ku-ring-gai Hydrology service: council FAQ defines the FPA as the 1% AEP
    # flood plus 500 mm freeboard (mainstream) / 300 mm (overland flow).
    "nsw_hazard_flood_ku_ring_gai": {
        **{c: ("flood", f"Ku-ring-gai mainstream flood planning area "
                        f"({c.split(' - ')[0]})") for c in _V2_KRG_MAINSTREAM},
        **{c: ("moderate", f"Ku-ring-gai overland flow flood planning area "
                           f"({c.split(' - ')[0]})") for c in _V2_KRG_OVERLAND},
    },
    # SES record hawkesbury-frmsp2025-flood-planning-area (cc-by): the
    # harvester labels it "1% AEP Flood Extent"; the dataset is the FRMSP 2025
    # Flood Planning Area.
    "nsw_hazard_flood_hawkesbury": {
        "1% AEP Flood Extent": ("flood", "Hawkesbury flood planning area "
                                         "(FRMSP 2025, 1% AEP)"),
    },
    # SES record design_flood_extents (cc-by), file 1AEP_Extent.
    "nsw_hazard_flood_campbelltown": {
        "1% AEP flood extent": ("flood", "Campbelltown 1% AEP flood extent"),
    },
    # SCC Planning Scheme 2014 Flood Hazard Overlay "Flooding and Inundation
    # Area": modelled DFE / storm-tide inundation, and the publisher says it
    # "does not specify a level of hazard" -> moderate, never flood.
    "qld_hazard_flood_sunshine_coast": {
        "Land Subject to Flood Hazard Overlay": (
            "moderate", "Sunshine Coast flooding and inundation area"),
    },
}

# VIC Special Building Overlay (overland flow), the same "moderate" the remote
# ENDPOINTS entry has always used. NOT version-gated since 2026-12-03: Foundit
# (pinned to v1) reported SBO addresses scored as a clean statewide check, and
# the fix applies the v2 SBO behaviour to v1 too (SBO only; the other v2 flood
# and BAL changes stay gated). See _vic_sbo_supplement for where it is read.
_VIC_SBO_KIND = "moderate"
_VIC_SBO_LABEL = "SBO - Special Building Overlay"


def _classify_v2(source: str, props: dict) -> tuple[str, str] | None:
    layer = _V2_COUNCIL_LAYERS.get(source)
    if layer is None:
        return None
    cat = str(props.get("category") or "").strip()
    return layer.get(cat) or layer.get("*")


def _classify(source: str, props: dict) -> tuple[str, str] | None:
    """(severity_kind, label) for a whitelisted source hit, else None."""
    if source == _VIC_SBO_SOURCE:
        # A dedicated SBO flood shard, should da_leads ever bake one.
        return _VIC_SBO_KIND, _VIC_SBO_LABEL
    if model_version.at_least("v2"):
        v2 = _classify_v2(source, props)
        if v2 is not None:
            return v2
    # reg-09: graded hazard sources (suffix _flood_hazard) carry an H-class
    # that drives severity; a coarse-extent hit on the same council is
    # superseded by the graded read where present.
    if _is_graded_hazard_source(source):
        hcls = _hazard_class(props)
        if hcls is None:
            return None  # hazard source but unclassifiable value: don't move the number
        return _HAZARD_CLASS_KIND[hcls], _HAZARD_CLASS_DESC[hcls]
    if source in ("vic_hazard_flood", "vic_hazard_flood_lsio"):
        return "flood", props.get("category") or "LSIO - Land Subject to Inundation Overlay"
    if source == "vic_hazard_flood_fo":
        return "floodway", props.get("category") or "FO/RFO - Floodway Overlay"
    if source == "act_hazard_flood":
        return "flood", "1% AEP Flood Extent (ACT)"
    if source == "qld_hazard_flood_brisbane_fam":
        return "flood", props.get("category") or "Brisbane 1% AEP flood (FAM)"
    if source == "nsw_hazard_flood":
        cat = (props.get("category") or "").strip()
        if cat in _NSW_NOT_FLOOD:
            return None  # not a flood control: visible, not score-bearing
        if model_version.at_least("v2") and cat in _NSW_CATEGORY_KIND_V2:
            kind = _NSW_CATEGORY_KIND_V2[cat]
        else:
            kind = _NSW_CATEGORY_KIND.get(cat, "moderate")
        return kind, cat or "NSW SEPP flood extent"
    return None


_conn = None
_conn_ino: int | None = None
_conn_lock = Lock()


def _get_conn():
    """A per-call CURSOR off one shared read-only DuckDB handle.

    The base handle is reopened when the bake swaps the file (the atomic rename
    changes the inode; a held handle would pin the old file).

    The cursor matters. A single DuckDB connection is not safe to drive from
    several threads at once, and this module is called from exactly that: the
    /scores batch path scores flood and bushfire in parallel, and both land
    here. Sharing the raw handle produced

        _duckdb.InternalException: Attempted to dereference unique_ptr
        that is NULL!

    which check() catches and turns into "the library cannot answer", so the
    flood score silently fell back off the official overlay. Measured against
    production on 2026-07-25 at 100 Sherwood Road Rocklea, a flood-plain
    address: serial calls returned 35 "High Risk" with the overlay hit every
    time, while at concurrency 4 two of eight and at concurrency 8 four of
    sixteen came back 60 "Moderate Risk" with official_layer
    checked_partial_coverage and no zones. Wrong, in the reassuring direction,
    on the score that matters most, and then cached for 90 days downstream.

    Separate cursors off one database instance are the supported multi-thread
    pattern, and every query here is read-only, so they cannot collide on
    catalog state. This mirrors common/overture.get_db(), which already
    documents the same reasoning; this module never picked it up.
    """
    global _conn, _conn_ino
    try:
        ino = os.stat(FEATURES_DB).st_ino
    except OSError:
        return None
    with _conn_lock:
        if _conn is None or ino != _conn_ino:
            if _conn is not None:
                try:
                    _conn.close()
                except Exception:
                    pass
                _conn = None
            try:
                import duckdb

                c = duckdb.connect(FEATURES_DB, read_only=True)
                c.execute("LOAD spatial")
                _conn, _conn_ino = c, ino
            except Exception:
                log.warning("local flood overlay library unavailable", exc_info=True)
                return None
        try:
            return _conn.cursor()
        except Exception:
            log.warning("local flood overlay cursor unavailable", exc_info=True)
            return None


# An unusable index (manifest damaged, or both copies gone) sends the callers
# to the remote endpoints. Those are not a full substitute: the council flood
# layers of QLD and NSW have none, and some bushfire services no longer match
# the library (bushfire.score._REMOTE_STANDS_IN). Those scores are withheld. So
# it is an error in the log. It is hit on every lookup while it lasts, hence
# one line per distinct problem per interval and process.
_INDEX_ERROR_REPEAT_S = 300.0
_index_error_lock = Lock()
_index_error_logged: tuple[str, float] | None = None


def _log_index_error(exc: ManifestError) -> None:
    global _index_error_logged
    message, now = str(exc), time.monotonic()
    with _index_error_lock:
        last = _index_error_logged
        if (last is not None and last[0] == message
                and now - last[1] < _INDEX_ERROR_REPEAT_S):
            return
        _index_error_logged = (message, now)
    log.error("feature layer index unusable, flood and bushfire scores are on "
              "the remote endpoints; QLD flood has no remote endpoint, NSW "
              "council flood layers have none either, and scores the remote "
              "endpoints cannot stand in for are withheld: %s", message)


_reader_lock = Lock()
_reader: ShardReader | None = None


def _get_reader() -> ShardReader | None:
    """The shard reader, or None where there is no shard layout to read.

    None sends the caller to the single-file library. A sharded library that
    lost both copies of its index is not that case: it gets a reader, whose
    first use raises ManifestError, and the caller goes remote."""
    global _reader
    if (resolve_manifest_path(FEATURES_MANIFEST) is None
            and not has_shard_layout(FEATURES_MANIFEST)):
        return None
    with _reader_lock:
        if _reader is None or _reader.manifest_path != FEATURES_MANIFEST:
            if _reader is not None:
                try:
                    _reader.close()
                except Exception:
                    pass
            _reader = ShardReader(FEATURES_MANIFEST,
                                  select=score_bearing_shards)
        return _reader


def _unlisted_flood(manifest: dict, st: str) -> list[str]:
    """Shard files of this state's flood layers that last-good does not list.

    No index describes them, so this goes by da_leads' source names: every
    flood layer is <state>_hazard_flood*, or <state>_*_flood_hazard when graded.
    """
    return [name for name in manifest.get("unlisted") or ()
            if name.startswith(f"{st}_hazard_flood")
            or (name.startswith(f"{st}_") and name.endswith("_flood_hazard"))]


def _manifest_answers(reader: ShardReader, category: str, st: str,
                      required: tuple[tuple[str, ...], ...] | None = None) -> bool:
    """Whether the shard manifest holds this state's layer for ``category``.

    A shard query over sources that are not there returns no rows, which the
    score paths read as "outside every overlay": for a 'full' trust state a
    clean miss, so one rebuild that dropped a state's shard would silently
    score the whole state as outside the official zone (bushfire: score at
    its floor, v2 BAL shown as BAL-LOW). Without the state's own shard the
    library cannot answer and the caller must fall back to the remote
    endpoints, exactly as for a state it has no trust class for.

    ``required`` lists groups of source names; each group needs one of its
    names present (VIC flood: LSIO under either name, and FO). It is set
    where a clean miss is vouched for (a 'full' trust state), because losing
    one of several statewide layers leaves the rest answering "outside" for
    every address only the lost layer covers. Without it any shard of the
    category for the state counts, but only while none is lost, because the
    state's other council shards would answer "outside" for the addresses only
    the lost one covers. Lost is a file that is gone under last-good
    ("missing"), one that does not open ("unreadable"), or one last-good does
    not list yet (_unlisted_flood). Any lost shard of the category counts,
    display-only ones included, rather than a hand-kept list of the ones that
    score. The national 'au' layers that select_sources admits with every
    state never count.
    """
    with reader.lock:
        manifest = reader.manifest() or {}

    def of_this_state(group: str) -> set[str]:
        return {
            name for name, entry in (manifest.get(group) or {}).items()
            if isinstance(entry, dict)
            and str(entry.get("category", "")).lower() == category
            and str(entry.get("state", "")).lower() == st
        }

    present = of_this_state("sources")
    if required is None:
        return bool(present) and not (
            of_this_state("missing") or of_this_state("unreadable")
            or _unlisted_flood(manifest, st))
    return all(present & set(group) for group in required)


def check(state: str, lat: float, lng: float) -> dict | None:
    """Query the library for whitelisted flood overlay hits at a point.

    Returns {"worst": kind|None, "hit_zones": [labels], "trust": class}
    or None when the library cannot answer for this state (caller falls
    back to the remote endpoints)."""
    st = (state or "").lower()
    trust = TRUST.get(st)
    if trust is None:
        return None
    reader = _get_reader()
    if reader is not None:
        try:
            if not _manifest_answers(reader, _FLOOD_CATEGORY, st,
                                     required=_FLOOD_REQUIRED.get(st)):
                log.warning("the library lacks a %s flood shard and cannot "
                            "answer for the state", st)
                return None
            rows = reader.query(
                "source, props",
                f"state = ? AND category = '{_FLOOD_CATEGORY}' "
                "AND ST_Contains(geom, ST_Point(?, ?))",
                [st, float(lng), float(lat)],
                categories=[_FLOOD_CATEGORY],
                states=[st],
            )
        except ManifestError as exc:
            _log_index_error(exc)
            return None
        except Exception:
            log.warning("sharded flood overlay query failed", exc_info=True)
            return None
    else:
        conn = _get_conn()
        if conn is None:
            return None
        try:
            rows = conn.execute(
                "SELECT source, props FROM features "
                f"WHERE state = ? AND category = '{_FLOOD_CATEGORY}' "
                "AND ST_Contains(geom, ST_Point(?, ?))",
                [st, float(lng), float(lat)],
            ).fetchall()
        except Exception:
            log.warning("local flood overlay query failed", exc_info=True)
            return None

    worst: str | None = None
    labels: list[str] = []
    hazard: dict | None = None  # reg-09: worst graded H-class hit + provenance
    for source, props_raw in rows:
        try:
            props = json.loads(props_raw) if isinstance(props_raw, str) else (props_raw or {})
        except (json.JSONDecodeError, TypeError):
            props = {}
        classified = _classify(source, props)
        if classified is None:
            continue  # visible in the hazards block, not score-bearing
        kind, label = classified
        if label not in labels:
            labels.append(label)
        if worst is None or _SEVERITY_RANK[kind] < _SEVERITY_RANK[worst]:
            worst = kind
        # capture the most severe graded hazard, with provenance for the report
        if _is_graded_hazard_source(source):
            hcls = _hazard_class(props)
            if hcls is not None and (hazard is None or hcls > hazard["hazard_class"]):
                hazard = {
                    "hazard_class": hcls,
                    "description": _HAZARD_CLASS_DESC[hcls],
                    "source": props.get("study") or source,
                    "aep": props.get("aep") or "1% AEP",
                    "year": props.get("year"),
                    "licence": props.get("licence"),
                }
    result = {"worst": worst, "hit_zones": labels, "trust": trust}
    if hazard is not None:
        result["hazard"] = hazard
    if st == "vic":
        # Both model versions (2026-12-03): see _VIC_SBO_KIND.
        _vic_sbo_supplement(result, reader, rows, lat, lng)
    return result


_VIC_SBO_SOURCE = "vic_hazard_flood_sbo"
# The statewide Vicmap Planning overlay layer da_leads already bakes
# (tiles/refresh/manifest.py, source vic_plan_overlay, category "overlay",
# ~40 overlay families). Its SBO rows are the same VicPlan polygons layer 16
# serves, and they are what the customer sees under planning.overlay, so
# reading them here keeps the score and the response on one source.
_VIC_PLAN_OVERLAY_SOURCE = "vic_plan_overlay"
_VIC_PLAN_OVERLAY_CATEGORY = "overlay"
_SBO_WARNING = "Could not reach VicPlan SBO (layer 16)"
_SBO_SKIPPED = "VicPlan SBO (layer 16) not checked: recent failures, retrying shortly"
# (connect, read) seconds. A VIC lookup must not hang on VicPlan: the remote
# path's 10 s TIMEOUT is too long for a call made on every VIC address.
_SBO_TIMEOUT = (3.0, 3.5)
# Process-local circuit breaker: after this many consecutive failures, skip the
# call for _SBO_OPEN_S seconds (the answer is then reported as incomplete, not
# clean). Bounds the cost of a VicPlan outage to one short window per worker.
_SBO_FAILS_TO_OPEN = 3
_SBO_OPEN_S = 300.0
_sbo_lock = Lock()
_sbo_state = {"fails": 0, "open_until": 0.0}


def _sbo_breaker_open(now: float) -> bool:
    with _sbo_lock:
        return now < _sbo_state["open_until"]


def _sbo_record(ok: bool, now: float) -> None:
    with _sbo_lock:
        if ok:
            _sbo_state["fails"] = 0
            return
        _sbo_state["fails"] += 1
        if _sbo_state["fails"] >= _SBO_FAILS_TO_OPEN:
            _sbo_state["open_until"] = now + _SBO_OPEN_S
            _sbo_state["fails"] = 0


def _is_sbo_overlay(props: dict) -> bool:
    """A vic_plan_overlay row of the Special Building Overlay family.

    The bake carries Vicmap's scheme_code as `scheme` ("SBO" for SBO, SBO1,
    SBO2 ...). Exact match, never a substring: "SBO" must not match a future
    family whose code merely contains it. A row without `scheme` falls back to
    the code's alphabetic prefix, the rule da_leads risk_flags.overlay_scheme
    uses for the same rows.
    """
    scheme = str(props.get("scheme") or "").strip().upper()
    if scheme:
        return scheme == "SBO"
    code = str(props.get("code") or "").strip().upper()
    prefix = code.rstrip("0123456789")
    return prefix == "SBO"


def _vic_sbo_from_overlay_library(reader, lat: float, lng: float) -> bool | None:
    """SBO at the point from the baked vic_plan_overlay shard.

    True/False when the shard is in the manifest and the query ran; None when
    it is absent or the query failed (the caller then asks VicPlan). One
    spatial predicate only, no props filter in SQL: the RTREE scan stays a
    point lookup (shards.select_sources note) and the family filter runs here.
    """
    if reader is None:
        return None
    try:
        with reader.lock:
            manifest = reader.manifest() or {}
        entry = (manifest.get("sources") or {}).get(_VIC_PLAN_OVERLAY_SOURCE)
        if not (isinstance(entry, dict)
                and str(entry.get("category", "")).lower() == _VIC_PLAN_OVERLAY_CATEGORY
                and str(entry.get("state", "")).lower() == "vic"):
            return None
        rows = reader.query(
            "props", "ST_Contains(geom, ST_Point(?, ?))",
            [float(lng), float(lat)],
            sources=[_VIC_PLAN_OVERLAY_SOURCE],
        )
    except Exception:
        log.warning("vic_plan_overlay SBO query failed; VicPlan fallback",
                    exc_info=True)
        return None
    for (props_raw,) in rows:
        try:
            props = (json.loads(props_raw) if isinstance(props_raw, str)
                     else (props_raw or {}))
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(props, dict) and _is_sbo_overlay(props):
            return True
    return False


def _vic_sbo_supplement(result: dict, reader, rows, lat: float, lng: float) -> None:
    """Close the SBO gap in the VIC flood library, in place (v1 and v2).

    VIC is a 'full' trust state, so a library miss is scored as a statewide
    statutory clean check (90). But the flood category has never held the
    Special Building Overlay (da_leads registers LSIO and FO only), so every
    SBO address was "checked clean" and landed at 70-80 Low (2026-11-05
    validation: 16 of 36 SBO addresses Low). The remote path this replaced
    queried SBO as 'moderate'. v2 fixed this on 2026-11-05; v1 since
    2026-12-03 (Foundit report), with the same result.

    Where the answer comes from, in order:
      1. a dedicated vic_hazard_flood_sbo flood shard, if one is ever baked
         (_classify already scored it; nothing to do here);
      2. the vic_plan_overlay shard da_leads already bakes statewide, the
         same rows the customer sees under planning.overlay. A miss there is
         a statewide statutory miss and keeps the clean check;
      3. only if that shard is absent or its query fails: VicPlan layer 16.

    Asked even when the library already hit LSIO/FO: SBO cannot raise the
    severity there, but it is one more mapped zone and the multi-zone penalty
    (-3 per extra zone, same as the pre-2026-07-03 remote path) moves the
    score, e.g. LSIO alone 40 Moderate vs LSIO + SBO 37 High. Skipping would
    change the conclusion, and would make the answer depend on whether SBO
    happens to be baked.

    If VicPlan cannot answer (or the breaker is open), a warning is recorded so
    the consumer does not pin the result, and a miss is no longer a full
    statewide check: trust drops to 'hit_only' rather than vouching a clean 90.
    """
    if any(src == _VIC_SBO_SOURCE for src, _ in rows):
        return
    if reader is not None:
        try:
            # manifest() may close the connection another thread is querying.
            with reader.lock:
                manifest = reader.manifest() or {}
            if _VIC_SBO_SOURCE in (manifest.get("sources") or {}):
                return  # library holds SBO and the point is not in it
        except Exception:
            log.warning("feature manifest unreadable for SBO check", exc_info=True)
    hit = _vic_sbo_from_overlay_library(reader, lat, lng)
    if hit is None:
        from property_scores.flood.score import VIC_PLAN_BASE, _layer_has_features

        now = time.monotonic()
        if _sbo_breaker_open(now):
            hit, warning = None, _SBO_SKIPPED
        else:
            hit = _layer_has_features(f"{VIC_PLAN_BASE}/16", lat, lng,
                                      timeout=_SBO_TIMEOUT)
            _sbo_record(hit is not None, now)
            warning = _SBO_WARNING
        if hit is None:
            result.setdefault("warnings", []).append(warning)
            if result["worst"] is None:
                result["trust"] = "hit_only"
            return
    if hit:
        kind, label = _VIC_SBO_KIND, _VIC_SBO_LABEL
        if label not in result["hit_zones"]:
            result["hit_zones"].append(label)
        if result["worst"] is None or _SEVERITY_RANK[kind] < _SEVERITY_RANK[result["worst"]]:
            result["worst"] = kind


# ---------------------------------------------------------------------------
# Bushfire: same library, same discipline. Six states baked as of
# 2026-07-06 (VIC BMO, QLD QFES BPA 2.56M, NSW BFPL, WA OBRM, SA P&D Code
# overlays, TAS Bushfire-prone Areas Code) — all full-precision direct
# downloads of the same datasets the remote endpoints serve, so severity
# classification below mirrors bushfire.score._check_layer exactly and
# only the basis changes. ACT/NT stay remote/modelled.
# ---------------------------------------------------------------------------

BUSHFIRE_TRUST: dict[str, str] = {
    "vic": "full",   # BMO statewide statutory: a clean miss is meaningful
    "qld": "full",   # QFES BPA statewide (July 2017 official release)
    "nsw": "full",   # Bushfire Prone Land statewide statutory (CC BY 4.0)
    "wa":  "full",   # OBRM Map of Bush Fire Prone Areas statewide
    "sa":  "full",   # Planning & Design Code hazard overlays, all six classes
    "tas": "full",   # Bushfire-prone Areas Code overlay (LIST layer 14)
}

# The one source per state that _classify_bushfire scores. A state's library
# answer exists only while this shard is in the manifest (_manifest_answers).
_BUSHFIRE_SOURCE: dict[str, str] = {st: f"{st}_hazard_bushfire" for st in BUSHFIRE_TRUST}

# Bushfire severities rank on the score module's scale — NOT the flood
# _SEVERITY_RANK above, which ranks flood overlay kinds.
_BUSHFIRE_SEVERITY_RANK = {"extreme": 0, "high": 1, "moderate": 2, "low": 3}

# Mirrors bushfire.score.NSW_CATEGORY_MAP — duplicated (not imported) to
# avoid a load-time import cycle with bushfire.score; these are stable
# statutory categories.
_NSW_BUSHFIRE_CATEGORY = {
    "Vegetation Category 1": "extreme",
    "Vegetation Category 2": "high",
    "Vegetation Category 3": "moderate",
    "Vegetation Buffer": "low",
}

# Official severity ordering per the SA Planning & Design Code: High Risk
# outranks Urban Interface (same ordering as the remote ENDPOINTS list).
_SA_BUSHFIRE_CATEGORY = {
    "High Risk": "high",
    "Urban Interface": "moderate",
    "Medium Risk": "moderate",
    "General Risk": "low",
    "Regional": "low",
    "Outback": "low",
}


def _classify_bushfire(source: str, props: dict) -> tuple[str, str] | None:
    """(severity, label) for a whitelisted bushfire source hit, else None.

    Severity semantics mirror bushfire.score._check_layer per state so a
    local_library basis scores identically to the remote state services."""
    if source == "vic_hazard_bushfire":
        return "high", "Bushfire Management Overlay (BMO)"
    if source == "qld_hazard_bushfire":
        cls = str(props.get("desc") or props.get("category") or "")
        low = cls.lower()
        if "very high" in low:
            sev = "high"
        elif "high" in low or "medium" in low:
            sev = "moderate"
        else:
            sev = "low"
        return sev, cls or "Bushfire Prone Area (QLD QFD 2017)"
    if source == "nsw_hazard_bushfire":
        cat = str(props.get("category") or "")
        return (_NSW_BUSHFIRE_CATEGORY.get(cat, "high"),
                cat or "Bushfire Prone Land")
    if source == "wa_hazard_bushfire":
        return "moderate", "Bush Fire Prone Area (OBRM-023)"
    if source == "sa_hazard_bushfire":
        cat = str(props.get("category") or "")
        label = f"Hazards (Bushfire - {cat})" if cat else "Bushfire hazard overlay"
        return _SA_BUSHFIRE_CATEGORY.get(cat, "moderate"), label
    if source == "tas_hazard_bushfire":
        return "moderate", str(props.get("desc") or "Bushfire-prone areas")
    return None


def check_bushfire(state: str, lat: float, lng: float) -> dict | None:
    """Whitelisted bushfire overlay hits from the local library.

    Returns {"worst": severity|None, "hit_zones": [labels],
    "category": str|None, "trust": class} or None when the library cannot
    answer for this state (caller falls back to the remote endpoints)."""
    st = (state or "").lower()
    trust = BUSHFIRE_TRUST.get(st)
    if trust is None:
        return None
    reader = _get_reader()
    if reader is not None:
        try:
            if not _manifest_answers(reader, _BUSHFIRE_CATEGORY, st,
                                     required=((_BUSHFIRE_SOURCE[st],),)):
                log.warning("no %s bushfire shard (%s) in the manifest; remote fallback",
                            st, _BUSHFIRE_SOURCE[st])
                return None
            rows = reader.query(
                "source, props",
                f"state = ? AND category = '{_BUSHFIRE_CATEGORY}' "
                "AND ST_Contains(geom, ST_Point(?, ?))",
                [st, float(lng), float(lat)],
                categories=[_BUSHFIRE_CATEGORY],
                states=[st],
            )
        except ManifestError as exc:
            _log_index_error(exc)
            return None
        except Exception:
            log.warning("sharded bushfire overlay query failed", exc_info=True)
            return None
    else:
        conn = _get_conn()
        if conn is None:
            return None
        try:
            rows = conn.execute(
                "SELECT source, props FROM features "
                f"WHERE state = ? AND category = '{_BUSHFIRE_CATEGORY}' "
                "AND ST_Contains(geom, ST_Point(?, ?))",
                [st, float(lng), float(lat)],
            ).fetchall()
        except Exception:
            log.warning("local bushfire overlay query failed", exc_info=True)
            return None

    worst: str | None = None
    labels: list[str] = []
    category: str | None = None
    for source, props_raw in rows:
        try:
            props = json.loads(props_raw) if isinstance(props_raw, str) else (props_raw or {})
        except (json.JSONDecodeError, TypeError):
            props = {}
        classified = _classify_bushfire(source, props)
        if classified is None:
            continue  # non-whitelisted: visible in the layers block only
        sev, label = classified
        if label not in labels:
            labels.append(label)
        if worst is None or _BUSHFIRE_SEVERITY_RANK[sev] < _BUSHFIRE_SEVERITY_RANK[worst]:
            worst = sev
            # VIC keeps its historical category (zone code); other states
            # surface the classified label, same as the remote detail.
            if source == "vic_hazard_bushfire":
                category = props.get("code") or "BMO"
            else:
                category = label
    return {"worst": worst, "hit_zones": labels, "category": category, "trust": trust}


# ---------------------------------------------------------------------------
# Score stamp input: which shards these scores read, and which build of each.
# ---------------------------------------------------------------------------

_shards_token_lock = Lock()
# (key, token, the manifest's missing shards: see missing_shard_returned)
_shards_token_cache: tuple[tuple[str, str], str, dict] | None = None


def score_bearing_shards(manifest: dict) -> list[str]:
    """Manifest sources whose rebuild can move a flood or bushfire score.

    Exactly the shard selections check() and check_bushfire() make, over every
    state they will answer for: the same select_sources() call, the same
    category constants, the same TRUST tables. Plus, by name, the two sources
    _vic_sbo_supplement reads outside the flood category: a dedicated SBO
    shard and vic_plan_overlay (its SBO rows set the score in both model
    versions since 2026-12-03, and its presence alone switches the answer
    from a VicPlan call to the library). The vic_plan_overlay term means a
    monthly rebuild of that layer moves the stamp, like any flood layer.

    Coarser than the whitelist in _classify on purpose: a display-only flood
    layer (a council trigger area) is in here even though it cannot move the
    number. Narrowing to _classify would mean a second list of source names
    that has to track _classify by hand, and the failure when it drifts is a
    wrong score cached for a month. The cost of the coarse cut is a wasted
    recompute when a display-only flood or bushfire layer is rebuilt; zoning,
    heritage and every other category stay out.
    """
    names = set(select_sources(manifest, categories=[_FLOOD_CATEGORY],
                               states=list(TRUST)))
    names |= set(select_sources(manifest, categories=[_BUSHFIRE_CATEGORY],
                                states=list(BUSHFIRE_TRUST)))
    for name in (_VIC_SBO_SOURCE, _VIC_PLAN_OVERLAY_SOURCE):
        if name in (manifest.get("sources") or {}):
            names.add(name)
    return sorted(names)


def _manifest_shards_token(manifest: dict) -> str:
    import hashlib

    sources = manifest.get("sources") or {}
    digest = hashlib.blake2s(digest_size=8)
    names = score_bearing_shards(manifest)
    for name in names:
        entry = sources.get(name)
        entry = entry if isinstance(entry, dict) else {}
        # build_id is inode:mtime of the shard file, and build.py only ever
        # replaces a shard by rename, so it moves on every rebuild even when
        # rows and bytes come out identical (a geometry fix that keeps the row
        # count). rows/bytes/file ride along for entries written without one.
        digest.update("{}\t{}\t{}\t{}\t{}\n".format(
            name, entry.get("file", ""), entry.get("rows", ""),
            entry.get("bytes", ""), entry.get("build_id", "")).encode())
    # A flood layer last-good does not list withholds its state. Without this
    # term the token would be the one from before that layer was published.
    for st in TRUST:
        for name in _unlisted_flood(manifest, st):
            digest.update(f"unlisted\t{name}\n".encode())
    return f"{len(names)}:{digest.hexdigest()}"


def score_shards_token() -> str:
    """Stamp term for the local overlay library, as the score paths see it.

    Never raises: the stamp is computed on every /scores response.

      shards:<n>:<hash>  index readable; hash over the score-bearing entries.
                         Read through last-good it is the same token as long as
                         the shards are the same files, so losing manifest.json
                         flushes nothing (shards._reconcile_with_disk)
      unreadable         the index exists but does not parse; check() then
                         cannot answer and scores fall back to the remote path,
                         which is a different scoring state
      absent             no index and nothing to stand in for it, including a
                         sharded library that lost both copies: remote path
      legacy:<ino:mtime:size>
                         no shard layout at all, the scores read the
                         single-file FEATURES_DB (dev boxes)

    Parsed at most once per manifest generation: build.py replaces the
    manifest by rename, so manifest_stamp() (one stat) changes on every ingest,
    and on every switch between manifest.json and last-good. A shard file that
    last-good lists and that reappears moves neither, so it is watched too.
    """
    global _shards_token_cache
    path = FEATURES_MANIFEST
    stat_key = manifest_stamp(path)
    if not stat_key:
        if has_shard_layout(path):
            _log_index_error(missing_index_error(path))
            return "absent"
        try:
            st = os.stat(FEATURES_DB)
            return f"legacy:{st.st_ino}:{int(st.st_mtime)}:{st.st_size}"
        except OSError:
            return "absent"
    key = (path, stat_key)
    with _shards_token_lock:
        cached = _shards_token_cache
    if (cached is not None and cached[0] == key
            and not missing_shard_returned(path, cached[2])):
        return cached[1]
    try:
        manifest = load_manifest(path)
        token = ("absent" if manifest is None
                 else "shards:" + _manifest_shards_token(manifest))
    except ManifestError as exc:
        _log_index_error(exc)
        return "unreadable"  # not cached, see below
    except Exception:
        # Not cached on purpose. A one-off read error (EMFILE, EIO) would
        # otherwise pin this worker to "unreadable" until the next ingest
        # rewrites the manifest, while its ShardReader and every other worker
        # carry on normally: two stamps live at once and cached payloads
        # flap. Re-reading a truly corrupt 28 KB manifest per request is cheap.
        log.warning("feature manifest unreadable for the score stamp",
                    exc_info=True)
        return "unreadable"
    with _shards_token_lock:
        _shards_token_cache = (key, token, (manifest or {}).get("missing") or {})
    return token
