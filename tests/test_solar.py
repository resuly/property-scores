"""Solar Resource contract tests. Every network input is stubbed."""

import pytest
from fastapi.testclient import TestClient

from property_scores.solar import score as ss


@pytest.fixture(autouse=True)
def _isolated_shared_cache(tmp_path, monkeypatch):
    """Point the shared SQLite cache at a per-test file (never ./data)."""
    monkeypatch.setattr(ss, "_CACHE_DB", str(tmp_path / "solar_cache.sqlite"))


def _solar(pvout=1500.0):
    return {
        "ghi_kwh_m2": 1600.0,
        "dni_kwh_m2": 1700.0,
        "gti_kwh_m2": 1800.0,
        "pvout_kwh_kwp": pvout,
        "optimal_tilt_deg": 31,
        "temp_avg_c": 15.2,
        "elevation_m": 42,
        "source_metadata": {
            "retrieved_at_ms": 1_788_012_279_987,
            "dataset_version": "1.7",
            "layers": {
                "GHI": {"period": {"from": "satregion", "to": "2025"},
                        "updated": "2026-04-01", "version": "2.2.68"},
                "DNI": {"period": {"from": "satregion", "to": "2025"},
                        "updated": "2026-04-01", "version": "2.2.68"},
                "PVOUT_csi": {"period": {"from": "satregion", "to": "2025"},
                              "updated": "2026-04-01", "version": "2.2.68"},
                "OPTA": {"period": {"from": "satregion", "to": "2025"},
                         "updated": "2026-04-01", "version": "2.2.68"},
            },
        },
    }


def test_resource_contract_separates_field_resolutions(monkeypatch):
    monkeypatch.setattr(ss, "_fetch_solar_data", lambda *_: _solar())

    out = ss.solar_score(-37.81, 144.96)

    assert out["product"] == "solar_resource"
    assert out["assessment_level"] == "regional_resource"
    assert out["open_horizon"] is True
    assert out["roof_model"] == {
        "roof_planes_modelled": False,
        "usable_area_modelled": False,
        "shading_modelled": False,
    }
    assert out["spatial_resolution_m"]["ghi_kwh_m2_year"] == 250
    assert out["spatial_resolution_m"]["pvout_kwh_kwp_year"] == 1000
    assert out["spatial_resolution_m"]["optimal_tilt_deg"] == 4000
    assert out["source"] == "Global Solar Atlas 2.0"
    assert out["licence"] == "CC BY 4.0"
    assert out["source_metadata"]["vintage"]["pvout"]["period_to"] == "2025"


def test_score_is_resource_only_and_orientation_changes_scenario_not_score(monkeypatch):
    monkeypatch.setattr(ss, "_fetch_solar_data", lambda *_: _solar(1750.0))

    optimal = ss.solar_score(-37.81, 144.96, roof_area_m2=50,
                             orientation="optimal")
    east = ss.solar_score(-37.81, 144.96, roof_area_m2=50,
                          orientation="east")

    assert optimal["score"] == east["score"] == 80
    assert optimal["estimated_annual_kwh"] == 17_500
    assert east["estimated_annual_kwh"] == 14_875
    assert east["generation_scenario"]["status"] == \
        "gross_open_horizon_scenario"
    assert "not validated usable roof area" in \
        east["generation_scenario"]["area_semantics"]
    assert "tree shading" in east["generation_scenario"]["not_modelled"]


@pytest.mark.parametrize(
    ("pvout", "expected_score", "expected_label"),
    [
        (2000, 100, "Excellent Solar Potential"),
        (1500, 60, "Good Solar Potential"),
        (1250, 40, "Moderate Solar Potential"),
        (1000, 20, "Low Solar Potential"),
        (750, 0, "Poor Solar Potential"),
    ],
)
def test_current_score_anchors(monkeypatch, pvout, expected_score, expected_label):
    monkeypatch.setattr(ss, "_fetch_solar_data", lambda *_: _solar(pvout))
    out = ss.solar_score(-37.81, 144.96)
    assert out["score"] == expected_score
    assert out["label"] == expected_label


@pytest.mark.parametrize("area", [0, -1, "50"])
def test_generation_scenario_rejects_invalid_area_before_fetch(monkeypatch, area):
    monkeypatch.setattr(ss, "_fetch_solar_data", lambda *_: _solar())
    with pytest.raises(ValueError, match="positive number"):
        ss.solar_score(-37.81, 144.96, roof_area_m2=area)


def test_unknown_orientation_is_not_silently_treated_as_east(monkeypatch):
    monkeypatch.setattr(ss, "_fetch_solar_data", lambda *_: _solar())
    with pytest.raises(ValueError, match="orientation must be"):
        ss.solar_score(-37.81, 144.96, orientation="north-east")


def test_upstream_failure_still_returns_rights_and_level(monkeypatch):
    monkeypatch.setattr(ss, "_fetch_solar_data", lambda *_: None)
    out = ss.solar_score(-37.81, 144.96)
    assert out["score"] is None
    assert out["assessment_level"] == "regional_resource"
    assert out["licence"] == "CC BY 4.0"


def test_batch_footprint_is_context_not_fake_usable_roof(monkeypatch):
    from property_scores.api import main

    monkeypatch.setattr(main, "building_footprint_m2", lambda *_: 123.4)
    monkeypatch.setattr(main, "get_db", lambda: object())
    monkeypatch.setattr(main, "solar_score", lambda *_args, **kwargs: {
        "score": 50,
        "estimated_annual_kwh": None,
        "received_kwargs": kwargs,
    })

    out = main._solar_with_footprint(-37.81, 144.96)

    assert out["received_kwargs"] == {}
    assert out["estimated_annual_kwh"] is None
    assert out["building_context"]["building_footprint_m2"] == 123
    assert out["building_context"]["used_in_generation_estimate"] is False
    assert "not a per-unit share or usable roof area" in \
        out["building_context"]["semantics"]


def test_missing_footprint_keeps_explicit_building_context_contract(monkeypatch):
    from property_scores.api import main

    monkeypatch.setattr(main, "building_footprint_m2", lambda *_: None)
    monkeypatch.setattr(main, "get_db", lambda: object())
    monkeypatch.setattr(main, "solar_score", lambda *_args, **_kwargs: {
        "score": 50, "estimated_annual_kwh": None,
    })

    out = main._solar_with_footprint(-37.81, 144.96)

    assert out["building_context"]["status"] == "unavailable"
    assert out["building_context"]["building_footprint_m2"] is None
    assert out["building_context"]["used_in_generation_estimate"] is False


@pytest.mark.parametrize(
    "query",
    [
        "orientation=north-east",
        "roof_area=0",
        "roof_area=-1",
        "roof_area=nan",
    ],
)
def test_solar_route_rejects_invalid_scenario_inputs_without_500(query):
    from property_scores.api.main import app

    response = TestClient(app).get(
        f"/scores/solar?lat=-37.81&lng=144.96&{query}")

    assert response.status_code == 422


def test_malformed_gsa_annual_block_degrades_to_unavailable(monkeypatch):
    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"annual": None}

    monkeypatch.setattr(ss.requests, "get", lambda *_args, **_kwargs: Response())

    out = ss.solar_score(-37.81, 144.96)

    assert out["score"] is None
    assert out["label"] == "Data unavailable"


def test_malformed_gsa_layer_metadata_degrades_to_unavailable(monkeypatch):
    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "annual": {
                    "data": {"GHI": 1600.0, "PVOUT_csi": 1500.0},
                    "metadata": {"layers": ["not", "an", "object"]},
                },
            }

    monkeypatch.setattr(ss.requests, "get", lambda *_args, **_kwargs: Response())

    out = ss.solar_score(-37.81, 144.96)

    assert out["score"] is None
    assert out["label"] == "Data unavailable"


@pytest.mark.parametrize("bad_pvout", ["not-a-number", float("nan"), [1500], True])
def test_malformed_gsa_numeric_metric_degrades_to_unavailable(
        monkeypatch, bad_pvout):
    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "annual": {
                    "data": {"GHI": 1600.0, "PVOUT_csi": bad_pvout},
                    "metadata": {},
                },
            }

    monkeypatch.setattr(ss.requests, "get", lambda *_args, **_kwargs: Response())

    out = ss.solar_score(-37.81, 144.96)

    assert out["score"] is None
    assert out["label"] == "Data unavailable"


@pytest.mark.parametrize(
    ("path", "target"),
    [
        ("/solar", "https://daleads.com.au/property-scores/solar/"),
        ("/heat-island",
         "https://daleads.com.au/property-scores/heat-island/"),
        ("/landscape-openness",
         "https://daleads.com.au/property-scores/view-quality/"),
    ],
)
def test_retired_embedded_pages_redirect_to_canonical_truth(path, target):
    from property_scores.api.main import app

    response = TestClient(app).get(path, follow_redirects=False)

    assert response.status_code == 308
    assert response.headers["location"] == target


def test_embedded_score_index_uses_current_public_boundaries():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1]
              / "property_scores/api/static/index.html").read_text(
                  encoding="utf-8")

    assert "Solar Resource" in source
    assert "Neighbourhood Heat" in source
    assert "Landscape Openness" in source
    assert "ERA5 Summer Mean" not in source
    assert "Est. Annual (50m" not in source
    assert "View Quality" not in source


# --- shared cross-worker cache -------------------------------------------
# 2026-11-29: the per-process dict let two workers re-fetch GSA separately, so
# the same address returned different source_metadata.retrieved_at_ms.

def _gsa_response(ts):
    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"annual": {
                "data": {"GHI": 1600.0, "DNI": 1700.0, "PVOUT_csi": 1500.0,
                         "GTI_opta": 1800.0, "OPTA": 31, "TEMP": 15.2,
                         "ELE": 42},
                "metadata": {"ts": ts, "version": {"data": "1.7"},
                             "layers": {}},
            }}
    return Response()


def _new_worker():
    """Simulate a fresh uvicorn worker: no connection state, same SQLite file."""
    from property_scores.common import result_cache
    for conn in result_cache._conns.values():
        conn.close()
    result_cache._conns.clear()
    result_cache._locks.clear()
    # A new process also starts with empty in-memory state: drop any
    # module-level cache container in the solar module (mapping/list/set).
    # Without this, a regression to a per-process dict would look shared.
    for name, value in vars(ss).items():
        if "cache" in name.lower() and isinstance(value, (dict, list, set)):
            value.clear()


def test_two_workers_share_one_upstream_fetch_and_one_retrieved_at(monkeypatch):
    calls = []

    def fake_get(*_args, **_kwargs):
        calls.append(1)
        # Every real upstream hit stamps a different metadata.ts.
        return _gsa_response(1_788_000_000_000 + len(calls) * 33_000)

    monkeypatch.setattr(ss.requests, "get", fake_get)

    first = ss.solar_score(-37.9140, 145.1300)
    _new_worker()
    second = ss.solar_score(-37.9140, 145.1300)

    assert len(calls) == 1, "second worker must not re-fetch upstream"
    assert first["source_metadata"]["retrieved_at_ms"] == 1_788_000_033_000
    assert (second["source_metadata"]["retrieved_at_ms"]
            == first["source_metadata"]["retrieved_at_ms"])
    assert second == first
    # Nearby point in the same ~110 m cell shares the entry too.
    near = ss._fetch_solar_data(-37.91401, 145.13001)
    assert near["source_metadata"]["retrieved_at_ms"] == 1_788_000_033_000
    assert len(calls) == 1


def test_upstream_failure_is_not_cached(monkeypatch):
    calls = []

    def flaky_get(*_args, **_kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise ss.requests.ConnectionError("down")
        return _gsa_response(1_788_000_000_000)

    monkeypatch.setattr(ss.requests, "get", flaky_get)

    assert ss._fetch_solar_data(-37.9140, 145.1300) is None
    _new_worker()
    again = ss._fetch_solar_data(-37.9140, 145.1300)

    assert len(calls) == 2, "a failure must be retried, not served from cache"
    assert again["source_metadata"]["retrieved_at_ms"] == 1_788_000_000_000


def test_unusable_shared_cache_falls_back_to_direct_fetch(monkeypatch, tmp_path):
    monkeypatch.setattr(ss, "_CACHE_DB", str(tmp_path / "no_such_dir" / "c.sqlite"))
    monkeypatch.setattr(ss.requests, "get",
                        lambda *_a, **_k: _gsa_response(1_788_000_000_000))

    result = ss._fetch_solar_data(-37.9140, 145.1300)

    assert result["source_metadata"]["retrieved_at_ms"] == 1_788_000_000_000


def test_concurrent_cold_misses_converge_on_the_first_stored_payload(monkeypatch):
    """Worker A misses and is still waiting on upstream when worker B misses,
    fetches and stores. A must not overwrite B's row, and must answer with it."""
    calls = []
    answers = {}

    def fake_get(*_args, **_kwargs):
        calls.append(1)
        n = len(calls)
        if n == 1:
            # While A's request is in flight, B runs its whole miss path.
            answers["b"] = ss._fetch_solar_data(-37.9140, 145.1300)
        return _gsa_response(1_788_000_000_000 + n * 33_000)

    monkeypatch.setattr(ss.requests, "get", fake_get)
    answers["a"] = ss._fetch_solar_data(-37.9140, 145.1300)

    assert len(calls) == 2
    b_ts = answers["b"]["source_metadata"]["retrieved_at_ms"]
    assert b_ts == 1_788_000_066_000  # B stored first
    assert answers["a"]["source_metadata"]["retrieved_at_ms"] == b_ts
    _new_worker()
    later = ss._fetch_solar_data(-37.9140, 145.1300)
    assert later["source_metadata"]["retrieved_at_ms"] == b_ts
    assert len(calls) == 2


def test_result_cache_put_default_still_replaces(tmp_path):
    """noise relies on the default last-writer-wins put; keep_fresh_ttl is opt-in."""
    from property_scores.common import result_cache as rc
    db = str(tmp_path / "rc.sqlite")
    rc.put(db, "k", {"v": 1})
    rc.put(db, "k", {"v": 2})
    assert rc.get(db, "k") == {"v": 2}
    rc.put(db, "k", {"v": 3}, keep_fresh_ttl=3600)
    assert rc.get(db, "k") == {"v": 2}
    rc.put(db, "k", {"v": 4}, keep_fresh_ttl=0)
    assert rc.get(db, "k") == {"v": 4}
