"""v2 asks the official contour about the address itself; v1 keeps its ~110 m grid."""

import pytest

from property_scores.common import model_version
from property_scores.noise import aircraft

EDGE = -37.70030  # contour edge: everything north of it is inside
INSIDE, OUTSIDE = (-37.70027, 144.9), (-37.70033, 144.9)  # about 7 m apart


@pytest.fixture(autouse=True)
def contour(monkeypatch):
    asked = []

    def vic(lat, lng):
        asked.append((lat, lng))
        if lat <= EDGE:
            return None
        return {"zone_code": "MAEO1", "zone_desc": "x", "anef_min": 25, "anef_max": 30,
                "lga": None, "airfield": "Melbourne Airport", "source": "test"}

    monkeypatch.setattr(aircraft, "_query_vic", vic)
    monkeypatch.setattr(aircraft, "_query_defence", lambda lat, lng: None)
    aircraft._aircraft_cached.cache_clear()
    yield asked
    aircraft._aircraft_cached.cache_clear()


@pytest.mark.parametrize("order", [(INSIDE, OUTSIDE), (OUTSIDE, INSIDE)])
def test_v2_separates_neighbours_on_either_side_of_the_line(monkeypatch, order):
    monkeypatch.setenv(model_version.ENV_VAR, "v2")
    codes = {p: aircraft.aircraft_noise_penalty(*p)["zone_code"] for p in order}
    assert codes == {INSIDE: "MAEO1", OUTSIDE: None}


def test_v1_still_asks_about_the_grid_point(monkeypatch, contour):
    monkeypatch.setenv(model_version.ENV_VAR, "v1")
    for p in (INSIDE, OUTSIDE):
        aircraft.aircraft_noise_penalty(*p)
    assert contour == [(-37.7, 144.9)]
