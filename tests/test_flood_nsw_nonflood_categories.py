"""NSW statewide flood layer: non-flood categories and Forbes "Area 1".

The Planning Portal Flood Planning Map (Hazard MapServer layer 230) that
nsw_hazard_flood is baked from carries two categories that are not flood
mapping at all, which `_NSW_CATEGORY_KIND.get(cat, "moderate")` scored as a
moderate official flood hit:

* "Transitional Land": SEPP (Precincts - Western Parkland City) 2021 s 3.2,
  South West Growth Centre land not yet fully planned.
* "Cultural Heritage Landscape Area": SEPP (Precincts - Central River City)
  2021 Part 3.7 s 3.32, the Rouse Hill House Estate setting.

Both model versions drop them (Bo, 2026-12-18: v2 first, then v1 with the
customer notice). Score model v2 also names Forbes LEP 2013 cl 7.9 "Area 1"
(high flood risk subdivision control) as "flood" explicitly instead of leaving
it to the "moderate" default; v1 keeps the default there. Every Area 1 point
found sits inside a Flood Planning Area as well, so the worst class there was
already "flood".

v1 (Foundit's pinned model) is frozen everywhere else: the golden file
tests/fixtures/nsw_nonflood_v1_golden.json was first produced by the code
before either change (commit 7f4bdc4); the v1 change re-recorded only the
entries for the two non-flood categories, and v1 must reproduce it byte for
byte.

Fixture rows are real bytes from the production nsw_hazard_flood shard; see
the fixture's `_provenance`. The "stacked" cases borrow a real polygon for a
real props row because no polygon of the two non-flood categories intersects
any other category in the production shard.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

duckdb = pytest.importorskip("duckdb")

from property_scores.common import model_version
from property_scores.flood import local_overlays as lo
from property_scores.flood import score as fs
from property_scores.flood import study_depth

FIX = Path(__file__).parent / "fixtures"
DATA = json.loads((FIX / "nsw_nonflood_categories_20261218.json").read_text())
GOLDEN = FIX / "nsw_nonflood_v1_golden.json"
COUNCIL = json.loads((FIX / "flood_council_layers_20261105.json").read_text())["rows"]

NON_FLOOD = ("Transitional Land", "Cultural Heritage Landscape Area")
CASES = {c["category"]: c for c in DATA["cases"]}
CATEGORY_PROPS = {c["category"]: c["props"] for c in DATA["category_props"]}

# Fixed non-overlay inputs, so the overlay is the only thing that differs
# between cases and versions. Shapes match the production payload's recorded
# inputs (tests/fixtures/flood_council_layers_20261105.json).
STUB_INPUTS = {
    "water_proximity": {"max_occurrence_pct": 0, "nearest_water_m": None,
                        "wet_cells": 0, "flood_cells": 0, "total_cells": 121,
                        "mean_occurrence_pct": 0},
    "hand": {"hand_m": 6.0, "point_elev_m": 60.0, "drainage_elev_m": 54.0,
             "relief_m": 8.0, "uncertain": False, "source": "lidar_5m_local"},
    "design_rainfall": None,
    "flood_depth": None,
}


def _fpa_row():
    """A real Flood Planning Area row (the Area 1 case carries four)."""
    return next(r for r in CASES["Area 1"]["rows"]
                if json.loads(r["props"])["category"] == "Flood Planning Area")


def _campbelltown_row():
    return next(r for r in COUNCIL if r["source"] == "nsw_hazard_flood_campbelltown")


def _stacked_rows(category, other):
    """The non-flood case's rows plus `other` (real props) laid on the first
    non-flood polygon, so both contain the case point."""
    case = CASES[category]
    borrowed = dict(other, wkt=case["rows"][0]["wkt"], state="nsw")
    return case["rows"] + [borrowed]


def _scenarios():
    """name -> (point, rows). Order fixed: the golden file follows it."""
    out = {}
    for cat in ("Transitional Land", "Cultural Heritage Landscape Area", "Area 1"):
        out[cat] = (CASES[cat]["point"], CASES[cat]["rows"])
    for cat in NON_FLOOD:
        out[f"{cat} + state FPA"] = (CASES[cat]["point"], _stacked_rows(cat, _fpa_row()))
        out[f"{cat} + Campbelltown 1% AEP"] = (
            CASES[cat]["point"], _stacked_rows(cat, _campbelltown_row()))
    return out


SCENARIOS = _scenarios()


def _build_library(tmp_path, rows):
    """A sharded library like production's: one shard file per source."""
    shards = tmp_path / "shards"
    shards.mkdir(exist_ok=True)
    by_source: dict[str, list] = {}
    for r in rows:
        by_source.setdefault(r["source"], []).append(r)
    sources = {}
    for source, rs in by_source.items():
        path = shards / f"{source}.duckdb"
        con = duckdb.connect(str(path))
        con.execute("LOAD spatial")
        con.execute("CREATE TABLE features (category VARCHAR, source VARCHAR, "
                    "state VARCHAR, props JSON, geom GEOMETRY)")
        for r in rs:
            con.execute("INSERT INTO features VALUES (?, ?, ?, ?, ST_GeomFromText(?))",
                        [r["category"], r["source"], r["state"], r["props"], r["wkt"]])
        con.close()
        sources[source] = {"category": "flood", "state": "nsw",
                           "file": f"shards/{source}.duckdb", "rows": len(rs),
                           "bytes": path.stat().st_size, "build_id": source}
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"build_id": "fx", "generated_at": "2026-12-18",
                                    "sources": sources, "version": 1}))
    return manifest


def _use_library(monkeypatch, manifest):
    if lo._reader is not None:
        lo._reader.close()
    monkeypatch.setattr(lo, "FEATURES_MANIFEST", str(manifest))
    monkeypatch.setattr(lo, "_reader", None)


def _patch_inputs(monkeypatch):
    monkeypatch.setattr(fs, "_water_proximity_local",
                        lambda lat, lng: STUB_INPUTS["water_proximity"])
    monkeypatch.setattr(fs, "_hand_local",
                        lambda lat, lng, state=None: STUB_INPUTS["hand"])
    monkeypatch.setattr(fs, "_query_ifd", lambda lat, lng: STUB_INPUTS["design_rainfall"])
    monkeypatch.setattr(study_depth, "depth_at", lambda lat, lng: STUB_INPUTS["flood_depth"])


def _no_remote(monkeypatch):
    def _fail(*a, **k):
        raise AssertionError("the NSW library answers; no remote call expected")
    monkeypatch.setattr(fs, "_overlay_check", _fail)


def snapshot(tmp_path, monkeypatch) -> str:
    """Everything v1 returns for these categories, serialised. Used to write
    the golden file (at the pre-change commit) and to compare against it."""
    out = {"classify": {}, "scenarios": {}}
    for cat in sorted(CATEGORY_PROPS):
        out["classify"][cat] = lo._classify("nsw_hazard_flood",
                                            json.loads(CATEGORY_PROPS[cat]))
    _patch_inputs(monkeypatch)
    _no_remote(monkeypatch)
    for i, (name, (p, rows)) in enumerate(SCENARIOS.items()):
        d = tmp_path / f"s{i}"
        d.mkdir()
        _use_library(monkeypatch, _build_library(d, rows))
        out["scenarios"][name] = {
            "point": p,
            "check": lo.check("nsw", p["lat"], p["lng"]),
            "flood_score": fs.flood_score(p["lat"], p["lng"]),
        }
    if lo._reader is not None:
        lo._reader.close()
        lo._reader = None
    return json.dumps(out, sort_keys=True, indent=1, default=str) + "\n"


@pytest.fixture
def version(monkeypatch):
    def _set(v):
        if v is None:
            monkeypatch.delenv(model_version.ENV_VAR, raising=False)
        else:
            monkeypatch.setenv(model_version.ENV_VAR, v)
    return _set


@pytest.fixture
def library(tmp_path, monkeypatch):
    """Point the overlay at a library built from `rows`; inputs stubbed."""
    _patch_inputs(monkeypatch)
    _no_remote(monkeypatch)
    n = [0]

    def _load(rows):
        n[0] += 1
        d = tmp_path / f"lib{n[0]}"
        d.mkdir()
        _use_library(monkeypatch, _build_library(d, rows))
    yield _load
    if lo._reader is not None:
        lo._reader.close()
    lo._reader = None


# --- fixture sanity: the real rows really contain the points -------------------

@pytest.mark.parametrize("name", list(SCENARIOS))
def test_every_fixture_row_contains_its_point(name):
    p, rows = SCENARIOS[name]
    con = duckdb.connect()
    con.execute("LOAD spatial")
    for r in rows:
        assert con.execute("SELECT ST_Contains(ST_GeomFromText(?), ST_Point(?, ?))",
                           [r["wkt"], p["lng"], p["lat"]]).fetchone()[0], r.get("shard_rowid")


def test_fixture_points_hit_only_the_documented_categories():
    for cat in NON_FLOOD:
        assert set(CASES[cat]["categories_at_point"]) == {cat}
    assert set(CASES["Area 1"]["categories_at_point"]) == {"Area 1", "Flood Planning Area"}


# --- the two non-flood categories, both versions ---------------------------------

@pytest.mark.parametrize("v", ["v1", "v2"])
@pytest.mark.parametrize("cat", NON_FLOOD)
def test_non_flood_category_is_not_a_flood_hit(version, cat, v):
    version(v)
    assert lo._classify("nsw_hazard_flood", json.loads(CATEGORY_PROPS[cat])) is None


@pytest.mark.parametrize("v", ["v1", "v2"])
@pytest.mark.parametrize("cat", NON_FLOOD)
def test_point_in_non_flood_area_has_no_official_hit(version, library, cat, v):
    p, rows = SCENARIOS[cat]
    library(rows)
    version(v)
    res = lo.check("nsw", p["lat"], p["lng"])
    assert res["worst"] is None and res["hit_zones"] == []
    payload = fs.flood_score(p["lat"], p["lng"])
    assert payload["flood_zones"] == []
    assert payload["official_layer"] != "hit"
    assert payload["zone_count"] == 0


@pytest.mark.parametrize("cat", NON_FLOOD)
@pytest.mark.parametrize("v,other,kind,label", [
    ("v1", "state FPA", "flood", "Flood Planning Area"),
    ("v2", "state FPA", "flood", "Flood Planning Area"),
    # Campbelltown is a v2-only council layer: in v1 neither row scores
    ("v1", "Campbelltown 1% AEP", None, None),
    ("v2", "Campbelltown 1% AEP", "flood", "Campbelltown 1% AEP flood extent"),
])
def test_other_flood_layer_still_scores_on_its_own(version, library, cat, v, other,
                                                   kind, label):
    p, rows = SCENARIOS[f"{cat} + {other}"]
    library(rows)
    version(v)
    res = lo.check("nsw", p["lat"], p["lng"])
    assert res["worst"] == kind
    zones = [label] if label else []
    assert res["hit_zones"] == zones   # the non-flood row adds no zone
    payload = fs.flood_score(p["lat"], p["lng"])
    assert payload["flood_zones"] == zones
    assert payload["zone_count"] == len(zones)
    # the whole payload is what the other layer alone gives at that point
    library([rows[-1]])
    assert fs.flood_score(p["lat"], p["lng"]) == payload


# --- Forbes Area 1: v2 only ---------------------------------------------------------

def test_v2_area_1_is_flood(version):
    version("v2")
    assert lo._classify("nsw_hazard_flood", json.loads(CATEGORY_PROPS["Area 1"])) == (
        "flood", "Area 1")


def test_v1_area_1_keeps_the_default(version):
    version("v1")
    assert lo._classify("nsw_hazard_flood", json.loads(CATEGORY_PROPS["Area 1"])) == (
        "moderate", "Area 1")


def test_v2_area_1_point_scores_like_its_flood_planning_area(version, library):
    """Area 1 is named "flood", not "floodway": the worst class at a real Area 1
    point is still "flood" and the two zones are both counted, as before."""
    p, rows = SCENARIOS["Area 1"]
    library(rows)
    version("v2")
    res = lo.check("nsw", p["lat"], p["lng"])
    assert res["worst"] == "flood"
    assert sorted(res["hit_zones"]) == ["Area 1", "Flood Planning Area"]


def test_v2_other_categories_unchanged(version):
    """Only Area 1 differs between v1 and v2; the non-flood pair is out of both."""
    for cat, props in CATEGORY_PROPS.items():
        version("v1")
        v1 = lo._classify("nsw_hazard_flood", json.loads(props))
        version("v2")
        v2 = lo._classify("nsw_hazard_flood", json.loads(props))
        if cat in NON_FLOOD:
            assert v1 is None and v2 is None
        elif cat == "Area 1":
            assert v1 == ("moderate", cat) and v2 == ("flood", cat)
        else:
            assert v1 == v2, cat


def test_v2_payload_moves_only_where_expected(version, tmp_path, monkeypatch):
    """v2 against the v1 golden: only the Campbelltown stacks differ (that
    layer scores in v2 only); the Area 1 point gives the same score."""
    golden = json.loads(GOLDEN.read_text())["scenarios"]
    version("v2")
    got = json.loads(snapshot(tmp_path, monkeypatch))["scenarios"]
    a1_v1, a1_v2 = golden["Area 1"]["flood_score"], got["Area 1"]["flood_score"]
    assert (a1_v2["score"], a1_v2["label"]) == (a1_v1["score"], a1_v1["label"])
    for name in SCENARIOS:
        if name == "Area 1":
            continue
        if name.endswith("Campbelltown 1% AEP"):
            assert got[name]["check"] != golden[name]["check"], name
        else:
            assert got[name]["check"] == golden[name]["check"], name


# --- v1: byte for byte as recorded -------------------------------------------------

@pytest.mark.parametrize("v", [None, "v1"])
def test_v1_reproduces_pre_change_golden_byte_for_byte(version, tmp_path, monkeypatch, v):
    version(v)
    assert snapshot(tmp_path, monkeypatch) == GOLDEN.read_text()


def test_golden_records_the_intended_behaviour():
    """Guards the golden file itself: no hit for the non-flood pair, and the
    pre-change v1 values everywhere else (Area 1 still the default)."""
    g = json.loads(GOLDEN.read_text())
    for cat in NON_FLOOD:
        assert g["classify"][cat] is None
        assert g["scenarios"][cat]["check"]["worst"] is None
        assert g["scenarios"][cat]["check"]["hit_zones"] == []
    assert g["classify"]["Area 1"] == ["moderate", "Area 1"]
    assert g["scenarios"]["Area 1"]["check"]["worst"] == "flood"


def test_remote_fallback_excludes_the_non_flood_categories(monkeypatch):
    """Library down: layer 230 is counted remotely and must skip the two
    non-flood categories, or a Transitional Land point is called a mapped
    flood area (review 2026-12-18)."""
    from property_scores.flood import local_overlays as lo
    seen: list = []

    def _fake(url, lat, lng, *, where=None, timeout=None):
        seen.append(where)
        return False

    monkeypatch.setattr(fs, "_layer_has_features", _fake)
    worst, hits, warnings = fs._overlay_check("NSW", -33.9, 150.8)
    assert (worst, hits, warnings) == (None, [], [])
    assert len(seen) == 1 and seen[0]
    for cat in lo._NSW_NOT_FLOOD:
        assert "'" + cat + "'" in seen[0]
    assert seen[0].startswith("LAY_CLASS NOT IN (")
