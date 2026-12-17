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

from property_scores.bushfire import score as bushfire_score
from property_scores.flood import local_overlays as lo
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
    con.execute("INSERT INTO features VALUES (?, ?, 'qld', ?, ST_GeomFromText(?))",
                [category, source, json.dumps(props), _box_around(point)])
    con.close()
    os.replace(shadow, path)
    return {"category": category, "state": "qld",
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
