"""WA: the Perth Airport SPP 5.1 ANEF layer is gone, Defence stays.

WA DPLH confirmed in writing on 2026-11-30 that the Perth Airport SPP 5.1
ANEF (DPLH-046, SLIP MapServer layer 77) is under the DPLH licence agreement,
not CC BY. We hold no such agreement, so the engine must not query it at all.
A WA point with no Defence hit is now not_assessed (only Defence was
checked), never a Perth contour hit and never a confident no_overlay.

Every source is stubbed so this runs on a clean checkout. The HTTP session is
replaced by a recorder: any request at all from the WA path, and any request
to slip.wa.gov.au from any path, fails the test. Defence runs for real
against a synthetic band so the WA Defence hit goes through _query_defence.
"""
import pytest

from property_scores.common.au_state import detect_state
from property_scores.noise import aircraft


class _RecordingSession:
    def __init__(self):
        self.urls = []

    def get(self, url, *a, **k):
        self.urls.append(url)
        raise AssertionError(f"unexpected HTTP request: {url}")


# Square band around RAAF Pearce (Bullsbrook WA), ANEF 30.
_PEARCE_BAND = {
    "type": "Feature",
    "properties": {"anef_min": 30, "airfield": "RAAF Base Pearce"},
    "geometry": {"type": "Polygon", "coordinates": [[
        [115.98, -31.70], [116.05, -31.70], [116.05, -31.64],
        [115.98, -31.64], [115.98, -31.70]]]},
}

PERTH_CBD = (-31.9523, 115.8613)
REDCLIFFE = (-31.9380, 115.9440)  # beside Perth Airport, inside old SPP 5.1
BROOME = (-17.9614, 122.2359)
KALGOORLIE = (-30.7490, 121.4660)
PEARCE = (-31.6700, 116.0150)


@pytest.fixture
def env(monkeypatch, request):
    sess = _RecordingSession()
    monkeypatch.setattr(aircraft, "_session", sess)
    calls = []

    def rec(name, hit=None):
        def _q(lat, lng):
            calls.append(name)
            return hit
        return _q

    monkeypatch.setattr(aircraft, "_query_vic", rec("vic"))
    monkeypatch.setattr(aircraft, "_query_nsw", rec("nsw"))
    monkeypatch.setattr(aircraft, "_query_qld", rec("qld"))
    monkeypatch.setattr(aircraft, "_query_gold_coast", rec("gc"))
    monkeypatch.setattr(aircraft, "_defence_loaded", True)
    monkeypatch.setattr(aircraft, "_defence_features", [_PEARCE_BAND])
    aircraft._aircraft_cached.cache_clear()
    request.addfinalizer(aircraft._aircraft_cached.cache_clear)
    return sess, calls, rec


def test_wa_source_is_gone_from_the_module():
    assert not hasattr(aircraft, "_query_wa")
    assert not hasattr(aircraft, "_WA_SLIP_URL")
    assert "WA" not in aircraft._CIVILIAN_ANEF_STATES


@pytest.mark.parametrize("label,pt", [
    ("perth_cbd", PERTH_CBD), ("redcliffe", REDCLIFFE),
    ("broome", BROOME), ("kalgoorlie", KALGOORLIE)])
def test_wa_without_defence_hit_is_not_assessed_and_sends_nothing(env, label, pt):
    sess, calls, _ = env
    assert detect_state(*pt) == "WA", label
    r = aircraft.aircraft_noise_penalty(*pt)
    assert r["assessment"] == "not_assessed", (label, r)
    assert r["penalty_db"] == 0.0 and r["zone_code"] is None, r
    assert r["source"] == "national", r
    assert sess.urls == [], sess.urls
    assert calls == [], calls  # no civilian state query for WA


def test_wa_defence_hit_still_reported(env):
    sess, calls, _ = env
    assert detect_state(*PEARCE) == "WA"
    r = aircraft.aircraft_noise_penalty(*PEARCE)
    assert r["source"] == "defence", r
    assert r["anef_min"] == 30 and "Pearce" in str(r), r
    assert r["penalty_db"] > 0, r
    assert r.get("assessment") != "not_assessed", r
    assert sess.urls == []


def test_melbourne_and_brisbane_unchanged(env):
    sess, calls, _ = env
    mel = aircraft.aircraft_noise_penalty(-37.8136, 144.9631)
    assert calls == ["vic"] and mel["assessment"] == "no_overlay", mel
    calls.clear()
    bne = aircraft.aircraft_noise_penalty(-27.4698, 153.0251)
    assert calls == ["qld", "gc"] and bne["assessment"] == "no_overlay", bne
    assert sess.urls == []


def test_civilian_hits_still_flow(env, monkeypatch):
    _, calls, rec = env
    monkeypatch.setattr(aircraft, "_query_qld", rec("qld", {
        "anef_min": 25, "zone_code": "ANEF 25-30",
        "airfield": "Brisbane Airport", "source": "qld_bcc"}))
    r = aircraft.aircraft_noise_penalty(-27.4187, 153.0700)
    assert r["source"] == "qld_bcc" and r["anef_min"] == 25, r


def test_sydney_unchanged(env):
    sess, calls, _ = env
    syd = aircraft.aircraft_noise_penalty(-33.9152, 151.1688)  # Sydenham
    assert syd["assessment"] == "not_assessed", syd
    assert "Kingsford Smith" in syd["zone_desc"], syd
    calls.clear()
    west = aircraft.aircraft_noise_penalty(-33.75, 150.69)  # Penrith, off box
    assert calls == ["nsw", "gc"] and west["assessment"] == "no_overlay", west
    assert sess.urls == []


def test_no_slip_url_left_in_the_aircraft_module():
    import inspect
    src = inspect.getsource(aircraft)
    assert "slip.wa.gov.au" not in src
    assert "MapServer/77" not in src
