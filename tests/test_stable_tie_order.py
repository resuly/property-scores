"""Facilities at the same distance come back in one order on every request.

Anchor (2026-12-18 production comparison, same address asked twice):
contamination.industrial.sites[0]/[1] (two sites both named Shell),
walkability library options[1]/[2], and park `nearest` plus options[0]/[1]
(Royal National Park / Ironbark Flat Picnic Area) swapped between requests,
because ties on distance kept whatever order the database returned the rows in.
"""
import random

import pytest

from property_scores.common import model_version
from property_scores.contamination import score as cs
from property_scores.walkability import score as walk

LAT, LNG = -37.8, 145.0
SHUFFLES = 40


@pytest.fixture(autouse=True)
def _v2(monkeypatch):
    """The stable order is v2 only; v1 tests below switch back explicitly."""
    monkeypatch.setenv(model_version.ENV_VAR, "v2")


# ---------------------------------------------------------------- walkability

@pytest.fixture
def run_walk(monkeypatch):
    def _run(pois, **streams):
        monkeypatch.setattr(walk, "get_db", lambda: object())
        monkeypatch.setattr(walk, "osm_parks_available", lambda: True)
        monkeypatch.setattr(walk, "pois_near_detailed", lambda *a, **k: list(pois))
        for name in ("transit_stops_near", "sports_fields_near",
                     "osm_amenities_near", "rail_stops_near",
                     "walking_trails_near", "osm_parks_near"):
            rows = list(streams.get(name, ()))
            monkeypatch.setattr(walk, name, lambda *a, _r=rows, **k: _r)
        monkeypatch.setattr(walk, "road_crossings", lambda *a, **k: set())
        monkeypatch.setattr(walk, "water_crossings", lambda *a, **k: set())
        monkeypatch.setattr(walk, "_slope_assessment",
                            lambda *a, **k: (1.0, "data_returned", 1.0))
        return walk.walkability_score(LAT, LNG)
    return _run


def _shuffled(rows, seed):
    rows = list(rows)
    random.Random(seed).shuffle(rows)
    return rows


def _names(options):
    return [o["name"] for o in options]


# Same whole-metre distance (the 0.3 m gaps are below the published precision),
# different names, different coordinates.
LIBRARIES = [
    ("library", 400.2, 145.0010, -37.8010, "Carlton Library"),
    ("library", 400.4, 145.0020, -37.8020, "Brunswick Library"),
    ("library", 400.1, 145.0030, -37.8030, "Alpha Library"),
    ("library", 700.0, 145.0040, -37.8040, "Far Library"),
]


def test_library_options_stable_when_distances_tie(run_walk):
    outs = [run_walk(_shuffled(LIBRARIES, s))["category_scores"]["library"]
            for s in range(SHUFFLES)]
    first = outs[0]
    assert _names(first["options"]) == ["Alpha Library", "Brunswick Library",
                                        "Carlton Library"]
    for o in outs[1:]:
        assert o["options"] == first["options"]
        assert o["nearest"] == first["nearest"]
        assert o["distance_m"] == first["distance_m"]


def test_park_nearest_matches_options_zero_across_streams(run_walk):
    """OSM park polygon vs an Overture park place 0.4 m apart."""
    overture_rows = [("park", 812.4, 151.0300, -34.0700,
                      "Ironbark Flat Picnic Area")]
    osm_rows = [("park", 812.0, 151.0500, -34.0900, "Royal National Park")]
    outs = []
    for s in range(SHUFFLES):
        # Both the stream order and the order inside the merged list vary.
        parks = _shuffled(overture_rows + osm_rows, s)
        outs.append(run_walk(
            [r for r in parks if r in overture_rows],
            osm_parks_near=[r for r in parks if r in osm_rows],
        )["category_scores"]["park"])
    first = outs[0]
    assert _names(first["options"]) == ["Ironbark Flat Picnic Area",
                                        "Royal National Park"]
    assert first["nearest"]["name"] == first["options"][0]["name"]
    for o in outs[1:]:
        assert o["options"] == first["options"]
        assert o["nearest"] == first["nearest"]


def test_same_named_sites_tie_break_on_coordinates(run_walk):
    rows = [("library", 500.0, 145.0030, -37.8030, "City Library"),
            ("library", 500.0, 145.0010, -37.8010, "City Library"),
            ("library", 500.0, 145.0020, -37.8020, "City Library")]
    outs = [run_walk(_shuffled(rows, s))["category_scores"]["library"]
            for s in range(SHUFFLES)]
    assert outs[0]["nearest"]["lng"] == 145.001
    for o in outs[1:]:
        assert o["options"] == outs[0]["options"]
        assert o["nearest"] == outs[0]["nearest"]


def test_tie_order_does_not_change_distance_or_score(run_walk):
    """Rounding is for ordering only: the raw nearest distance still scores."""
    a = run_walk(LIBRARIES)
    b = run_walk(_shuffled(LIBRARIES, 3))
    assert a["score"] == b["score"]
    lib = a["category_scores"]["library"]
    assert lib["distance_m"] == 400  # raw minimum 400.1, not the first-listed row
    assert lib["decay"] == b["category_scores"]["library"]["decay"]


def test_a_nearer_row_still_comes_first(run_walk):
    rows = [("library", 300.0, 145.0, -37.8, "Zed Library"),
            ("library", 301.6, 145.1, -37.8, "Aaa Library")]
    opts = run_walk(rows)["category_scores"]["library"]["options"]
    assert _names(opts) == ["Zed Library", "Aaa Library"]


# --------------------------------------------------------------- contamination

def _industrial(monkeypatch, rows):
    monkeypatch.setattr(cs, "get_db", lambda: object())
    monkeypatch.setattr(cs, "pois_near_detailed", lambda *a, **k: list(rows))
    return cs._industrial_proximity(LAT, LNG)


SHELLS = [
    ("gas_station", 120.4, 145.0011, -37.8011, "Shell"),
    ("gas_station", 119.6, 145.0099, -37.8099, "Shell"),   # also 120 m
    ("gas_station", 119.8, 145.0050, -37.8050, "Caltex"),
    ("auto_repair", 300.0, 145.0070, -37.8070, "Bob's Mechanics"),
]


def test_industrial_sites_stable_when_distances_tie(monkeypatch):
    outs = [_industrial(monkeypatch, _shuffled(SHELLS, s))
            for s in range(SHUFFLES)]
    first = outs[0]
    assert [(x["name"], x["lng"]) for x in first["sites"]] == [
        ("Caltex", 145.005), ("Shell", 145.0011), ("Shell", 145.0099),
        ("Bob's Mechanics", 145.007)]
    for o in outs[1:]:
        assert o == first
    assert first["nearest_m"] == 120
    assert first["nearest_type"] == "gas station"


# ------------------------------------------------------------------------ v1
# Foundit is pinned to v1 and its output must not move: v1 keeps the old
# distance-only sort (stable, so equal distances follow the input order) and
# the old strict raw-distance `nearest`.

@pytest.fixture
def v1(monkeypatch):
    monkeypatch.setenv(model_version.ENV_VAR, "v1")


def test_v1_walkability_keeps_the_legacy_order(run_walk, v1):
    # Raw-distance order, no rounding, no name key.
    cs_ = run_walk(LIBRARIES)["category_scores"]["library"]
    assert _names(cs_["options"]) == ["Alpha Library", "Carlton Library",
                                      "Brunswick Library"]
    assert cs_["nearest"]["name"] == "Alpha Library"

    # Exact ties keep the input order, whichever way it comes.
    tied = [("library", 500.0, 145.0 + i * 0.001, -37.8, n)
            for i, n in enumerate(["Zed Library", "Mid Library", "Abe Library",
                                   "Bob Library"])]
    for rows in (tied, tied[::-1]):
        opts = run_walk(rows)["category_scores"]["library"]["options"]
        assert _names(opts) == [r[4] for r in rows][:3]


def test_v1_industrial_sites_keep_the_legacy_order(monkeypatch, v1):
    out = _industrial(monkeypatch, SHELLS)
    assert [(x["name"], x["distance_m"]) for x in out["sites"]] == [
        ("Shell", 120), ("Shell", 120), ("Caltex", 120),
        ("Bob's Mechanics", 300)]
    assert [x["lng"] for x in out["sites"][:3]] == [145.0011, 145.0099, 145.005]
    rev = _industrial(monkeypatch, SHELLS[::-1])
    assert [x["lng"] for x in rev["sites"][:3]] == [145.005, 145.0099, 145.0011]
