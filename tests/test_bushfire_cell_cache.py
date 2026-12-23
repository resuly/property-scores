"""v2 scores every address on its own; v1 keeps the shared-cell answers.

The ~330 m cell cache holds the whole result, so the first address asked about
in a cell decided in_zone / outside for all of them. Macgregor ACT read in_zone
at a point where the official ACT map has no polygon. v2 shares only the fire
history. v1 is Foundit's pinned model, so it must not move:
tests/fixtures/bushfire_v1/golden.json is what commit 89bafb2, the code before
the change, returned for the request sequence in `_replay`. Do not re-record it
from newer code.
"""
import json
from pathlib import Path

import pytest

from property_scores.bushfire import cache, score
from property_scores.common import model_version

GOLDEN = Path(__file__).parent / "fixtures" / "bushfire_v1" / "golden.json"

# One cell (rounds to the same 0.003 degree step), about 130 m apart.
IN_ZONE = (-35.2100, 149.0100)
OUTSIDE = (-35.2110, 149.0108)
ERROR = {"error": {"code": 500, "message": "Error performing query"}}
FIRES = {"features": [{"attributes": {"FireYear": 201920, "Label": "2019-20 Wildfire"}}]}


class World:
    """Real scoring path; only the network, rasters and BAL are replaced.

    Fuel, slope and elevation differ between the two houses, as they do on the
    ground, so any value borrowed from the neighbour shows up in the payload.
    """

    def __init__(self, monkeypatch):
        self.state = "ACT"
        self.official = {IN_ZONE: {"features": [{"attributes": {"Hazard_Category": "1"}}]},
                         OUTSIDE: {"features": []}}
        self.fire_body = FIRES
        self.fire_boxes = []
        for name in ("_detect_state", "_query_arcgis", "_overlay_check",
                     "_vegetation_fuel", "_terrain_slope"):
            monkeypatch.setattr(score, name, getattr(self, name)
                                if name != "_overlay_check" else self._overlay(score._overlay_check))
        monkeypatch.setattr(score.requests, "get", self._get)
        monkeypatch.setattr("property_scores.bal_prescreen.bal_prescreen", self._bal)
        self.restart()

    def restart(self):
        cache._cache.clear()
        getattr(cache, "_fire", {}).clear()  # absent in the recorded code

    def _detect_state(self, lat, lng):
        return self.state

    def _query_arcgis(self, url, lat, lng, **kw):
        return self.official[(lat, lng)]

    def _overlay(self, real):
        def check(state, lat, lng):
            if state == "ACT":
                return real(state, lat, lng)
            hit = bool(self.official[(lat, lng)]["features"])
            return (("moderate", ["Vegetation Buffer"], "Vegetation Buffer", True, "local_library")
                    if hit else (None, [], None, True, "local_library"))
        return check

    def _vegetation_fuel(self, lat, lng):
        near = (lat, lng) == IN_ZONE
        return {"land_cover_class": 10 if near else 50, "land_cover_label": "x",
                "fuel_risk": 0.9 if near else 0.3, "has_nearby_trees": near}

    def _terrain_slope(self, lat, lng):
        deg, elev = (9.0, 580) if (lat, lng) == IN_ZONE else (2.0, 566)
        return {"slope_deg": deg, "mean_slope_deg": deg,
                "max_slope_deg": deg * 1.5, "elevation_m": elev}

    def _get(self, url, params=None, **kw):
        self.fire_boxes.append(params.get("geometry") or params.get("CQL_FILTER"))
        body = self.fire_body

        class Response:
            ok = True

            @staticmethod
            def json():
                return body
        return Response()

    def _bal(self, lat, lng, *, state, elevation, slope_deg, overlay):
        return {"indicative_bal": f"{overlay[0]}/{elevation}/{slope_deg}"}


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setenv(model_version.ENV_VAR, "v2")
    w = World(monkeypatch)
    yield w
    w.restart()


def _replay(world):
    """Every answer of a fixed request sequence, both orders in one cell."""
    out = {}
    for state in ("ACT", "NSW", "VIC"):
        world.state = state
        for body_name, body in (("fires", FIRES), ("error", ERROR), ("none", {"features": []})):
            if state == "VIC" and body_name == "fires":
                body = {"features": [{"properties": {"firetype": "Bushfire", "season": 2020}}]}
            world.fire_body = body
            for order_name, order in (("in_first", (IN_ZONE, OUTSIDE)),
                                      ("out_first", (OUTSIDE, IN_ZONE))):
                world.restart()
                out[f"{state}/{body_name}/{order_name}"] = [
                    score.bushfire_score(*p, quick=quick)
                    for quick in (False, True) for p in order + order]
    return out


@pytest.mark.parametrize("version", ["v1", None])
def test_v1_answers_the_same_sequence_exactly_as_before(world, monkeypatch, version):
    if version:
        monkeypatch.setenv(model_version.ENV_VAR, version)
    else:
        monkeypatch.delenv(model_version.ENV_VAR)
    assert json.dumps(_replay(world)) == json.dumps(json.loads(GOLDEN.read_text()))


@pytest.mark.parametrize("state", ["ACT", "NSW"])
def test_v2_gives_the_same_payload_whichever_neighbour_asks_first(world, state):
    world.state = state
    assert cache._key(*IN_ZONE, "") == cache._key(*OUTSIDE, "")
    alone = {}
    for point in (IN_ZONE, OUTSIDE):
        world.restart()
        alone[point] = score.bushfire_score(*point)
    for order in ((IN_ZONE, OUTSIDE), (OUTSIDE, IN_ZONE)):
        world.restart()
        for point in order + order:
            assert score.bushfire_score(*point) == alone[point]
    inside, outside = alone[IN_ZONE], alone[OUTSIDE]
    assert (inside["official_zone_status"], outside["official_zone_status"]) == (
        "in_zone", "outside")
    assert (inside["slope"]["elevation_m"], outside["slope"]["elevation_m"]) == (580, 566)
    assert inside["indicative_bal"]["bal"].endswith("/580/9.0")
    assert outside["indicative_bal"]["bal"] == "None/566/2.0"
    assert inside["score"] < outside["score"]


def test_v2_reads_fire_history_once_per_cell_around_its_centre(world):
    world.state = "NSW"
    for point in (IN_ZONE, OUTSIDE):
        assert score.bushfire_score(*point)["fire_history"]["total_fires"] == 1
    first = world.fire_boxes[:]
    world.restart()
    score.bushfire_score(*OUTSIDE)
    assert len(first) == 1 and world.fire_boxes == first * 2


@pytest.mark.parametrize("state", ["NSW", "VIC"])
@pytest.mark.parametrize("body", [ERROR, {**ERROR, "features": []}, {}])
def test_v2_an_error_body_is_not_zero_fires_and_is_not_kept(world, state, body):
    world.state, world.fire_body = state, body
    out = score.bushfire_score(*IN_ZONE)
    assert "fire_history" not in out
    assert out["coverage"]["fire_history"] == "unavailable"
    world.fire_body = {"features": []}
    out = score.bushfire_score(*OUTSIDE)
    assert out["fire_history"]["total_fires"] == 0
    assert out["coverage"]["fire_history"] == "data_returned"
    assert len(world.fire_boxes) == 2


def test_v2_a_failed_fire_read_is_not_kept(world, monkeypatch):
    world.state = "NSW"
    real = score.requests.get

    def timeout(*a, **k):
        raise score.requests.Timeout()

    monkeypatch.setattr(score.requests, "get", timeout)
    assert "fire_history" not in score.bushfire_score(*IN_ZONE)
    monkeypatch.setattr(score.requests, "get", real)
    assert score.bushfire_score(*OUTSIDE)["fire_history"]["total_fires"] == 1


def test_v2_a_cell_across_a_border_keeps_each_states_fire_history(world):
    world.state = "ACT"
    assert "fire_history" not in score.bushfire_score(*IN_ZONE)
    world.state = "NSW"
    assert score.bushfire_score(*OUTSIDE)["fire_history"]["total_fires"] == 1
    world.state = "VIC"
    world.fire_body = {"features": []}
    assert score.bushfire_score(*OUTSIDE)["fire_history"]["total_fires"] == 0


def test_v2_an_unanswered_check_is_not_outside_and_does_not_stick(world):
    answer = world.official[OUTSIDE]
    assert score.bushfire_score(*IN_ZONE)["official_zone_status"] == "in_zone"
    world.official[OUTSIDE] = None  # what _query_arcgis returns on a timeout
    out = score.bushfire_score(*OUTSIDE)
    assert out["official_zone_status"] == "unavailable"
    assert out["coverage"]["official_overlay"] == "unavailable"
    assert out["bushfire_zones"] == []
    world.official[OUTSIDE] = answer
    assert score.bushfire_score(*OUTSIDE)["official_zone_status"] == "outside"
