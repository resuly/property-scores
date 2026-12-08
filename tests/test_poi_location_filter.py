"""Location-consistency filter for Overture places (walkability).

Fixture: real records cut on 2026-12-09 from the production POI file
(Overture 2026-04 release, overture_pois.parquet, 1,416,006 rows), contact
columns (emails, phones, socials) blanked:
  * all 176 places on the Melbourne CBD geocoder-fallback point
    (-37.814003, 144.963318), e.g. "Pharmacy NEO Malvern Central";
  * every record named Busy Bees at Doncaster East, Brigidine College,
    Sine Qua Non, Melbourne Central Station, Melbourne Elizabeth Street
    Supermarket, Federal Coffee Palace, Parramatta CBD, SUPRE GEELONG WESTFIELD;
  * 20 shops on the Westfield Doncaster point (a legitimate stack);
  * all places on the Robina Town Centre point (48; 3 postcodes, modal share
    0.56) and the Westfield Plenty Valley point (43; 5 postcodes, modal share
    0.84): legitimate shop stacks, kept by the postcode-count and the
    modal-share guard respectively;
  * every record claiming rural postcode 3239 (37): Carlisle River Primary
    School is 13.2 km from the postcode median, beyond the 5 km floor but
    inside 2 x the postcode's d90 (13.3 km);
  * both records named Lockridge Medical Centre (meta, Foursquare; both claim
    postcode 6054, both beyond its d90, 1.3 km apart): neither copy sits
    inside the postcode, so neither is evidence against the other;
  * 40 records (ordered by hash(id)) per postcode 3000, 3108, 3109, 4068,
    2150, 3220, 6054, so each claimed postcode has a median to test against.
    One 6054 sample ("Clothing Alterations", 49 km from the median) is itself
    a postcode_far case.
"""
from pathlib import Path

import duckdb
import pytest

from property_scores.common import overture
from property_scores.common import poi_location_filter as plf

FIX = Path(__file__).resolve().parent / "fixtures" / "poi_location"
POIS = FIX / "overture_pois.parquet"

CBD = (-37.8136, 144.9631)
STACK_POINT = (144.963318, -37.814003)
BUSY_BEES = "Busy Bees at Doncaster East"


def _records():
    return duckdb.sql(f"""
        SELECT id, names.primary AS name, addresses[1].postcode AS pc,
               [s.dataset FOR s IN sources IF s.dataset <> 'Overture'][1] AS src,
               bbox.xmin AS x, bbox.ymin AS y
        FROM read_parquet('{POIS}')""").fetchall()


@pytest.fixture(scope="module")
def flagged():
    db = duckdb.connect()
    plf.build_tables(db, POIS)
    return {i: r for i, r, _ in db.sql("SELECT * FROM misplaced").fetchall()}


def _ids(name, **kw):
    out = []
    for i, n, pc, src, x, y in _records():
        if n == name and all({"pc": pc, "src": src}[k] == v for k, v in kw.items()):
            out.append(i)
    assert out, (name, kw)
    return out


def test_cbd_geocoder_stack_is_dropped(flagged):
    on_point = [i for i, *_r, x, y in _records()
                if (round(x, 6), round(y, 6)) == STACK_POINT]
    assert len(on_point) == 176
    assert all(flagged.get(i) == "coordinate_stack" for i in on_point)
    # The pharmacy whose address is in Malvern, pinned to the CBD point.
    assert flagged[_ids("Pharmacy NEO Malvern Central")[0]] == "coordinate_stack"


def test_shopping_centre_stack_is_kept(flagged):
    westfield = [i for i, *_r, x, y in _records()
                 if (round(x, 6), round(y, 6)) == (145.127853, -37.783295)]
    assert len(westfield) >= 20  # 20 picked + any 3108 sample on the point
    assert not [i for i in westfield if i in flagged]


@pytest.mark.parametrize("point,n", [((153.386612, -28.076843), 48),   # Robina
                                     ((145.066376, -37.65168), 43)])   # Plenty Valley
def test_multi_postcode_shopping_centre_stack_is_kept(flagged, point, n):
    shops = [i for i, *_r, x, y in _records() if (round(x, 6), round(y, 6)) == point]
    assert len(shops) == n
    assert not [i for i in shops if i in flagged]


def test_rural_school_far_from_postcode_median_is_kept(flagged):
    assert _ids("Carlisle River Primary School", pc="3239")[0] not in flagged


def test_branch_geocoded_to_cbd_is_dropped(flagged):
    # Address postcode 3109 (Doncaster East), coordinate in Southbank.
    assert flagged[_ids(BUSY_BEES)[0]] == "postcode_far"
    # Foursquare: Indooroopilly QLD 4068 address, Melbourne coordinate.
    assert flagged[_ids("Brigidine College", src="Foursquare")[0]] == "postcode_far"


def test_correctly_placed_twin_is_kept(flagged):
    # The Meta record of the same school sits in Indooroopilly.
    assert _ids("Brigidine College", src="meta")[0] not in flagged


def test_duplicate_off_by_two_km_is_dropped_by_twin_rule(flagged):
    # Both claim 3 Degraves St, Melbourne 3000. The Microsoft record is in
    # the CBD; the Meta one sits 1.9 km away in South Melbourne, short of the
    # stand-alone 5 km postcode bar, so only the twin evidence can drop it.
    assert flagged[_ids("Sine Qua Non", src="meta")[0]] == "duplicate_misplaced"
    assert _ids("Sine Qua Non", src="Microsoft")[0] not in flagged


def test_duplicate_needs_a_twin_inside_the_postcode(flagged):
    # Both copies claim 6054 and both sit beyond its d90 (2.2 and 2.9 km from
    # the median, 1.3 km apart): neither location is confirmed, so the twin
    # rule must not pick one to drop.
    ids = _ids("Lockridge Medical Centre")
    assert len(ids) == 2
    assert not [i for i in ids if i in flagged]


def test_correct_cbd_places_are_kept(flagged):
    for name in ("Melbourne Central Station",
                 "Melbourne Elizabeth Street Supermarket"):
        assert not [i for i in _ids(name) if i in flagged], name
    assert _ids("Federal Coffee Palace", pc="3000")[0] not in flagged


def test_build_writes_sidecar(tmp_path):
    out = tmp_path / plf.SIDECAR_FILE
    counts = plf.build(POIS, out)
    assert counts == {"coordinate_stack": 176, "duplicate_misplaced": 1,
                      "postcode_far": 4}
    rows = duckdb.sql(f"SELECT count(*), count(DISTINCT id) FROM '{out}'").fetchone()
    assert rows == (181, 181)


@pytest.fixture
def fixture_data(monkeypatch, tmp_path):
    def _path(f):
        return (tmp_path / f) if f == plf.SIDECAR_FILE else (FIX / f)
    monkeypatch.setattr(overture, "data_path", _path)
    return tmp_path


def _names(rows):
    return {r[4] for r in rows}


def test_walkability_query_drops_misplaced(fixture_data):
    plf.build(POIS, fixture_data / plf.SIDECAR_FILE)
    db = overture.get_db()
    before = _names(overture.pois_near_detailed(db, *CBD, 1500))
    after = _names(overture.pois_near_detailed(db, *CBD, 1500, drop_misplaced=True))
    for bad in (BUSY_BEES, "Pharmacy NEO Malvern Central"):
        assert bad in before and bad not in after
    for good in ("Melbourne Elizabeth Street Supermarket", "Melbourne Central Station",
                 "Federal Coffee Palace"):
        assert good in after
    # Brigidine: only the misplaced Foursquare copy was ever in the CBD.
    assert "Brigidine College" in before and "Brigidine College" not in after


def test_missing_sidecar_is_a_noop(fixture_data):
    db = overture.get_db()
    assert (sorted(map(repr, overture.pois_near_detailed(db, *CBD, 800)))
            == sorted(map(repr, overture.pois_near_detailed(db, *CBD, 800,
                                                            drop_misplaced=True))))


def test_alltheplaces_branch_name_gets_brand(fixture_data):
    db = overture.get_db()
    parramatta = (-33.815, 151.0011)
    plain = _names(overture.pois_near_detailed(db, *parramatta, 300))
    branded = _names(overture.pois_near_detailed(db, *parramatta, 300, brand_names=True))
    assert "Parramatta CBD" in plain
    assert "Guzman y Gomez Parramatta CBD" in branded
    assert "Parramatta CBD" not in branded
    # Brand already in the name (accents and case aside): unchanged.
    geelong = (-38.14671, 144.36284)
    assert "SUPRE GEELONG WESTFIELD" in _names(
        overture.pois_near_detailed(db, *geelong, 50, brand_names=True))


def test_walkability_asks_for_the_filter_and_brand_names(monkeypatch):
    from property_scores.walkability import score as walk
    seen = {}

    def _pois(*a, **k):
        seen.update(k)
        return []
    monkeypatch.setattr(walk, "get_db", lambda: object())
    monkeypatch.setattr(walk, "pois_near_detailed", _pois)
    for name in ("transit_stops_near", "sports_fields_near", "osm_amenities_near",
                 "rail_stops_near", "walking_trails_near", "osm_parks_near"):
        monkeypatch.setattr(walk, name, lambda *a, **k: [])
    monkeypatch.setattr(walk, "road_crossings", lambda *a, **k: set())
    monkeypatch.setattr(walk, "water_crossings", lambda *a, **k: set())
    monkeypatch.setattr(walk, "_slope_penalty", lambda *a, **k: 1.0)
    walk.walkability_score(*CBD)
    assert seen.get("drop_misplaced") is True
    assert seen.get("brand_names") is True
