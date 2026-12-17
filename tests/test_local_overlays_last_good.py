"""What the overlay scores do when the feature index is missing or damaged.

The per-source shards are found through manifest.json. da_leads publishes a
byte-identical manifest.json.last-good beside it, and its own map readers fall
back to that copy when manifest.json is gone. This service used to read "no
manifest.json" as "no local library": the official layers went unanswered and
the scores moved, silently, to the remote endpoints.

Every case here runs real DuckDB shards on disk. The fixture's two files hold
one polygon each, and their manifest entries carry the build_id and bytes
build.py would write (inode:mtime and size of the shard file).
"""
import concurrent.futures
import json
import logging
import os
import shutil

import pytest

duckdb = pytest.importorskip("duckdb")

from property_scores.bushfire import cache as bushfire_cache
from property_scores.bushfire import score as bushfire_score
from property_scores.flood import local_overlays as lo
from property_scores.flood import score as flood_score
from property_scores.flood import shards

FLOOD = "qld_hazard_flood_brisbane_fam"
FIRE = "qld_hazard_bushfire"
INSIDE = (-27.5, 153.0)
ELSEWHERE = (-28.5, 152.0)

_BOX = "POLYGON(({w} {s}, {e} {s}, {e} {n}, {w} {n}, {w} {s}))"


def _box_around(point):
    lat, lng = point
    return _BOX.format(w=lng - 0.1, e=lng + 0.1, s=lat - 0.1, n=lat + 0.1)


def _bake(root, source, category, props, point):
    """Write one shard the way build.py does: shadow file, then rename."""
    path = root / "shards" / f"{source}.duckdb"
    shadow = path.with_suffix(".shadow")
    con = duckdb.connect(str(shadow))
    con.execute("LOAD spatial")
    con.execute("CREATE TABLE features (category VARCHAR, source VARCHAR, "
                "state VARCHAR, props JSON, geom GEOMETRY)")
    state = source.split("_")[0]
    con.execute("INSERT INTO features VALUES (?, ?, ?, ?, ST_GeomFromText(?))",
                [category, source, state, json.dumps(props), _box_around(point)])
    con.close()
    os.replace(shadow, path)
    return {"category": category, "state": state,
            "file": f"shards/{source}.duckdb", "rows": 1,
            "bytes": path.stat().st_size,
            "build_id": shards.shard_build_id(str(path))}


def _bake_flood(root, point=INSIDE):
    return _bake(root, FLOOD, "flood",
                 {"category": "Maximum extent of 1% AEP"}, point)


def _publish(path, sources):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"version": 1, "build_id": "b", "sources": sources}))
    os.replace(tmp, path)


class Library:
    def __init__(self, root):
        self.root = root
        self.manifest = root / "manifest.json"
        self.last_good = root / "manifest.json.last-good"
        self.sources = {}

    def publish(self):
        _publish(self.manifest, self.sources)
        shutil.copyfile(self.manifest, self.last_good)


def _fresh_process():
    """Drop the per-process caches, as a recycled gunicorn worker would."""
    if lo._reader is not None:
        lo._reader.close()
    lo._reader = None
    lo._conn = lo._conn_ino = None
    lo._shards_token_cache = None
    lo._index_error_logged = None


@pytest.fixture
def lib(tmp_path, monkeypatch):
    (tmp_path / "shards").mkdir()
    library = Library(tmp_path)
    library.sources = {
        FLOOD: _bake_flood(tmp_path),
        FIRE: _bake(tmp_path, FIRE, "bushfire",
                    {"desc": "High Bushfire Hazard Area"}, INSIDE),
    }
    library.publish()
    monkeypatch.setattr(lo, "FEATURES_MANIFEST", str(library.manifest))
    monkeypatch.setattr(lo, "FEATURES_DB", str(tmp_path / "features.duckdb"))
    monkeypatch.setattr(lo, "_index_error_logged", None, raising=False)
    _fresh_process()
    yield library
    _fresh_process()


def _flood_hit(point=INSIDE):
    """True/False from the library, None when it did not answer."""
    result = lo.check("qld", *point)
    return None if result is None else result["worst"] == "flood"


def _fire_hit(point=INSIDE):
    result = lo.check_bushfire("qld", *point)
    return None if result is None else result["worst"] == "moderate"


def _records(caplog, level):
    return [r for r in caplog.records
            if r.levelno == level and r.name.startswith("property_scores.flood")]


# --- 1. manifest.json missing, last-good present ---------------------------

def test_scores_keep_reading_the_shards_from_last_good(lib):
    lib.manifest.unlink()
    assert _flood_hit() is True
    assert _fire_hit() is True
    assert _flood_hit(ELSEWHERE) is False


def test_a_reader_already_open_survives_losing_the_manifest(lib):
    assert _flood_hit() is True
    lib.manifest.unlink()
    assert _flood_hit() is True
    assert _fire_hit() is True


def test_the_bushfire_score_stays_on_the_local_library(lib, monkeypatch):
    """The customer-visible half: the basis, not just the hit."""
    def no_remote(*args, **kwargs):
        raise AssertionError("asked a remote endpoint")

    monkeypatch.setattr(bushfire_score, "_check_layer", no_remote)
    lib.manifest.unlink()
    worst, _hits, _cat, all_ok, basis = bushfire_score._overlay_check("qld", *INSIDE)
    assert (worst, all_ok, basis) == ("moderate", True, "local_library")


def test_last_good_is_announced_but_not_once_per_query(lib, caplog):
    caplog.set_level(logging.INFO)
    lib.manifest.unlink()
    for _ in range(15):
        assert _flood_hit() is True
        assert _fire_hit() is True
        lo.score_shards_token()
    warnings = [r.getMessage() for r in _records(caplog, logging.WARNING)]
    # One from the reader opening, one from the stamp; 45 calls were made.
    assert 1 <= len(warnings) <= 2, warnings
    assert all("last-good" in w and "missing" in w for w in warnings)
    assert not _records(caplog, logging.ERROR)


# --- 4. the stamp cached answers are compared against ----------------------

def test_the_same_data_through_last_good_keeps_the_same_stamp(lib):
    """Losing the file changes no score, so it must not flush every consumer."""
    token = lo.score_shards_token()
    assert token.startswith("shards:2:")
    lib.manifest.unlink()
    assert lo.score_shards_token() == token


def test_a_last_good_older_than_the_shards_does_not_revive_the_old_stamp(lib):
    """build.py may publish an index and fail to copy last-good. The stale copy
    then names the flood file's previous build while queries read the new one;
    stamping those answers with the old token would vouch for old cached
    scores and file new ones under it."""
    old = lo.score_shards_token()
    lib.sources[FLOOD] = _bake_flood(lib.root, point=ELSEWHERE)
    _publish(lib.manifest, lib.sources)
    new = lo.score_shards_token()
    assert new != old

    lib.manifest.unlink()
    assert _flood_hit(ELSEWHERE) is True, "the shard on disk is the new build"
    assert lo.score_shards_token() != old


def test_a_last_good_naming_a_dropped_shard_loses_only_that_layer(lib, caplog):
    """The other way last-good goes stale: the build dropped a source, so its
    file is gone. One missing file must not take the other layers with it."""
    full = lo.score_shards_token()
    (lib.root / "shards" / f"{FIRE}.duckdb").unlink()
    lib.manifest.unlink()
    assert _flood_hit() is True
    assert _fire_hit() is None, "no shard: hand over to the remote endpoints"
    token = lo.score_shards_token()
    assert token.startswith("shards:1:") and token != full
    assert any(FIRE in r.getMessage() for r in _records(caplog, logging.WARNING))


def test_a_restored_manifest_is_picked_up_without_a_restart(lib, caplog):
    """Back from last-good to a manifest that has moved on in the meantime."""
    lib.manifest.unlink()
    assert _flood_hit() is True
    on_last_good = lo.score_shards_token()

    lib.sources[FLOOD] = _bake_flood(lib.root, point=ELSEWHERE)
    _publish(lib.manifest, lib.sources)
    caplog.clear()
    assert _flood_hit(ELSEWHERE) is True
    assert _flood_hit(INSIDE) is False
    assert lo.score_shards_token() != on_last_good
    assert not _records(caplog, logging.WARNING), "still reading last-good"


def test_the_manifest_wins_whenever_it_exists(lib):
    """last-good is a spare, never a vote: an index published without its copy
    is served as published."""
    lib.sources.pop(FIRE)
    _publish(lib.manifest, lib.sources)
    assert _fire_hit() is None
    assert lo.score_shards_token().startswith("shards:1:")


def test_the_index_stamp_tells_the_two_files_apart(lib):
    """`mv last-good manifest.json` keeps inode, mtime and size; a reader must
    still see that the index it reads from changed."""
    lib.manifest.unlink()
    fallback = shards.manifest_stamp(str(lib.manifest))
    os.rename(lib.last_good, lib.manifest)
    restored = shards.manifest_stamp(str(lib.manifest))
    assert fallback and restored and fallback != restored


# --- 2. manifest damaged ---------------------------------------------------

def _assert_remote_with_one_error(lib, caplog, needle, token):
    caplog.set_level(logging.INFO)
    for _ in range(10):
        assert _flood_hit() is None
        assert _fire_hit() is None
        assert lo.score_shards_token() == token
    errors = [r.getMessage() for r in _records(caplog, logging.ERROR)]
    assert len(errors) == 1, errors
    assert needle in errors[0] and str(lib.root) in errors[0]
    assert "remote" in errors[0]


def test_a_corrupt_manifest_is_an_error_and_not_papered_over(lib, caplog):
    """A good last-good sits right there and is deliberately not used: the
    damage has to be seen. Scores still come out, from the remote endpoints,
    under a stamp of their own."""
    lib.manifest.write_text("{not json")
    _assert_remote_with_one_error(lib, caplog, "not valid JSON", "unreadable")
    lib.publish()
    assert _flood_hit() is True
    assert lo.score_shards_token().startswith("shards:2:")


def test_a_corrupt_last_good_is_an_error_too(lib, caplog):
    lib.manifest.unlink()
    lib.last_good.write_text("{not json")
    _assert_remote_with_one_error(lib, caplog, "last-good", "unreadable")


# --- 3. both files gone, shards/ still there -------------------------------

def test_losing_both_indexes_still_scores_and_says_so(lib, caplog, monkeypatch):
    lib.manifest.unlink()
    lib.last_good.unlink()
    _assert_remote_with_one_error(lib, caplog, "index lost", "absent")

    monkeypatch.setattr(bushfire_score, "_check_layer",
                        lambda *a, **k: ("high", "remote", True))
    worst, _hits, _cat, _ok, basis = bushfire_score._overlay_check("QLD", *INSIDE)
    assert (worst, basis) == ("high", "state_service")

    lib.publish()
    assert _flood_hit() is True
    assert lo.score_shards_token().startswith("shards:2:")


def test_the_stamp_alone_reports_a_lost_index(lib, caplog):
    """/version and the other scores compute the stamp without a lookup."""
    lib.manifest.unlink()
    lib.last_good.unlink()
    assert lo.score_shards_token() == "absent"
    assert len(_records(caplog, logging.ERROR)) == 1


def test_an_outage_that_lasts_is_repeated_in_the_log(lib, caplog, monkeypatch):
    lib.manifest.unlink()
    lib.last_good.unlink()
    clock = {"now": 1000.0}
    monkeypatch.setattr(lo.time, "monotonic", lambda: clock["now"])
    lo.check("qld", *INSIDE)
    clock["now"] += lo._INDEX_ERROR_REPEAT_S - 1
    lo.check("qld", *INSIDE)
    assert len(_records(caplog, logging.ERROR)) == 1
    clock["now"] += 2
    lo.check("qld", *INSIDE)
    assert len(_records(caplog, logging.ERROR)) == 2


def _single_file(lib):
    """A leftover single-file library whose polygon is somewhere else."""
    shutil.copyfile(lib.root / "shards" / f"{FLOOD}.duckdb",
                    lib.root / "features.duckdb")


def test_a_lost_index_never_falls_back_to_a_leftover_single_file(lib):
    """A single file beside shards/ is a retired copy of old data. Scores must
    not come from it, nor be stamped as if they did."""
    _single_file(lib)
    lib.manifest.unlink()
    lib.last_good.unlink()
    assert _flood_hit() is None
    assert lo.score_shards_token() == "absent"


def test_without_a_shards_directory_the_single_file_still_answers(lib, caplog):
    """Dev boxes and the older fixtures: nothing is lost, nothing is logged."""
    _single_file(lib)
    lib.manifest.unlink()
    lib.last_good.unlink()
    shutil.rmtree(lib.root / "shards")
    assert _flood_hit() is True
    assert lo.score_shards_token().startswith("legacy:")
    assert not _records(caplog, logging.ERROR)


def test_a_migration_in_progress_is_not_a_lost_index(lib, caplog):
    """build.py --split-legacy fills shards/ before it publishes an index and
    keeps manifest.json.partial meanwhile: the single file is still current."""
    _single_file(lib)
    lib.manifest.unlink()
    os.rename(lib.last_good, lib.root / "manifest.json.partial")
    assert _flood_hit() is True
    assert lo.score_shards_token().startswith("legacy:")
    assert not _records(caplog, logging.ERROR)


def test_a_stray_partial_file_does_not_hide_last_good(lib):
    """Once an index has been published the migration is over; a progress file
    left behind must not send the scores back to the single file."""
    os.rename(lib.manifest, lib.root / "manifest.json.partial")
    assert _flood_hit() is True
    assert _fire_hit() is True
    assert lo.score_shards_token().startswith("shards:2:")


def test_switching_index_under_load_loses_no_answer(lib):
    """The /scores batch path queries from several threads; the switch to
    last-good and back happens between their queries."""
    spare = lib.root / "aside.json"

    def one(i):
        if i == 20:
            os.rename(lib.manifest, spare)
        if i == 60:
            os.rename(spare, lib.manifest)
        return _flood_hit() if i % 2 else _fire_hit()

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        assert list(pool.map(one, range(96))) == [True] * 96


# --- 5. what the customer's flood score says while the library is down ------
#
# Queensland and the NSW council layers exist only in the library: there is no
# remote endpoint that answers the same question. "Fall back to the remote
# service" is therefore not an answer for them.

NSW_MAIN = "nsw_hazard_flood"
NSW_COUNCIL = "nsw_hazard_flood_hawkesbury"
QLD_COUNCIL = "qld_hazard_flood_redland_city"


@pytest.fixture
def overlay_only(monkeypatch):
    """flood_score with every non-overlay input silent; the remote NSW layer
    answers `remote["hit"]` and counts its calls."""
    for name in ("_water_proximity_local", "_hand_local", "_query_ifd"):
        monkeypatch.setattr(flood_score, name, lambda *a, **k: None)
    monkeypatch.setattr("property_scores.flood.study_depth.depth_at",
                        lambda *a: None)
    remote = {"hit": False, "calls": 0}

    def layer(*_a, **_k):
        remote["calls"] += 1
        return remote["hit"]

    monkeypatch.setattr(flood_score, "_layer_has_features", layer)
    return remote


def _in_state(monkeypatch, state):
    monkeypatch.setattr(flood_score, "_detect_state", lambda *_: state)


def _corrupt(lib):
    lib.manifest.write_text("{not json")


def _lose_both(lib):
    lib.manifest.unlink()
    lib.last_good.unlink()


def _assert_not_checked(out):
    assert out["score"] is None, out
    assert out["label"] == "Official Flood Check Incomplete"
    assert out["official_layer"] == "none"
    assert out["warnings"] == [flood_score._LIBRARY_DOWN_WARNING]
    assert "not checked" in out["official_layer_note"]
    assert "note" not in out, "must not say QLD has no official overlay"


@pytest.mark.parametrize("damage", [_corrupt, _lose_both])
def test_qld_flood_is_unknown_not_low_risk_without_the_library(
        lib, overlay_only, damage):
    before = flood_score.flood_score(*INSIDE)
    assert (before["score"], before["official_layer"]) == (40, "hit")
    damage(lib)
    _assert_not_checked(flood_score.flood_score(*INSIDE))
    lib.publish()
    assert flood_score.flood_score(*INSIDE) == before


def test_qld_study_depth_still_scores_without_the_library(
        lib, overlay_only, monkeypatch):
    """A modelled depth is evidence of its own; only the gap is added."""
    _corrupt(lib)
    monkeypatch.setattr("property_scores.flood.study_depth.depth_at",
                        lambda *a: {"depth_m": 1.5, "aep": "1% AEP",
                                    "source": "Study", "licence": "CC BY"})
    out = flood_score.flood_score(*INSIDE)
    assert out["score"] == 15
    assert out["warnings"] == [flood_score._LIBRARY_DOWN_WARNING]
    assert "not checked" in out["official_layer_note"]


@pytest.mark.parametrize("hit, score", [(True, 40), (False, 85)])
def test_nsw_falls_back_and_says_the_council_layers_were_skipped(
        lib, overlay_only, monkeypatch, hit, score):
    _in_state(monkeypatch, "NSW")
    _lose_both(lib)
    overlay_only["hit"] = hit
    out = flood_score.flood_score(*INSIDE)
    assert (out["score"], out["overlay_basis"]) == (score, "state_service")
    assert out["warnings"] == [flood_score._LIBRARY_DOWN_WARNING]


@pytest.mark.parametrize("state", ["VIC", "ACT"])
def test_states_with_equal_remote_layers_carry_no_warning(
        lib, overlay_only, monkeypatch, state):
    """The remote service serves the same statewide layers, so a clean answer
    from it is complete."""
    _in_state(monkeypatch, state)
    _lose_both(lib)
    out = flood_score.flood_score(*INSIDE)
    assert out["official_layer"] == "checked_no_hit"
    assert "warnings" not in out


def test_the_error_log_does_not_promise_a_remote_answer_for_qld(lib, caplog):
    _corrupt(lib)
    lo.check("qld", *INSIDE)
    (record,) = _records(caplog, logging.ERROR)
    assert "QLD flood has no remote endpoint" in record.getMessage()


# --- 6. last-good lists a shard whose file is gone, its siblings are there --

def _multi_shard(lib):
    """One main and one council flood shard per state, as production has many.
    The council polygon is elsewhere: it cannot speak for INSIDE."""
    lib.sources[QLD_COUNCIL] = _bake(lib.root, QLD_COUNCIL, "flood",
                                     {"category": "x"}, ELSEWHERE)
    lib.sources[NSW_MAIN] = _bake(lib.root, NSW_MAIN, "flood",
                                  {"category": "Flood Planning Area"}, INSIDE)
    lib.sources[NSW_COUNCIL] = _bake(lib.root, NSW_COUNCIL, "flood",
                                     {"category": "x"}, ELSEWHERE)
    lib.publish()


def _take_away(lib, source):
    shard = lib.root / "shards" / f"{source}.duckdb"
    aside = lib.root / f"{source}.aside"
    os.rename(shard, aside)
    lib.manifest.unlink()
    return lambda: os.rename(aside, shard)


def test_nsw_goes_remote_when_one_of_its_flood_shards_is_gone(
        lib, overlay_only, monkeypatch):
    _in_state(monkeypatch, "NSW")
    _multi_shard(lib)
    assert flood_score.flood_score(*INSIDE)["overlay_basis"] == "local_library"
    assert overlay_only["calls"] == 0

    _take_away(lib, NSW_MAIN)
    overlay_only["hit"] = True
    out = flood_score.flood_score(*INSIDE)
    assert overlay_only["calls"] == 1
    assert (out["score"], out["official_layer"]) == (40, "hit")
    assert out["overlay_basis"] == "state_service"
    assert out["warnings"] == [flood_score._LIBRARY_DOWN_WARNING]


def test_qld_is_unknown_when_one_of_its_flood_shards_is_gone(lib, overlay_only):
    _multi_shard(lib)
    _take_away(lib, FLOOD)
    _assert_not_checked(flood_score.flood_score(*INSIDE))
    assert _fire_hit() is True, "another category of the state is unaffected"


def test_a_missing_shard_of_one_state_does_not_silence_another(
        lib, overlay_only, monkeypatch):
    _multi_shard(lib)
    _take_away(lib, FLOOD)
    _in_state(monkeypatch, "NSW")
    out = flood_score.flood_score(*INSIDE)
    assert (out["score"], out["overlay_basis"]) == (40, "local_library")


def test_a_shard_put_back_is_used_without_a_restart(lib, overlay_only, caplog):
    """Nothing about the index file changes when a shard file reappears."""
    _multi_shard(lib)
    healthy = lo.score_shards_token()
    put_back = _take_away(lib, FLOOD)
    assert _flood_hit() is None
    assert lo.score_shards_token() != healthy
    caplog.clear()
    for _ in range(5):
        lo.score_shards_token()
    assert not caplog.records, "the stamp re-read the index on every call"

    put_back()
    assert _flood_hit() is True
    assert lo.score_shards_token() == healthy


# --- 7. the restore instruction in the log ---------------------------------

def _last_good_message(lib, caplog):
    caplog.clear()
    lib.manifest.unlink()
    _fresh_process()
    lo.check("qld", *INSIDE)
    (message,) = [r.getMessage() for r in _records(caplog, logging.WARNING)
                  if "is missing; serving" in r.getMessage()]
    return message


def test_a_current_last_good_comes_with_the_copy_command(lib, caplog):
    message = _last_good_message(lib, caplog)
    assert f"cp -p {lib.last_good} " in message
    assert "Do NOT copy" not in message


def test_a_stale_last_good_must_not_be_copied_back(lib, caplog):
    """Copied over manifest.json it is no longer checked against the disk, so
    the old stamp comes back and vouches for old cached scores."""
    lib.sources[FLOOD] = _bake_flood(lib.root, point=ELSEWHERE)
    _publish(lib.manifest, lib.sources)
    message = _last_good_message(lib, caplog)
    assert "Do NOT copy" in message and "cp -p" not in message
    assert FLOOD in message and FIRE not in message


def test_a_last_good_naming_a_lost_shard_must_not_be_copied_back(lib, caplog):
    (lib.root / "shards" / f"{FIRE}.duckdb").unlink()
    message = _last_good_message(lib, caplog)
    assert "Do NOT copy" in message and "cp -p" not in message
    assert FIRE in message and FLOOD not in message


def test_a_last_good_without_a_new_shard_must_not_be_copied_back(lib, caplog):
    """The publish that last-good missed added a source."""
    lib.sources[QLD_COUNCIL] = _bake(lib.root, QLD_COUNCIL, "flood",
                                     {"category": "x"}, ELSEWHERE)
    _publish(lib.manifest, lib.sources)
    message = _last_good_message(lib, caplog)
    assert "Do NOT copy" in message and "cp -p" not in message
    assert QLD_COUNCIL in message and FLOOD not in message


# --- 8. the process-local bushfire cache -----------------------------------

@pytest.fixture
def fire_remote(monkeypatch):
    """bushfire_score with satellite inputs silent and the remote layer down."""
    for name in ("_vegetation_fuel", "_terrain_slope", "_fire_history_local"):
        monkeypatch.setattr(bushfire_score, name, lambda *a, **k: None)
    monkeypatch.setattr("property_scores.bal_prescreen.bal_prescreen",
                        lambda *a, **k: {})
    monkeypatch.setattr(bushfire_score, "_detect_state", lambda *_: "QLD")
    monkeypatch.setattr(bushfire_score, "_check_layer",
                        lambda *a, **k: (None, None, False))
    bushfire_cache._cache.clear()
    yield
    bushfire_cache._cache.clear()


def _fire():
    out = bushfire_score.bushfire_score(*INSIDE)
    return out["official_zone_status"], out.get("cached", False)


@pytest.mark.parametrize("damage", [_corrupt, _lose_both])
def test_a_bushfire_score_from_an_outage_ends_with_it(lib, fire_remote, damage):
    assert _fire() == ("in_zone", False)
    assert _fire() == ("in_zone", True)
    damage(lib)
    assert _fire() == ("unavailable", False)
    assert _fire() == ("unavailable", True)
    lib.publish()
    assert _fire()[0] == "in_zone"


def test_a_rebuilt_bushfire_shard_is_not_answered_from_the_cache(lib, fire_remote):
    assert _fire() == ("in_zone", False)
    lib.sources[FIRE] = _bake(lib.root, FIRE, "bushfire",
                              {"desc": "High Bushfire Hazard Area"}, ELSEWHERE)
    lib.publish()
    assert _fire() == ("outside", False)


def test_losing_the_index_mid_score_is_not_filed_as_healthy(
        lib, fire_remote, monkeypatch):
    """The stamp is read before the lookup; the index breaks in between."""
    real = bushfire_score._overlay_check

    def breaks_first(*args):
        _corrupt(lib)
        return real(*args)

    monkeypatch.setattr(bushfire_score, "_overlay_check", breaks_first)
    assert _fire() == ("unavailable", False)
    monkeypatch.setattr(bushfire_score, "_overlay_check", real)
    lib.publish()
    assert _fire() == ("in_zone", False)


def test_an_outage_answer_is_not_filed_under_the_restored_index(
        lib, fire_remote, monkeypatch):
    """The other way round: the index comes back just after the lookup."""
    real = bushfire_score._overlay_check

    def restores_after(*args):
        answer = real(*args)
        lib.publish()
        return answer

    _corrupt(lib)
    monkeypatch.setattr(bushfire_score, "_overlay_check", restores_after)
    assert _fire() == ("unavailable", False)
    monkeypatch.setattr(bushfire_score, "_overlay_check", real)
    assert _fire() == ("in_zone", False)


# --- 9. the shared connection ----------------------------------------------

def test_every_index_read_holds_the_reader_lock(lib, monkeypatch):
    """manifest() may close the connection another thread is querying on, so
    it is only safe under the lock query() takes."""
    for name in ("vic_hazard_flood", "vic_hazard_flood_fo"):
        lib.sources[name] = _bake(lib.root, name, "flood", {}, ELSEWHERE)
    lib.sources["vic_plan_overlay"] = _bake(
        lib.root, "vic_plan_overlay", "overlay", {"scheme": "SBO"}, INSIDE)
    lib.publish()
    held = []
    real = shards.ShardReader.manifest

    def manifest(self):
        held.append(self.lock.locked())
        return real(self)

    monkeypatch.setattr(shards.ShardReader, "manifest", manifest)
    assert lo.check("vic", *INSIDE)["hit_zones"] == [lo._VIC_SBO_LABEL]
    assert len(held) >= 3 and all(held), held
