"""WA: the DWER floodplain mapping must not reach the flood score.

Its licence does not allow commercial use or onward supply. The shard stays on
the box (da_leads owns the library), so these tests build one with the real
production props around a real address and prove the engine ignores it, asks no
remote service instead, and says the official mapping was not assessed.
"""
import json

import duckdb
import pytest

from property_scores.common import model_version
from property_scores.flood import local_overlays as lo
from property_scores.flood import score as fs
from property_scores.flood import study_depth

# 59 Cygnus Parade Waterford, production inputs recorded 2026-12-13.
WATERFORD = (-32.01695976, 115.89709688)
INPUTS = {
    "water_proximity": {"max_occurrence_pct": 95, "nearest_water_m": 92,
                        "wet_cells": 6, "flood_cells": 8, "total_cells": 121,
                        "mean_occurrence_pct": 57},
    "hand": {"hand_m": 1.6, "point_elev_m": 1.6, "drainage_elev_m": 0.0,
             "relief_m": 8.2, "uncertain": False, "source": "lidar_5m_local"},
    "design_rainfall": {"ifd_1pct_1h_mm": 43.0, "ifd_1pct_6h_mm": 90.1,
                        "grid_dist_deg": 0.1,
                        "source": "BOM 2016 IFD (CC BY 4.0)"},
}
PROPS = {"desc": "Active", "source": "wa_flood",
         "category": "Perth (Fremantle to Walyunga & Canning Bridge to "
                     "Brookton Highway)"}


@pytest.fixture(params=["Floodway", "Flood fringe"])
def wa_library(request, tmp_path, monkeypatch):
    """The real shard shape with a polygon over the address."""
    (tmp_path / "shards").mkdir()
    path = tmp_path / "shards" / "wa_hazard_flood.duckdb"
    con = duckdb.connect(str(path))
    con.execute("LOAD spatial")
    con.execute("CREATE TABLE features (category VARCHAR, source VARCHAR, "
                "state VARCHAR, props JSON, geom GEOMETRY)")
    lat, lng = WATERFORD
    con.execute(
        "INSERT INTO features VALUES ('flood', 'wa_hazard_flood', 'wa', ?, "
        "ST_MakeEnvelope(?, ?, ?, ?))",
        [json.dumps({**PROPS, "code": request.param}),
         lng - .01, lat - .01, lng + .01, lat + .01])
    con.close()
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "build_id": "fx", "generated_at": "2026-12-13", "version": 1,
        "sources": {"wa_hazard_flood": {
            "category": "flood", "state": "wa", "rows": 1, "build_id": "fx",
            "file": "shards/wa_hazard_flood.duckdb",
            "bytes": path.stat().st_size}}}))
    monkeypatch.setattr(lo, "FEATURES_MANIFEST", str(manifest))
    monkeypatch.setattr(lo, "_reader", None)
    yield request.param
    if lo._reader is not None:
        lo._reader.close()
    lo._reader = None


@pytest.fixture(params=["v1", "v2"])
def engine(request, monkeypatch):
    monkeypatch.setenv(model_version.ENV_VAR, request.param)

    def no_network(url, **k):
        raise AssertionError(f"unexpected HTTP request: {url}")

    monkeypatch.setattr(fs.requests, "get", no_network)
    for name, key in (("_water_proximity_local", "water_proximity"),
                      ("_hand_local", "hand"), ("_query_ifd", "design_rainfall")):
        monkeypatch.setattr(fs, name, lambda *a, _k=key, **k: INPUTS[_k])
    monkeypatch.setattr(study_depth, "depth_at", lambda lat, lng: None)


def test_mapped_address_scores_without_the_mapping(wa_library, engine):
    out = fs.flood_score(*WATERFORD)
    assert out["state"] == "WA"
    assert out["flood_zones"] == [] and out["zone_count"] == 0
    assert out["official_layer"] == "none"
    assert "overlay_basis" not in out
    assert "was not assessed" in out["official_layer_note"]
    # Our own evidence still carries a number, the same for both mapped codes
    # (a floodway polygon used to pull this address to 10-20).
    assert (out["score"], out["label"]) == (22, "High Risk")
    assert out["hand"] == INPUTS["hand"]
    blob = json.dumps(out).lower()
    assert "wa floodplain" not in blob and "fringe" not in blob


def test_payload_is_the_same_with_and_without_the_shard(
        wa_library, engine, monkeypatch, tmp_path):
    mapped = fs.flood_score(*WATERFORD)
    monkeypatch.setattr(lo, "FEATURES_MANIFEST", str(tmp_path / "absent.json"))
    monkeypatch.setattr(lo, "FEATURES_DB", str(tmp_path / "absent.duckdb"))
    assert fs.flood_score(*WATERFORD) == mapped


def test_no_second_route_to_the_source():
    assert "wa" not in lo.TRUST
    assert "WA" not in fs.ENDPOINTS
    for code in ("Floodway", "Flood fringe"):
        assert lo._classify("wa_hazard_flood", {**PROPS, "code": code}) is None


def test_other_states_keep_their_trust_class():
    assert lo.TRUST == {"vic": "full", "act": "full",
                        "nsw": "hit_only", "qld": "hit_only"}
    assert set(fs._OFFICIAL_NOT_ASSESSED_NOTE) == {"WA"}
