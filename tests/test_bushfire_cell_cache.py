"""Neighbours share fuel, slope and fire history, never the official zone.

Until 2026-12-23 the ~330 m cell cache held the whole result, so the first
address asked about in a cell decided in_zone / outside for all of them. Macgregor
ACT read in_zone with cached: true at a point where the official ACT map has
no polygon. The polygon answers below are the ones the ACT service gives:
Hazard_Category "1" at one house, an empty feature list at the other.
"""
from collections import Counter

import pytest

from property_scores.bushfire import cache, score

# One cell (rounds to the same 0.003 degree step), about 130 m apart.
IN_ZONE = (-35.2100, 149.0100)
OUTSIDE = (-35.2110, 149.0108)
FOREST = {"land_cover_class": 10, "land_cover_label": "Tree cover",
          "fuel_risk": 0.9, "has_nearby_trees": True}


@pytest.fixture
def world(monkeypatch):
    """Real scoring path; only the network and the rasters are replaced."""
    calls = Counter()
    answers = {
        IN_ZONE: {"features": [{"attributes": {"Hazard_Category": "1"}}]},
        OUTSIDE: {"features": []},
    }

    def arcgis(url, lat, lng, **kw):
        calls["official", (lat, lng)] += 1
        return answers[(lat, lng)]

    def once(name, value):
        def read(*args):
            calls[name] += 1
            return value
        return read

    monkeypatch.setattr(score, "_detect_state", lambda *_: "ACT")
    monkeypatch.setattr(score, "_query_arcgis", arcgis)
    monkeypatch.setattr(score, "_vegetation_fuel", once("fuel", FOREST))
    monkeypatch.setattr(score, "_terrain_slope", once(
        "slope", {"slope_deg": 4.0, "mean_slope_deg": 4.0,
                  "max_slope_deg": 6.0, "elevation_m": 580}))
    monkeypatch.setattr(score, "_fire_history_local", once("fire", None))

    def bal(lat, lng, *, overlay, **kw):
        return {"indicative_bal": "BAL-FZ" if overlay[0] else "BAL-LOW"}

    monkeypatch.setattr("property_scores.bal_prescreen.bal_prescreen", bal)
    cache._cache.clear()
    yield calls, answers
    cache._cache.clear()


def _facts(point):
    out = score.bushfire_score(*point)
    return (out["official_zone_status"], out["coverage"]["official_overlay"],
            bool(out["bushfire_zones"]), out["category"], out["score"],
            out["indicative_bal"]["bal"])


EXPECTED = {
    IN_ZONE: ("in_zone", "data_returned", True, "Hazard Category 1", 10, "BAL-FZ"),
    OUTSIDE: ("outside", "checked_clear", False, None, 55, "BAL-LOW"),
}


@pytest.mark.parametrize("order", [(IN_ZONE, OUTSIDE), (OUTSIDE, IN_ZONE)])
def test_two_addresses_in_one_cell_each_get_their_own_zone(world, order):
    assert cache._key(*IN_ZONE, "ACT") == cache._key(*OUTSIDE, "ACT")
    for point in order + order:
        assert _facts(point) == EXPECTED[point]


def test_the_slow_reads_are_still_shared_by_the_cell(world):
    calls, _ = world
    first, second = (score.bushfire_score(*p) for p in (IN_ZONE, OUTSIDE))
    assert (calls["fuel"], calls["slope"], calls["fire"]) == (1, 1, 1)
    assert calls["official", OUTSIDE] == 1
    assert "cached" not in first and second["cached"] is True
    assert second["vegetation"] == FOREST and second["slope_assessment"] == "measured"


def test_an_unanswered_check_is_not_outside_and_does_not_stick(world):
    """A timeout next door to an answered address says so, then clears."""
    _, answers = world
    answer = answers[OUTSIDE]
    assert _facts(IN_ZONE)[0] == "in_zone"
    answers[OUTSIDE] = None  # what _query_arcgis returns on a timeout
    out = score.bushfire_score(*OUTSIDE)
    assert out["official_zone_status"] == "unavailable"
    assert out["coverage"]["official_overlay"] == "unavailable"
    assert out["bushfire_zones"] == []
    answers[OUTSIDE] = answer
    assert _facts(OUTSIDE) == EXPECTED[OUTSIDE]


def test_a_cell_across_a_border_keeps_each_states_fire_history(world, monkeypatch):
    calls, _ = world
    score.bushfire_score(*IN_ZONE)
    monkeypatch.setattr(score, "_detect_state", lambda *_: "NSW")
    monkeypatch.setattr(score, "_overlay_check",
                        lambda *_: (None, [], None, True, "local_library"))
    score.bushfire_score(*OUTSIDE)
    assert calls["fire"] == 2
