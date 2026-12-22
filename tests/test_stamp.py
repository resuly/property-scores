"""The model stamp consumers cache against.

A consumer (DA Leads) keeps score payloads for weeks and decides whether to
trust one by comparing this string. So the properties that matter are: it
MOVES when the engine would score differently, and it does NOT move otherwise.
A stamp that never changes is the bug it was written to fix; a stamp that
changes on every call silently disables every downstream cache.
"""
import os

from fastapi.testclient import TestClient

from property_scores.api import stamp
from property_scores.api.main import app


client = TestClient(app)


def test_stamp_is_stable_across_calls():
    """If this drifts, every cached score in the consumer is invalidated on
    every request -- nine live models recomputed per lookup, forever, and
    nothing anywhere reports a fault."""
    assert stamp.model_stamp() == stamp.model_stamp()


def test_stamp_is_short_and_hex():
    """It is carried inside a cached payload and compared, never parsed."""
    value = stamp.model_stamp()
    assert len(value) == 12
    int(value, 16)


def test_stamp_moves_when_a_component_moves(monkeypatch):
    """The mechanism itself. Driven through components() rather than by
    reaching into the hash, so the test survives a change of hash function."""
    base = stamp.model_stamp()
    monkeypatch.setattr(stamp, "components",
                        lambda: {"code": "git:deadbeef", "noise_config": "x"})
    assert stamp.model_stamp() != base


def test_stamp_is_order_independent(monkeypatch):
    """Adding a component in a different position must not by itself flush
    every consumer cache."""
    monkeypatch.setattr(stamp, "components", lambda: {"a": "1", "b": "2"})
    forward = stamp.model_stamp()
    monkeypatch.setattr(stamp, "components", lambda: {"b": "2", "a": "1"})
    assert stamp.model_stamp() == forward


def test_components_name_what_they_cover():
    """`components` exists so that "why did every cache just flush" has an
    answer. The noise config signature and the resolved model artefact are the
    two that move most often."""
    parts = stamp.components()
    assert "code" in parts
    assert "noise_config" in parts
    assert "noise_model" in parts
    assert all(isinstance(v, str) for v in parts.values())


def test_parcel_database_generation_is_stamped(monkeypatch, tmp_path):
    parcels = tmp_path / "parcels.duckdb"
    parcels.write_bytes(b"generation-one")
    monkeypatch.setenv("PARCELS_DB", str(parcels))

    paths = dict(stamp._artefact_paths())
    assert paths["parcels_db"] == parcels
    before = stamp._artefact_tokens()["parcels_db"]

    parcels.write_bytes(b"generation-two-is-different")
    assert stamp._artefact_tokens()["parcels_db"] != before


def test_noise_config_signature_is_the_engines_own(monkeypatch):
    """Not a re-derivation. _CONFIG_SIG already encodes every flag and tunable
    that changes noise numbers without changing code; copying that logic here
    would drift from it."""
    from property_scores.noise.score import _CONFIG_SIG

    assert stamp.components()["noise_config"] == _CONFIG_SIG


def test_a_missing_input_artefact_is_a_distinct_state(monkeypatch, tmp_path):
    """"absent" has to be part of the stamp: a missing WorldCover mosaic
    degrades bushfire fuel to the building-density proxy, so restoring the
    mosaic must invalidate everything scored without it."""
    present = tmp_path / "lc.vrt"
    present.write_text("x")

    monkeypatch.setattr(stamp, "_artefact_paths",
                        lambda: [("worldcover_vrt", present)])
    with_file = stamp.model_stamp()

    monkeypatch.setattr(stamp, "_artefact_paths",
                        lambda: [("worldcover_vrt", tmp_path / "gone.vrt")])
    without_file = stamp.model_stamp()

    assert stamp._artefact_tokens()["worldcover_vrt"] == "absent"
    assert with_file != without_file


def test_code_revision_prefers_an_explicit_deploy_marker(monkeypatch):
    monkeypatch.setattr(stamp, "_code_revision", None)
    monkeypatch.setenv("PROPERTY_SCORES_REV", "release-42")
    assert stamp.code_revision() == "env:release-42"


def test_code_revision_is_never_unknown(monkeypatch):
    """An unknown code revision would make the stamp claim more stability than
    it has: a deploy would look like "nothing changed" to every consumer."""
    monkeypatch.setattr(stamp, "_code_revision", None)
    monkeypatch.delenv("PROPERTY_SCORES_REV", raising=False)
    value = stamp.code_revision()
    assert value.split(":", 1)[0] in {"py", "pid"}
    assert value.split(":", 1)[1]


def test_code_revision_ignores_docs_and_static_pages(monkeypatch, tmp_path):
    """This repo holds docs/, CHANGES.md, scripts/, tests/ and api/static/*.html
    beside the scoring modules, and its history is full of docs-only commits.
    Keying on repo HEAD would make a README fix invalidate every cached score
    downstream -- nine live models per parcel for a change that cannot move a
    number. Only the scoring sources are in the stamp."""
    pkg = tmp_path / "property_scores"
    (pkg / "api" / "static").mkdir(parents=True)
    (pkg / "noise").mkdir()
    (pkg / "noise" / "score.py").write_text("SCORE = 1\n")
    (pkg / "api" / "static" / "page.py").write_text("PAGE = 1\n")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "readme.md").write_text("hello\n")
    monkeypatch.setattr(stamp, "_REPO_ROOT", tmp_path)
    monkeypatch.delenv("PROPERTY_SCORES_REV", raising=False)

    monkeypatch.setattr(stamp, "_code_revision", None)
    before = stamp.code_revision()

    # Docs change, and a static page change: neither may move it.
    (tmp_path / "docs" / "readme.md").write_text("hello, world\n")
    (pkg / "api" / "static" / "page.py").write_text("PAGE = 2\n")
    monkeypatch.setattr(stamp, "_code_revision", None)
    assert stamp.code_revision() == before

    # A scoring module changes: it must move.
    (pkg / "noise" / "score.py").write_text("SCORE = 2\n")
    monkeypatch.setattr(stamp, "_code_revision", None)
    assert stamp.code_revision() != before


def test_code_revision_is_content_not_mtime(monkeypatch, tmp_path):
    """A redeploy that rewrites an unchanged file (rsync, fresh clone) must not
    read as a change."""
    pkg = tmp_path / "property_scores" / "noise"
    pkg.mkdir(parents=True)
    src = pkg / "score.py"
    src.write_text("SCORE = 1\n")
    monkeypatch.setattr(stamp, "_REPO_ROOT", tmp_path)
    monkeypatch.delenv("PROPERTY_SCORES_REV", raising=False)
    monkeypatch.setattr(stamp, "_code_revision", None)
    before = stamp.code_revision()

    os.utime(src, (1_700_000_000, 1_700_000_000))
    src.write_text("SCORE = 1\n")          # same bytes, new mtime
    monkeypatch.setattr(stamp, "_code_revision", None)
    assert stamp.code_revision() == before


def test_small_json_artefacts_are_content_hashed(monkeypatch, tmp_path):
    """Same argument one level down: a deploy that rewrites a byte-identical
    registry.json must not flush every consumer cache."""
    reg = tmp_path / "registry.json"
    reg.write_text('{"active": "eu-transfer-v1"}')
    monkeypatch.setattr(stamp, "_artefact_paths",
                        lambda: [("noise_registry", reg)])

    before = stamp._artefact_tokens()["noise_registry"]
    assert before.startswith("sha:")

    os.utime(reg, (1_700_000_000, 1_700_000_000))
    reg.write_text('{"active": "eu-transfer-v1"}')     # identical content
    assert stamp._artefact_tokens()["noise_registry"] == before

    reg.write_text('{"active": "eu-transfer-v2"}')     # real change
    assert stamp._artefact_tokens()["noise_registry"] != before


def test_repo_head_is_reported_but_not_stamped(monkeypatch):
    """It is the first thing a human wants when asking why the stamp moved, and
    exactly the wrong thing to invalidate caches on."""
    # The direct assertion: the stamped `code` term is the scoped content hash,
    # never the commit id. Without this, swapping code_revision() for
    # repo_head() in components() passes every other test in this file.
    assert stamp.components()["code"].split(":", 1)[0] in {"py", "env", "pid"}
    assert stamp.components()["code"] != f"git:{stamp.repo_head()}"

    monkeypatch.setattr(stamp, "components", lambda: {"code": "py:abc"})
    base = stamp.model_stamp()
    monkeypatch.setattr(stamp, "repo_head", lambda: "ffffff")
    assert stamp.model_stamp() == base

    body = client.get("/version").json()
    assert "repo_head" in body
    assert "repo_head" not in body["components"]


def test_startup_pins_the_code_revision_before_first_use(monkeypatch):
    """A deploy is `git pull` then restart. If the revision were resolved
    lazily on the first /version, a poll landing in that window would report
    the NEW commit while the OLD code is still scoring: consumers flush, refill
    with old-code payloads stamped as new, and the restart does not move the
    stamp again -- so those payloads are trusted for good."""
    monkeypatch.setattr(stamp, "_code_revision", None)
    with TestClient(app):
        assert stamp._code_revision is not None


def test_version_endpoint_publishes_the_stamp():
    r = client.get("/version")
    assert r.status_code == 200
    body = r.json()
    assert body["model_stamp"] == stamp.model_stamp()
    assert body["components"]["noise_config"]


def test_scores_response_carries_the_stamp_that_produced_it(monkeypatch):
    """The consumer records provenance from the response that computed the
    payload, not from a poll it made at some other moment."""
    monkeypatch.setattr(stamp, "model_stamp", lambda: "aabbccddeeff")
    r = client.get("/scores", params={"lat": -37.8, "lng": 145.0})
    assert r.status_code == 200
    assert r.json()["model_stamp"] == "aabbccddeeff"


def test_a_rebuilt_vrt_catalogue_moves_the_stamp(monkeypatch, tmp_path):
    """The mosaic gap is real but narrower than "nothing catches it": a REBUILT
    .vrt (tiles added or removed, paths changed) is caught, because the
    catalogue is content-hashed. Only rewriting the COGs underneath an
    unchanged .vrt escapes, and the docstring says so and names
    PROPERTY_SCORES_REV as the deliberate act for that case."""
    vrt = tmp_path / "lc.vrt"
    vrt.write_text("<VRTDataset><band>1</band></VRTDataset>")
    monkeypatch.setattr(stamp, "_artefact_paths",
                        lambda: [("worldcover_vrt", vrt)])

    before = stamp._artefact_tokens()["worldcover_vrt"]
    assert before.startswith("sha:")

    # Same byte count, different content -- size+mtime alone could miss this if
    # the rebuild landed inside the same second.
    vrt.write_text("<VRTDataset><band>2</band></VRTDataset>")
    assert stamp._artefact_tokens()["worldcover_vrt"] != before


def test_a_restart_alone_does_not_move_the_stamp(monkeypatch):
    """Stated as a limitation in the docstring, so it must be true: the code
    term is a content hash of the source, and restarting changes no source. A
    reader who believes otherwise will swap a mosaic, restart, and think every
    consumer has been invalidated."""
    monkeypatch.delenv("PROPERTY_SCORES_REV", raising=False)
    monkeypatch.setattr(stamp, "_code_revision", None)
    first = stamp.code_revision()
    monkeypatch.setattr(stamp, "_code_revision", None)   # "restart"
    assert stamp.code_revision() == first


def test_property_scores_rev_is_the_deliberate_override(monkeypatch):
    """The documented escape hatch for a mosaic swap. If this stops taking
    precedence, the docstring's only mitigation stops existing."""
    monkeypatch.setattr(stamp, "_code_revision", None)
    monkeypatch.setenv("PROPERTY_SCORES_REV", "mosaic-2026-08-07")
    with_rev = stamp.components()["code"]

    monkeypatch.setattr(stamp, "_code_revision", None)
    monkeypatch.delenv("PROPERTY_SCORES_REV")
    assert stamp.components()["code"] != with_rev


def test_the_static_exclusion_is_a_path_prefix_not_a_substring(monkeypatch,
                                                               tmp_path):
    """`"api/static" in path` would also drop api/static_helpers.py -- a
    scoring source silently outside the stamp, which is the failure this whole
    module exists to prevent, hidden in a string test."""
    pkg = tmp_path / "property_scores"
    (pkg / "api" / "static").mkdir(parents=True)
    (pkg / "api" / "static" / "page.py").write_text("PAGE = 1\n")
    (pkg / "api" / "static_helpers.py").write_text("HELP = 1\n")
    monkeypatch.setattr(stamp, "_REPO_ROOT", tmp_path)
    monkeypatch.delenv("PROPERTY_SCORES_REV", raising=False)

    monkeypatch.setattr(stamp, "_code_revision", None)
    before = stamp.code_revision()

    (pkg / "api" / "static" / "page.py").write_text("PAGE = 2\n")
    monkeypatch.setattr(stamp, "_code_revision", None)
    assert stamp.code_revision() == before, "static pages are excluded"

    (pkg / "api" / "static_helpers.py").write_text("HELP = 2\n")
    monkeypatch.setattr(stamp, "_code_revision", None)
    assert stamp.code_revision() != before, (
        "static_helpers.py is a scoring source and must be in the stamp")


# --- feature shard manifest (flood/bushfire overlay library) ---------------

import json as _json

from property_scores.flood import local_overlays as _lo


def _write_manifest(path, sources):
    """Written the way build.py writes it: a new file renamed over the old
    one, so the inode moves just as it does in production.
    The top-level build_id and generated_at change on every write, as they do
    whenever ANY source is ingested in production, so a stamp that hashed them
    would move on an unrelated rebuild and the test for that would go red."""
    tmp = path.with_suffix(".tmp")
    n = next(_manifest_writes)
    tmp.write_text(_json.dumps({"version": 1, "build_id": f"top-{n}",
                                "generated_at": f"2026-11-17T00:00:{n:02d}",
                                "sources": sources}, sort_keys=True))
    os.replace(tmp, path)


_manifest_writes = __import__("itertools").count(1)


def _entry(category, state, build_id, rows=10, nbytes=4096):
    return {"category": category, "state": state, "rows": rows,
            "bytes": nbytes, "build_id": build_id,
            # Constant per source in production (shards/<source>.duckdb),
            # so it must not be what tells two builds apart here either.
            "file": "shards/source.duckdb",
            "ingested_at": "2026-11-17T00:00:00"}


def _base_sources():
    return {
        "nsw_hazard_flood_hawkesbury": _entry("flood", "nsw", "a1"),
        "vic_hazard_bushfire": _entry("bushfire", "vic", "b1"),
        "nsw_zoning": _entry("zoning", "nsw", "z1"),
        "lga_boundaries": _entry("boundary", "au", "l1"),
    }


def _point_at(monkeypatch, manifest, db=None):
    monkeypatch.setattr(_lo, "FEATURES_MANIFEST", str(manifest))
    monkeypatch.setattr(_lo, "FEATURES_DB", str(db or manifest.parent / "none.duckdb"))
    monkeypatch.setattr(_lo, "_shards_token_cache", None)


def test_a_rebuilt_flood_shard_moves_the_stamp(monkeypatch, tmp_path):
    """The 2026-11-17 gap: eight flood layers rebuilt, stamp unchanged, every
    cached flood score kept for the full downstream TTL. Same rows and bytes
    on purpose: a geometry fix that keeps the row count is still a rebuild,
    and only the shard's build_id records it."""
    manifest = tmp_path / "manifest.json"
    sources = _base_sources()
    _write_manifest(manifest, sources)
    _point_at(monkeypatch, manifest)
    before = stamp.model_stamp()
    token = stamp.components()["feature_shards"]
    assert token.startswith("shards:")

    sources["nsw_hazard_flood_hawkesbury"] = _entry("flood", "nsw", "a2")
    _write_manifest(manifest, sources)
    assert stamp.components()["feature_shards"] != token
    assert stamp.model_stamp() != before


def test_a_rebuilt_bushfire_shard_moves_the_stamp(monkeypatch, tmp_path):
    """check_bushfire reads the same library, so it has the same gap."""
    manifest = tmp_path / "manifest.json"
    sources = _base_sources()
    _write_manifest(manifest, sources)
    _point_at(monkeypatch, manifest)
    before = stamp.model_stamp()

    sources["vic_hazard_bushfire"] = _entry("bushfire", "vic", "b2", rows=11)
    _write_manifest(manifest, sources)
    assert stamp.model_stamp() != before


def test_an_unrelated_shard_rebuild_does_not_move_the_stamp(monkeypatch,
                                                            tmp_path):
    """A zoning or boundary rebuild cannot move a flood or bushfire score, and
    the manifest is rewritten on every ingest of every source. Hashing the
    whole file would flush every downstream cache each time any of 150
    sources refreshes."""
    manifest = tmp_path / "manifest.json"
    sources = _base_sources()
    _write_manifest(manifest, sources)
    _point_at(monkeypatch, manifest)
    before = stamp.model_stamp()

    sources["nsw_zoning"] = _entry("zoning", "nsw", "z2", rows=99, nbytes=1)
    sources["lga_boundaries"] = _entry("boundary", "au", "l2")
    sources["nsw_heritage"] = _entry("heritage", "nsw", "h1")
    _write_manifest(manifest, sources)
    assert stamp.model_stamp() == before


def test_score_bearing_shards_follow_the_query_selection(tmp_path):
    """The stamp's shard set is the score paths' own selection, not a list
    kept beside them: flood in a TRUST state, bushfire in a BUSHFIRE_TRUST
    state, and the two SBO sources by presence (a dedicated SBO shard, and
    vic_plan_overlay whose SBO rows set the VIC flood score since
    2026-12-03). A flood shard for a state check() never answers (SA) and
    every other overlay layer (vic_plan_zone, sa_plan_overlay) are not in it."""
    manifest = {"sources": {
        **_base_sources(),
        "sa_hazard_flood": _entry("flood", "sa", "s1"),
        "vic_hazard_flood_sbo": _entry("overlay", "vic", "o1"),
        "vic_plan_overlay": _entry("overlay", "vic", "p1"),
        "vic_plan_zone": _entry("zone", "vic", "z1"),
        "sa_plan_overlay": _entry("overlay", "sa", "p2"),
    }}
    assert _lo.score_bearing_shards(manifest) == [
        "nsw_hazard_flood_hawkesbury", "vic_hazard_bushfire",
        "vic_hazard_flood_sbo", "vic_plan_overlay"]


def test_a_rebuilt_vic_plan_overlay_moves_the_stamp(monkeypatch, tmp_path):
    """Its SBO rows set the VIC flood score (both model versions), so a
    rebuild of that layer must flush the cached flood scores like a flood
    layer rebuild does."""
    manifest = tmp_path / "manifest.json"
    sources = {**_base_sources(),
               "vic_plan_overlay": _entry("overlay", "vic", "p1")}
    _write_manifest(manifest, sources)
    _point_at(monkeypatch, manifest)
    before = stamp.model_stamp()

    sources["vic_plan_overlay"] = _entry("overlay", "vic", "p2")
    _write_manifest(manifest, sources)
    assert stamp.model_stamp() != before


def test_a_missing_or_corrupt_manifest_does_not_break_the_stamp(monkeypatch,
                                                               tmp_path):
    """No manifest means the scores read the legacy single file (or nothing),
    and a corrupt one makes check() fall back to the remote path. Each is a
    real, distinct scoring state; none may raise out of the stamp, which is
    computed on every /scores response."""
    manifest = tmp_path / "manifest.json"
    _point_at(monkeypatch, manifest)
    assert stamp.components()["feature_shards"] == "absent"
    absent = stamp.model_stamp()

    legacy = tmp_path / "features.duckdb"
    legacy.write_bytes(b"legacy")
    _point_at(monkeypatch, manifest, db=legacy)
    assert stamp.components()["feature_shards"].startswith("legacy:")

    manifest.write_text("{not json")
    _point_at(monkeypatch, manifest, db=legacy)
    assert stamp.components()["feature_shards"] == "unreadable"
    assert stamp.model_stamp() != absent

    _write_manifest(manifest, _base_sources())
    assert stamp.components()["feature_shards"].startswith("shards:")


def test_a_transient_manifest_read_error_is_not_cached(monkeypatch, tmp_path):
    """One failed read must not pin the worker to "unreadable" until the next
    ingest: the manifest on disk is fine and the very next request sees it."""
    manifest = tmp_path / "manifest.json"
    _write_manifest(manifest, _base_sources())
    _point_at(monkeypatch, manifest)
    real = _lo.load_manifest
    calls = {"n": 0}

    def flaky(path):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError(24, "Too many open files")
        return real(path)

    monkeypatch.setattr(_lo, "load_manifest", flaky)
    assert stamp.components()["feature_shards"] == "unreadable"
    assert stamp.components()["feature_shards"].startswith("shards:")


def test_poi_location_sidecar_is_stamped_for_v2(monkeypatch, tmp_path):
    # A rebuilt walkability location sidecar changes which places a v2 walk
    # score names as nearest, so it must move the stamp; absent is a state.
    from property_scores.common import config, model_version
    from property_scores.common.poi_location_filter import SIDECAR_FILE
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setenv(model_version.ENV_VAR, "v2")
    sidecar = tmp_path / SIDECAR_FILE
    assert dict(stamp._artefact_paths())["poi_misplaced_sidecar"] == sidecar
    assert stamp._artefact_tokens()["poi_misplaced_sidecar"] == "absent"
    sidecar.write_bytes(b"generation-one")
    one = stamp._artefact_tokens()["poi_misplaced_sidecar"]
    assert one.startswith("14:")
    sidecar.write_bytes(b"generation-two-is-longer")
    assert stamp._artefact_tokens()["poi_misplaced_sidecar"] not in ("absent", one)


def test_poi_location_sidecar_does_not_touch_the_v1_stamp(monkeypatch, tmp_path):
    # v1 never reads the sidecar: rebuilding it must not flush v1 caches.
    from property_scores.common import config, model_version
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setenv(model_version.ENV_VAR, "v1")
    assert "poi_misplaced_sidecar" not in dict(stamp._artefact_paths())


def test_swapping_the_heat_mosaic_moves_the_stamp(monkeypatch, tmp_path):
    """The mosaic is published by repointing one symlink. Without this term a
    swap changed heat scores while DA Leads kept serving cached ones."""
    from property_scores.heat_island import score as heat

    active = tmp_path / "current"
    monkeypatch.setattr(heat, "_ACTIVE_MOSAIC_DIR", str(active))
    legacy = stamp._artefact_tokens()["heat_mosaic_manifest"]
    assert legacy == "absent"

    seen = {legacy}
    for name in ("a", "b"):
        release = tmp_path / name
        release.mkdir()
        (release / "modis_lst_metadata.json").write_text(
            '{"release_id": "%s"}' % name)
        active.unlink(missing_ok=True)
        active.symlink_to(release)
        seen.add(stamp._artefact_tokens()["heat_mosaic_manifest"])
    assert len(seen) == 3

    active.unlink()  # rollback to the unmanifested mosaic
    assert stamp._artefact_tokens()["heat_mosaic_manifest"] == legacy
