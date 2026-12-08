"""Category tightening for walkability (2026-12-09 nearest-facility audit).

Every (category, name) pair below is a real Overture 2026-04 record that the
live panel showed, or a real record the rule must keep.
"""
import pytest

from property_scores.common import model_version
from property_scores.walkability.score import CATEGORY_MAP, _match_category


@pytest.fixture(autouse=True)
def _v2(monkeypatch):
    # These rules are v2 only; tests/test_walkability_v1_frozen.py pins v1.
    monkeypatch.setenv(model_version.ENV_VAR, "v2")


DROP = [
    # schools
    ("elementary_school", "द वे एजुकेसन सर्भिसेज मेलबर्न", "primary_school"),
    ("elementary_school", "The Way Education Services", "primary_school"),
    ("elementary_school", "Valley Creche & Kindergarten", "primary_school"),
    ("elementary_school", "Hastings Pre-School Kindergarten", "primary_school"),
    ("high_school", "Ethos Migration Lawyers", "secondary_school"),
    # GP
    ("doctor", "BreastScreen The Rose Clinic", "gp_clinic"),
    ("medical_center", "Foot & Leg Centre", "gp_clinic"),
    ("doctor", "Glenelg Podiatrist", "gp_clinic"),
    # hospital
    ("hospital", "Healthcare on Collins", "hospital"),
    ("hospital", "Collins Street Medical Clinic", "hospital"),
    # gym in a hotel
    ("gym", "SKYE Suites Parramatta", "fitness"),
    # head offices
    ("supermarket", "Woolworths Head Office", "supermarket"),
    ("pharmacy", "Enovis - APAC Headquarters", "pharmacy"),
    ("child_care_and_day_care", "MindChamps Australia Headquarters", "childcare"),
]

KEEP = [
    ("elementary_school", "St Mary's Memorial School - Glenelg", "primary_school"),
    ("elementary_school", "Oakleigh Primary School and Kindergarten", "primary_school"),
    ("high_school", "Brigidine College", "secondary_school"),
    ("doctor", "Malouf Family Medical Practice", "gp_clinic"),
    ("doctor", "Footscray Medical Centre", "gp_clinic"),
    ("hospital", "Royal Parramatta Private Hospital", "hospital"),
    ("hospital", "Montserrat Day Hospitals", "hospital"),
    ("hospital", "Royal Melbourne Hospital Clinic", "hospital"),
    ("gym", "The Alley Gym", "fitness"),
    ("supermarket", "Melbourne Elizabeth Street Supermarket", "supermarket"),
    ("elementary_school", "Our Lady of Mercy Primary & Pre-Primary & Kindergarten",
     "primary_school"),
    ("gym", "Headquarters Fitness Centre", "fitness"),
    ("cafe", "Headquarters on Henley", "cafe"),
    ("sports_and_recreation_venue", "Athletics field", "sports"),
]


@pytest.mark.parametrize("cat,name,scenario", DROP)
def test_drops(cat, name, scenario):
    # The category alone still maps to the scenario: it is the name that drops it.
    assert CATEGORY_MAP[cat][0] == scenario
    assert _match_category(cat, name) is None


@pytest.mark.parametrize("cat,name,scenario", KEEP)
def test_keeps(cat, name, scenario):
    assert _match_category(cat, name) == scenario


def test_sports_clubs_need_a_place():
    # Name alone (no address passed): organisations drop, places stay.
    assert CATEGORY_MAP["sports_club_and_league"][0] == "sports"
    assert _match_category("sports_club_and_league", "ArchiSoccer") is None
    assert _match_category("sports_club_and_league", "Sri Lanka Cricket Sydney") is None
    assert _match_category("sports_club_and_league", "Bronte Bowling Club") == "sports"
