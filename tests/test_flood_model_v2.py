"""Score model v2 (flood): CC BY council layers, VIC SBO, unverified-terrain guard.

The contract under test has two halves and both matter equally:

* v1 (the default, Foundit's pinned model) must reproduce production exactly.
  The fixtures carry the production /scores/flood score recorded at the same
  point on 2026-11-05, and v1 is asserted to equal it.
* v2 must move those same points for the documented reasons.

Fixtures are real bytes: props JSON and polygons copied verbatim from the
production feature shards, VicPlan's own /query response bodies, and the
production payload's recorded HAND / water / rainfall inputs. See each
fixture's `_provenance`.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

duckdb = pytest.importorskip("duckdb")

from property_scores.common import model_version
from property_scores.flood import local_overlays as lo
from property_scores.flood import score as fs
from property_scores.flood import study_depth

FIX = Path(__file__).parent / "fixtures"
COUNCIL = json.loads((FIX / "flood_council_layers_20261105.json").read_text())["rows"]
SBO = json.loads((FIX / "vicplan_sbo_20261105.json").read_text())["cases"]


def _row(source, needle=None):
    for r in COUNCIL:
        if r["source"] == source and (needle is None or needle in r["props"]):
            return r
    raise KeyError((source, needle))


@pytest.fixture(autouse=True)
def _reset_sbo_breaker(monkeypatch):
    monkeypatch.setattr(lo, "_sbo_state", {"fails": 0, "open_until": 0.0})


@pytest.fixture
def version(monkeypatch):
    def _set(v):
        if v is None:
            monkeypatch.delenv(model_version.ENV_VAR, raising=False)
        else:
            monkeypatch.setenv(model_version.ENV_VAR, v)
    return _set


@pytest.fixture
def shard_library(tmp_path, monkeypatch):
    """A real sharded library built from the fixture rows (geometry + props)."""
    shards = tmp_path / "shards"
    shards.mkdir()
    sources = {}
    for r in COUNCIL:
        if not r.get("wkt"):
            continue
        path = shards / f"{r['source']}.duckdb"
        con = duckdb.connect(str(path))
        con.execute("LOAD spatial")
        con.execute("CREATE TABLE IF NOT EXISTS features (category VARCHAR, "
                    "source VARCHAR, state VARCHAR, props JSON, geom GEOMETRY)")
        con.execute("INSERT INTO features VALUES (?, ?, ?, ?, ST_GeomFromText(?))",
                    [r["category"], r["source"], r["state"], r["props"], r["wkt"]])
        con.close()
        sources[r["source"]] = {"category": "flood", "state": r["state"],
                                "file": f"shards/{r['source']}.duckdb", "rows": 1,
                                "bytes": path.stat().st_size, "build_id": r["source"]}
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"build_id": "fx", "generated_at": "2026-11-05",
                                    "sources": sources, "version": 1}))
    monkeypatch.setattr(lo, "FEATURES_MANIFEST", str(manifest))
    monkeypatch.setattr(lo, "_reader", None)
    yield manifest
    if lo._reader is not None:
        lo._reader.close()
    lo._reader = None


def _patch_inputs(monkeypatch, recorded):
    """Recorded production inputs at the point; the overlay is NOT patched."""
    monkeypatch.setattr(fs, "_water_proximity_local",
                        lambda lat, lng: recorded.get("water_proximity"))
    monkeypatch.setattr(fs, "_hand_local",
                        lambda lat, lng, state=None: recorded.get("hand"))
    monkeypatch.setattr(fs, "_query_ifd",
                        lambda lat, lng: recorded.get("design_rainfall"))
    monkeypatch.setattr(study_depth, "depth_at",
                        lambda lat, lng: recorded.get("flood_depth"))


# --- the version switch -----------------------------------------------------

def test_default_is_v1(version):
    version(None)
    assert model_version.current() == "v1"
    assert not model_version.at_least("v2")


def test_unknown_version_fails_closed(version):
    version("v3")
    with pytest.raises(model_version.UnknownModelVersion):
        model_version.current()
    version("v2")
    with pytest.raises(model_version.UnknownModelVersion):
        model_version.at_least("v9")


def test_stamp_separates_v1_and_v2(version):
    from property_scores.api import stamp
    version("v1")
    v1 = stamp.model_stamp()
    assert stamp.components()["score_model"] == "v1"
    version("v2")
    assert stamp.components()["score_model"] == "v2"
    assert stamp.model_stamp() != v1


# --- council layers: classification on real props -----------------------------

EXPECTED_V2 = [
    (("nsw_hazard_flood_ku_ring_gai", "Mainstream Flow"), "flood"),
    (("nsw_hazard_flood_ku_ring_gai", "Overland FPA"), "moderate"),
    (("nsw_hazard_flood_hawkesbury", None), "flood"),
    (("nsw_hazard_flood_campbelltown", None), "flood"),
    (("qld_hazard_flood_sunshine_coast", None), "moderate"),
]
DISPLAY_ONLY = ["nsw_hazard_flood_ses", "qld_hazard_flood_gold_coast",
                "qld_hazard_flood_logan_city", "qld_hazard_flood_redland_city",
                "nsw_hazard_flood_georges_river", "qld_hazard_flood_floodplain"]


@pytest.mark.parametrize("key,kind", EXPECTED_V2)
def test_v2_classifies_cleared_council_rows(version, key, kind):
    r = _row(*key)
    props = json.loads(r["props"])
    version("v1")
    assert lo._classify(r["source"], props) is None
    version("v2")
    got = lo._classify(r["source"], props)
    assert got is not None and got[0] == kind


@pytest.mark.parametrize("source", DISPLAY_ONLY)
def test_unverified_or_restricted_rows_stay_display_only(version, source):
    version("v2")
    assert lo._classify(source, json.loads(_row(source)["props"])) is None


def test_renamed_category_drops_out_instead_of_guessing(version):
    version("v2")
    props = json.loads(_row("nsw_hazard_flood_campbelltown")["props"])
    props["category"] = "PMF flood extent"
    assert lo._classify("nsw_hazard_flood_campbelltown", props) is None


@pytest.mark.parametrize("key,kind", EXPECTED_V2)
def test_check_over_real_shards(version, shard_library, key, kind):
    r = _row(*key)
    p = r["point"]
    version("v1")
    v1 = lo.check(r["state"], p["lat"], p["lng"])
    assert v1["worst"] is None and v1["hit_zones"] == []
    version("v2")
    v2 = lo.check(r["state"], p["lat"], p["lng"])
    assert v2["worst"] == kind and len(v2["hit_zones"]) == 1


def test_restricted_hornsby_rows_never_score(version, shard_library):
    r = _row("nsw_hazard_flood_ses")
    version("v2")
    res = lo.check("nsw", r["point"]["lat"], r["point"]["lng"])
    assert res["worst"] is None and res["hit_zones"] == []


# --- end to end: v1 reproduces production, v2 moves the number ---------------

E2E = [
    # (fixture key, expected v2 score, expected v2 label)
    (("nsw_hazard_flood_campbelltown", None), 40, "Moderate Risk"),
    (("nsw_hazard_flood_ku_ring_gai", "Overland FPA"), 60, "Moderate Risk"),
    (("nsw_hazard_flood_ku_ring_gai", "Mainstream Flow"), 35, "High Risk"),
]


@pytest.mark.parametrize("key,v2_score,v2_label", E2E)
def test_flood_score_v1_equals_production_v2_moves(
        version, shard_library, monkeypatch, key, v2_score, v2_label):
    r = _row(*key)
    _patch_inputs(monkeypatch, r["recorded_inputs"])
    p = r["point"]
    version(None)
    v1 = fs.flood_score(p["lat"], p["lng"])
    assert (v1["score"], v1["label"]) == (r["live_v1_score"], r["live_v1_label"])
    version("v2")
    v2 = fs.flood_score(p["lat"], p["lng"])
    assert (v2["score"], v2["label"]) == (v2_score, v2_label)
    assert v2["official_layer"] == "hit"


# --- VIC SBO ------------------------------------------------------------------

class _Resp:
    def __init__(self, body):
        self._body = body

    def raise_for_status(self):
        pass

    def json(self):
        return json.loads(self._body)


# Manifest fields of a VIC flood shard. local_overlays.check() answers for a
# state only while its manifest holds a flood shard of that state.
_VIC_FLOOD = {"category": "flood", "state": "vic"}


@pytest.fixture
def vic_library(monkeypatch):
    """The real VIC library shape: LSIO/FO sources, no SBO source. Returns
    the recorded library hits for the point."""
    class Reader:
        rows: list = []

        def query(self, *a, **k):
            return self.rows

        lock = threading.Lock()

        def manifest(self):
            return {"sources": {"vic_hazard_flood": dict(_VIC_FLOOD),
                                "vic_hazard_flood_fo": dict(_VIC_FLOOD)}}
    reader = Reader()
    monkeypatch.setattr(lo, "_get_reader", lambda: reader)
    return reader


BOTH = ["v1", "v2"]


@pytest.mark.parametrize("v", BOTH)
def test_sbo_scores_moderate_in_both_versions(version, vic_library, monkeypatch, v):
    """2026-12-03 (Foundit, pinned to v1): v1 used to score this SBO address
    80 Low (live_v1_score, the production :8099 payload) because the VIC
    library has no SBO. SBO now counts as moderate in v1 exactly as in v2."""
    case = next(c for c in SBO if c["truth"] == "in_sbo")
    assert (case["live_v1_score"], case["live_v1_label"]) == (80, "Low Risk")
    monkeypatch.setattr(fs.requests, "get",
                        lambda url, **k: _Resp(case["vicplan_sbo_count_response"]))
    _patch_inputs(monkeypatch, case["recorded_inputs"])
    version(v)
    out = fs.flood_score(case["lat"], case["lng"])
    assert out["official_layer"] == "hit"
    assert out["flood_zones"] == ["SBO - Special Building Overlay"]
    assert (out["score"], out["label"]) == (60, "Moderate Risk")


@pytest.mark.parametrize("v", BOTH)
def test_sbo_outside_keeps_clean_check(version, vic_library, monkeypatch, v):
    case = next(c for c in SBO if c["truth"] == "outside")
    monkeypatch.setattr(fs.requests, "get",
                        lambda url, **k: _Resp(case["vicplan_sbo_count_response"]))
    _patch_inputs(monkeypatch, case["recorded_inputs"])
    version(v)
    out = fs.flood_score(case["lat"], case["lng"])
    assert out["official_layer"] == "checked_no_hit"
    assert out["score"] == case["live_v1_score"]
    assert "warnings" not in out


@pytest.mark.parametrize("v", BOTH)
def test_sbo_vicplan_down_is_not_a_clean_check(version, vic_library, monkeypatch, v):
    """Only reachable without the vic_plan_overlay shard (dev boxes, or a
    production rebuild that lost it): the VicPlan fallback's degrade rule."""
    case = next(c for c in SBO if c["truth"] == "outside")
    import requests

    def boom(url, **k):
        raise requests.ConnectionError("down")
    monkeypatch.setattr(fs.requests, "get", boom)
    version(v)
    res = lo.check("vic", case["lat"], case["lng"])
    assert res["trust"] == "hit_only"
    assert res["warnings"] == [lo._SBO_WARNING]
    # and the warning reaches the payload, so da_leads does not pin it
    _patch_inputs(monkeypatch, case["recorded_inputs"])
    out = fs.flood_score(case["lat"], case["lng"])
    assert out["warnings"] == [lo._SBO_WARNING]
    assert out["official_layer"] == "checked_partial_coverage"


def test_sbo_call_uses_short_timeout(version, vic_library, monkeypatch):
    case = next(c for c in SBO if c["truth"] == "outside")
    seen = {}

    def get(url, **k):
        seen["timeout"] = k.get("timeout")
        return _Resp(case["vicplan_sbo_count_response"])
    monkeypatch.setattr(fs.requests, "get", get)
    version("v2")
    lo.check("vic", case["lat"], case["lng"])
    connect, read = seen["timeout"]
    assert connect <= 4 and read <= 4


def test_sbo_breaker_opens_after_repeated_failures(version, vic_library, monkeypatch):
    import requests
    calls = []

    def boom(url, **k):
        calls.append(url)
        raise requests.Timeout("slow")
    monkeypatch.setattr(fs.requests, "get", boom)
    version("v2")
    for _ in range(lo._SBO_FAILS_TO_OPEN):
        lo.check("vic", -37.98, 145.07)
    assert len(calls) == lo._SBO_FAILS_TO_OPEN
    res = lo.check("vic", -37.98, 145.07)          # breaker open: no call
    assert len(calls) == lo._SBO_FAILS_TO_OPEN
    assert res["trust"] == "hit_only" and res["warnings"] == [lo._SBO_SKIPPED]
    # after the window it tries again, and a success closes it
    monkeypatch.setattr(lo.time, "monotonic", lambda: 10**9)
    monkeypatch.setattr(fs.requests, "get", lambda url, **k: _Resp('{"count":0}'))
    res = lo.check("vic", -37.98, 145.07)
    assert res["trust"] == "full" and "warnings" not in res


def _library_rows(monkeypatch, rows, sources):
    class Reader:
        lock = threading.Lock()

        def query(self, *a, **k):
            return rows

        def manifest(self):
            # The statewide LSIO and FO shards are always there in the real
            # library; `sources` adds the ones a test is about (SBO).
            names = {"vic_hazard_flood", "vic_hazard_flood_fo", *sources}
            return {"sources": {s: dict(_VIC_FLOOD) for s in names}}
    monkeypatch.setattr(lo, "_get_reader", lambda: Reader())


LSIO_ROW = ("vic_hazard_flood",
            json.dumps({"category": "LSIO - Land Subject to Inundation Overlay"}))


@pytest.mark.parametrize("sbo_via", ["vicplan", "library"])
def test_lsio_plus_sbo_stacks_like_the_remote_path(version, monkeypatch, sbo_via):
    """LSIO keeps the worst severity ('flood', not SBO's 'moderate') and SBO
    adds one zone: 40 - 3 = 37 High, as the pre-07-03 remote path scored it.
    Same in v1 since 2026-12-03 (it read LSIO alone, 40 Moderate, before)."""
    if sbo_via == "vicplan":
        _library_rows(monkeypatch, [LSIO_ROW], ["vic_hazard_flood"])
        monkeypatch.setattr(fs.requests, "get", lambda url, **k: _Resp('{"count":1}'))
    else:
        _library_rows(monkeypatch, [LSIO_ROW, ("vic_hazard_flood_sbo", json.dumps(
            {"category": "SBO - Special Building Overlay"}))],
            ["vic_hazard_flood", "vic_hazard_flood_sbo"])
        monkeypatch.setattr(fs.requests, "get",
                            lambda *a, **k: pytest.fail("VicPlan must not be asked"))
    hand = {"hand_m": 6.0, "point_elev_m": 30.0, "drainage_elev_m": 24.0,
            "relief_m": 8.0, "uncertain": False, "source": "lidar_5m_local"}
    _patch_inputs(monkeypatch, {"hand": hand, "water_proximity": NO_WATER})
    version("v1")
    v1 = fs.flood_score(-37.98, 145.07)
    assert (v1["score"], v1["label"]) == (37, "High Risk")
    version("v2")
    res = lo.check("vic", -37.98, 145.07)
    assert res["worst"] == "flood" and len(res["hit_zones"]) == 2
    v2 = fs.flood_score(-37.98, 145.07)
    assert (v2["score"], v2["label"]) == (37, "High Risk")


def test_sbo_after_fo_keeps_floodway(version, monkeypatch):
    _library_rows(monkeypatch, [("vic_hazard_flood_fo", json.dumps(
        {"category": "FO - Floodway Overlay"}))], ["vic_hazard_flood_fo"])
    monkeypatch.setattr(fs.requests, "get", lambda url, **k: _Resp('{"count":1}'))
    version("v2")
    res = lo.check("vic", -37.98, 145.07)
    assert res["worst"] == "floodway" and len(res["hit_zones"]) == 2


def test_sbo_source_in_library_point_outside_does_not_ask_vicplan(version, monkeypatch):
    _library_rows(monkeypatch, [], ["vic_hazard_flood", "vic_hazard_flood_sbo"])
    monkeypatch.setattr(fs.requests, "get",
                        lambda *a, **k: pytest.fail("VicPlan must not be asked"))
    version("v2")
    res = lo.check("vic", -37.98, 145.07)
    assert res == {"worst": None, "hit_zones": [], "trust": "full"}


def test_unknown_version_stops_startup(version):
    from property_scores.api import main
    version("v3")
    with pytest.raises(model_version.UnknownModelVersion):
        main._resolve_score_stamp()


def test_sbo_from_library_when_baked(version, monkeypatch):
    """Once da_leads bakes SBO, the library row scores and VicPlan is not asked."""
    class Reader:
        lock = threading.Lock()

        def query(self, *a, **k):
            return [("vic_hazard_flood_sbo",
                     json.dumps({"category": "SBO - Special Building Overlay"}))]

        def manifest(self):
            return {"sources": {s: dict(_VIC_FLOOD) for s in (
                "vic_hazard_flood", "vic_hazard_flood_fo", "vic_hazard_flood_sbo")}}
    monkeypatch.setattr(lo, "_get_reader", lambda: Reader())
    monkeypatch.setattr(fs.requests, "get",
                        lambda *a, **k: pytest.fail("VicPlan must not be asked"))
    version("v2")
    res = lo.check("vic", -37.98, 145.07)
    assert res["worst"] == "moderate"


# --- VIC SBO from the baked vic_plan_overlay shard (2026-12-03) ---------------
#
# Real bytes: five production vic_plan_overlay rows (props + polygons) cut on
# 2026-12-03 for da_leads tests/fixtures/nearby_hazards_20261203, ingested here
# into a real shard under a real manifest and read through the real
# ShardReader. Points are shapely representative points of those polygons.
OVERLAY_ROWS = [json.loads(line) for line in
                (FIX / "vic_plan_overlay_sbo_20261203.ndjson").read_text().splitlines()]
GEELONG_SBO_IN = (-38.169126, 144.3205131)      # inside pfi 4228390 (SBO)
GEELONG_SBO_NEAR = (-38.1693900140493, 144.32074229679324)  # 4.8 m outside it
MORNINGTON_BMO_IN = (-38.3910315, 145.0693981)  # inside pfi 4246794 (BMO only)


@pytest.fixture
def overlay_library(tmp_path, monkeypatch, request):
    """VIC LSIO + FO flood shards (empty: no flood hit at these points) and
    the real vic_plan_overlay rows, as the production manifest lists them.
    Indirect parametrisation may replace the overlay rows (in insert order)."""
    overlay_rows = getattr(request, "param", OVERLAY_ROWS)
    shards = tmp_path / "shards"
    shards.mkdir()
    sources = {}

    def shard(name, category, rows):
        path = shards / f"{name}.duckdb"
        con = duckdb.connect(str(path))
        con.execute("LOAD spatial")
        con.execute("CREATE TABLE features (category VARCHAR, source VARCHAR, "
                    "state VARCHAR, props JSON, geom GEOMETRY)")
        for props, geom in rows:
            con.execute("INSERT INTO features VALUES (?, ?, 'vic', ?, "
                        "ST_GeomFromGeoJSON(?))",
                        [category, name, json.dumps(props), json.dumps(geom)])
        con.close()
        sources[name] = {"category": category, "state": "vic",
                         "file": f"shards/{name}.duckdb", "rows": len(rows),
                         "bytes": path.stat().st_size, "build_id": name}

    shard("vic_hazard_flood", "flood", [])
    shard("vic_hazard_flood_fo", "flood", [])
    shard("vic_plan_overlay", "overlay",
          [(f["properties"], f["geometry"]) for f in overlay_rows])
    manifest = tmp_path / "manifest.json"

    def write(srcs):
        manifest.write_text(json.dumps({"build_id": "fx", "version": 1,
                                        "generated_at": "2026-12-03",
                                        "sources": srcs}))
    write(sources)
    monkeypatch.setattr(lo, "FEATURES_MANIFEST", str(manifest))
    monkeypatch.setattr(lo, "_reader", None)
    monkeypatch.setattr(fs.requests, "get",
                        lambda *a, **k: pytest.fail("VicPlan must not be asked"))
    yield type("Lib", (), {"sources": sources, "write": staticmethod(write)})
    if lo._reader is not None:
        lo._reader.close()
    lo._reader = None


@pytest.mark.parametrize("v", BOTH)
def test_sbo_from_overlay_shard_scores_without_vicplan(version, overlay_library, v):
    version(v)
    res = lo.check("vic", *GEELONG_SBO_IN)
    assert res == {"worst": "moderate",
                   "hit_zones": ["SBO - Special Building Overlay"],
                   "trust": "full"}


# A Heritage Overlay over the same polygon, inserted before the SBO row, so
# the shard returns it first (review P2-2, 2026-12-03): one non-SBO row at the
# point must not hide an SBO row behind it. Geometry reused from pfi 4228390.
_GEELONG_SBO = next(f for f in OVERLAY_ROWS if f["properties"]["pfi"] == 4228390)
_HO_ON_SBO = {"type": "Feature", "geometry": _GEELONG_SBO["geometry"],
              "properties": {"pfi": 9000001, "code": "HO12",
                             "desc": "HERITAGE OVERLAY", "scheme": "HO",
                             "lga": "327"}}


@pytest.mark.parametrize("v", BOTH)
@pytest.mark.parametrize("overlay_library", [[_HO_ON_SBO, *OVERLAY_ROWS]],
                         indirect=True, ids=["ho_row_first"])
def test_sbo_behind_another_overlay_row_still_counts(version, overlay_library, v):
    version(v)
    rows = lo._get_reader().query(
        "props", "ST_Contains(geom, ST_Point(?, ?))",
        [GEELONG_SBO_IN[1], GEELONG_SBO_IN[0]], sources=["vic_plan_overlay"])
    schemes = [json.loads(r[0])["scheme"] for r in rows]
    assert schemes[0] == "HO" and "SBO" in schemes, schemes
    res = lo.check("vic", *GEELONG_SBO_IN)
    assert res == {"worst": "moderate",
                   "hit_zones": ["SBO - Special Building Overlay"],
                   "trust": "full"}


@pytest.mark.parametrize("v", BOTH)
@pytest.mark.parametrize("point", [GEELONG_SBO_NEAR, MORNINGTON_BMO_IN],
                         ids=["4.8m_outside_sbo", "inside_bmo_only"])
def test_overlay_shard_miss_or_other_family_is_a_clean_check(
        version, overlay_library, v, point):
    """A point 4.8 m outside the SBO polygon, and a point inside a BMO row of
    the same shard: neither is SBO, so the statewide check stays clean and
    VicPlan is not asked (the fixture fails the test if it is)."""
    version(v)
    assert lo.check("vic", *point) == {"worst": None, "hit_zones": [],
                                       "trust": "full"}


def test_overlay_shard_feeds_the_score_end_to_end(version, overlay_library,
                                                  monkeypatch):
    """Same recorded inputs as the Mentone production case (80 Low on v1 with
    no SBO); at a point inside a real SBO polygon both versions give 60."""
    case = next(c for c in SBO if c["truth"] == "in_sbo")
    _patch_inputs(monkeypatch, case["recorded_inputs"])
    out = {}
    for v in BOTH:
        version(v)
        out[v] = fs.flood_score(*GEELONG_SBO_IN)
    for v in BOTH:
        assert (out[v]["score"], out[v]["label"]) == (60, "Moderate Risk")
        assert out[v]["official_layer"] == "hit"
        assert out[v]["flood_zones"] == ["SBO - Special Building Overlay"]
        assert "warnings" not in out[v]


def test_overlay_shard_absent_falls_back_to_vicplan(version, overlay_library,
                                                    monkeypatch):
    srcs = {k: v for k, v in overlay_library.sources.items()
            if k != "vic_plan_overlay"}
    overlay_library.write(srcs)
    calls = []
    monkeypatch.setattr(fs.requests, "get",
                        lambda url, **k: calls.append(url) or _Resp('{"count":1}'))
    version("v1")
    res = lo.check("vic", *GEELONG_SBO_NEAR)
    assert len(calls) == 1 and calls[0].endswith("/16/query")
    assert res["worst"] == "moderate"


def test_overlay_shard_query_failure_falls_back_to_vicplan(version, monkeypatch):
    class Reader:
        lock = threading.Lock()

        def query(self, cols, where, params=None, **k):
            if k.get("sources") == ["vic_plan_overlay"]:
                raise RuntimeError("shard unreadable")
            return []

        def manifest(self):
            return {"sources": {
                "vic_hazard_flood": dict(_VIC_FLOOD),
                "vic_hazard_flood_fo": dict(_VIC_FLOOD),
                "vic_plan_overlay": {"category": "overlay", "state": "vic"}}}
    monkeypatch.setattr(lo, "_get_reader", lambda: Reader())
    monkeypatch.setattr(fs.requests, "get", lambda url, **k: _Resp('{"count":0}'))
    version("v1")
    assert lo.check("vic", -37.98, 145.07) == {"worst": None, "hit_zones": [],
                                               "trust": "full"}
    import requests

    def boom(url, **k):
        raise requests.ConnectionError("down")
    monkeypatch.setattr(fs.requests, "get", boom)
    res = lo.check("vic", -37.98, 145.07)
    assert res["trust"] == "hit_only" and res["warnings"] == [lo._SBO_WARNING]


@pytest.mark.parametrize("props,is_sbo", [
    ({"scheme": "SBO", "code": "SBO2"}, True),
    ({"scheme": "sbo", "code": "SBO"}, True),
    ({"code": "SBO1"}, True),
    ({"scheme": "SBOX", "code": "SBOX1"}, False),
    ({"scheme": "LSIO", "code": "LSIO1"}, False),
    ({"scheme": "BMO", "code": "SBO1"}, False),    # scheme wins over code
    ({"code": "XSBO1"}, False),
    ({}, False),
])
def test_sbo_family_match_is_exact(props, is_sbo):
    assert lo._is_sbo_overlay(props) is is_sbo


def test_other_v2_differences_stay_gated_off_in_v1(version):
    """Only SBO moved into v1. The council layers, the unverified-terrain cap
    and the overlay-hit ceiling are still v2 only (their own tests above pin
    the numbers); this pins the gates themselves."""
    version("v1")
    assert lo._classify("vic_hazard_flood_sbo", {})[0] == "moderate"
    r = _row("nsw_hazard_flood_campbelltown")
    assert lo._classify(r["source"], json.loads(r["props"])) is None
    assert fs._v2_overlay_ceiling(80, "moderate") == 80
    assert fs._v2_unverified_terrain_cap(80, None, None) == (80, False)


# --- unverified terrain guard ---------------------------------------------------

def _mo_inputs(monkeypatch, hand, water=None):
    monkeypatch.setattr(lo, "check", lambda st, lat, lng: {
        "worst": None, "hit_zones": [], "trust": "hit_only"})
    _patch_inputs(monkeypatch, {"hand": hand, "water_proximity": water})


NO_WATER = {"max_occurrence_pct": 0, "nearest_water_m": None, "wet_cells": 0,
            "flood_cells": 0, "total_cells": 121, "mean_occurrence_pct": 0}


@pytest.mark.parametrize("hand", [
    {"hand_m": 3.1, "point_elev_m": 115.7, "drainage_elev_m": 112.6,
     "relief_m": 4.2, "uncertain": True, "source": "dem_relief"},   # flat 30 m DEM
    {"hand_m": 1.2, "point_elev_m": 9.0, "drainage_elev_m": 7.8,
     "relief_m": 6.0, "uncertain": False, "source": "lidar_5m_local"},  # low HAND
    None,                                                              # no elevation
    {"hand_m": 20.0},                                  # proxy read, no source
], ids=["uncertain", "low_hand", "no_hand", "proxy_no_source"])
def test_v2_unverified_terrain_is_never_low(version, monkeypatch, hand):
    _mo_inputs(monkeypatch, hand, NO_WATER)
    version("v1")
    v1 = fs.flood_score(-36.38, 145.40)   # Shepparton, NSW-like (no overlay)
    assert v1["score"] >= 70
    version("v2")
    v2 = fs.flood_score(-36.38, 145.40)
    assert v2["score"] == 65 and v2["label"] == "Moderate Risk"
    assert v2["terrain_check"] == "unverified"


def test_v2_verified_high_ground_still_very_low(version, monkeypatch):
    hand = {"hand_m": 25.0, "point_elev_m": 140.0, "drainage_elev_m": 115.0,
            "relief_m": 30.0, "uncertain": False, "source": "lidar_5m_local"}
    _mo_inputs(monkeypatch, hand, NO_WATER)
    version("v2")
    out = fs.flood_score(-33.75, 151.15)
    assert out["score"] >= 90 and "terrain_check" not in out


def test_v2_clean_statutory_check_is_not_capped(version, monkeypatch):
    hand = {"hand_m": 0.4, "point_elev_m": 113.0, "drainage_elev_m": 112.6,
            "relief_m": 1.6, "uncertain": True, "source": "dem_relief"}
    monkeypatch.setattr(lo, "check", lambda st, lat, lng: {
        "worst": None, "hit_zones": [], "trust": "full"})
    _patch_inputs(monkeypatch, {"hand": hand, "water_proximity": NO_WATER})
    version("v2")
    out = fs.flood_score(-36.38, 145.40)
    assert out["score"] == 90 and "terrain_check" not in out


def test_v2_overlay_hit_ceiling_blocks_hand_boost(version, monkeypatch):
    hand = {"hand_m": 25.0, "point_elev_m": 140.0, "drainage_elev_m": 115.0,
            "relief_m": 30.0, "uncertain": False, "source": "lidar_5m_local"}
    monkeypatch.setattr(lo, "check", lambda st, lat, lng: {
        "worst": "moderate", "hit_zones": ["x"], "trust": "hit_only"})
    _patch_inputs(monkeypatch, {"hand": hand, "water_proximity": NO_WATER})
    version("v1")
    assert fs.flood_score(-33.75, 151.15)["score"] == 70
    version("v2")
    assert fs.flood_score(-33.75, 151.15)["score"] == 60
