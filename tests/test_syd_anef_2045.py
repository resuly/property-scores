"""Sydney Airport ANEF 2045 bands, opt-in only (syd_anef_2045=True).

This repository is public and the contours are Sydney Airport's, so the
real band file is never committed here (it lives in the private DA Leads
repository and in the production data directory). These tests run on a
SYNTHETIC file of the same shape: four bands built from nested squares
somewhere inside the Sydney box, with holes, a 20-25 island outside the 25
contour and a 30-35 island inside the 25-30 band. None of it is SACL data.

The loader pins the real file's sha256, so each test that loads the
synthetic file pins the synthetic file's own hash for its duration.

Pinned:
* without the parameter every answer is the pre-existing not_assessed gate;
* with it, a point is in exactly the band whose holes it is outside of;
* a file that is not the pinned delivery, or is structurally broken, or
  breaks the lookup, gives not_assessed: never an error, never "outside".
"""
import copy
import hashlib
import json
from pathlib import Path

import pytest

from property_scores.noise import aircraft


def _sq(x0, y0, x1, y1, ccw=True):
    ring = [[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]
    return ring if ccw else list(reversed(ring))


# Synthetic contours (lng, lat), all inside _SYD_BBOX (151.0..151.3,
# -34.1..-33.8), nowhere near the airport.
A20 = _sq(151.02, -34.08, 151.10, -34.02)
A20_ISLAND = _sq(151.12, -34.08, 151.13, -34.07)
A25 = _sq(151.04, -34.07, 151.08, -34.03)
A30 = _sq(151.05, -34.06, 151.07, -34.04)
A30_ISLAND = _sq(151.041, -34.065, 151.045, -34.061)
A35 = _sq(151.055, -34.055, 151.065, -34.045)


def _hole(ring):
    return list(reversed(ring))


def synthetic_bands() -> dict:
    bands = [
        (20, 25, [[A20, _hole(A25)], [A20_ISLAND]]),
        (25, 30, [[A25, _hole(A30), _hole(A30_ISLAND)]]),
        (30, 35, [[A30, _hole(A35)], [A30_ISLAND]]),
        (35, None, [[A35]]),
    ]
    feats = []
    for lo, hi, polys in bands:
        band = f"{lo}-{hi}" if hi is not None else f"{lo}+"
        feats.append({"type": "Feature",
                      "properties": {"source": "syd_anef_2045", "anef_min": lo,
                                     "anef_max": hi, "band": band,
                                     "zone_code": f"ANEF {band}"},
                      "geometry": {"type": "MultiPolygon", "coordinates": polys}})
    return {"type": "FeatureCollection", "name": "syd_anef_2045",
            "metadata": {"note": "synthetic test file, not SACL data"},
            "features": feats}


# (label, lat, lng, zone_code or None for outside every band)
POINTS = [
    ("20-25 main", -34.05, 151.03, "ANEF 20-25"),
    ("20-25 island", -34.075, 151.125, "ANEF 20-25"),
    ("25-30 (inside the 20 ring, in its hole)", -34.035, 151.045, "ANEF 25-30"),
    ("30-35 main", -34.05, 151.052, "ANEF 30-35"),
    ("30-35 island inside 25-30", -34.063, 151.043, "ANEF 30-35"),
    ("35+", -34.05, 151.06, "ANEF 35+"),
    ("outside every band", -33.90, 151.20, None),
]
INSIDE_25 = (-34.035, 151.045)
OUTSIDE = (-33.90, 151.20)


def _write(tmp_path, data, name="bands.geojson") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(data, separators=(",", ":")))
    return path


def _use(monkeypatch, request, path, *, pin=True):
    """Point the loader at `path`; pin its own hash unless pin=False."""
    monkeypatch.setattr(aircraft, "data_path",
                        lambda name: path if name == aircraft._SYD_2045_FILE
                        else Path("/nonexistent") / name)
    if pin and path.exists():
        monkeypatch.setattr(aircraft, "_SYD_2045_SHA256",
                            hashlib.sha256(path.read_bytes()).hexdigest())
    monkeypatch.setattr(aircraft, "_syd2045_loaded", False)
    monkeypatch.setattr(aircraft, "_syd2045_features", [])
    monkeypatch.setattr(aircraft, "_syd2045_sha", "none")
    aircraft._aircraft_cached.cache_clear()
    request.addfinalizer(aircraft._aircraft_cached.cache_clear)


def _stub_remote(monkeypatch):
    for name in ("_query_vic", "_query_nsw", "_query_qld", "_query_wa",
                 "_query_gold_coast", "_query_defence"):
        monkeypatch.setattr(aircraft, name, lambda lat, lng: None)


@pytest.fixture
def stubbed(monkeypatch, request, tmp_path):
    _stub_remote(monkeypatch)
    _use(monkeypatch, request, _write(tmp_path, synthetic_bands()))
    return monkeypatch


GATE = {
    "penalty_db": 0.0, "assessment": "not_assessed", "zone_code": None,
    "zone_desc": "Sydney Kingsford Smith ANEF not available",
    "anef_min": None, "anef_max": None, "lga": None,
    "impact": ("Civilian aircraft-noise contours for Sydney Kingsford "
               "Smith are not available under our data licences; "
               "treat as not assessed, not as zero."),
    "source": "national", "airport_type": None}


@pytest.mark.parametrize("label,lat,lng,zone", POINTS)
def test_opted_in_point_lands_in_its_band(stubbed, label, lat, lng, zone):
    r = aircraft.aircraft_noise_penalty(lat, lng, syd_anef_2045=True)
    assert r["syd_anef_2045_data"] == aircraft.syd_2045_signature() != "none"
    if zone is None:
        assert r["assessment"] == "no_overlay", f"{label}: {r}"
        assert r["zone_code"] is None and r["penalty_db"] == 0.0, r
        return
    assert "assessment" not in r, r
    assert r["zone_code"] == zone, f"{label}: {r}"
    lo = int(zone.split()[1].split("-")[0].rstrip("+"))
    assert r["anef_min"] == lo, r
    assert r["anef_max"] == (None if zone.endswith("+") else lo + 5), r
    assert r["penalty_db"] == aircraft._anef_to_penalty(lo), r
    assert r["source"] == "syd_anef_2045" and r["airport_type"] == "civilian", r
    assert "forecast" in r["zone_desc"] and "—" not in r["zone_desc"], r


@pytest.mark.parametrize("label,lat,lng,zone", POINTS)
def test_without_the_parameter_the_gate_answer_is_unchanged(stubbed, label,
                                                            lat, lng, zone):
    assert aircraft.aircraft_noise_penalty(lat, lng) == GATE
    assert aircraft._syd2045_loaded is False, "the band file was read unasked"


def test_missing_band_file_keeps_not_assessed(monkeypatch, request):
    _stub_remote(monkeypatch)
    _use(monkeypatch, request, Path("/nonexistent/syd.geojson"))
    assert aircraft.aircraft_noise_penalty(*OUTSIDE, syd_anef_2045=True) == GATE


def test_any_bytes_but_the_pinned_ones_are_refused(monkeypatch, request, tmp_path):
    """The real pin, a synthetic file: refused, so not_assessed everywhere."""
    _stub_remote(monkeypatch)
    _use(monkeypatch, request, _write(tmp_path, synthetic_bands()), pin=False)
    assert aircraft._SYD_2045_SHA256.startswith("e61a3e91")
    for lat, lng, *_ in [p[1:] for p in POINTS]:
        assert aircraft.aircraft_noise_penalty(lat, lng, syd_anef_2045=True) == GATE


def _broken(kind):
    fc = synthetic_bands()
    if kind == "coordinates_null":
        fc["features"][1]["geometry"]["coordinates"] = None
    elif kind == "coordinates_strings":
        ring = fc["features"][1]["geometry"]["coordinates"][0][0]
        fc["features"][1]["geometry"]["coordinates"][0][0] = [
            [str(x), str(y)] for x, y in ring]
    elif kind == "band_emptied":
        fc["features"][1]["geometry"]["coordinates"] = []
    return fc


@pytest.mark.parametrize("kind", ["coordinates_null", "coordinates_strings",
                                  "band_emptied"])
def test_well_formed_but_broken_file_is_not_assessed(monkeypatch, request,
                                                     tmp_path, kind):
    """The reviewer's three files, each with its own hash pinned (so only the
    structural check stands between them and a lookup). A point inside the
    damaged 25-30 band must not come back as no_overlay, and nothing raises."""
    _stub_remote(monkeypatch)
    _use(monkeypatch, request, _write(tmp_path, _broken(kind)))
    for pt in (INSIDE_25, OUTSIDE):
        assert aircraft.aircraft_noise_penalty(*pt, syd_anef_2045=True) == GATE


@pytest.mark.parametrize("kind", ["coordinates_null", "coordinates_strings",
                                  "band_emptied"])
def test_a_lookup_that_breaks_is_not_assessed(stubbed, kind):
    """Belt and braces: even if broken data got past the loader, the lookup
    turns any failure into not_assessed rather than an error or a miss."""
    aircraft._load_syd_2045()
    feats = copy.deepcopy(_broken(kind)["features"])
    stubbed.setattr(aircraft, "_syd2045_features", feats)
    aircraft._aircraft_cached.cache_clear()
    r = aircraft.aircraft_noise_penalty(*INSIDE_25, syd_anef_2045=True)
    if kind == "band_emptied":
        # An emptied band cannot be told from "outside" at query time; the
        # loader's structural check is what refuses it (test above).
        assert r["assessment"] in ("no_overlay", "not_assessed")
    else:
        assert r == GATE


def test_outside_the_box_the_parameter_changes_nothing(stubbed):
    for lat, lng in ((-33.88, 150.72), (-33.75, 151.20), (-37.8136, 144.9631)):
        assert (aircraft.aircraft_noise_penalty(lat, lng, syd_anef_2045=True)
                == aircraft.aircraft_noise_penalty(lat, lng))
    assert aircraft._syd2045_loaded is False


def test_higher_defence_hit_still_wins(stubbed):
    stubbed.setattr(aircraft, "_query_defence", lambda lat, lng: {
        "anef_min": 40, "zone_code": "ANEF 40+", "airfield": "Test Field",
        "source": "defence"})
    aircraft._aircraft_cached.cache_clear()
    assert aircraft.aircraft_noise_penalty(
        *INSIDE_25, syd_anef_2045=True)["source"] == "defence"


def test_signature_is_the_file_hash_prefix(stubbed):
    assert aircraft.syd_2045_signature() == aircraft._SYD_2045_SHA256[:12]


# ---------------------------------------------------------------------------
# noise_score, the API and the grid
# ---------------------------------------------------------------------------

def _stub_noise_inputs(monkeypatch):
    from property_scores.noise import score as ns
    for name in ("aadt_near", "nfdh_near", "roads_near", "rail_near",
                 "gtfs_rail_near"):
        monkeypatch.setattr(ns, name, lambda *a, **k: [])
    monkeypatch.setattr(ns, "get_db", lambda *a, **k: object())
    monkeypatch.setattr(ns, "buildings_in_radius", lambda *a, **k: [])
    monkeypatch.setattr(ns, "buildings_to_arrays", lambda *a, **k: None)
    monkeypatch.setattr(ns, "barrier_attenuation", lambda *a, **k: 0.0)
    monkeypatch.setattr(ns, "terrain_attenuation", lambda *a, **k: 0.0)
    keys = []
    monkeypatch.setattr(ns, "_cache_get", lambda db, k, ttl: keys.append(k))
    monkeypatch.setattr(ns, "_cache_put", lambda *a, **k: None)
    return ns, keys


def test_noise_inside_a_band_carries_the_contour_term(stubbed):
    ns, keys = _stub_noise_inputs(stubbed)
    off = ns.noise_score(*INSIDE_25, 500)
    on = ns.noise_score(*INSIDE_25, 500, syd_anef_2045=True)
    assert off.get("aircraft_assessment") == "not_assessed" and "aircraft" not in off
    assert "aircraft_assessment" not in on, on
    assert on["aircraft"]["zone_code"] == "ANEF 25-30", on
    assert on["aircraft"]["anef_max"] == 30, on
    assert on["aircraft"]["source"] == "syd_anef_2045", on
    assert on["aircraft_db"] == ns.AMBIENT_DB + 25.0, on
    assert on["lden_db"] > off["lden_db"], (on["lden_db"], off["lden_db"])
    assert keys[0] != keys[1] and ":syd45-" in keys[1] and ":syd45" not in keys[0]


def test_noise_outside_every_band_is_no_longer_flagged(stubbed):
    ns, _ = _stub_noise_inputs(stubbed)
    on = ns.noise_score(*OUTSIDE, 500, syd_anef_2045=True)
    assert "aircraft_assessment" not in on
    assert "aircraft" not in on and "aircraft_db" not in on


def test_noise_parameter_is_ignored_under_exclude_aircraft(stubbed):
    ns, keys = _stub_noise_inputs(stubbed)
    a = ns.noise_score(*INSIDE_25, 500, exclude_aircraft=True)
    b = ns.noise_score(*INSIDE_25, 500, exclude_aircraft=True, syd_anef_2045=True)
    assert a == b and keys[0] == keys[1]


def test_api_forwards_the_parameter(stubbed):
    from fastapi.testclient import TestClient
    from property_scores.api import main
    ns, _ = _stub_noise_inputs(stubbed)
    stubbed.setattr(main, "noise_score", ns.noise_score)
    client = TestClient(main.app)
    p = {"lat": INSIDE_25[0], "lng": INSIDE_25[1], "nocache": True}
    off = client.get("/scores/noise", params=p).json()
    on = client.get("/scores/noise", params={**p, "syd_anef_2045": "true"}).json()
    assert off.get("aircraft_assessment") == "not_assessed", off
    assert on["aircraft"]["zone_code"] == "ANEF 25-30", on
    q = {"lat": INSIDE_25[0], "lng": INSIDE_25[1]}
    air = client.get("/scores/aircraft-noise", params={**q, "syd_anef_2045": "true"}).json()
    assert air["source"] == "syd_anef_2045", air
    assert client.get("/scores/aircraft-noise", params=q).json() == GATE


def test_scores_exclude_aircraft_wins_over_the_parameter(stubbed):
    """/scores?exclude_aircraft=true&syd_anef_2045=true: no contour anywhere."""
    from fastapi.testclient import TestClient
    from property_scores.api import main
    ns, _ = _stub_noise_inputs(stubbed)
    stubbed.setattr(main, "noise_score", ns.noise_score)
    for name in ("walkability_score", "flood_score", "bushfire_score",
                 "heat_island_score", "view_quality_score", "contamination_score"):
        stubbed.setattr(main, name, lambda lat, lng, **k: {"score": 50})
    stubbed.setattr(main, "_solar_with_footprint", lambda lat, lng: {"score": 50})
    body = TestClient(main.app).get("/scores", params={
        "lat": INSIDE_25[0], "lng": INSIDE_25[1], "exclude_aircraft": "true",
        "syd_anef_2045": "true"}).json()
    assert body["aircraft_noise"] == main._EXCLUDED_AIRCRAFT_NOISE
    assert body["noise"]["aircraft_excluded"] is True
    assert "aircraft" not in body["noise"] and "syd_anef_2045" not in json.dumps(body)


def test_surface_asks_every_node_and_echoes_only_when_set(stubbed):
    from property_scores.noise import surface as sf
    stubbed.setattr(sf, "_coverage_gap", lambda lat, lng: False)
    seen = []

    def fake(lat, lng, **kw):
        seen.append(kw)
        return {"lden_db": 60.0, "score": 50, "lden_source": "physics"}

    stubbed.setattr(sf, "noise_score", fake)
    off = sf.noise_surface(*INSIDE_25, radius_m=1500, cells=5)
    assert all(kw == {} for kw in seen) and "syd_anef_2045" not in off
    seen.clear()
    on = sf.noise_surface(*INSIDE_25, radius_m=1500, cells=5, syd_anef_2045=True)
    assert len(seen) == 25 and all(kw == {"syd_anef_2045": True} for kw in seen)
    assert on["syd_anef_2045"] is True
    assert on["syd_anef_2045_data"] == aircraft._SYD_2045_SHA256[:12]
    seen.clear()
    ex = sf.noise_surface(*INSIDE_25, radius_m=1500, cells=5,
                          exclude_aircraft=True, syd_anef_2045=True)
    assert "syd_anef_2045" not in ex and "syd_anef_2045_data" not in ex
    assert ex["aircraft_excluded"] is True


def test_no_sacl_geometry_or_coordinates_in_this_repository():
    """The real file and the delivery stay out of this public repository."""
    root = Path(__file__).resolve().parents[1]
    tracked = [p for p in root.rglob("*") if p.is_file() and ".git" not in p.parts
               and "node_modules" not in p.parts and "data" not in p.parts[len(root.parts):len(root.parts) + 1]]
    for p in tracked:
        if p.suffix.lower() in (".zip", ".shp", ".dbf", ".geojson", ".json"):
            assert hashlib.sha256(p.read_bytes()).hexdigest() != aircraft._SYD_2045_SHA256, p
            assert b"AN_ANEF_SYD2045" not in p.read_bytes(), p
