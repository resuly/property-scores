# Walkability Score — Technical Specification

> ⚠️ 部分过时 (2026-07-19):现役为 24 个 scenario(SCENARIO_CONFIG,从旧 13/14 类重写)+ 坡度惩罚(_slope_penalty)+ highway barrier penalty。本文 14 类表与因子集为旧版;现状以 walkability/score.py 为准。

## Status: v1 Functional

| Item | Status |
|------|--------|
| Overture POI categories | Done (14 categories) |
| Distance-weighted scoring | Done |
| Product page | Done (walkability.html) |
| Validation vs Walk Score | TODO |
| Network distance (vs straight-line) | TODO |

## Data Source

**Overture Maps Places** (via local parquet)
- File: `overture_pois.parquet` (227,646 Melbourne POIs, 41.7 MB)
- Categories: primary category from Overture schema
- Coverage: Melbourne metro (global data available)

### Location-consistency sidecar (2026-12-09)

`overture_pois_misplaced.parquet` (id, rule, detail) lists Overture places whose
coordinate contradicts their own address: geocoder-fallback stacks on a city
centre point, records far from their address postcode's median coordinate, and
same-name twins where one copy sits in its postcode and the other does not.
Built from `overture_pois.parquet` alone by
`scripts/build_poi_location_filter.py` (rules and evidence in
`property_scores/common/poi_location_filter.py`); walkability anti-joins on it.
Rebuild it whenever `overture_pois.parquet` is replaced: it is keyed on
Overture ids. Missing sidecar = no filtering plus one log warning.

### Category vetoes from alternates and address (2026-12-09)

Walkability asks `pois_near_detailed(with_context=True)` for each Overture
place's `categories.alternate` and first address line, and
`_match_category` uses them (`walkability/score.py`, each table with its
national evidence):

- sports clubs (`sports_club_and_league`) count only when the name names a
  place or facility (courts, oval, bowls, tennis, golf, surf life saving ...)
  or the address line opens at a ground ("Power Reserve, ...");
- schools drop on `adult_education`, `tutoring_center`,
  `after_school_program`, `vocational_and_technical_school` alternates and
  finishing / etiquette school names;
- GPs drop on allied-health, alternative-medicine, diagnostic, cosmetic, vet,
  real-estate and office alternates unless a family-practice alternate or a
  GP name ("Medical Centre", "Doctors", "General Practice") says otherwise;
- hospitals need a hospital word in the name or a hospital-type alternate;
- pools drop pool builders and shops, and hotel or apartment pools (name or
  address line).

## Scoring Method

14 walkability categories, each with a weight and ideal distance:

| Category | Keywords | Weight | Ideal (m) | Max (m) |
|----------|----------|--------|-----------|---------|
| Grocery | supermarket, grocery | 3.0 | 400 | 1500 |
| Restaurant/Cafe | restaurant, cafe, coffee | 2.0 | 500 | 1500 |
| School | school, education | 2.5 | 800 | 1500 |
| Park | park, garden, recreation | 2.0 | 400 | 1500 |
| Public Transport | bus, train, tram, station | 3.0 | 400 | 1500 |
| Medical | hospital, medical, pharmacy | 2.0 | 800 | 1500 |
| Bank/ATM | bank, atm | 1.0 | 800 | 1500 |
| Shopping | shop, retail, mall | 1.5 | 500 | 1500 |
| Gym/Sports | gym, fitness, sport | 1.0 | 800 | 1500 |
| Library | library | 1.0 | 1000 | 1500 |
| Childcare | childcare, kindergarten | 2.0 | 800 | 1500 |
| Post Office | post office | 0.5 | 1000 | 1500 |
| Community | community, church, temple | 1.0 | 800 | 1500 |
| Entertainment | cinema, theatre, museum | 1.0 | 1000 | 1500 |

Per-category score: `weight * max(0, 1 - distance/max_distance)`

Total: weighted sum normalized to 0-100.

## Output Fields

- score (0-100)
- label
- poi_count (total POIs found in radius)
- category_scores (per-category: nearest distance, score, POI name)

## Validation Plan

1. **Walk Score API** — compare our scores to walkscore.com for 100 random Melbourne addresses. Target: correlation > 0.7
2. **Manual spot-check** — 20 locations with known walkability (CBD vs outer suburb vs rural)
3. **AURIN walkability index** — if available, compare against academic walkability datasets

## Known Limitations

1. **Straight-line distance** — real walking routes may be 30-50% longer due to street network. Network distance would require routing (e.g., OSRM).
2. **POI quality** — Overture Places has gaps. Some categories (childcare, post office) have low coverage.
3. **No pedestrian infrastructure** — doesn't consider footpath quality, crossings, lighting.

## Future Improvements

- Network distance using OSRM or Valhalla
- Pedestrian infrastructure quality (OSM footway data)
- Time-based walkability (opening hours from POIs)
- Public transport accessibility score (frequency + travel time to CBD)
