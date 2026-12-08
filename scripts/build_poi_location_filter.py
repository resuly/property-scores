#!/usr/bin/env python3
"""Build overture_pois_misplaced.parquet: Overture place ids whose coordinate
contradicts their own address (see property_scores/common/poi_location_filter.py).

Reads only data/overture_pois.parquet; one streaming DuckDB pass, a few
seconds and well under 1 GB for the 1.4 M-row AU file. Re-run whenever
overture_pois.parquet is replaced: the sidecar is keyed on Overture ids and a
sidecar from another release would filter the wrong rows (or none).

Usage: .venv/bin/python scripts/build_poi_location_filter.py
           [--pois data/overture_pois.parquet] [--out data/overture_pois_misplaced.parquet]
"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from property_scores.common import poi_location_filter as plf  # noqa: E402

# Sanity band for a full-AU build against the 2026-04 file (1,416,006 rows):
# 24,933 ids (1.76%) on 2026-12-09 (27,886 before the postcode_far
# exemptions). Far fewer means the address columns did not parse; far
# more means a rule misfired. Either way keep the last good sidecar.
MIN_SHARE, MAX_SHARE = 0.005, 0.06


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pois", type=Path, default=ROOT / "data" / "overture_pois.parquet")
    ap.add_argument("--out", type=Path, default=ROOT / "data" / plf.SIDECAR_FILE)
    ap.add_argument("--memory-limit", default="2GB")
    ap.add_argument("--temp-dir", default=None)
    ap.add_argument("--no-sanity", action="store_true",
                    help="skip the share band (fixture / bbox builds)")
    args = ap.parse_args()

    import duckdb
    total = duckdb.sql(f"SELECT count(*) FROM read_parquet('{args.pois}')").fetchone()[0]
    tmp_out = args.out.with_name(args.out.stem + ".candidate.parquet")
    counts = plf.build(args.pois, tmp_out, memory_limit=args.memory_limit,
                       temp_dir=args.temp_dir)
    dropped = sum(counts.values())
    share = dropped / max(total, 1)
    print(f"{dropped} of {total} places flagged ({share:.2%}): {counts}", file=sys.stderr)
    if not args.no_sanity and not (MIN_SHARE <= share <= MAX_SHARE):
        tmp_out.unlink(missing_ok=True)
        sys.exit(f"share {share:.2%} outside [{MIN_SHARE:.1%}, {MAX_SHARE:.1%}]; "
                 f"keeping last good {args.out}")
    tmp_out.replace(args.out)
    print(f"Saved {args.out}", file=sys.stderr)


if __name__ == "__main__":
    main()
