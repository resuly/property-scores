"""Walkability v1 is frozen: the 2026-12-09 changes are v2 only.

Foundit is pinned to the v1 score model, and its licence asks for 40 business
days' notice before a material methodology change (docs/score-model-versions.md).
The location-consistency sidecar, AllThePlaces brand names, and the category,
alternate and address vetoes therefore sit behind model_version.at_least("v2").

The golden file tests/fixtures/walk_v1_golden/walkability_v1.json is the full
walkability payload produced by the code before those changes (commit
f43333c) on the real-record fixtures below, with the non-POI streams (GTFS,
OSM, roads, water, DEM) held empty. v1 must reproduce it byte for byte (apart
from the descriptive fields in ADDED) even with the sidecar deployed; v2 must not.
"""
import json
from pathlib import Path

import pytest

from property_scores.common import model_version, overture
from property_scores.common import poi_location_filter as plf
from property_scores.walkability import score as walk
from property_scores.walkability.score import CATEGORY_MAP, _match_category

FIXT = Path(__file__).resolve().parent / "fixtures"
GOLDEN = FIXT / "walk_v1_golden" / "walkability_v1.json"

RUNS = {"poi_location/cbd": ("poi_location", (-37.8136, 144.9631)),
        "poi_location/parramatta": ("poi_location", (-33.815, 151.0011)),
        "walk_categories/cbd": ("walk_categories", (-37.8136, 144.9631))}


@pytest.fixture
def version(monkeypatch):
    def _set(v):
        monkeypatch.setenv(model_version.ENV_VAR, v)
    return _set


@pytest.fixture
def streams(monkeypatch):
    for name in ("transit_stops_near", "sports_fields_near", "osm_amenities_near",
                 "rail_stops_near", "walking_trails_near", "osm_parks_near"):
        monkeypatch.setattr(walk, name, lambda *a, **k: [])
    monkeypatch.setattr(walk, "osm_parks_available", lambda: False)
    monkeypatch.setattr(walk, "road_crossings", lambda *a, **k: set())
    monkeypatch.setattr(walk, "water_crossings", lambda *a, **k: set())
    monkeypatch.setattr(walk, "_slope_assessment",
                        lambda *a, **k: (1.0, "data_returned", 1.0))


@pytest.fixture(scope="module")
def sidecars(tmp_path_factory):
    """A real sidecar per fixture, so an ungated filter would bite."""
    out = {}
    for fx in ("poi_location", "walk_categories"):
        d = tmp_path_factory.mktemp(fx)
        plf.build(FIXT / fx / "overture_pois.parquet", d / plf.SIDECAR_FILE)
        out[fx] = d / plf.SIDECAR_FILE
    return out


# 2026-12-12 screening contract: fields added to both versions that describe
# the result. Everything else, the disclaimer included, must still match.
ADDED = {"poi_count_basis", "screening_contract", "coverage",
         "unique_facility_count", "amenity_source_categories",
         "slope_grade_proxy_pct"}


def _without_added(payload):
    out = {k: v for k, v in payload.items() if k not in ADDED}
    for cs in out["category_scores"].values():
        assert cs.pop("count_basis")
        for item in [cs.get("nearest"), *(cs.get("options") or [])]:
            if item:
                assert item.pop("source") == "overture_places"
    return out


def _run(monkeypatch, sidecars):
    res = {}
    for key, (fx, pt) in RUNS.items():
        def _path(f, fx=fx):
            return sidecars[fx] if f == plf.SIDECAR_FILE else FIXT / fx / f
        monkeypatch.setattr(overture, "data_path", _path)
        res[key] = _without_added(walk.walkability_score(*pt))
    return json.dumps(res, sort_keys=True, indent=1, ensure_ascii=False)


def test_v1_walkability_is_byte_identical_to_before(version, streams, sidecars,
                                                    monkeypatch):
    version("v1")
    assert _run(monkeypatch, sidecars) == GOLDEN.read_text()


def test_v2_walkability_moves_on_the_same_fixtures(version, streams, sidecars,
                                                   monkeypatch):
    # Guards the test above: the fixtures must exercise the gated changes.
    version("v2")
    actual = _run(monkeypatch, sidecars)
    # Captured using the unmodified _run and streams from af5220b with v2.
    assert actual == GOLDEN.with_name("walkability_v2.json").read_text()
    got = json.loads(actual)
    old = json.loads(GOLDEN.read_text())
    for key in RUNS:
        assert got[key] != old[key], key
    names = json.dumps(got["poi_location/cbd"])
    assert "Busy Bees at Doncaster East" in GOLDEN.read_text()
    assert "Busy Bees at Doncaster East" not in names


def test_v1_query_asks_for_nothing_new(version, monkeypatch):
    seen = {}

    def _pois(*a, **k):
        seen.update(k)
        return []
    monkeypatch.setattr(walk, "get_db", lambda: object())
    monkeypatch.setattr(walk, "pois_near_detailed", _pois)
    for name in ("transit_stops_near", "sports_fields_near", "osm_amenities_near",
                 "rail_stops_near", "walking_trails_near", "osm_parks_near"):
        monkeypatch.setattr(walk, name, lambda *a, **k: [])
    monkeypatch.setattr(walk, "osm_parks_available", lambda: False)
    version("v1")
    walk.walkability_score(-37.8136, 144.9631)
    assert seen == {"drop_meta_parks": False, "drop_misplaced": False,
                    "brand_names": False, "with_context": False}
    version("v2")
    walk.walkability_score(-37.8136, 144.9631)
    assert seen["drop_misplaced"] and seen["brand_names"] and seen["with_context"]


# Every place the v2 rules drop, with the context that drops it. v1 keeps the
# category's scenario for all of them, as the code before 2026-12-09 did
# (Collins Street Medical Clinic was already dropped by the v1 "medical
# clinic" hospital false positive).
V2_DROPS = [
    ("supermarket", "Woolworths Head Office", None, None),
    ("pharmacy", "Enovis - APAC Headquarters", None, None),
    ("doctor", "BreastScreen The Rose Clinic", None, None),
    ("doctor", "Glenelg Podiatrist", None, None),
    ("medical_center", "Foot & Leg Centre", None, None),
    ("elementary_school", "The Way Education Services", None, None),
    ("elementary_school", "Valley Creche & Kindergarten", None, None),
    ("high_school", "Ethos Migration Lawyers", None, None),
    ("hospital", "Healthcare on Collins", None, None),
    ("gym", "SKYE Suites Parramatta", None, None),
    ("sports_club_and_league", "ArchiSoccer", [], "350 Bourke St"),
    ("elementary_school", "The School For Excellence", ["adult_education"], None),
    ("doctor", "LH Chinese Medicine Clinic", ["acupuncture"], None),
    ("doctor", "Latitudes Group International", ["real_estate"], None),
    ("hospital", "Assure Programs", ["topic_concert_venue"], None),
    ("swimming_pool", "Wet", [], "W Hotel, 408 Flinders Lane"),
    ("swimming_pool", "Narellan Pools Toowoomba", ["pool_and_hot_tub_services"], None),
]


@pytest.mark.parametrize("cat,name,alt,addr", V2_DROPS)
def test_v2_rules_are_gated_off_in_v1(version, cat, name, alt, addr):
    version("v1")
    assert _match_category(cat, name, alt, addr) == CATEGORY_MAP[cat][0]
    assert _match_category(cat, name) == CATEGORY_MAP[cat][0]
    version("v2")
    assert _match_category(cat, name, alt, addr) is None


def test_v1_hospital_false_positive_is_unchanged(version):
    version("v1")
    assert _match_category("hospital", "Collins Street Medical Clinic") is None
