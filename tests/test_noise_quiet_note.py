"""confidence_note must not call an area quiet when the level it sits beside is loud.

The quiet-end correction looks only at the road model's raw output, so it also
fires next to a railway or an airport. Measured on the production result cache
on 2026-12-12: 1,006 of 8,259 points carrying the "Quiet, low-density area"
sentence were labelled Loud or Very Loud.
"""
import pytest

from property_scores.noise import score as ns
from property_scores.noise import transfer

ADELAIDE = (-34.95, 138.60)  # no measured-validation bias note in SA
_RAIL = [(2, "Main line", 20.0, 12, 8, 138.6001, -34.95)]


def _setup(monkeypatch, *, rail, version, raw=50.0):
    monkeypatch.setenv("PROPERTY_SCORES_MODEL_VERSION", version)
    for name in ("aadt_near", "nfdh_near", "roads_near", "rail_near",
                 "gtfs_rail_near", "buildings_in_radius"):
        monkeypatch.setattr(ns, name, lambda *a, **k: [])
    if rail:
        monkeypatch.setattr(ns, "gtfs_rail_near", lambda *a, **k: list(_RAIL))
    monkeypatch.setattr(ns, "get_db", lambda *a, **k: object())
    monkeypatch.setattr(ns, "buildings_to_arrays", lambda *a, **k: None)
    monkeypatch.setattr(ns, "barrier_attenuation", lambda *a, **k: 0.0)
    monkeypatch.setattr(ns, "terrain_attenuation", lambda *a, **k: 0.0)
    monkeypatch.setattr(ns, "aircraft_noise_penalty",
                        lambda *a, **k: dict(ns._AIRCRAFT_EXCLUDED,
                                             assessment="no_overlay"))
    monkeypatch.setattr(ns, "_TRANSFER_ENABLED", True)
    monkeypatch.setattr(transfer, "transfer_lden",
                        lambda *a, **k: (52.0, raw, True))
    store = {}
    monkeypatch.setattr(ns, "_cache_get", lambda db, k, ttl: store.get(k))
    monkeypatch.setattr(ns, "_cache_put", lambda db, k, v: store.__setitem__(k, v))
    return store


def test_loud_site_is_not_called_quiet(monkeypatch):
    _setup(monkeypatch, rail=True, version="v2")
    r = ns.noise_score(*ADELAIDE, 500)
    assert r["label"] in ("Loud", "Very Loud"), r["label"]
    assert "quiet" not in r["confidence_note"].lower()
    # Still disclosed as an extrapolation, and still low confidence.
    assert "extrapolated" in r["confidence_note"]
    assert r["low_confidence"] is True


def test_quiet_site_keeps_its_sentence(monkeypatch):
    _setup(monkeypatch, rail=False, version="v2")
    r = ns.noise_score(*ADELAIDE, 500)
    assert r["label"] in ("Quiet", "Very Quiet"), r["label"]
    assert r["confidence_note"].startswith("Quiet, low-density area")


def test_no_extrapolation_no_note(monkeypatch):
    _setup(monkeypatch, rail=True, version="v2", raw=65.0)
    r = ns.noise_score(*ADELAIDE, 500)
    assert "extrapolated" not in (r["confidence_note"] or "")


def test_v1_wording_is_frozen_and_only_the_note_differs(monkeypatch):
    _setup(monkeypatch, rail=True, version="v1")
    v1 = ns.noise_score(*ADELAIDE, 500)
    assert v1["confidence_note"].startswith(
        "Quiet, low-density area below the model's calibrated range; this "
        "estimate is extrapolated. Verify on site.")
    _setup(monkeypatch, rail=True, version="v2")
    v2 = ns.noise_score(*ADELAIDE, 500)
    assert {k for k in v1 if v1[k] != v2.get(k)} == {"confidence_note"}
    assert v1.keys() == v2.keys()


def test_shared_cache_never_crosses_versions(monkeypatch):
    store = _setup(monkeypatch, rail=True, version="v1")
    ns.noise_score(*ADELAIDE, 500)
    (v1_key,) = store
    assert ":qn2" not in v1_key  # the v1 cache key is unchanged
    assert ":ax5" not in v1_key
    monkeypatch.setenv("PROPERTY_SCORES_MODEL_VERSION", "v2")
    r = ns.noise_score(*ADELAIDE, 500)
    assert not r.get("cached")
    assert "quiet" not in r["confidence_note"].lower()


def test_v2_result_from_the_old_contour_lookup_is_not_served(monkeypatch):
    store = _setup(monkeypatch, rail=True, version="v2")
    ns.noise_score(*ADELAIDE, 500)
    (key,) = store
    assert ns.noise_score(*ADELAIDE, 500).get("cached")
    store[key.replace(":ax5", "")] = store.pop(key)  # the slot used before the change
    assert not ns.noise_score(*ADELAIDE, 500).get("cached")


@pytest.mark.parametrize("label,quiet", [
    ("Very Quiet", True), ("Quiet", True), ("Moderate", False),
    ("Loud", False), ("Very Loud", False)])
def test_note_follows_the_published_label(monkeypatch, label, quiet):
    monkeypatch.setenv("PROPERTY_SCORES_MODEL_VERSION", "v2")
    assert ns._quiet_end_note(label).startswith("Quiet") is quiet
