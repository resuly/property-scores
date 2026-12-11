"""View quality and heat island read parks the way walkability does (v2 only).

Both used to count every Overture place whose category merely CONTAINS a green
word within 1 km: Meta pages pinned to an address their owner typed ("Loftus,
Royal National Park" 25 m from Crows Nest, Royal National Park is 25 km
south), and car parks, gardeners and beer gardens ("parking" contains "park").
Under the v2 model they read OSM park polygons (distance to the park edge)
plus non-Meta Overture park-class places, one per park name. v1 is frozen:
Foundit is pinned to it (docs/score-model-versions.md).

Fixtures are the real records of tests/test_park_sources.py (Crows Nest /
St Leonards / North Sydney, cut 2026-11-09).
"""
from pathlib import Path

import duckdb
import pytest

from property_scores.common import landcover as lc
from property_scores.common import model_version, overture
from property_scores.heat_island import score as hs
from property_scores.view_quality import score as vs

FIX = Path(__file__).resolve().parent / "fixtures" / "parks"
POIS = FIX / "overture_pois.parquet"
PARKS = FIX / "au_osm_parks.parquet"

CROWS_NEST = (-33.8243, 151.2012)
# Willoughby Rd side: legacy nearest "park" is a car park / Meta page.
NAREMBURN = (-33.8200, 151.1950)


@pytest.fixture
def data(monkeypatch):
    def _set(parks_present=True):
        def path(f):
            if f == overture.PARKS_FILE and not parks_present:
                return FIX / "missing.parquet"
            return FIX / f
        monkeypatch.setattr(overture, "data_path", path)
        monkeypatch.setattr(vs, "data_path", path)
    return _set


@pytest.fixture
def version(monkeypatch):
    return lambda v: monkeypatch.setenv(model_version.ENV_VAR, v)


@pytest.fixture
def no_landcover(monkeypatch):
    # The park signal is only visible on its own when WorldCover is absent.
    monkeypatch.setattr(lc, "canopy_fraction", lambda *a, **k: None)
    monkeypatch.setattr(lc, "green_fraction", lambda *a, **k: None)


def _oracle(lat, lng, radius_m=1000):
    """Expected green places, computed straight from the fixture files with
    plain SQL (planar metres, not the module's helpers): distinct lower-cased
    names of OSM park polygons within radius, plus Overture park-class
    places within radius whose sources are not Meta."""
    import math
    mx = 111_320 * math.cos(math.radians(lat))
    my = 110_574  # close enough at 1 km; the assertions use counts and a 1 m tolerance
    con = duckdb.connect()
    con.sql("INSTALL spatial; LOAD spatial;")
    pt = f"ST_Point({lng}, {lat})"
    scale = f"ST_Affine(g, {mx}, 0, 0, {my}, 0, 0)"
    osm = con.sql(f"""
        SELECT lower(name), min(ST_Distance({scale.replace('g', 'ST_GeomFromWKB(geometry)')},
                                            ST_Affine({pt}, {mx}, 0, 0, {my}, 0, 0)))
        FROM '{PARKS}' GROUP BY 1""").fetchall()
    ov = con.sql(f"""
        SELECT lower(names.primary), min(ST_Distance(ST_Affine(geometry, {mx}, 0, 0, {my}, 0, 0),
                                                     ST_Affine({pt}, {mx}, 0, 0, {my}, 0, 0)))
        FROM '{POIS}'
        WHERE categories.primary IN ('park', 'memorial_park', 'garden', 'botanical_garden',
                                     'recreation_area', 'nature_reserve', 'national_park')
          AND NOT list_contains(list_transform(coalesce(sources, []), s -> s.dataset), 'meta')
        GROUP BY 1""").fetchall()
    best = {}
    for name, d in osm + ov:
        if d < radius_m:
            best[name] = min(d, best.get(name, d))
    return best


# --------------------------------------------------------------------------
# view_quality green_space
# --------------------------------------------------------------------------

def test_v1_view_green_space_is_frozen(data, version, no_landcover):
    data()
    version("v1")
    g = vs._green_space_factor(overture.get_db(), *CROWS_NEST)
    # Recorded from the code before this change (8111db8): the Meta ghost at
    # 25 m is the nearest, and 38 keyword matches (car parks included).
    assert g["nearest_m"] == 25
    assert g["count"] == 38
    assert g["signals_used"] == ["overture_places"]


def test_v2_meta_ghost_and_car_parks_no_longer_count(data, version, no_landcover):
    data()
    version("v2")
    g = vs._green_space_factor(overture.get_db(), *CROWS_NEST)
    expected = _oracle(*CROWS_NEST)
    assert "loftus, royal national park" not in expected
    # Nearest real park: Hume Street Park Expansion, 89 m to its edge (the
    # same answer walkability and the 2026-11-10 production check give).
    assert g["nearest_m"] == pytest.approx(min(expected.values()), abs=3)
    assert 85 <= g["nearest_m"] <= 95
    assert g["count"] == len(expected)
    assert "osm_parks" in g["signals_used"]


def test_v2_car_park_is_not_green(data, version, no_landcover):
    data()
    version("v2")
    g = vs._green_space_factor(overture.get_db(), *NAREMBURN)
    expected = _oracle(*NAREMBURN)
    assert g["nearest_m"] == pytest.approx(min(expected.values()), abs=3)
    assert g["count"] == len(expected)


def test_v2_point_inside_an_osm_park_is_zero(data, version, no_landcover):
    data()
    version("v2")
    # Ernest Place has no Overture record; only the OSM polygon can put the
    # point inside a park.
    g = vs._green_space_factor(overture.get_db(), -33.8258, 151.2017)
    assert g["nearest_m"] == 0
    assert g["value"] > 0.6


def test_v2_without_park_polygons_keeps_the_v1_stream(data, version, no_landcover):
    data(parks_present=False)
    version("v2")
    g = vs._green_space_factor(overture.get_db(), *CROWS_NEST)
    assert g["nearest_m"] == 25 and g["count"] == 38
    assert g["signals_used"] == ["overture_places"]


def test_v2_park_floor_under_canopy(data, version, monkeypatch):
    data()
    monkeypatch.setattr(lc, "canopy_fraction", lambda *a, **k: 0.02)
    version("v1")
    v1 = vs._green_space_factor(overture.get_db(), *CROWS_NEST)
    version("v2")
    v2 = vs._green_space_factor(overture.get_db(), *CROWS_NEST)
    # Treeless point: only the park floor (0.5 x park value) moves the factor.
    # The ghost at 25 m gave proximity 0.975; the real park at 89 m gives 0.911.
    assert v1["value"] != v2["value"]
    assert v2["signals_used"][0] == "esa_worldcover"
    assert "osm_parks" in v2["signals_used"]


def test_v2_sources_credit_openstreetmap(data, version, no_landcover):
    data()
    version("v2")
    g = vs._green_space_factor(overture.get_db(), *CROWS_NEST)
    rows = vs._source_rows({"green_space": g})
    osm = [r for r in rows if "OpenStreetMap" in r["attribution"]]
    assert osm and "ODbL" in osm[0]["licence"]
    version("v1")
    g1 = vs._green_space_factor(overture.get_db(), *CROWS_NEST)
    assert not [r for r in vs._source_rows({"green_space": g1})
                if "OpenStreetMap" in r["attribution"]]


# --------------------------------------------------------------------------
# heat_island greenspace fallback (WorldCover absent)
# --------------------------------------------------------------------------

def test_v1_heat_greenspace_fallback_is_frozen(data, version, no_landcover):
    data()
    version("v1")
    # 38 keyword matches / 20, capped.
    assert hs._greenspace_proxy(*CROWS_NEST) == 1.0
    assert hs._greenspace_proxy(*NAREMBURN) == 1.0


def test_v2_heat_greenspace_fallback_counts_real_parks(data, version, no_landcover):
    data()
    version("v2")
    for pt in (CROWS_NEST, NAREMBURN):
        expected = _oracle(*pt)
        assert hs._greenspace_proxy(*pt) == pytest.approx(min(len(expected) / 20.0, 1.0))
        assert len(expected) < 20  # the cap would hide a regression


def test_heat_prefers_worldcover_in_both_versions(data, version, monkeypatch):
    data()
    monkeypatch.setattr(lc, "green_fraction", lambda *a, **k: 0.33)
    for v in ("v1", "v2"):
        version(v)
        assert hs._greenspace_proxy(*CROWS_NEST) == 0.33


def test_green_places_one_row_per_park_name(monkeypatch):
    # A park in both streams counts once, at its nearest; an unnamed Overture
    # park place counts on its own; a non-park category never counts.
    monkeypatch.setattr(overture, "osm_parks_near", lambda *a, **k: [
        ("park", 900.0, 0, 0, "St Leonards Park"), ("park", 40.0, 0, 0, "Ernest Place")])
    monkeypatch.setattr(overture, "pois_near_detailed", lambda *a, **k: [
        ("park", 950.0, 0, 0, "st leonards park "), ("park", 30.0, 0, 0, "Ernest Place"),
        ("park", 500.0, 0, 0, None), ("parking", 10.0, 0, 0, "Wilson Parking")])
    rows = overture.green_places_near(None, *CROWS_NEST, 1000)
    assert rows == [("overture_places", 30.0), ("overture_places", 500.0),
                    ("osm_parks", 900.0)]
