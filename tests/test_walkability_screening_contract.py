"""The contract fields DA Leads needs to sell scores.walkability on its own.

Each assertion ties a declared string to what the code did in that request.
"""
import pytest

from property_scores.common import overture
from property_scores.walkability import score as walk

LAT, LNG = -37.8, 145.0
STREAMS = ("transit_stops_near", "sports_fields_near", "osm_amenities_near",
           "rail_stops_near", "walking_trails_near", "osm_parks_near")


@pytest.fixture
def run(monkeypatch, tmp_path):
    def _run(*, deployed=True, road=set(), water=set(),
             slope=(1.0, "data_returned", 1.5), pois=(), **streams):
        monkeypatch.setattr(walk, "get_db", lambda: object())
        monkeypatch.setattr(walk, "artefact_deployed", lambda f: f != deployed
                            if isinstance(deployed, str) else deployed)
        monkeypatch.setattr(walk, "osm_parks_available", lambda: True)
        monkeypatch.setattr(walk, "pois_near_detailed", lambda *a, **k: list(pois))
        for name in STREAMS:
            rows = list(streams.get(name, ()))
            monkeypatch.setattr(walk, name, lambda *a, _r=rows, **k: _r)
        monkeypatch.setattr(walk, "road_crossings", lambda *a, **k: road)
        monkeypatch.setattr(walk, "water_crossings", lambda *a, **k: water)
        monkeypatch.setattr(walk, "_slope_assessment", lambda *a, **k: slope)
        return walk.walkability_score(LAT, LNG)
    return _run


MARKET = ("supermarket", 300, 145.0, -37.8, "Market")


def test_contract_fields_present(run):
    r = run(pois=[MARKET])
    c = r["screening_contract"]
    assert c["schema_version"] == "amenity-walkability-screening-v1"
    assert c["distance_basis"] == "straight_line_metres"
    assert c["route_network_time"] == "not_computed"
    assert c["scenario_count"] == len(walk.SCENARIO_CONFIG) == 24
    assert "each matched segment" in c["count_contract"]
    assert r["coverage"]["amenities"] == "data_returned"
    assert r["coverage"]["road_barrier"] == "data_returned"
    assert r["coverage"]["water_barrier"] == "data_returned"
    assert r["coverage"]["slope"] == "data_returned"


def test_trail_segments_are_counted_one_by_one_and_declared_so(run):
    seg = [("hiking_trail", d, 145.0 + d / 1e5, -37.8, "Merri Creek Trail")
           for d in (100, 200, 300)]
    r = run(walking_trails_near=seg)
    trail = r["category_scores"]["walking_trail"]
    assert trail["count"] == r["poi_count"] == 3
    assert trail["count_basis"] == "source_rows_including_named_trail_segments"
    assert r["poi_count_basis"] == "source_rows_before_general_deduplication"
    assert r["unique_facility_count"] == 1


def test_school_count_basis_is_distinct_names(run):
    r = run(pois=[("primary_school", 100, 145.0, -37.8, "Hill Primary School"),
                  ("primary_school", 200, 145.001, -37.8, "Hill Primary School")])
    cs = r["category_scores"]["primary_school"]
    assert (cs["count"], cs["count_basis"]) == (1, "distinct_school_names")


def test_missing_source_file_is_not_an_empty_answer(run):
    ok = run(pois=[MARKET])["coverage"]
    assert ok["amenity_sources"]["gtfs_rail"] == "no_rows_within_radius"
    bad = run(pois=[MARKET], deployed=walk.RAIL_STOPS_FILE)["coverage"]
    assert bad["amenity_sources"]["gtfs_rail"] == "unavailable"
    assert bad["amenities"] == "partial"


def test_failed_checks_are_disclosed_without_moving_the_score(run):
    ok = run(pois=[MARKET])
    bad = run(pois=[MARKET], water=None, slope=(1.0, "unavailable_neutral", None))
    assert bad["score"] == ok["score"]
    assert bad["coverage"]["water_barrier"] == "unavailable_unadjusted"
    assert bad["coverage"]["slope"] == "unavailable_neutral"
    assert bad["water_barrier_check"] == "unavailable_unadjusted"
    assert "slope_grade_proxy_pct" not in bad
    road = run(pois=[MARKET], road=None)
    assert road["coverage"]["road_barrier"] == "unavailable_conservative"


def test_no_destination_means_the_barrier_checks_did_not_run(run):
    c = run()["coverage"]
    assert c["road_barrier"] == c["water_barrier"] == "not_run_no_destinations"
    assert c["amenities"] == "no_rows_within_radius"


def test_delivered_rows_name_their_source(run):
    r = run(pois=[MARKET],
            rail_stops_near=[("train_station", 50, 145.0, -37.8, "Clayton")],
            sports_fields_near=[("sports_and_recreation_venue", 60, 145.0,
                                 -37.8, "City Oval")])
    assert r["amenity_source_categories"] == {
        "gtfs_rail": ["train"], "osm_sports": ["sports"],
        "overture_places": ["supermarket"]}
    assert r["osm_amenity_categories"] == ["sports"]
    assert r["gtfs_amenity_categories"] == ["train"]


@pytest.mark.parametrize("elevs, expected", [
    (None, (1.0, "unavailable_neutral")),
    ([10, 30, 30, 30, 30], (0.9, "data_returned")),
    ([10, 30, None, 30, 30], (0.9, "data_returned_some_samples_missing")),
])
def test_slope_status_follows_the_dem(monkeypatch, elevs, expected):
    monkeypatch.setattr(walk, "_elevations", lambda c: elevs)
    monkeypatch.setattr(walk, "_confirmed_elevation_gap", lambda coords: True)
    assert walk._slope_assessment(LAT, LNG)[:2] == expected


def test_water_check_failure_is_none_not_clear(monkeypatch, tmp_path):
    import duckdb
    path = tmp_path / "overture_water.parquet"
    monkeypatch.setattr(overture, "data_path", lambda f: path)
    target = [("supermarket", 145.001, -37.8)]
    assert overture.water_crossings(duckdb.connect(), LAT, LNG, target) is None
    path.write_bytes(b"not parquet")
    assert overture.water_crossings(duckdb.connect(), LAT, LNG, target) is None
    assert overture.water_crossings(duckdb.connect(), LAT, LNG, []) == set()


def test_mixed_trail_rows_and_empty_trails_have_the_same_basis(run):
    point = ("mountain_bike_trails", 50, 145., -37.8, "Ridge")
    segment = ("hiking_trail", 100, 145., -37.8, "Ridge")
    r = run(pois=[point], walking_trails_near=[segment, segment])
    trail = r["category_scores"]["walking_trail"]
    assert trail["count"] == r["poi_count"] == 3
    assert r["unique_facility_count"] == 2
    assert trail["nearest"]["source"] == "overture_places"
    assert trail["count_basis"] == run()["category_scores"]["walking_trail"]["count_basis"]
    assert "Overture Places" in r["screening_contract"]["count_contract"]
    assert "osm_named_trails" not in r["amenity_source_categories"]
    assert "walking_trail" not in r.get("osm_amenity_categories", [])


@pytest.mark.parametrize("failure", [None, "lidar", "dem", "missing_tile", "covered"])
def test_neutral_slope_requires_confirmed_gap(monkeypatch, tmp_path, failure):
    from property_scores.common import terrain, lidar_local
    from property_scores.noise import raster_sample
    from types import SimpleNamespace

    vrt = tmp_path / "dem.vrt"
    tile = "DEMH_S38_E145" if failure == "missing_tile" else "DEMH_S39_E146"
    vrt.write_text(f"<VRTDataset><SourceFilename>dem_h/{tile}.tif</SourceFilename></VRTDataset>")
    monkeypatch.setattr(terrain, "DEM_VRT", str(vrt))
    monkeypatch.setattr(terrain, "elevation", lambda *a: None)
    monkeypatch.setattr(terrain, "covered", lambda *a: failure == "covered")
    lidar = SimpleNamespace(nodata=-32768, crs=None, sample=lambda pts: iter([[-32768]]))

    def source(path):
        if failure == "lidar" and path == lidar_local.LIDAR_VRT:
            return None
        if failure == "dem" and path == str(vrt):
            return None
        return lidar

    monkeypatch.setattr(raster_sample, "_src", source)
    status = "unavailable_neutral" if failure else "unavailable_no_elevation_coverage_slope_not_assessed"
    assert walk._slope_assessment(LAT, LNG) == (1.0, status, None)


def test_no_coverage_explains_neutral_score(run):
    result = run(slope=(1.0, "unavailable_no_elevation_coverage_slope_not_assessed", None))
    assert "Slope was not assessed" in result["disclaimer"]
    assert "slope_grade_proxy_pct" not in result


def test_failed_neighbour_read_keeps_grade_but_blocks_focused_delivery(monkeypatch):
    monkeypatch.setattr(walk, "_elevations", lambda coords: [10, 30, None, 30, 30])
    monkeypatch.setattr(walk, "_confirmed_elevation_gap", lambda coords: False)
    assert walk._slope_assessment(LAT, LNG) == (0.9, "unavailable_partial_read", 4.0)
