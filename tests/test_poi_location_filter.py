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
  * (2026-12-09, postcode_far exemptions) Gumlu State School (60 km from its
    postcode 4805 median) with every 4805 record; Appin Public School (15 km
    from postcode 2560's median) with a 1-in-10 hash sample of 2560 and 12
    records claiming locality Appin NSW; 12 records claiming Doncaster East
    VIC (Busy Bees' own locality); every record of postcodes 6321 (Stirling
    Ranges National Park, 59 km out) and 3419 (Billyho Bushwalk, a hiking
    trail 10 km out). The cut is described in CHANGES.md (2026-12-09).
"""
from pathlib import Path

import duckdb
import pytest

from property_scores.common import model_version, overture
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


def _flag_without_exemptions(monkeypatch):
    monkeypatch.setattr(plf, "LOC_NEAR_M", 0.0)
    monkeypatch.setattr(plf, "POSTCODE_FAR_EXEMPT_CATEGORIES", ())
    db = duckdb.connect()
    plf.build_tables(db, POIS)
    return {i: r for i, r, _ in db.sql("SELECT * FROM misplaced").fetchall()}


RURAL_SCHOOLS = [("Gumlu State School", "4805"), ("Appin Public School", "2560")]
NATURAL_AREAS = [("Stirling Ranges National Park", "6321"),
                 ("Billyho Bushwalk", "3419")]


@pytest.mark.parametrize("name,pc", RURAL_SCHOOLS)
def test_rural_school_named_for_its_locality_is_kept(flagged, name, pc):
    # Gumlu State School is 60 km from postcode 4805's median, Appin Public
    # School 15 km from 2560's, but each sits in the locality its name and
    # address give (within 1 km of the median of the records claiming it).
    assert _ids(name, pc=pc)[0] not in flagged


@pytest.mark.parametrize("name,pc", NATURAL_AREAS)
def test_natural_area_categories_are_exempt(flagged, name, pc):
    assert _ids(name, pc=pc)[0] not in flagged


def test_exempt_cases_are_postcode_far_without_the_exemptions(monkeypatch):
    # The fixture really exercises the exemptions: switch them off and every
    # one of these is flagged.
    off = _flag_without_exemptions(monkeypatch)
    for name, pc in RURAL_SCHOOLS + NATURAL_AREAS:
        assert off.get(_ids(name, pc=pc)[0]) == "postcode_far", name


def test_rural_school_far_from_postcode_median_is_kept(flagged):
    # Kept by the postcode's own spread (2 x d90), no exemption needed.
    assert _ids("Carlisle River Primary School", pc="3239")[0] not in flagged


def test_name_with_locality_is_not_enough(flagged):
    # Busy Bees names its locality (Doncaster East, address locality too),
    # but sits 18 km from where the Doncaster East records are: still dropped.
    rec = duckdb.sql(f"""SELECT names.primary, addresses[1].locality
        FROM read_parquet('{POIS}') WHERE names.primary = '{BUSY_BEES}'""").fetchone()
    assert rec[1].lower() in rec[0].lower()
    assert flagged[_ids(BUSY_BEES)[0]] == "postcode_far"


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
                      "postcode_far": 59}
    rows = duckdb.sql(f"SELECT count(*), count(DISTINCT id) FROM '{out}'").fetchone()
    assert rows == (236, 236)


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
    monkeypatch.setenv(model_version.ENV_VAR, "v2")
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
    monkeypatch.setattr(walk, "_slope_assessment",
                        lambda *a, **k: (1.0, "data_returned", 1.0))
    walk.walkability_score(*CBD)
    assert seen.get("drop_misplaced") is True
    assert seen.get("brand_names") is True


@pytest.fixture
def fresh_sidecar_state(monkeypatch):
    monkeypatch.setattr(overture, "_misplaced_checked", None)
    monkeypatch.setattr(overture, "_misplaced_ok", False)


def test_damaged_sidecar_does_not_fail_the_request(fixture_data, fresh_sidecar_state,
                                                   caplog):
    (fixture_data / plf.SIDECAR_FILE).write_bytes(b"PAR1 truncated copy")
    db = overture.get_db()
    plain = sorted(map(repr, overture.pois_near_detailed(db, *CBD, 800)))
    with caplog.at_level("ERROR", logger=overture.__name__):
        first = overture.pois_near_detailed(db, *CBD, 800, drop_misplaced=True)
        overture.pois_near_detailed(db, *CBD, 800, drop_misplaced=True)
    # Unfiltered, and the error is logged once, not per request.
    assert sorted(map(repr, first)) == plain
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1 and "does not read" in errors[0].getMessage()
    # A rebuilt sidecar is picked up without a restart.
    plf.build(POIS, fixture_data / plf.SIDECAR_FILE)
    after = _names(overture.pois_near_detailed(db, *CBD, 800, drop_misplaced=True))
    assert BUSY_BEES not in after


def _walk_cbd(monkeypatch):
    from property_scores.walkability import score as walk
    for name in ("transit_stops_near", "sports_fields_near", "osm_amenities_near",
                 "rail_stops_near", "walking_trails_near", "osm_parks_near"):
        monkeypatch.setattr(walk, name, lambda *a, **k: [])
    monkeypatch.setattr(walk, "osm_parks_available", lambda: False)
    monkeypatch.setattr(walk, "road_crossings", lambda *a, **k: set())
    monkeypatch.setattr(walk, "water_crossings", lambda *a, **k: set())
    monkeypatch.setattr(walk, "_slope_assessment",
                        lambda *a, **k: (1.0, "data_returned", 1.0))
    cats = walk.walkability_score(*CBD)["category_scores"]
    shown = set()
    for v in cats.values():
        shown |= {(v.get("nearest") or {}).get("name")}
        shown |= {o["name"] for o in v.get("options") or []}
    return cats, shown


def test_misplaced_places_never_reach_the_walkability_payload(
        fixture_data, fresh_sidecar_state, monkeypatch):
    # End to end through walkability_score (v2) on the real CBD records:
    # without the sidecar Busy Bees (Doncaster East), the Indooroopilly copy
    # of Brigidine College and the pharmacies on the geocoder stack are the
    # nearest childcare, secondary school and pharmacy; with it none of the
    # flagged ids is named anywhere in the payload.
    monkeypatch.setenv(model_version.ENV_VAR, "v2")
    cats, shown = _walk_cbd(monkeypatch)
    assert cats["childcare"]["nearest"]["name"] == BUSY_BEES
    assert cats["secondary_school"]["nearest"]["name"] == "Brigidine College"
    plf.build(POIS, fixture_data / plf.SIDECAR_FILE)
    cats, shown = _walk_cbd(monkeypatch)
    flagged_names = {r[0] for r in duckdb.sql(f"""
        SELECT p.names.primary FROM read_parquet('{POIS}') p
        WHERE p.id IN (SELECT id FROM '{fixture_data / plf.SIDECAR_FILE}')
          AND p.names.primary NOT IN (SELECT q.names.primary FROM read_parquet('{POIS}') q
              WHERE q.id NOT IN (SELECT id FROM '{fixture_data / plf.SIDECAR_FILE}'))
        """).fetchall()}
    assert {BUSY_BEES, "Pharmacy NEO Malvern Central"} <= flagged_names
    assert not shown & flagged_names
    assert cats["childcare"].get("nearest") is None
    assert (cats["secondary_school"].get("nearest") or {}).get("name") != "Brigidine College"
