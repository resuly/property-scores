"""Source selection rules of reg09_localtest/brisbane_depth_batch.py, on real
Brisbane City Council attachment and grid names."""
import importlib.util
from pathlib import Path

import pytest

_P = Path(__file__).resolve().parents[1] / "reg09_localtest" / "brisbane_depth_batch.py"
_spec = importlib.util.spec_from_file_location("brisbane_depth_batch", _P)
bdb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bdb)


@pytest.mark.parametrize("name", ["norman_100y_d.zip", "upperkedron_100y_d.zip",
                                  "enoggera_100yr_d.zip", "lower_bulimba_100yr_d.zip"])
def test_overland_attachment_both_spellings(name):
    att = [{"title": name.replace("100y", "10y"), "url": "no"}, {"title": name, "url": "u"}]
    got, kind = bdb.pick_attachment({"dataset_id": "flood-study-x"}, att)
    assert (got["title"], kind) == (name, "overland")


def test_breakfast_creek_takes_the_package_labelled_future():
    att = [{"title": f"{p}_19012026.zip", "url": "u"} for p in (
        "2_breakfastcreek_depth", "6_breakfastcreek_depth_future",
        "14_breakfastcreek_ultimate_future_depth")]
    got, _ = bdb.pick_attachment({"dataset_id": "flood-study-breakfast-creek"}, att)
    assert got["title"] == "6_breakfastcreek_depth_future_19012026.zip"
    other, _ = bdb.pick_attachment({"dataset_id": "flood-study-kedron-brook"}, att)
    assert other["title"] == "2_breakfastcreek_depth_19012026.zip"


@pytest.mark.parametrize("name", [
    "kbfs_s1_0100_env_022_d_max.asc",
    "CCFS_S1_DES_100y_Max_Depth-mapped.asc",
    "BCFS_DES_S1_100y060m_010_d_g001_Max(maxmax).asc",
    "Albany_Design_Q100_060_d(maxmax)_g002.asc",
    "HL_S01_Q0100_Peak_of_Peaks-mapped-tidy-clip_edges-Depth.asc",
    "Y2023_1in0100_S1_d_Max_Val.asc",
    "norman_d_100.asc",
    "oxleycreek_q100_d.asc",
    "lota_s01_1p_d_max_median.asc",
    "MCFS_s1_DES_100y_Max_Water_Level-mapped-Depth.asc",
    "TCFS_S1D003_HPC_01PC_M00030-M00360_FULLEnsemble_MHWS_026_d_Max_MaxMedian.asc",
    "StableSwamp13_Exst_100yr_53s-peaks_Mapped-Level_1D2D_Stretched-Depth.asc",
])
def test_creek_grid_names(name):
    others = ["oxleycreek_q2000_d.asc", "oxleycreek_q10_d.asc", "BCFS_DES_S1_010y060m_d.asc",
              "Y2023_1in1000_S1_d_Max_Val.asc", "norman_d_1000.asc"]
    assert bdb.pick_asc("flood-study-x", others + [name], "creek") == name


@pytest.mark.parametrize("name", [
    "kbfs_s1_0100cc_env_022_d_max.asc",
    "BCKFS_S1_DES_HPC_1in100AEPCC_d_Max_Val-mapd-cleaned-clipped.asc",
    "study_100yr_cc_d.asc",
])
def test_climate_change_grids_are_never_picked(name):
    assert bdb.pick_asc("flood-study-x", [name], "creek") is None


def test_two_candidates_is_not_a_guess():
    assert bdb.pick_asc("flood-study-x", ["a_100y_d.asc", "b_100y_d.asc"], "creek") is None


def test_tingalpa_reservoir_files_do_not_collide():
    stem = "flood-study-citywide-overland-flow-tingalpa-res-{}-sub-model"
    assert bdb.file_slug(stem.format("east")) != bdb.file_slug(stem.format("west"))
    assert bdb.study_key(stem.format("east")) != bdb.study_key(stem.format("west"))


def test_missing_studies_reports_a_short_build():
    overland = [{"key": f"qld_brisbane_flood-study-citywide-overland-flow-{i}"} for i in range(27)]
    creek = [{"key": f"qld_brisbane_flood-study-c{i}"} for i in range(25)]
    assert bdb.missing_studies(overland + creek) == {}
    assert bdb.missing_studies(overland[:22] + creek) == {"overland": "22/27"}


def test_clip_drops_water_far_outside_the_footprint(tmp_path):
    rasterio = pytest.importorskip("rasterio")
    np = pytest.importorskip("numpy")
    from rasterio.transform import from_origin

    def write(name, arr):
        p = tmp_path / name
        with rasterio.open(p, "w", driver="GTiff", dtype="float32", count=1, crs="EPSG:28356",
                           transform=from_origin(0, 10, 1, 1), width=10, height=1, nodata=-999.0) as d:
            d.write(arr.astype("float32"), 1)
        return str(p)

    foot = np.full((1, 10), -999.0)
    foot[0, :3] = 1.0
    src = write("src.tif", np.full((1, 10), 0.5))
    out = str(tmp_path / "out.tif")
    bdb.clip_to_footprint(src, write("foot.tif", foot), out)
    with rasterio.open(out) as d:
        kept = (d.read(1)[0] > 0).tolist()
    assert kept == [True] * 5 + [False] * 5  # 3 footprint cells + 2 cells of slack


def _tif(path, value):
    import numpy as np
    import rasterio
    from rasterio.transform import from_origin
    with rasterio.open(path, "w", driver="GTiff", width=4, height=4, count=1,
                       dtype="float32", crs="EPSG:4326", nodata=-9999,
                       transform=from_origin(153.0, -27.0, 0.01, 0.01)) as d:
        d.write(np.full((4, 4), value, "float32"), 1)


def test_nodata_and_dry_grids_give_no_depth(tmp_path, monkeypatch):
    from property_scores.flood import study_depth
    grids = []
    for key, value in [("nodata", -9999), ("dry", 0.04), ("nan", float("nan"))]:
        _tif(tmp_path / f"{key}.tif", value)
        grids.append({"key": key, "cog": str(tmp_path / f"{key}.tif"), "aep": "1% AEP",
                      "source": key, "licence": "x",
                      "bounds": [153.0, -27.04, 153.04, -27.0]})
    monkeypatch.setattr(study_depth, "_REGISTRY", grids)
    assert study_depth.depth_at(-27.02, 153.02) is None
    _tif(tmp_path / "edge.tif", 0.05)
    grids.append({**grids[0], "cog": str(tmp_path / "edge.tif"), "source": "edge"})
    assert study_depth.depth_at(-27.02, 153.02)["depth_m"] == 0.05


def test_stamp_and_depth_follow_the_manifest_the_process_loaded(tmp_path, monkeypatch):
    import importlib
    import json
    from property_scores.api import stamp
    from property_scores.flood import study_depth

    def entry(key, value):
        _tif(tmp_path / f"{key}.tif", value)
        return {"key": key, "cog": str(tmp_path / f"{key}.tif"), "aep": f"aep-{key}",
                "source": key, "licence": f"licence-{key}",
                "bounds": [153.0, -27.04, 153.04, -27.0]}

    m = tmp_path / "manifest.json"
    m.write_text(json.dumps([entry("dry", 0.01), entry("wet", 0.4),
                             entry("deep", 1.2), entry("mid", 0.7)]))
    monkeypatch.setenv("STUDY_DEPTH_MANIFEST", str(m))
    try:
        importlib.reload(study_depth)
        # overlapping grids: the deepest wins wherever it sits, with its own source
        got = study_depth.depth_at(-27.02, 153.02)
        assert got == {"depth_m": 1.2, "aep": "aep-deep", "source": "deep",
                       "licence": "licence-deep"}
        assert study_depth.depth_at(-27.02, 153.5) is None
        before = stamp.model_stamp()

        m.write_text(json.dumps([entry("new", 0.9)]))
        # not restarted: still the old depth, so still the old stamp
        assert study_depth.depth_at(-27.02, 153.02)["depth_m"] == 1.2
        assert stamp.model_stamp() == before

        importlib.reload(study_depth)
        assert study_depth.depth_at(-27.02, 153.02)["depth_m"] == 0.9
        assert stamp.model_stamp() != before
    finally:
        monkeypatch.undo()
        importlib.reload(study_depth)
