"""
Aircraft noise penalty from national ANEF data.

Three data layers, queried by state:
1. VIC — VicPlan ArcGIS (MAEO/AEO overlays, Melbourne + regional airports)
2. NSW - ePlanning SEPP layer 280 (Western Sydney Airport). Sydney Kingsford
        Smith: the Sydney Airport ANEF 2045 bands (SACL, 2026-11-30), read
        only when the caller passes syd_anef_2045=True. Otherwise a point in
        the Sydney basin with no other hit returns assessment="not_assessed"
        (see _SYD_BBOX).
3. QLD — Brisbane Open Data API (Brisbane + Archerfield airports)
        + Gold Coast City Plan v13 FeatureServer layer 94 (Gold Coast / OOL)
4. WA  — SLIP MapServer layer 77 (Perth Airport SPP 5.1)
5. ALL — Defence ANEF GeoJSON (14 military airfields nationally, via DuckDB)

ANEF → dB mapping (AS2021-2015):
  ANEF 15  ~  52 dB Leq(24h)
  ANEF 20  ~  55 dB Leq(24h) — noticeable
  ANEF 25  ~  60 dB Leq(24h) — significant
  ANEF 30  ~  65 dB Leq(24h) — severe
  ANEF 35  ~  70 dB Leq(24h) — extreme
  ANEF 40  ~  75 dB Leq(24h) — airport vicinity
"""

from __future__ import annotations

import json
import logging
import math
import threading
from functools import lru_cache
from typing import Any

import requests

_session = requests.Session()

from property_scores.common.au_state import detect_state
from property_scores.common.config import data_path

logger = logging.getLogger(__name__)

_TIMEOUT = 10

# ---------------------------------------------------------------------------
# ANEF → penalty mapping
# ---------------------------------------------------------------------------

def _anef_to_penalty(anef_min: int) -> float:
    # ANEF -> dB-over-ambient penalty. The old curve capped at 15 (aircraft_db =
    # AMBIENT_DB 35 + 15 = 50 dB), below typical loud-road Leq, so aircraft could
    # never be named dominant even in the severest zones beside a major airport.
    # Lifted to track AS2021 aircraft Leq: ANEF40 ~74 dB, 35 ~70, 30 ~65, 25 ~60,
    # 20 ~55 (aircraft_db = AMBIENT_DB + penalty).
    if anef_min >= 40:
        return 39.0
    if anef_min >= 35:
        return 35.0
    if anef_min >= 30:
        return 30.0
    if anef_min >= 25:
        return 25.0
    if anef_min >= 20:
        return 20.0
    if anef_min >= 15:
        return 17.0
    return 0.0


def _anef_impact(anef_min: int) -> str:
    if anef_min >= 30:
        return "Severe aircraft noise. Only commercial/industrial recommended."
    if anef_min >= 25:
        return "Significant aircraft noise. Residential not recommended."
    if anef_min >= 20:
        return "Moderate aircraft noise. Acoustic treatment required for dwellings."
    if anef_min >= 15:
        return "Noticeable aircraft noise."
    return "Minimal aircraft noise impact."


# ---------------------------------------------------------------------------
# VIC — VicPlan MAEO/AEO (existing, enhanced)
# ---------------------------------------------------------------------------

_VICPLAN_BASE = (
    "https://plan-gis.mapshare.vic.gov.au/arcgis/rest/services"
    "/Planning/Vicplan_PlanningSchemeOverlays/MapServer"
)

_VIC_ZONE_ANEF = {
    "MAEO1": 25, "MAEO2": 20,
    "AEO1": 25, "AEO2": 20, "AEO": 20,
}


def _query_vic(lat: float, lng: float) -> dict | None:
    for layer in (27, 22):  # MAEO, AEO
        url = f"{_VICPLAN_BASE}/{layer}"
        try:
            resp = _session.get(f"{url}/query", params={
                "geometry": f"{lng},{lat}",
                "geometryType": "esriGeometryPoint",
                "inSR": "4326",
                "spatialRel": "esriSpatialRelIntersects",
                "outFields": "ZONE_CODE,LGA",
                "f": "json",
                "returnGeometry": "false",
            }, timeout=_TIMEOUT)
            if not resp.ok:
                continue
            features = resp.json().get("features", [])
            for feat in features:
                zone = feat["attributes"].get("ZONE_CODE", "")
                anef = _VIC_ZONE_ANEF.get(zone)
                if anef:
                    return {
                        "anef_min": anef,
                        "zone_code": zone,
                        "airfield": "Melbourne Airport" if "MAEO" in zone else "Regional Airport",
                        "source": "vicplan",
                        "lga": feat["attributes"].get("LGA"),
                    }
        except (requests.RequestException, ValueError, KeyError):
            continue
    return None


# ---------------------------------------------------------------------------
# NSW — ePlanning SEPP (Western Sydney Airport)
# ---------------------------------------------------------------------------

_NSW_SEPP_URL = (
    "https://mapprod3.environment.nsw.gov.au/arcgis/rest/services"
    "/ePlanning/Planning_Portal_SEPP/MapServer/280"
)


def _query_nsw(lat: float, lng: float) -> dict | None:
    try:
        resp = _session.get(f"{_NSW_SEPP_URL}/query", params={
            "geometry": f"{lng},{lat}",
            "geometryType": "esriGeometryPoint",
            "inSR": "4326",
            "spatialRel": "esriSpatialRelIntersects",
            "outFields": "ANEF_CODE,LAY_NAME",
            "f": "json",
        }, timeout=_TIMEOUT)
        if not resp.ok:
            return None
        features = resp.json().get("features", [])
        if not features:
            return None
        attrs = features[0]["attributes"]
        anef_code = attrs.get("ANEF_CODE", "")
        # Parse "20 - 25" → 20
        import re
        match = re.search(r"(\d+)", anef_code)
        anef_min = int(match.group(1)) if match else 20
        return {
            "anef_min": anef_min,
            "zone_code": anef_code,
            "airfield": "Western Sydney Airport",
            "source": "nsw_sepp",
        }
    except (requests.RequestException, ValueError, KeyError):
        return None


# ---------------------------------------------------------------------------
# QLD — Brisbane Open Data
# ---------------------------------------------------------------------------

_QLD_BNE_URL = (
    "https://data.brisbane.qld.gov.au/api/explore/v2.1/catalog/datasets"
    "/cp14-airport-environs-overlay-australian-noise-exposure-forecast-anef"
    "/exports/geojson"
)

_qld_cache: list | None = None


def _load_qld_data() -> list:
    global _qld_cache
    if _qld_cache is not None:
        return _qld_cache
    try:
        resp = _session.get(_QLD_BNE_URL, timeout=15)
        if resp.ok:
            _qld_cache = resp.json().get("features", [])
            return _qld_cache
    except (requests.RequestException, ValueError):
        pass
    _qld_cache = []
    return _qld_cache


def _point_in_polygon(lat: float, lng: float, coords: list) -> bool:
    """Ray casting point-in-polygon test."""
    ring = coords[0] if coords and isinstance(coords[0][0], list) else coords
    n = len(ring)
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if ((yi > lat) != (yj > lat)) and (lng < (xj - xi) * (lat - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def _query_qld(lat: float, lng: float) -> dict | None:
    features = _load_qld_data()
    best_anef = 0
    best_desc = ""
    for feat in features:
        geom = feat.get("geometry", {})
        gtype = geom.get("type")
        coords = geom.get("coordinates", [])
        # Brisbane Open Data ANEF is 100% MultiPolygon — handle both so the
        # airport noise actually fires (was silently skipped before).
        if gtype == "Polygon":
            polys = [coords]
        elif gtype == "MultiPolygon":
            polys = coords  # [[[ring],[hole]...], ...]
        else:
            continue
        if any(_point_in_polygon(lat, lng, poly) for poly in polys):
            props = feat.get("properties", {})
            desc = props.get("ovl2_desc", "")
            import re
            match = re.search(r"(\d+)", desc)
            anef = int(match.group(1)) if match else 20
            if anef > best_anef:
                best_anef = anef
                best_desc = props.get("description", "Brisbane/Archerfield Airport")
    if best_anef == 0:
        return None
    return {
        "anef_min": best_anef,
        "zone_code": f"ANEF {best_anef}+",
        "airfield": best_desc or "Brisbane Airport",
        "source": "qld_bcc",
    }


# ---------------------------------------------------------------------------
# QLD — Gold Coast City Plan v13 (Gold Coast / OOL airport)
# ---------------------------------------------------------------------------
# Layer 94 = Special Overlay "Sensitive Use" — Airport Noise Exposure Area.
# Single polygon: Gold Coast Airport ANEF 25 contour (trimmed to GC boundary).
# Geometry SR is EPSG:28356; we pass inSR=4326 and let the server reproject.
# ANEF value lives in BUFFER_DISTANCE free text ("ANEF 25 value countour ...").

_QLD_GC_URL = (
    "https://services-ap1.arcgis.com/lnVW0dLI3fvST2hd/arcgis/rest/services"
    "/City_Plan_Version_13_Open_Data/FeatureServer/94"
)


def _query_gold_coast(lat: float, lng: float) -> dict | None:
    try:
        resp = _session.get(f"{_QLD_GC_URL}/query", params={
            "geometry": f"{lng},{lat}",
            "geometryType": "esriGeometryPoint",
            "inSR": "4326",
            "spatialRel": "esriSpatialRelIntersects",
            "outFields": "SENSITIVE_USE_TYPE,BUFFER_SOURCE,BUFFER_DISTANCE",
            "returnGeometry": "false",
            "f": "json",
        }, timeout=_TIMEOUT)
        if not resp.ok:
            return None
        features = resp.json().get("features", [])
        if not features:
            return None
        attrs = features[0]["attributes"]
        # Only treat as ANEF if it is the airport noise overlay
        sut = attrs.get("SENSITIVE_USE_TYPE", "") or ""
        if "noise" not in sut.lower() and "anef" not in (attrs.get("BUFFER_DISTANCE", "") or "").lower():
            return None
        import re
        match = re.search(r"ANEF\s*(\d+)", attrs.get("BUFFER_DISTANCE", "") or "", re.I)
        anef_min = int(match.group(1)) if match else 25
        return {
            "anef_min": anef_min,
            "zone_code": f"ANEF {anef_min}+",
            "airfield": attrs.get("BUFFER_SOURCE") or "Gold Coast Airport",
            "source": "qld_gccc",
        }
    except (requests.RequestException, ValueError, KeyError):
        return None


# ---------------------------------------------------------------------------
# WA — SLIP Perth Airport
# ---------------------------------------------------------------------------

_WA_SLIP_URL = (
    "https://public-services.slip.wa.gov.au/public/rest/services"
    "/SLIP_Public_Services/Property_and_Planning/MapServer/77"
)


def _query_wa(lat: float, lng: float) -> dict | None:
    try:
        resp = _session.get(f"{_WA_SLIP_URL}/query", params={
            "geometry": f"{lng},{lat}",
            "geometryType": "esriGeometryPoint",
            "inSR": "4326",
            "spatialRel": "esriSpatialRelIntersects",
            "outFields": "feature_type,feature_name",
            "f": "json",
        }, timeout=_TIMEOUT)
        if not resp.ok:
            return None
        features = resp.json().get("features", [])
        if not features:
            return None
        attrs = features[0]["attributes"]
        ft = attrs.get("feature_type", "20")
        anef_min = int(ft) if ft.isdigit() else 20
        return {
            "anef_min": anef_min,
            "zone_code": attrs.get("feature_name", f"ANEF {anef_min}"),
            "airfield": "Perth Airport",
            "source": "wa_slip",
        }
    except (requests.RequestException, ValueError, KeyError):
        return None


# ---------------------------------------------------------------------------
# Defence ANEF (national, GeoJSON + DuckDB spatial)
# ---------------------------------------------------------------------------

_defence_loaded = False
_defence_features: list = []
_defence_lock = threading.Lock()


def _load_defence():
    # Lock + flag-set-last: /scores now runs noise_score and the standalone
    # aircraft component concurrently, and the old flag-before-populate order
    # let the losing thread observe loaded=True with an empty feature list,
    # caching a false penalty_db=0 for points inside a real ANEF contour.
    global _defence_loaded, _defence_features
    if _defence_loaded:
        return
    with _defence_lock:
        if _defence_loaded:
            return
        try:
            geojson_path = data_path("defence_anef.geojson")
            if geojson_path.exists():
                with open(geojson_path) as f:
                    data = json.load(f)
                _defence_features = data.get("features", [])
        except Exception:
            pass
        finally:
            _defence_loaded = True


def _query_defence(lat: float, lng: float) -> dict | None:
    _load_defence()
    if not _defence_features:
        return None

    best_anef = 0
    best_airfield = ""
    for feat in _defence_features:
        props = feat.get("properties", {})
        geom = feat.get("geometry", {})
        gtype = geom.get("type")
        coords = geom.get("coordinates", [])
        if not coords:
            continue
        # Defence bands are Polygon for single-piece airfields and MultiPolygon
        # for multi-piece ones (e.g. Darwin). Test every sub-polygon.
        if gtype == "Polygon":
            polys = [coords]
        elif gtype == "MultiPolygon":
            polys = coords
        else:
            continue
        if any(_point_in_polygon(lat, lng, poly) for poly in polys):
            anef = props.get("anef_min", 20)
            if anef > best_anef:
                best_anef = anef
                best_airfield = props.get("airfield", "Defence Airfield")

    if best_anef == 0:
        return None
    return {
        "anef_min": best_anef,
        "zone_code": f"ANEF {best_anef}+",
        "airfield": best_airfield,
        "source": "defence",
    }


# ---------------------------------------------------------------------------
# NSW - Sydney Kingsford Smith (SYD): honesty gate only, no contour data
# ---------------------------------------------------------------------------
# The NSW ePlanning SEPP layer (_query_nsw) only covers Western Sydney Airport,
# and SYD's ANEF is not published as a queryable web service. Until 2026-10-22
# this module shipped a GeoJSON digitised from the 2033 Master Plan chart. It
# was removed: it carries no redistribution licence and the current ANEF is the
# 2045 one. With no licensed replacement, a point inside this box that no other
# source hits is reported as not_assessed, never as a confident zero.
_SYD_BBOX = (-34.1, -33.8, 151.0, 151.3)  # (lat_min, lat_max, lng_min, lng_max)


def _in_syd_bbox(lat: float, lng: float) -> bool:
    lat_min, lat_max, lng_min, lng_max = _SYD_BBOX
    return lat_min <= lat <= lat_max and lng_min <= lng <= lng_max


# ---------------------------------------------------------------------------
# NSW - Sydney Kingsford Smith ANEF 2045 (SACL, received 2026-11-30)
# ---------------------------------------------------------------------------
# The Sydney Airport Master Plan 2045 team sent the ANEF 2045 contours on
# 2026-11-30 in reply to DA Leads' written description of the use. The band
# file is built by DA Leads (tiles/scripts/import_syd_anef_2045.py there) from
# the delivered shapefile: four MultiPolygon bands 20-25, 25-30, 30-35 and 35+,
# each with the next contour cut out as holes, so a point lies in at most one.
#
# Read ONLY when the caller asks for it per request (syd_anef_2045=True).
# Whether a surface may use these contours is DA Leads' call
# (web/aircraft_noise_rights.py there: a default-off switch, and contract keys
# whose Schedule A does not name the source never ask). Without the
# parameter every result is byte-identical to the Sydney honesty gate above.
_SYD_2045_FILE = "syd_anef_2045_bands.geojson"
_SYD_2045_SOURCE = "syd_anef_2045"
_SYD_2045_BANDS = ((20, 25), (25, 30), (30, 35), (35, None))
# sha256 of the one band file built from the 2026-11-30 delivery. The file
# itself is never committed here (this repository is public and the contours
# are SACL's); only its hash is. A file with any other bytes is refused, so a
# truncated, edited or half-written copy cannot answer a Sydney point.
_SYD_2045_SHA256 = (
    "e61a3e91896cecd929d7393e8b5c06b91147c9f0a47b2f111f869d6938c729b2")
_syd2045_loaded = False
_syd2045_features: list = []
_syd2045_sha = "none"
_syd2045_lock = threading.Lock()


def _finite_pair(pt) -> bool:
    return (isinstance(pt, (list, tuple)) and len(pt) >= 2
            and all(isinstance(v, (int, float)) and not isinstance(v, bool)
                    and math.isfinite(v) for v in pt[:2]))


def _bands_valid(data) -> bool:
    """Exactly the four bands, each a non-empty MultiPolygon whose every
    ring is closed and made of at least four finite coordinate pairs."""
    if not isinstance(data, dict) or data.get("name") != _SYD_2045_SOURCE:
        return False
    feats = data.get("features")
    if not isinstance(feats, list) or len(feats) != len(_SYD_2045_BANDS):
        return False
    for feat, (lo, hi) in zip(feats, _SYD_2045_BANDS):
        props = feat.get("properties") if isinstance(feat, dict) else None
        geom = feat.get("geometry") if isinstance(feat, dict) else None
        if not isinstance(props, dict) or not isinstance(geom, dict):
            return False
        if (props.get("source") != _SYD_2045_SOURCE
                or props.get("anef_min") != lo or props.get("anef_max") != hi
                or geom.get("type") != "MultiPolygon"):
            return False
        polys = geom.get("coordinates")
        if not isinstance(polys, list) or not polys:
            return False
        for poly in polys:
            if not isinstance(poly, list) or not poly:
                return False
            for ring in poly:
                if (not isinstance(ring, list) or len(ring) < 4
                        or not all(_finite_pair(pt) for pt in ring)
                        or list(ring[0][:2]) != list(ring[-1][:2])):
                    return False
    return True


def _load_syd_2045() -> None:
    """Load the band file once: pinned bytes, then a full structural check.
    Any doubt leaves it empty, and empty means not_assessed (never a
    confident "outside")."""
    global _syd2045_loaded, _syd2045_features, _syd2045_sha
    if _syd2045_loaded:
        return
    with _syd2045_lock:
        if _syd2045_loaded:
            return
        try:
            import hashlib
            path = data_path(_SYD_2045_FILE)
            if path.exists():
                raw = path.read_bytes()
                digest = hashlib.sha256(raw).hexdigest()
                if digest != _SYD_2045_SHA256:
                    logger.error("%s sha256 %s is not the pinned delivery; "
                                 "Sydney stays not_assessed", path, digest)
                else:
                    data = json.loads(raw)
                    if _bands_valid(data):
                        _syd2045_features = data["features"]
                        _syd2045_sha = digest[:12]
                    else:
                        logger.error("%s failed its structural check; Sydney "
                                     "stays not_assessed", path)
        except Exception:
            logger.exception("could not load %s; Sydney stays not_assessed",
                             _SYD_2045_FILE)
        finally:
            _syd2045_loaded = True


def syd_2045_signature() -> str:
    """Data version of the loaded band file (first 12 hex of its sha256, or
    "none"): part of the result-cache key, and echoed to the caller as
    syd_anef_2045_data so it can tell which file answered."""
    _load_syd_2045()
    return _syd2045_sha


def _in_ring(lat: float, lng: float, ring: list) -> bool:
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if ((yi > lat) != (yj > lat)) and (lng < (xj - xi) * (lat - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def _query_syd_2045(lat: float, lng: float) -> dict | None:
    """The 2045 band containing the point, or None (outside every band).

    Raises LookupError when the band file is not loaded, or when anything at
    all goes wrong reading it: the caller then keeps the not_assessed gate
    rather than report a confident miss (or fail the request). Holes are
    honoured (a point in the 25-30 band is inside the 20-25 outer ring too,
    and only the hole test keeps it out of that band).
    """
    _load_syd_2045()
    if not _syd2045_features:
        raise LookupError("syd_anef_2045 bands not loaded")
    try:
        for feat in _syd2045_features:
            for poly in feat["geometry"]["coordinates"]:
                if not poly or not _in_ring(lat, lng, poly[0]):
                    continue
                if any(_in_ring(lat, lng, hole) for hole in poly[1:]):
                    continue
                props = feat["properties"]
                lo, hi = props["anef_min"], props["anef_max"]
                band = f"{lo}-{hi}" if hi is not None else f"{lo}+"
                return {
                    "anef_min": lo,
                    "anef_max": hi,
                    "zone_code": f"ANEF {band}",
                    "zone_desc": (f"Sydney Airport ANEF 2045 forecast: "
                                  f"ANEF {band}"),
                    "airfield": "Sydney Airport",
                    "source": _SYD_2045_SOURCE,
                }
    except Exception as exc:
        logger.exception("syd_anef_2045 lookup failed at %s,%s", lat, lng)
        raise LookupError("syd_anef_2045 lookup failed") from exc
    return None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

# States with a civilian ANEF source wired up. Outside these, a no-hit result
# means "not assessed" (only Defence airfields were checked), not "no aircraft
# noise" - so we must not report a confident zero near Adelaide/Hobart/Canberra
# civilian airports.
_CIVILIAN_ANEF_STATES = {"VIC", "NSW", "QLD", "WA"}


def aircraft_noise_penalty(lat: float, lng: float, *,
                           syd_anef_2045: bool = False) -> dict:
    """Query ANEF zones from all national data sources.

    ``syd_anef_2045=True`` also reads the Sydney Airport ANEF 2045 bands
    inside the Sydney box (see _query_syd_2045). Off, the call is exactly
    the pre-existing one.
    """
    if syd_anef_2045:
        return _aircraft_cached(round(lat, 3), round(lng, 3), True)
    return _aircraft_cached(round(lat, 3), round(lng, 3))


@lru_cache(maxsize=256)
def _aircraft_cached(lat: float, lng: float, syd_anef_2045: bool = False) -> dict:
    state = detect_state(lat, lng)

    results: list[dict] = []
    # True only when the 2045 bands were asked for, apply here and were
    # actually read: then a miss inside the box is a real "outside".
    syd_2045_checked = False

    # State-specific civilian queries
    if state == "VIC":
        hit = _query_vic(lat, lng)
        if hit:
            results.append(hit)
    elif state == "NSW":
        hit = _query_nsw(lat, lng)  # Western Sydney Airport (SEPP layer)
        if hit:
            results.append(hit)
        if syd_anef_2045 and _in_syd_bbox(lat, lng):
            try:
                syd = _query_syd_2045(lat, lng)
                syd_2045_checked = True
            except LookupError:
                syd = None
            if syd:
                results.append(syd)
    elif state == "QLD":
        hit = _query_qld(lat, lng)  # Brisbane / Archerfield
        if hit:
            results.append(hit)
    elif state == "WA":
        hit = _query_wa(lat, lng)
        if hit:
            results.append(hit)

    # Gold Coast / OOL airport: the ANEF 25 contour straddles the QLD/NSW
    # border (the runway itself sits on the state line), and detect_state()'s
    # bbox classifies the airport vicinity as NSW. Query for both QLD and NSW
    # so the overlay actually fires near the airport. The contour is tiny and
    # trimmed to the GC boundary, so this is a no-op everywhere else.
    if state in ("QLD", "NSW"):
        gc_hit = _query_gold_coast(lat, lng)
        if gc_hit:
            results.append(gc_hit)

    # Defence (all states)
    defence = _query_defence(lat, lng)
    if defence:
        results.append(defence)

    if not results:
        if state == "NSW" and not syd_2045_checked and _in_syd_bbox(lat, lng):
            # Inside the Sydney basin the civilian contour that matters is SYD's,
            # which we do not hold under licence. Western Sydney, Gold Coast and
            # Defence were all checked and missed, but a miss here says nothing
            # about Kingsford Smith.
            return {
                "penalty_db": 0.0,
                "assessment": "not_assessed",
                "zone_code": None,
                "zone_desc": "Sydney Kingsford Smith ANEF not available",
                "anef_min": None,
                "anef_max": None,
                "lga": None,
                "impact": ("Civilian aircraft-noise contours for Sydney Kingsford "
                           "Smith are not available under our data licences; "
                           "treat as not assessed, not as zero."),
                "source": "national",
                "airport_type": None,
            }
        if state not in _CIVILIAN_ANEF_STATES:
            # SA/TAS/ACT/NT have no civilian ANEF source; only Defence was
            # checked. Report not_assessed rather than a confident zero.
            return {
                "penalty_db": 0.0,
                "assessment": "not_assessed",
                "zone_code": None,
                "zone_desc": "No civilian ANEF data for this state",
                "anef_min": None,
                "anef_max": None,
                "lga": None,
                "impact": ("Civilian aircraft-noise overlays are not available "
                           "for this state; only Defence airfields were checked. "
                           "Treat as not assessed, not as zero."),
                "source": "national",
                "airport_type": None,
            }
        out = {
            "penalty_db": 0.0,
            "assessment": "no_overlay",
            "zone_code": None,
            "zone_desc": "Outside airport noise overlay",
            "anef_min": None,
            "anef_max": None,
            "lga": None,
            "impact": "No aircraft noise overlay applies to this location.",
            "source": "national",
            "airport_type": None,
        }
        if syd_2045_checked:
            # Said only when the 2045 bands answered this miss, so the caller
            # can tell it from a box no_overlay it must not trust.
            out["syd_anef_2045_data"] = _syd2045_sha
        return out

    # Take worst (highest ANEF)
    worst = max(results, key=lambda r: r["anef_min"])
    anef = worst["anef_min"]
    penalty = _anef_to_penalty(anef)

    if worst.get("source") == _SYD_2045_SOURCE:
        # Same keys and types as every other hit. The band file states both
        # edges, so anef_max is filled (None for the open 35+ band).
        return {
            "penalty_db": penalty,
            "zone_code": worst["zone_code"],
            "zone_desc": worst["zone_desc"],
            "anef_min": anef,
            "anef_max": worst["anef_max"],
            "lga": None,
            "impact": _anef_impact(anef),
            "source": _SYD_2045_SOURCE,
            "airport_type": "civilian",
            "syd_anef_2045_data": _syd2045_sha,
        }

    return {
        "penalty_db": penalty,
        "zone_code": worst.get("zone_code"),
        "zone_desc": f"{worst['airfield']} — ANEF {anef}+",
        "anef_min": anef,
        "anef_max": None,
        "lga": worst.get("lga"),
        "impact": _anef_impact(anef),
        "source": worst.get("source", "national"),
        "airport_type": "defence" if worst.get("source") == "defence" else "civilian",
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Query aircraft noise penalty (national)")
    parser.add_argument("--lat", type=float, required=True)
    parser.add_argument("--lng", type=float, required=True)
    args = parser.parse_args()

    result = aircraft_noise_penalty(args.lat, args.lng)
    if result["zone_code"]:
        print(f"Zone: {result['zone_code']}")
        print(f"ANEF: {result['anef_min']}+")
        print(f"Penalty: +{result['penalty_db']} dB")
        print(f"Airport: {result['zone_desc']}")
        print(f"Impact: {result['impact']}")
        print(f"Source: {result['source']}")
    else:
        print("No aircraft noise overlay at this location.")
