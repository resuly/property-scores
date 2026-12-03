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

NEVER = {"Regulation under CLM Act not required"}
NO_LONGER = {
    "Contamination formerly regulated under the CLM Act",
    "Contamination formerly regulated under the POEO Act",
    "Contamination was addressed via the planning process (EP&A Act)",
}
RELAXED = NEVER | NO_LONGER  # relaxed when the entry is NEARBY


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
    # no-longer-regulated on the address itself keeps the pre-fix score
    ("Contamination formerly regulated under the CLM Act", 10),
    ("Contamination formerly regulated under the POEO Act", 10),
    ("Contamination was addressed via the planning process (EP&A Act)", 10),
    ("Contamination currently regulated under CLM Act", 10),
    ("Ongoing maintenance required to manage residual contamination (CLM Act)", 10),
])
def test_on_site_entry_band_by_status(monkeypatch, mclass, expected):
    feat = (FIXTURE["alstonville_feature"] if mclass in NEVER
            else _feature_with_class(mclass))
    a = feat["attributes"]
    _serve(monkeypatch, [feat])
    sites = cs._nsw_epa_sites(a["Latitude"], a["Longitude"])
    assert sites[0]["distance_m"] == 0
    assert cs._epa_to_score(sites) == expected


@pytest.mark.parametrize("metres, never_expected, no_longer_expected", [
    (70, 55, 10),   # inside _ON_SITE_M: treated as the address itself
    (75, 55, 10),   # boundary is inclusive
    (80, 85, 85),   # just outside: a different, nearby site
])
def test_on_site_boundary_for_the_two_tiers(monkeypatch, metres,
                                            never_expected, no_longer_expected):
    assert cs._ON_SITE_M == 75
    for feat, expected in ((FIXTURE["alstonville_feature"], never_expected),
                           (FIXTURE["albury_gasworks_feature"], no_longer_expected)):
        a = feat["attributes"]
        _serve(monkeypatch, [feat])
        # step a little under/over so rounding lands on the intended metre
        sites = cs._nsw_epa_sites(*_north_of(a["Latitude"], a["Longitude"], metres))
        assert sites[0]["distance_m"] == metres
        assert cs._epa_to_score(sites) == expected, (a["ManagementClass"], metres)


def test_albury_gasworks_anchor_still_scores_active_on_site(monkeypatch):
    """Truth anchor data/truth_anchors/contamination_anchors.csv: score<=14."""
    monkeypatch.setattr(cs, "_detect_state", lambda *a: "NSW")
    _serve(monkeypatch, [FIXTURE["albury_gasworks_feature"]])
    r = cs.contamination_score(*FIXTURE["albury_anchor_point"])
    assert r["score"] <= 14
    assert r["on_site"]["epa_active"] is True
    assert r["on_site"]["epa_remediated"] is False
    assert r["on_site"]["epa_regulation_not_required"] is False


def test_never_regulated_on_site_reports_not_active(monkeypatch):
    monkeypatch.setattr(cs, "_detect_state", lambda *a: "NSW")
    a = FIXTURE["alstonville_feature"]["attributes"]
    _serve(monkeypatch, [FIXTURE["alstonville_feature"]])
    r = cs.contamination_score(a["Latitude"], a["Longitude"])
    assert r["score"] == 55
    assert r["on_site"]["epa_active"] is False
    # never regulated is not "remediated": it has its own flag
    assert r["on_site"]["epa_remediated"] is False
    assert r["on_site"]["epa_regulation_not_required"] is True


def test_nearby_never_regulated_entry_sets_no_on_site_flag(monkeypatch):
    monkeypatch.setattr(cs, "_detect_state", lambda *a: "NSW")
    _serve(monkeypatch, [FIXTURE["alstonville_feature"]])
    r = cs.contamination_score(*FIXTURE["alstonville_query_point"])
    assert r["on_site"]["epa_regulation_not_required"] is False
    assert r["on_site"]["epa_remediated"] is False
    assert r["on_site"]["epa_active"] is False


def test_on_site_flags_for_mixed_entries(monkeypatch):
    """Not-required plus a remediated VIC-style record at the address: both
    facts are reported; an active entry still wins over remediated."""
    never = {"name": "n", "issue": "Service Station", "distance_m": 10,
             "geom": "point", "source": "NSW EPA CLR",
             "management_class": "Regulation under CLM Act not required"}
    # shape of the existing remediated-path test records (test_contamination.py)
    remediated = {"name": "r", "issue": "Site remediated", "distance_m": 20,
                  "geom": "point", "source": "VIC EPA PSR"}
    active = {"name": "a", "issue": "Landfill", "distance_m": 30,
              "geom": "point", "source": "NSW EPA CLR",
              "management_class": "Contamination currently regulated under CLM Act"}
    monkeypatch.setattr(cs, "_detect_state", lambda *a: "NSW")

    def run(sites):
        monkeypatch.setattr(cs, "_nsw_epa_sites", lambda *a, **k: [dict(s) for s in sites])
        cs._contam_cache.clear()
        return cs.contamination_score(-33.9, 151.2)

    r = run([never, remediated])
    assert r["on_site"]["epa_regulation_not_required"] is True
    assert r["on_site"]["epa_remediated"] is True
    assert r["on_site"]["epa_active"] is False
    r = run([never, active])
    assert r["on_site"]["epa_regulation_not_required"] is True
    assert r["on_site"]["epa_remediated"] is False
    assert r["on_site"]["epa_active"] is True
    assert r["score"] == 10


def test_no_longer_regulated_nearby_is_not_an_on_site_flag(monkeypatch):
    monkeypatch.setattr(cs, "_detect_state", lambda *a: "NSW")
    a = FIXTURE["albury_gasworks_feature"]["attributes"]
    _serve(monkeypatch, [FIXTURE["albury_gasworks_feature"]])
    r = cs.contamination_score(*_north_of(a["Latitude"], a["Longitude"], 150))
    assert r["score"] == 85
    assert not any(r["on_site"][k] for k in (
        "epa_active", "epa_remediated", "epa_regulation_not_required"))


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


def test_relaxed_sets_are_exactly_the_official_statuses():
    official = {k.lower() for k in FIXTURE["all_classes_with_counts_20261203"]}
    # a typo would silently disable the relaxation
    assert cs._NSW_NEVER_REGULATED <= official
    assert cs._NSW_NO_LONGER_REGULATED <= official
    assert cs._NSW_NEVER_REGULATED == {s.lower() for s in NEVER}
    assert cs._NSW_NO_LONGER_REGULATED == {s.lower() for s in NO_LONGER}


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


# --- an inactive on-site record must not hide nearby active entries --------
# Review finding 2026-12-03: _epa_to_score returned 55 as soon as the address
# carried an inactive record, skipping an active point 75-250 m away, so the
# parcel scored HIGHER (55) than the same parcel without the record (45).

def _nsw(name, distance_m, mclass, issue="Service Station"):
    return {"name": name, "issue": issue, "distance_m": distance_m,
            "geom": "point", "source": "NSW EPA CLR", "management_class": mclass}


_NEARBY_ACTIVE = _nsw("active 150 m", 150,
                      "Contamination currently regulated under CLM Act")
_ON_SITE_NEVER = _nsw("never on site", 20, "Regulation under CLM Act not required")
_ON_SITE_REMEDIATED_VIC = {"name": "vic remediated", "issue": "Site remediated",
                           "distance_m": 20, "geom": "point",
                           "source": "VIC EPA PSR"}
_NEARBY_ACTIVE_VIC = {"name": "vic active", "distance_m": 150, "geom": "point",
                      "issue": "Current Service Station. Requires assessment and/or clean up",
                      "source": "VIC EPA PSR"}


@pytest.mark.parametrize("on_site_entry, nearby", [
    (_ON_SITE_NEVER, _NEARBY_ACTIVE),
    (_ON_SITE_REMEDIATED_VIC, _NEARBY_ACTIVE_VIC),
], ids=["nsw_not_required_on_site", "vic_remediated_on_site"])
def test_inactive_on_site_record_never_raises_the_score(on_site_entry, nearby):
    without = cs._epa_to_score([dict(nearby)])
    with_record = cs._epa_to_score(sorted([dict(on_site_entry), dict(nearby)],
                                          key=lambda s: s["distance_m"]))
    assert without == 45
    assert with_record <= without
    assert with_record == 45


def test_inactive_on_site_record_alone_keeps_55():
    assert cs._epa_to_score([dict(_ON_SITE_NEVER)]) == 55
    assert cs._epa_to_score([dict(_ON_SITE_REMEDIATED_VIC)]) == 55
    # a far active entry (85 band) does not lift it above the 55 cap
    far = _nsw("far active", 1500, "Contamination currently regulated under CLM Act")
    assert cs._epa_to_score([dict(_ON_SITE_NEVER), far]) == 55


def test_on_site_flags_and_label_unchanged_with_nearby_active(monkeypatch):
    monkeypatch.setattr(cs, "_detect_state", lambda *a: "NSW")
    monkeypatch.setattr(cs, "_nsw_epa_sites", lambda *a, **k: [
        dict(_ON_SITE_NEVER), dict(_NEARBY_ACTIVE)])
    r = cs.contamination_score(-33.9, 151.2)
    assert r["score"] == 45
    assert r["label"] == "Elevated Mapped Risk"
    assert r["on_site"]["epa_active"] is False
    assert r["on_site"]["epa_remediated"] is False
    assert r["on_site"]["epa_regulation_not_required"] is True
