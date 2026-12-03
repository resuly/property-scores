"""NSW EPA ManagementClass (official "Site Status") drives active vs not.

Anchor (2026-12-03, Foundit): Alstonville, Rose Bay and Coogee parcels were
held at 45 "Elevated Mapped Risk" by service stations 94-216 m away whose
ManagementClass is "Regulation under CLM Act not required". The field was
fetched but never read, so every NSW entry scored as active contamination.

Fixture records are verbatim NSW EPA MapServer output (see the fixture's
_source); meanings are from the EPA Site Status table cited in score.py.
"""
import json
from pathlib import Path

import pytest

from property_scores.contamination import score as cs

FIXTURE = json.loads((Path(__file__).parent / "fixtures"
                      / "contamination_nsw_management_class_20261203.json").read_text())
_NEUTRAL_SIGNAL = {"status": "not_integrated", "score": None, "entries": []}
_NO_INDUSTRY = {"count_500m": 0, "nearest_m": None, "nearest_type": None,
                "sites": [], "industrial_status": "ok"}

RELAXED = {
    "Regulation under CLM Act not required",
    "Contamination formerly regulated under the CLM Act",
    "Contamination formerly regulated under the POEO Act",
    "Contamination was addressed via the planning process (EP&A Act)",
}


class _Resp:
    ok = True
    status_code = 200

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    for name in ("_historical_use_signal", "_environmental_audit_signal",
                 "_landfill_signal", "_groundwater_signal"):
        monkeypatch.setattr(cs, name, lambda *a, **k: dict(_NEUTRAL_SIGNAL))
    monkeypatch.setattr(cs, "_industrial_proximity", lambda *a: dict(_NO_INDUSTRY))
    cs._contam_cache.clear()
    yield
    cs._contam_cache.clear()


def _serve(monkeypatch, features):
    monkeypatch.setattr(cs.requests, "get",
                        lambda *a, **k: _Resp({"features": features}))


def _north_of(lat, lng, metres):
    return lat - metres / 111_320, lng  # south of the site = site is north


def _feature_with_class(mclass):
    for feat in FIXTURE["one_per_class"]:
        if feat["attributes"]["ManagementClass"] == mclass:
            return feat
    raise KeyError(mclass)


def test_adapter_carries_management_class_from_the_real_record(monkeypatch):
    _serve(monkeypatch, [FIXTURE["alstonville_feature"]])
    sites = cs._nsw_epa_sites(*FIXTURE["alstonville_query_point"])
    assert len(sites) == 1
    assert sites[0]["management_class"] == "Regulation under CLM Act not required"
    assert sites[0]["issue"] == "Service Station"
    assert 75 < sites[0]["distance_m"] < 250


def test_alstonville_not_required_servo_no_longer_drags_parcel_to_45(monkeypatch):
    monkeypatch.setattr(cs, "_detect_state", lambda *a: "NSW")
    _serve(monkeypatch, [FIXTURE["alstonville_feature"]])
    r = cs.contamination_score(*FIXTURE["alstonville_query_point"])
    assert r["score"] == 85
    assert r["label"] == cs.LABEL_MAPPED_CONTEXT
    assert r["on_site"]["epa_active"] is False
    assert r["epa_sites"][0]["management_class"] == "Regulation under CLM Act not required"


@pytest.mark.parametrize("feat", FIXTURE["one_per_class"],
                         ids=lambda f: f["attributes"]["ManagementClass"])
def test_nearby_point_band_follows_official_status(monkeypatch, feat):
    a = feat["attributes"]
    qlat, qlng = _north_of(a["Latitude"], a["Longitude"], 150)
    _serve(monkeypatch, [feat])
    sites = cs._nsw_epa_sites(qlat, qlng)
    assert 140 <= sites[0]["distance_m"] <= 160
    expected = 85 if a["ManagementClass"] in RELAXED else 45
    assert cs._epa_to_score(sites) == expected


@pytest.mark.parametrize("mclass, expected", [
    ("Regulation under CLM Act not required", 55),
    ("Contamination currently regulated under CLM Act", 10),
    ("Ongoing maintenance required to manage residual contamination (CLM Act)", 10),
])
def test_on_site_entry_keeps_review_band_or_active_band(monkeypatch, mclass, expected):
    feat = (FIXTURE["alstonville_feature"] if mclass in RELAXED
            else _feature_with_class(mclass))
    a = feat["attributes"]
    _serve(monkeypatch, [feat])
    sites = cs._nsw_epa_sites(a["Latitude"], a["Longitude"])
    assert sites[0]["distance_m"] == 0
    assert cs._epa_to_score(sites) == expected


@pytest.mark.parametrize("mclass", [
    "Regulation under CLM Act not required ",   # trailing space seen on Data.NSW
    "REGULATION UNDER CLM ACT NOT REQUIRED",
])
def test_status_match_ignores_case_and_whitespace(monkeypatch, mclass):
    feat = json.loads(json.dumps(FIXTURE["alstonville_feature"]))
    feat["attributes"]["ManagementClass"] = mclass
    _serve(monkeypatch, [feat])
    sites = cs._nsw_epa_sites(*FIXTURE["alstonville_query_point"])
    assert cs._epa_to_score(sites) == 85


@pytest.mark.parametrize("mclass", ["", None, "Some status the EPA adds later"])
def test_missing_or_unknown_status_stays_active(monkeypatch, mclass):
    feat = json.loads(json.dumps(FIXTURE["alstonville_feature"]))
    feat["attributes"]["ManagementClass"] = mclass
    _serve(monkeypatch, [feat])
    sites = cs._nsw_epa_sites(*FIXTURE["alstonville_query_point"])
    assert cs._epa_to_score(sites) == 45


def test_relaxed_set_is_exactly_the_four_official_statuses():
    official = {k.lower() for k in FIXTURE["all_classes_with_counts_20261203"]}
    assert cs._NSW_NOT_REGULATED <= official  # a typo would silently disable it
    assert cs._NSW_NOT_REGULATED == {s.lower() for s in RELAXED}


def test_other_states_ignore_a_nsw_style_status():
    vic = {"name": "x", "issue": "Current Service Station", "distance_m": 150,
           "geom": "point", "source": "VIC EPA PSR",
           "management_class": "Regulation under CLM Act not required"}
    assert cs._entry_is_active(vic) is True
    assert cs._epa_to_score([vic]) == 45


def test_disclaimer_matches_the_scoring_radii(monkeypatch):
    monkeypatch.setattr(cs, "_detect_state", lambda *a: "NSW")
    _serve(monkeypatch, [])
    d = cs.contamination_score(*FIXTURE["alstonville_query_point"])["disclaimer"]
    assert "context only" not in d
    assert "at the address itself" not in d
    for radius in ("2 km", "500 m", "1 km", "250 m", "75 m"):
        assert radius in d
    assert "\u2014" not in d
