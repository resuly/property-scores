"""The heat mosaic must never be built from fewer composites than it claims.

2026-07-02 build: read failures were printed and skipped, so the tile over
Melbourne and Adelaide used 21 of 26 composites and the Perth tile 13 of 26.
"""
import json
import shutil
import subprocess
import sys

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

from scripts import download_modis_lst as d

PERIODS_2023 = [
    f"{p}.A{t}" for p in ("MOD11A2", "MYD11A2")
    for t in ("2023329", "2023337", "2023345", "2023353", "2023361",
              "2024001", "2024009", "2024017", "2024025", "2024033",
              "2024041", "2024049", "2024057")]


def _write_cog(path, dn):
    with rasterio.open(
            path, "w", driver="GTiff", height=4, width=4, count=1,
            dtype="uint16", crs="EPSG:3857",
            transform=from_origin(0, 4, 1, 1)) as ds:
        ds.write(np.full((4, 4), dn, dtype="uint16"), 1)


def _dn(celsius):
    return int(round((celsius + 273.15) / 0.02))


@pytest.fixture
def world(monkeypatch, tmp_path):
    """One tile, 26 real files on disk whose day value is 20, 21, ... 45 °C."""
    items = []
    for i, period in enumerate(PERIODS_2023):
        assets = {}
        for asset, base in (("LST_Day_1km", 20), ("LST_Night_1km", 0)):
            f = tmp_path / f"{period}.h29v12.061.1_{asset}.tif"
            _write_cog(f, _dn(base + i))
            assets[asset] = {"href": str(f)}
        items.append({"id": f"{period}.h29v12.061.1", "assets": assets})
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(d, "AU_TILES", frozenset({(29, 12)}))
    monkeypatch.setattr(d, "stac_search_all", lambda seasons: {(29, 12): items})
    monkeypatch.setattr(d, "sign", lambda href, refresh=False: href)
    monkeypatch.setattr(d.time, "sleep", lambda s: None)
    # Stand-in for the gdalbuildvrt binary: one tile, so the "VRT" is that tile.
    monkeypatch.setattr(d.subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(
        d, "build_vrt", lambda vrt, tiles, *, cwd: bool(
            shutil.copy(f"{cwd}/{tiles[0]}", f"{cwd}/{vrt}")))
    monkeypatch.setattr(sys, "argv", ["x", "--seasons", "2023"])
    return tmp_path, items


def _active(tmp_path):
    return tmp_path / d.ACTIVE_LINK


def test_expected_periods_are_worked_out_from_the_calendar():
    assert d.expected_periods([2023]) == set(PERIODS_2023)
    assert len(d.expected_periods([2023, 2024, 2025])) == 78
    assert "MYD11A2.A2024329" in d.expected_periods([2024])  # ends 1 December


def test_complete_build_publishes_and_records_the_count(world):
    tmp_path, _ = world
    d.main()
    release = _active(tmp_path).resolve()
    meta = json.loads((release / d.METADATA_NAME).read_text())
    assert meta["expected_composites_per_tile"] == 26
    assert meta["tiles"]["h29v12"]["day_composites"] == 26
    assert meta["tiles"]["h29v12"]["night_composites"] == 26
    assert meta["periods"] == sorted(PERIODS_2023)
    with rasterio.open(release / d.DAY_VRT_NAME) as ds:
        assert ds.read(1)[0, 0] == pytest.approx(32.5, abs=0.02)  # of 20..45


@pytest.mark.parametrize("asset", ["LST_Day_1km", "LST_Night_1km"])
def test_an_unreadable_composite_stops_the_build(world, asset):
    tmp_path, items = world
    bad = items[7]["assets"][asset]["href"]
    open(bad, "wb").write(b"not a tiff")
    with pytest.raises(d.IncompleteCompositesError, match="unreadable after"):
        d.main()
    assert not _active(tmp_path).exists()
    assert list((tmp_path / d.RELEASES_DIR).iterdir()) == []


def test_a_composite_missing_from_the_catalogue_stops_the_build(world):
    tmp_path, items = world
    gone = items.pop(3)
    with pytest.raises(d.IncompleteCompositesError,
                       match=d.period_key(gone["id"])):
        d.main()
    assert not _active(tmp_path).exists()


def test_a_missing_tile_stops_the_build(world, monkeypatch):
    monkeypatch.setattr(d, "stac_search_all", lambda seasons: {})
    with pytest.raises(d.IncompleteCompositesError, match="h29v12"):
        d.main()


def test_a_missing_band_stops_the_build(world):
    _, items = world
    del items[5]["assets"]["LST_Night_1km"]
    with pytest.raises(d.IncompleteCompositesError, match="LST_Night_1km"):
        d.main()


def test_a_transient_read_failure_is_retried_not_dropped(world, monkeypatch):
    tmp_path, _ = world
    real, failed = d.sign, set()

    def flaky(href, refresh=False):
        if href not in failed:
            failed.add(href)
            raise OSError("HTTP response code: 503")
        return real(href)

    monkeypatch.setattr(d, "sign", flaky)
    d.main()
    meta = json.loads((_active(tmp_path) / d.METADATA_NAME).read_text())
    assert len(failed) == 52
    assert meta["tiles"]["h29v12"]["day_composites"] == 26


@pytest.mark.parametrize("partial", [["--max-composites", "3"],
                                     ["--tiles", "29,12"]])
def test_a_partial_test_run_is_not_activated(world, monkeypatch, partial):
    tmp_path, _ = world
    monkeypatch.setattr(sys, "argv", ["x", "--seasons", "2023", *partial])
    d.main()
    assert not _active(tmp_path).exists()


def test_a_published_release_is_readable_by_other_users(world):
    tmp_path, _ = world
    d.main()
    assert _active(tmp_path).resolve().stat().st_mode & 0o755 == 0o755


_SERVER = """
import http.server, pathlib, sys
body = pathlib.Path(sys.argv[1]).read_bytes()
up, status = pathlib.Path(sys.argv[2]), int(sys.argv[3])
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if not up.exists():
            return self.send_error(status)
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command == "GET":
            self.wfile.write(body)
    do_HEAD = do_GET
    def log_message(self, *a): pass
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
print(srv.server_port, flush=True)
srv.serve_forever()
"""


@pytest.mark.parametrize("status", [403, 404, 429, 500, 503])
def test_an_http_error_is_really_requested_again(monkeypatch, tmp_path, status):
    """GDAL used to answer the retries from its own memory of the failure."""
    _write_cog(tmp_path / "a.tif", _dn(30))
    up = tmp_path / "up"
    monkeypatch.setattr(d, "sign", lambda href, refresh=False: href)
    # The server recovers while the first retry is waiting.
    monkeypatch.setattr(d.time, "sleep", lambda s: up.touch())
    # A separate process: rasterio holds the GIL while it waits for a reply.
    srv = subprocess.Popen(
        [sys.executable, "-c", _SERVER, str(tmp_path / "a.tif"), str(up), str(status)],
        stdout=subprocess.PIPE, text=True)
    try:
        port = int(srv.stdout.readline())
        arr, _ = d.read_lst_c(f"http://127.0.0.1:{port}/a.tif")
    finally:
        srv.kill()
        srv.wait()
    assert arr[0, 0] == pytest.approx(30, abs=0.02)


def test_the_aggregate_is_the_median_and_ignores_fill(monkeypatch):
    values = {"a": 10.0, "b": 11.0, "c": 30.0, "d": np.nan}
    monkeypatch.setattr(d, "read_lst_c", lambda h: (
        np.full((1, 1), values[h], dtype="float32"), "meta"))
    out = d.agg_stack(list("abcd"), None, workers=1, stat="median")
    assert float(np.asarray(out[0]).ravel()[0]) == 11.0


def test_count_gate_names_the_short_tile():
    ok = {"day_composites": 26, "night_composites": 26}
    d.validate_composite_counts({"h30v12": ok}, 26)
    with pytest.raises(d.IncompleteCompositesError, match="h27v12.*13"):
        d.validate_composite_counts(
            {"h30v12": ok, "h27v12": {"day_composites": 13,
                                      "night_composites": 26}}, 26)


def test_read_errors_never_print_the_signed_url(monkeypatch, capsys):
    monkeypatch.setattr(d.time, "sleep", lambda s: None)

    def boom(href, refresh=False):
        raise OSError(f"cannot open {href}?sig=SECRET")

    monkeypatch.setattr(d, "sign", boom)
    with pytest.raises(d.IncompleteCompositesError) as err:
        d.read_lst_c("https://x.blob.core.windows.net/c/a.tif")
    assert "SECRET" not in str(err.value) + capsys.readouterr().out


def test_a_stalled_server_times_out(monkeypatch):
    """A server that accepts and never answers must fail, not hang the build."""
    import socket

    monkeypatch.setattr(d, "READ_ATTEMPTS", 1)
    monkeypatch.setattr(d, "GDAL_HTTP", {**d.GDAL_HTTP, "GDAL_HTTP_TIMEOUT": "1"})
    monkeypatch.setattr(d, "sign", lambda href, refresh=False: href)
    with socket.create_server(("127.0.0.1", 0)) as srv:
        port = srv.getsockname()[1]
        with pytest.raises(d.IncompleteCompositesError):
            d.read_lst_c(f"http://127.0.0.1:{port}/a.tif")
