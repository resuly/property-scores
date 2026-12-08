"""Location-consistency filter for the Overture places file.

Why (2026-12-09 audit, Melbourne CBD): 10 of the 18 Overture places that the
walkability panel showed as "nearest" were wrong, and the fault sat in the
Overture 2026-04 records themselves, not in our query:

* Foursquare records whose geocoding failed land on the city centre point.
  -37.814003, 144.963318 alone carries 176 places with 166 different
  addresses and 36 different postcodes ("Pharmacy NEO Malvern Central").
* Branch records geocoded to the CBD while their own address is elsewhere:
  "Busy Bees at Doncaster East" (address postcode 3109) in Southbank,
  "Brigidine College" with an Indooroopilly QLD 4068 address in Melbourne
  (a Meta record of the same school sits at the right place).

Overture's confidence does not separate these (every Foursquare record is
0.77), so a threshold cannot help. The file's own addresses can: this module
computes, from the POI file alone (no new data source), which ids are
misplaced, and writes them to a small sidecar parquet. Walkability anti-joins
on it at query time (overture.pois_near_detailed(drop_misplaced=True)).

The sidecar, not a rewritten POI file, because the noise transfer model and
the contamination screen read the same overture_pois.parquet and must not move.

Rules, each emitted with its name in the ``rule`` column:

``coordinate_stack``  >= STACK_MIN_ROWS places on one coordinate (rounded to
    1e-6 deg) with >= STACK_MIN_ADDRESSES distinct street addresses, >=
    STACK_MIN_POSTCODES distinct postcodes and no postcode holding
    STACK_MAX_MODAL_SHARE of them. Shopping centres stack legitimately (127
    shops on one Westfield Doncaster point) and mostly share a postcode, but a
    few spill into 3-4 (Robina Town Centre: 3 postcodes, modal share 0.56;
    Canberra Centre, DFO Brisbane, Broadway Sydney); Westfield Plenty Valley
    reaches 5 postcodes at 0.84. Geocoder fallbacks spread over many postcodes
    with no majority (Melbourne CBD 36 postcodes, 0.55; Perth 28, 0.20;
    Sydney 22, 0.65; the 145E 20S Queensland centroid 27, 0.37).
``postcode_far``  the record's own address postcode has a median coordinate
    (computed from the file's records claiming that postcode, when there are
    >= PC_MIN_ROWS of them) further than max(PC_FAR_FLOOR_M, PC_SPREAD_MULT x
    that postcode's 90th-percentile member distance) away. The spread term keeps
    big rural postcodes from losing their real outlying places.
    Two exemptions (2026-12-09 review: in sparse rural postcodes the rule also
    caught real places, e.g. Gumlu State School 60 km and Appin Public School
    15 km from their postcode medians; 8.5% of national_park records):
    * natural-area categories (POSTCODE_FAR_EXEMPT_CATEGORIES): a national
      park or a trail is an area, its point and its postal address are both
      arbitrary, and walkability reads these classes from OSM anyway;
    * a place whose name contains its own address locality (whole word), when
      the coordinate agrees with that locality: within LOC_NEAR_M of the
      median coordinate of the >= LOC_MIN_ROWS records claiming the same
      locality and region, and that locality is compact (d90 <=
      LOC_MAX_SPREAD_M). The name alone is not enough: "Busy Bees at Doncaster
      East" names its locality too, but sits in Southbank, 18 km from where
      the 206 Doncaster East records put it. The spread cap keeps city-wide
      "localities" out ("Melbourne" is claimed by 151k records with a d90 of
      32 km, so a CBD geocoder fallback addressed "Melbourne" is no evidence).
``duplicate_misplaced``  same name (and brand) from >= 2 sources, the name used
    by at most DUP_MAX_GROUP places nationally (not a chain), both records
    claim the same postcode, the twin sits within that postcode's d90 while
    this record is beyond max(DUP_MIN_FAR_M, d90) and > DUP_MIN_SEPARATION_M
    from the twin. The twin is the evidence for where the place is, so the
    bar is lower than the stand-alone postcode rule.
"""
from __future__ import annotations

from pathlib import Path

SIDECAR_FILE = "overture_pois_misplaced.parquet"

STACK_MIN_ROWS = 5
STACK_MIN_ADDRESSES = 5
STACK_MIN_POSTCODES = 5
STACK_MAX_MODAL_SHARE = 0.8

PC_MIN_ROWS = 10
PC_FAR_FLOOR_M = 5000.0
PC_SPREAD_MULT = 2.0

# postcode_far exemptions (see the module docstring).
POSTCODE_FAR_EXEMPT_CATEGORIES = (
    "park", "memorial_park", "garden", "botanical_garden", "recreation_area",
    "national_park", "state_park", "nature_reserve", "forest",
    "wildlife_sanctuary", "hiking_trail", "trail", "mountain_bike_trails",
    "lake", "beach", "river", "waterfall", "mountain", "island", "cave",
    "lookout", "canyon", "desert", "natural_hot_springs", "hot_springs")
LOC_MIN_ROWS = 3
LOC_NEAR_M = 3000.0
LOC_MAX_SPREAD_M = 10000.0

DUP_MAX_GROUP = 4
DUP_MIN_FAR_M = 2000.0
DUP_MIN_SEPARATION_M = 1000.0

_M_PER_DEG = 111_320.0


def _dist_sql(x1: str, y1: str, x2: str, y2: str) -> str:
    return (f"sqrt(pow(({x1} - {x2}) * {_M_PER_DEG} * cos(radians({y2})), 2)"
            f" + pow(({y1} - {y2}) * {_M_PER_DEG}, 2))")


def build_tables(db, pois_path: str | Path, *, pc_min_rows: int = PC_MIN_ROWS,
                 rules: tuple[str, ...] = ("coordinate_stack", "postcode_far",
                                           "duplicate_misplaced")) -> None:
    """Create temp table ``misplaced(id, rule, detail)`` on ``db``.

    Streams the POI file once into a narrow temp table (id, point, postcode,
    address, name, brand, source); never materialises the full records.
    """
    src = str(pois_path).replace("'", "''")
    db.sql(f"""
        CREATE OR REPLACE TEMP TABLE _pts AS
        SELECT id,
               bbox.xmin AS x, bbox.ymin AS y,
               CASE WHEN addresses[1].country = 'AU'
                    THEN nullif(regexp_extract(addresses[1].postcode,
                                               '^\\s*(\\d{{4}})\\s*$', 1), '')
               END AS pc,
               lower(trim(addresses[1].freeform)) AS ff,
               lower(trim(names.primary)) AS name_key,
               nullif(lower(trim(addresses[1].locality)), '') AS loc,
               addresses[1].region AS reg,
               categories.primary AS cat,
               coalesce(lower(trim(brand.names.primary)), '') AS brand_key,
               [s.dataset FOR s IN coalesce(sources, [])
                IF s.dataset <> 'Overture'][1] AS src
        FROM read_parquet('{src}')
    """)
    db.sql(f"""
        CREATE OR REPLACE TEMP TABLE _pc AS
        WITH m AS (
            SELECT pc, count(*) AS n, median(x) AS mx, median(y) AS my
            FROM _pts WHERE pc IS NOT NULL GROUP BY pc HAVING count(*) >= {pc_min_rows}
        )
        SELECT m.pc, m.n, m.mx, m.my,
               quantile_cont({_dist_sql('p.x', 'p.y', 'm.mx', 'm.my')}, 0.9) AS d90
        FROM m JOIN _pts p USING (pc) GROUP BY m.pc, m.n, m.mx, m.my
    """)
    db.sql(f"""
        CREATE OR REPLACE TEMP TABLE _loc AS
        WITH m AS (
            SELECT loc, reg, count(*) AS n, median(x) AS mx, median(y) AS my
            FROM _pts WHERE loc IS NOT NULL GROUP BY loc, reg
            HAVING count(*) >= {LOC_MIN_ROWS}
        )
        SELECT m.loc, m.reg, m.n, m.mx, m.my,
               quantile_cont({_dist_sql('p.x', 'p.y', 'm.mx', 'm.my')}, 0.9) AS d90
        FROM m JOIN _pts p ON p.loc = m.loc AND p.reg IS NOT DISTINCT FROM m.reg
        GROUP BY m.loc, m.reg, m.n, m.mx, m.my
    """)
    db.sql(f"""
        CREATE OR REPLACE TEMP TABLE _chk AS
        SELECT p.*, c.d90, {_dist_sql('p.x', 'p.y', 'c.mx', 'c.my')} AS dm
        FROM _pts p LEFT JOIN _pc c USING (pc)
    """)
    parts = []
    if "coordinate_stack" in rules:
        db.sql(f"""
            CREATE OR REPLACE TEMP TABLE _stack AS
            WITH k AS (
                SELECT round(x, 6) AS kx, round(y, 6) AS ky, count(*) AS n,
                       count(DISTINCT ff) AS n_addr, count(DISTINCT pc) AS n_pc,
                       count(pc) AS with_pc
                FROM _pts GROUP BY 1, 2
                HAVING count(*) >= {STACK_MIN_ROWS}
                   AND count(DISTINCT ff) >= {STACK_MIN_ADDRESSES}
                   AND count(DISTINCT pc) >= {STACK_MIN_POSTCODES}
            ), modal AS (
                SELECT round(x, 6) AS kx, round(y, 6) AS ky, pc, count(*) AS c
                FROM _pts JOIN k ON round(x, 6) = k.kx AND round(y, 6) = k.ky
                WHERE pc IS NOT NULL GROUP BY 1, 2, 3
            )
            SELECT k.kx, k.ky, k.n, k.n_addr, k.n_pc, max(modal.c) / k.with_pc AS modal_share
            FROM k JOIN modal USING (kx, ky)
            GROUP BY k.kx, k.ky, k.n, k.n_addr, k.n_pc, k.with_pc
            HAVING max(modal.c) / k.with_pc < {STACK_MAX_MODAL_SHARE}
        """)
        parts.append("""
            SELECT p.id, 'coordinate_stack' AS rule, 1 AS prio,
                   format('{} places, {} addresses, {} postcodes on one point',
                          s.n, s.n_addr, s.n_pc) AS detail
            FROM _pts p JOIN _stack s ON round(p.x, 6) = s.kx AND round(p.y, 6) = s.ky
        """)
    if "postcode_far" in rules:
        exempt = ", ".join(f"'{c}'" for c in POSTCODE_FAR_EXEMPT_CATEGORIES)
        exempt_sql = (f"AND coalesce(c.cat, '') NOT IN ({exempt})"
                      if exempt else "")
        parts.append(f"""
            SELECT c.id, 'postcode_far' AS rule, 2 AS prio,
                   format('postcode {{}} median {{}} km away', c.pc,
                          round(c.dm / 1000, 1)) AS detail
            FROM _chk c
            LEFT JOIN _loc l ON l.loc = c.loc AND l.reg IS NOT DISTINCT FROM c.reg
            WHERE c.dm > greatest({PC_FAR_FLOOR_M}, {PC_SPREAD_MULT} * c.d90)
              {exempt_sql}
              AND NOT coalesce(
                  l.d90 <= {LOC_MAX_SPREAD_M}
                  AND {_dist_sql('c.x', 'c.y', 'l.mx', 'l.my')} <= {LOC_NEAR_M}
                  AND regexp_matches(c.name_key,
                                     '\\b' || regexp_escape(c.loc) || '\\b'),
                  false)
        """)
    if "duplicate_misplaced" in rules:
        db.sql(f"""
            CREATE OR REPLACE TEMP TABLE _dupkeys AS
            SELECT name_key, brand_key FROM _pts
            WHERE name_key IS NOT NULL GROUP BY name_key, brand_key
            HAVING count(*) BETWEEN 2 AND {DUP_MAX_GROUP} AND count(DISTINCT src) >= 2
        """)
        parts.append(f"""
            SELECT b.id, 'duplicate_misplaced' AS rule, 3 AS prio,
                   format('{{}}: twin from {{}} in postcode {{}} is {{}} km away',
                          b.src, any_value(o.src), b.pc,
                          round(min({_dist_sql('b.x', 'b.y', 'o.x', 'o.y')}) / 1000, 1))
                       AS detail
            FROM (SELECT _chk.* FROM _chk JOIN _dupkeys USING (name_key, brand_key)) b
            JOIN _chk o ON o.name_key = b.name_key AND o.brand_key = b.brand_key
                       AND o.pc = b.pc AND o.id <> b.id AND o.src <> b.src
            WHERE b.dm > greatest({DUP_MIN_FAR_M}, b.d90)
              AND o.dm <= o.d90
            GROUP BY b.id, b.src, b.pc
            HAVING min({_dist_sql('b.x', 'b.y', 'o.x', 'o.y')}) > {DUP_MIN_SEPARATION_M}
        """)
    if not parts:
        db.sql("CREATE OR REPLACE TEMP TABLE misplaced (id VARCHAR, rule VARCHAR, detail VARCHAR)")
        return
    union = " UNION ALL ".join(parts)
    # One row per id: the first rule (stack, then postcode, then duplicate).
    db.sql(f"""
        CREATE OR REPLACE TEMP TABLE misplaced AS
        SELECT id, arg_min(rule, prio) AS rule, arg_min(detail, prio) AS detail
        FROM ({union}) GROUP BY id
    """)


def build(pois_path: str | Path, out_path: str | Path, *,
          pc_min_rows: int = PC_MIN_ROWS, memory_limit: str = "2GB",
          temp_dir: str | None = None) -> dict:
    """Write the sidecar (id, rule, detail) and return {rule: count}."""
    import os

    import duckdb
    db = duckdb.connect()
    db.sql(f"SET memory_limit='{memory_limit}'")
    if temp_dir:
        db.sql(f"SET temp_directory='{temp_dir}'")
    build_tables(db, pois_path, pc_min_rows=pc_min_rows)
    out_path = Path(out_path)
    tmp = out_path.with_suffix(".parquet.tmp")
    db.sql(f"COPY (SELECT * FROM misplaced ORDER BY id) TO '{tmp}' "
           "(FORMAT PARQUET, COMPRESSION ZSTD)")
    os.replace(tmp, out_path)
    return dict(db.sql("SELECT rule, count(*) FROM misplaced GROUP BY 1 ORDER BY 1").fetchall())
