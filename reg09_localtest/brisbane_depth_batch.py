#!/usr/bin/env python3
"""reg-09 QLD: batch-build 1% AEP depth COGs from Brisbane City Council open data
(Opendatasoft API, CC-BY 4.0, no login). Deterministic recipe (cheaper than agents):
  catalog search "flood study" -> 64 datasets -> attachments ->
    overland sub-models: <area>_100yr_d.zip  (1% AEP depth, single .asc)
    creek/river studies: <n>_<creek>_depth_<date>.zip  (all-AEP bundle -> pick 100yr .asc)
  -> gdalwarp -s_srs EPSG:28356 -t_srs EPSG:4326 COG + numeric depth gate + manifest.

Disk-safe: one study at a time, delete its temp immediately. Run:
  python3 brisbane_depth_batch.py <out_dir>

Exits 1 unless every Citywide Overland Flow sub-model (27) and creek study (25)
ends up in the manifest. A skipped study reads as "no modelled water" downstream,
so a partial build must never be deployed.
"""
import json, os, re, subprocess, sys, tempfile, zipfile, glob, shutil
import requests, warnings
warnings.filterwarnings("ignore")
for v in ("PROJ_LIB", "PROJ_DATA", "GDAL_DATA"):
    os.environ.pop(v, None)

OUT = sys.argv[1] if len(sys.argv) > 1 else "depth_cogs"
B = "https://data.brisbane.qld.gov.au/api/explore/v2.1/catalog"
S = requests.Session(); S.headers["User-Agent"] = "Mozilla/5.0 (limon-reg09)"

# 1% AEP = 100yr in Brisbane naming. depth = _d (NOT _dv/_h/_v). exclude future/ultimate/climate.
# <area>_100yr_d.zip, or <area>_100y_d.zip (Norman, Airport, Inner West, Central, Upper Kedron)
OVERLAND_DEPTH = re.compile(r"_100y(?:ea)?r?_d\.zip$", re.I)
CREEK_DEPTH = re.compile(r"_depth[_.].*\.zip$", re.I)         # <creek>_depth_<date>.zip
# 1% AEP inside creek bundles is named differently by almost every study:
# _0100_, 100yr, 100y, Q100, Q0100, 1in0100, 01PC, _1p_, <creek>_d_100.asc.
ASC_1PCT = re.compile(r"((?<![0-9])(?:q|1in)?0?100(?:yr?)?(?![0-9])|(?<![0-9])0?1pc|_1p_|(?<![0-9])1%)", re.I)
ASC_EXCLUDE = re.compile(r"(future|ultimate|climate|_cc|aepcc|\d{2,4}cc[_.]|_0002_|_0005_|_0010_|_0020_|_0050_|_0200_|_0500_|_2000_|2yr|5yr|10yr|20yr|50yr|500yr|1000yr|2000yr|velocity|_dv|_v\.asc)", re.I)


# The portal has Breakfast Creek's two packages the wrong way round: the "depth"
# zip holds only climate-change grids and the existing-climate grid sits in
# "depth_future" (checked 2026-12-21 against the 2024 study report, table 6.21).
# The raw existing-climate grid is uncleaned, so it is clipped to the published
# (climate-change) mapping footprint.
OVERRIDES = {
    "flood-study-breakfast-creek": {
        "attachment": re.compile(r"^6_breakfastcreek_depth_future_\d+\.zip$", re.I),
        "asc": "BCKFS_S1_DES_HPC_1in100AEP_d_Max_Val.asc",
        "clip_attachment": re.compile(r"^2_breakfastcreek_depth_\d+\.zip$", re.I),
        "clip_asc": "BCKFS_S1_DES_HPC_1in100AEPCC_d_Max_Val-mapd-cleaned-clipped.asc",
    },
}
EXPECTED = {"overland": 27, "creek": 25}
# File names are cut at 36 characters, where the two Tingalpa Reservoir
# sub-models collide and one silently overwrites the other.
FILE_SLUG = {"flood-study-citywide-overland-flow-tingalpa-res-east-sub-model":
             "citywide-overland-flow-tingalpa-res-east"}


def file_slug(did):
    return FILE_SLUG.get(did, did.replace("flood-study-", "")[:36])


def study_key(did):
    """Manifest key. Cut at 44 characters, except where that makes two collide."""
    if did in FILE_SLUG or did.endswith("tingalpa-res-west-sub-model"):
        return f"qld_brisbane_{did.replace('-sub-model', '')}"
    return f"qld_brisbane_{did[:44]}"


def list_datasets():
    r = S.get(f"{B}/datasets", params={"where": 'search("flood study")', "limit": 100}, timeout=60).json()
    return r.get("results", [])


def _att_list(did):
    """Attachments live only on the dedicated endpoint, not the dataset list/detail meta."""
    r = S.get(f"{B}/datasets/{did}/attachments", timeout=60)
    try:
        j = r.json()
    except Exception:
        return []
    lst = j.get("attachments", j) if isinstance(j, dict) else j
    out = []
    for a in (lst or []):
        title = (a.get("metas", {}) or {}).get("title") or a.get("title") or a.get("id") or ""
        url = a.get("href") or a.get("url")
        if url:
            out.append({"title": title, "url": url})
    return out


def pick_attachment(d, att=None):
    att = _att_list(d["dataset_id"]) if att is None else att
    override = OVERRIDES.get(d["dataset_id"])
    if override:
        hit = [a for a in att if override["attachment"].search(a["title"])]
        return (hit[0], "creek") if len(hit) == 1 else (None, "override-attachment-missing")
    overland = [a for a in att if OVERLAND_DEPTH.search(a["title"])]
    if overland:
        return overland[0], "overland"
    creek = [a for a in att if CREEK_DEPTH.search(a["title"])
             and not re.search(r"(future|ultimate|climate)", a["title"], re.I)]
    if creek:
        return creek[0], "creek"
    return None, "no-depth-attachment"


def pick_asc(did, ascs, kind):
    """The one existing-climate 1% AEP depth grid, or None if not exactly one."""
    override = OVERRIDES.get(did)
    if override:
        target = [n for n in ascs if os.path.basename(n) == override["asc"]]
    elif kind == "overland":
        target = ascs  # single 100yr depth grid
    else:
        target = [n for n in ascs if ASC_1PCT.search(n) and not ASC_EXCLUDE.search(n)]
    return target[0] if len(target) == 1 else None


def _fetch(url, path):
    with S.get(url, stream=True, timeout=600) as r:
        r.raise_for_status()
        with open(path, "wb") as f:
            for c in r.iter_content(1 << 20):
                f.write(c)


def clip_to_footprint(src_asc, footprint_asc, out_tif, cells=2):
    """Set NoData on wet cells of src that are more than `cells` cells outside
    the wet footprint of footprint_asc (both MGA56)."""
    import numpy as np
    import rasterio
    with rasterio.open(footprint_asc) as f:
        fa, ft = f.read(1), f.transform
        fwet = (fa != f.nodata) & (fa > 0)
    with rasterio.open(src_asc) as s:
        a, t = s.read(1).astype("float32"), s.transform
        wet = (a != s.nodata) & (a > 0)
    rows, cols = np.indices(a.shape)
    fc = np.floor((t.c + (cols + 0.5) * t.a - ft.c) / ft.a).astype(int)
    fr = np.floor((t.f + (rows + 0.5) * t.e - ft.f) / ft.e).astype(int)
    inside = (fr >= 0) & (fr < fwet.shape[0]) & (fc >= 0) & (fc < fwet.shape[1])
    mask = np.zeros(a.shape, bool)
    mask[inside] = fwet[fr[inside], fc[inside]]
    for _ in range(cells):
        grown = mask.copy()
        grown[1:] |= mask[:-1]
        grown[:-1] |= mask[1:]
        grown[:, 1:] |= mask[:, :-1]
        grown[:, :-1] |= mask[:, 1:]
        mask = grown
    out = np.where(wet & mask, a, -9999.0).astype("float32")
    with rasterio.open(out_tif, "w", driver="GTiff", dtype="float32", count=1, crs="EPSG:28356",
                       transform=t, width=a.shape[1], height=a.shape[0], nodata=-9999.0,
                       compress="deflate") as o:
        o.write(out, 1)


def build(d, wd):
    did = d["dataset_id"]
    att_list = _att_list(did)
    att, kind = pick_attachment(d, att_list)
    if not att:
        return None, kind
    zp = os.path.join(wd, "d.zip")
    _fetch(att["url"], zp)
    try:
        zf = zipfile.ZipFile(zp)
    except zipfile.BadZipFile:
        return None, "bad-zip"
    ascs = [n for n in zf.namelist() if n.lower().endswith(".asc")]
    if not ascs:
        return None, f"no-asc (of {len(zf.namelist())} files)"
    target = pick_asc(did, ascs, kind)
    if not target:
        return None, f"not exactly one 1% AEP depth .asc ({len(ascs)} ascs)"
    exd = os.path.join(wd, "ex")
    try:
        tif_in = zf.extract(target, exd)
    except NotImplementedError:  # Deflate64 (D'Aguilar); Info-ZIP can read it
        subprocess.run(["unzip", "-q", "-o", zp, target, "-d", exd], check=True, timeout=1800)
        tif_in = os.path.join(exd, target)
    override = OVERRIDES.get(did)
    if override:
        hit = [a for a in att_list if override["clip_attachment"].search(a["title"])]
        if len(hit) != 1:
            return None, "clip-attachment-missing"
        czp = os.path.join(wd, "clip.zip")
        _fetch(hit[0]["url"], czp)
        czf = zipfile.ZipFile(czp)
        members = [n for n in czf.namelist() if os.path.basename(n) == override["clip_asc"]]
        if len(members) != 1:
            return None, "clip-asc-missing"
        clipped = os.path.join(wd, "clipped.tif")
        clip_to_footprint(tif_in, czf.extract(members[0], exd), clipped)
        tif_in = clipped
    cog = os.path.join(OUT, f"qld_brisbane_{file_slug(did)}_q100y_depth_4326.tif")
    subprocess.run(["gdalwarp", "-s_srs", "EPSG:28356", "-t_srs", "EPSG:4326", "-r", "bilinear",
                    "-dstnodata", "-9999", "-co", "TILED=YES", "-co", "COMPRESS=DEFLATE", "-overwrite",
                    tif_in, cog], capture_output=True, timeout=1800)
    if not (os.path.exists(cog) and os.path.getsize(cog) > 1000):
        return None, "warp-failed"
    # stats + gate via rasterio
    stat = subprocess.run([sys.executable, "-c",
        "import rasterio,numpy as np,sys;b=rasterio.open(sys.argv[1]).read(1);r=b[(b>0)&(b<1e6)];"
        "import json;print(json.dumps({} if len(r)==0 else {'p50':float(np.percentile(r,50)),"
        "'p99':float(np.percentile(r,99)),'max':float(r.max()),'pct8':100*float((r>8).sum())/len(r),'n':int(len(r))}))",
        cog], capture_output=True, timeout=300, text=True)
    try:
        st = json.loads(stat.stdout.strip())
    except Exception:
        return None, "stats-failed"
    if not st or st["p99"] > 10 or st["pct8"] > 3 or st["max"] > 50:
        os.remove(cog)
        return None, f"failed depth gate (p50={st.get('p50')} p99={st.get('p99')} pct8={st.get('pct8')})"
    gi = json.loads(subprocess.run(["gdalinfo", "-json", cog], capture_output=True, timeout=120).stdout)
    ext = gi.get("wgs84Extent", {}).get("coordinates", [[]])[0]
    xs = [c[0] for c in ext]; ys = [c[1] for c in ext]
    return {"key": study_key(did), "cog": os.path.abspath(cog), "aep": "1% AEP",
            "source": f"Brisbane City Council — {d.get('metas',{}).get('default',{}).get('title', did)}",
            "licence": "CC BY 4.0", "bounds": [min(xs), min(ys), max(xs), max(ys)],
            "p50": round(st["p50"], 2), "p99": round(st["p99"], 2), "pct8": round(st["pct8"], 3),
            "source_file": f"{att['title']}:{target}"}, "ok"


def missing_studies(manifest):
    """Per-kind shortfall against EXPECTED; empty when the build is complete."""
    keys = [e["key"] for e in manifest]
    overland = sum("citywide-overland-flow-" in k for k in keys)
    got = {"overland": overland, "creek": len(keys) - overland}
    return {k: f"{got[k]}/{n}" for k, n in EXPECTED.items() if got[k] != n}


def main():
    os.makedirs(OUT, exist_ok=True)
    ds = list_datasets()
    print(f"{len(ds)} Brisbane flood-study datasets", flush=True)
    manifest_path = os.path.join(OUT, "manifest.json")
    manifest = json.load(open(manifest_path)) if os.path.exists(manifest_path) else []
    have = {e["cog"] for e in manifest}
    have_keys = {e["key"] for e in manifest}
    built, log = [], []
    for i, d in enumerate(ds):
        if study_key(d["dataset_id"]) in have_keys:  # already built on a prior run — don't re-download
            log.append(f"HAVE {d['dataset_id'][:48]}")
            print(f"[{i+1}/{len(ds)}] HAVE {d['dataset_id'][:40]}", flush=True)
            continue
        wd = tempfile.mkdtemp()
        try:
            res, status = build(d, wd)
            if res:
                if res["cog"] not in have:
                    manifest.append({k: res[k] for k in ("key", "cog", "aep", "source", "licence", "bounds")})
                built.append(res)
                log.append(f"OK   {d['dataset_id'][:48]:48} p50={res['p50']} p99={res['p99']} {res['source_file']}")
            else:
                log.append(f"SKIP {d['dataset_id'][:48]:48} :: {status}")
        except Exception as e:
            log.append(f"ERR  {d['dataset_id'][:48]:48} :: {str(e)[:50]}")
        finally:
            shutil.rmtree(wd, ignore_errors=True)
        json.dump(manifest, open(manifest_path, "w"), indent=1)
        open(os.path.join(OUT, "brisbane_build.log"), "w").write("\n".join(log))
        print(f"[{i+1}/{len(ds)}] {log[-1]}", flush=True)
    print(f"\nDONE: {len(built)} Brisbane depth COGs built (manifest now {len(manifest)} entries)")
    short = missing_studies(manifest)
    if short:
        sys.exit(f"INCOMPLETE, do not deploy: {short}")


if __name__ == "__main__":
    main()
