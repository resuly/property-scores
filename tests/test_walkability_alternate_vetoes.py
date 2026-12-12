"""Walkability category vetoes that read Overture's alternate categories and
address line (2026-12-09, second pass of the CBD nearest-facility audit).

Fixture: real records cut from the production POI file (Overture 2026-04,
overture_pois.parquet), every record carrying one of the (name, category)
pairs below, contact columns (emails, phones, socials) blanked. Each row is
checked with the alternates and address it really has, so a rule that stops
reading them, or reads them wrongly, turns a row red.
"""
from pathlib import Path

import duckdb
import pytest

from property_scores.common import model_version, overture
from property_scores.walkability import score as walk
from property_scores.walkability.score import _match_category


@pytest.fixture(autouse=True)
def _v2(monkeypatch):
    # These rules are v2 only; tests/test_walkability_v1_frozen.py pins v1.
    monkeypatch.setenv(model_version.ENV_VAR, "v2")


FIX = Path(__file__).resolve().parent / "fixtures" / "walk_categories"
POIS = FIX / "overture_pois.parquet"

# (name, Overture category, expected scenario; None = must drop)
CASES = [
    # sports: organisations, no ground in the name or the address line
    ("ArchiSoccer", "sports_club_and_league", None),
    ("Sri Lanka Cricket Sydney", "sports_club_and_league", None),
    ("Croweaters Netball Club", "sports_club_and_league", None),
    ("Drummoyne Swimming Club", "sports_club_and_league", None),
    ("Trafalgar Football Netball Club", "sports_club_and_league", None),  # 15 Reserve Rd
    ("Foster Cricket Club", "sports_club_and_league", None),  # 7 Reserve St
    # sports: clubs that are a place, by name or by the ground they give
    ("Ulladulla Netball Courts", "sports_club_and_league", "sports"),
    ("North Steyne Surf Life Saving Club", "sports_club_and_league", "sports"),
    ("Wye River SLSC", "sports_club_and_league", "sports"),
    ("Bronte Bowling Club", "sports_club_and_league", "sports"),
    ("Eastwood Croquet Club", "sports_club_and_league", "sports"),
    ("Royal Kings Park Tennis Club", "sports_club_and_league", "sports"),
    ("Walwa Golf Club", "sports_club_and_league", "sports"),
    ("Lambert Park", "sports_club_and_league", "sports"),
    ("Doveton North Cricket Club", "sports_club_and_league", "sports"),  # Power Reserve
    ("Medowie Soccer Club", "sports_club_and_league", "sports"),  # Yulong Oval
    ("West Brunswick Amateur Football Club", "sports_club_and_league", "sports"),
    # schools
    ("The School For Excellence", "elementary_school", None),  # adult_education
    ("Mr McClelland's Finishing School", "middle_school", None),
    ("YMCA OSHC - Reynella Primary School", "elementary_school", None),
    ("The Cottage OSHC", "elementary_school", None),
    ("Normanhurst Primary School", "elementary_school", "primary_school"),  # test_preparation
    ("Kelso High School", "high_school", "secondary_school"),  # arts_and_entertainment
    ("Milpera State High School", "high_school", "secondary_school"),  # language_school
    ("Australian Science & Mathematics School", "middle_school", "secondary_school"),
    # GP
    ("LH Chinese Medicine Clinic", "doctor", None),  # acupuncture
    ("Latitudes Group International", "doctor", None),  # real_estate
    ("Quantum Pain Management", "doctor", None),  # acupuncture, name says nothing
    ("Greencross Vets Maroochydore", "medical_center", None),
    ("Australian Hearing Hub", "doctor", None),
    ("Robina 7 Day Doctors and Acupuncture", "doctor", "gp_clinic"),
    ("Port Kennedy General Practice", "doctor", "gp_clinic"),  # chiropractor
    ("Redfern Health Centre", "medical_center", "gp_clinic"),  # real_estate
    ("Next Practice Erina", "doctor", "gp_clinic"),  # family_practice + naturopathic
    ("MyClinic", "medical_center", "gp_clinic"),
    ("Kylie Sartori Naturopathy", "doctor", None),  # name only, no veto alternate
    # hospital
    ("Assure Programs", "hospital", None),
    ("Greenfield Parade Car Park", "hospital", None),
    ("Oshgroup Pty LTD", "hospital", None),
    ("Barwon Health", "hospital", "hospital"),
    ("Trundle Multi Purpose Service", "hospital", "hospital"),
    ("The Park Centre for Mental Health", "hospital", "hospital"),
    ("Peter MacCallum Cancer Centre", "hospital", "hospital"),
    ("Northeast Health Wangaratta", "hospital", "hospital"),  # emergency_room alt
    ("Epworth Geelong", "hospital", "hospital"),
    # A practice inside Geelong Hospital: the address says hospital, the
    # record is not one.
    ("Geelong Cardiology Practice", "hospital", None),
    # pool
    ("Wet", "swimming_pool", None),  # address "W Hotel, 408 Flinders Lane"
    ("Narellan Pools Toowoomba", "swimming_pool", None),
    ("Crown Promenade Pool & Gymnasium", "swimming_pool", None),
    ("Hyatt Swimming Pool", "swimming_pool", None),
    ("Alpha Pools", "swimming_pool", None),  # pool_and_hot_tub_services only
    ("Everlast Pool Builders Geelong", "swimming_pool", None),  # name only
    ("Manly Aquatic Centre", "swimming_pool", "pool"),  # hotel alternate
    ("Binnaway Memorial Swimming Pool", "swimming_pool", "pool"),  # pool_cleaning
]
# Same club, two records: the one whose address gives its ground stays; the
# one with only a street address drops ("Queens Park" is the suburb).
BY_ADDRESS = [
    ("Queens Park Soccer Club", "Coker Park, 181 Wharf Street", "sports"),
    ("Queens Park Soccer Club", "181 Wharf St", None),
]


def _rows():
    return duckdb.sql(f"""
        SELECT names.primary, categories.primary,
               coalesce(categories.alternate, []::VARCHAR[]), addresses[1].freeform
        FROM read_parquet('{POIS}')""").fetchall()


ROWS = _rows()


@pytest.mark.parametrize("name,cat,expected", CASES)
def test_real_record(name, cat, expected):
    hits = [(alt, addr) for n, c, alt, addr in ROWS if n == name and c == cat]
    assert hits, (name, cat)
    for alt, addr in hits:
        assert _match_category(cat, name, alt, addr) == expected, (name, alt, addr)


@pytest.mark.parametrize("name,addr,expected", BY_ADDRESS)
def test_sports_club_address(name, addr, expected):
    hits = [(c, alt, a) for n, c, alt, a in ROWS if n == name and a == addr]
    assert len(hits) == 1
    c, alt, a = hits[0]
    assert _match_category(c, name, alt, a) == expected


def test_vetoes_need_the_context():
    # Without alternates / address the vetoes cannot fire: these are the
    # records only the context catches.
    assert _match_category("swimming_pool", "Wet") == "pool"
    assert _match_category("swimming_pool", "Wet", [], "W Hotel, 408 Flinders Lane") is None
    assert _match_category("doctor", "Latitudes Group International") == "gp_clinic"
    assert _match_category("doctor", "Latitudes Group International", ["real_estate"]) is None
    assert _match_category("elementary_school", "The School For Excellence") == "primary_school"


@pytest.fixture
def fixture_data(monkeypatch):
    monkeypatch.setattr(overture, "data_path", lambda f: FIX / f)


CBD = (-37.8136, 144.9631)


def test_query_returns_alternates_and_address(fixture_data):
    db = overture.get_db()
    rows = overture.pois_near_detailed(db, *CBD, 1500, with_context=True)
    wet = [r for r in rows if r[4] == "Wet"]
    assert wet and len(wet[0]) == 7
    assert list(wet[0][5]) == [] and wet[0][6] == "W Hotel, 408 Flinders Lane"
    lh = [r for r in rows if r[4] == "LH Chinese Medicine Clinic"][0]
    assert "acupuncture" in lh[5]
    # Default shape unchanged for the other callers.
    assert all(len(r) == 5 for r in overture.pois_near_detailed(db, *CBD, 1500))


def test_walkability_nearest_skips_the_cbd_errors(fixture_data, monkeypatch):
    for name in ("transit_stops_near", "sports_fields_near", "osm_amenities_near",
                 "rail_stops_near", "walking_trails_near", "osm_parks_near"):
        monkeypatch.setattr(walk, name, lambda *a, **k: [])
    monkeypatch.setattr(walk, "osm_parks_available", lambda: False)
    monkeypatch.setattr(walk, "road_crossings", lambda *a, **k: set())
    monkeypatch.setattr(walk, "water_crossings", lambda *a, **k: set())
    monkeypatch.setattr(walk, "_slope_assessment",
                        lambda *a, **k: (1.0, "data_returned", 1.0))
    cats = walk.walkability_score(*CBD)["category_scores"]
    nearest = {k: (v.get("nearest") or {}).get("name") for k, v in cats.items()}
    # LH Chinese Medicine (125 m) was the nearest GP; MyClinic (190 m) is.
    assert nearest.get("gp_clinic") == "MyClinic"
    for scenario in ("pool", "hospital", "primary_school", "secondary_school"):
        assert scenario not in nearest or nearest[scenario] is None, (scenario, nearest)
