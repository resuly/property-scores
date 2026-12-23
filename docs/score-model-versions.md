# Score model versions (v1 / v2)

DA Leads pins each paid API key to a score model (`api_keys.delivery_policy.
score_model_version`) and routes it through `PROPERTY_SCORES_VERSION_BASES`
to a separate scores process (da_leads `docs/property-intelligence-v1-versioning.md`).
Foundit's key is pinned to `v1`. This repo serves both models from one
codebase. `PROPERTY_SCORES_MODEL_VERSION` selects the model for each process
(`property_scores/common/model_version.py`):

- unset or `v1`: the model Foundit is pinned to. Every v2 change is gated off.
- `v2`: the changes listed below.
- anything else: the service refuses to start. It never falls back to another model.

The selected version is a score-stamp component (`/version` ->
`components.score_model`), so v1 and v2 cache rows can never be mixed up downstream.

## Changes applied to both v1 and v2

- **2026-12-03: VIC SBO counts as `moderate` in v1 too** (methodology change
  to v1, requested after Foundit, which is pinned to v1, reported SBO
  addresses scored as a clean statewide check). The SBO behaviour below
  (item 2 of the v2 list: severity, label, stacking) is no longer gated on the
  version. Nothing else moved: the council layers, the unverified-terrain
  cap, the overlay-hit ceiling and the two BAL changes stay v2 only
  (`tests/test_flood_model_v2.py::test_other_v2_differences_stay_gated_off_in_v1`).
  Source: the SBO rows of the `vic_plan_overlay` shard da_leads already bakes
  statewide (Vicmap Planning, the same rows the customer sees under
  `planning.overlay`), read from the same shard library; a miss there keeps
  the clean statewide check. VicPlan layer 16 is asked only when that shard
  is absent from the manifest or its query fails, with the timeout, breaker
  and `warnings` rules in item 2. `vic_plan_overlay` is now a score-bearing
  shard in the stamp, so its monthly rebuild flushes cached scores once.
- **2026-12-18: NSW "Transitional Land" and "Cultural Heritage Landscape
  Area" are not flood hits in v1 either** (`local_overlays._NSW_NOT_FLOOD`;
  wrong-value fix, customer notice before release). They were v2 only first,
  see the 2026-12-18 v2 section. Forbes "Area 1" stays v2 only; in v1 it keeps
  the `moderate` default.
- **State LiDAR answers kept on disk** (defect fix, customer notice on the
  release day). Outside the baked 5 m grid, HAND comes from a live state
  elevation service (NSW, QLD, VIC, TAS, WA) and falls back to DEM-H when the
  service does not answer, so the same address could move between the two.
  `flood/lidar_store.py` keeps the first real answer per scored coordinate in
  `DATA_DIR/lidar_hand_store.sqlite`, with its source, service and date. Both
  services share DATA_DIR, so v1 and v2 use the same row.
  - An elevation is reused for 180 days. An explicit "nothing here" is reused
    for 1 day, and for 30 days once three reads agree. After that the next
    request asks again. If that fails, or the service now says "nothing here"
    for a point it once measured, the stored elevation stays.
  - Contours are read to the last page before they are kept. The old reader
    took the first 2,000 and ignored `exceededTransferLimit` (seen in VIC).
  - To clear a wrong value: stop BOTH services, delete the row, start both.
    Restarting one at a time does not work: a process that has used the value
    writes it back. Or UPDATE the row's `v` with the right value, no restart.
  - `scripts/prewarm_lidar_store.py` reads a list of points with a long timeout
    before a release, because a live request gives up after 5 s.
  - A failure is never stored. ArcGIS sends errors as HTTP 200 with an `error`
    body; the old reader took that for "no contours" (VIC) or "not LiDAR" (QLD).
  - A point first scored while the service is down still gets DEM-H until the
    first successful read, so it can change then. It can change again at a
    180-day refresh if the state has published a new survey.
  - QLD "is this a LiDAR capture" is asked per point, not per ~500 m cell, so
    the answer no longer depends on which neighbour was scored first.
  - Corrupt file, full disk, locks: see the module docstring. None fails a score.
  - Changing `_hand_from_elev`, the ring or a service in `lidar.py` means
    bumping `lidar_store._KEY_VERSION`, or old heights stay in use.
  - Tests: `tests/test_lidar_store.py`. For a point with no stored answer, v1
    payloads and request URLs equal `tests/fixtures/lidar_store/v1_golden.json`
    (recorded from cd5c067, not re-recorded) byte for byte, except in a cell
    whose contour list the old reader cut off at 2,000. The steps that
    differ once an answer is stored are listed in the test.

## v2 changes (flood, 2026-11-05)

1. **CC BY council layers count toward the score** (`local_overlays._V2_COUNCIL_LAYERS`).
   Each layer must be on the da_leads hazard geometry allowlist, and its
   meaning must be checked against the publisher's record. Matching uses the
   exact baked category, so a renamed category drops out of the score.
   - Ku-ring-gai mainstream FPA (1% AEP + 0.5 m): `flood`. Overland FPA: `moderate`.
   - Hawkesbury FRMSP 2025 Flood Planning Area: `flood`.
   - Campbelltown 1% AEP design extent: `flood`.
   - Sunshine Coast flooding and inundation area (no hazard level published): `moderate`.
   - Display-only, with reasons in the code comment: SES "Northern Lakes"
     (it actually holds Hornsby data licensed `3rd`), Gold Coast and Logan
     (assessment triggers), Redland (CC BY-SA), Georges River (invalid
     geometry gives about 1 in 3 false hits), QLD SPP floodplain, and QFMP.
2. **VIC SBO counts as `moderate` again** (in v1 too since 2026-12-03, see
   above; the source is now the `vic_plan_overlay` shard first). The flood
   category has no SBO source, so without that shard the check asks VicPlan
   layer 16 directly: timeout 3 s to connect and 3.5 s to
   read, and a per-process breaker that skips the call for 5 minutes after 3
   failures in a row. When the call fails or is skipped, the result carries
   `warnings` (for example "Could not reach VicPlan SBO (layer 16)") and a miss
   is no longer reported as a clean statewide check (`trust` becomes
   `hit_only`). da_leads `_score_component_bad` refuses to cache a flood
   component with `warnings`, so a degraded answer is never pinned for 31
   days. If the library gains `vic_hazard_flood_sbo`, the library answers and
   VicPlan is not asked.
   **Stacking.** SBO never lowers the worst severity: LSIO stays `flood` and
   FO stays `floodway`. Each extra mapped zone takes 3 points off the band's
   top (at most 3 extra zones), the same as the remote path did before
   2026-07-03. So LSIO alone gives 40 Moderate, and LSIO plus SBO gives 37
   High. VicPlan is still asked when LSIO or FO already hit: skipping it would
   change that 37 into 40 and cross a label boundary.
3. **Unverified terrain is never Low** (`score._v2_unverified_terrain_cap`).
   This applies when no official overlay vouches for the point and there is
   no study depth. If HAND is uncertain, missing, proxy-based or has no
   source, or is below 2 m, the score is capped at 65 and the payload gets
   `terrain_check: "unverified"`.
   **Meaning: the model cannot measure the terrain here. It is not a finding
   of moderate risk.** The 65 says "not shown to be low". A Moderate score
   without `terrain_check` comes from actual flood evidence. The customer
   API docs (da_leads "Flood score vs flood layers") say the same.
4. **An official overlay hit caps the score** at the top of its severity
   band, so the HAND > 20 m boost cannot lift a mapped hit into Low.

Tests: `tests/test_flood_model_v2.py`. It asserts that v1 equals the recorded
production score at every non-SBO fixture point, that v2 moves those points,
and that both versions score the SBO points the same way.

## v2 changes (walkability, 2026-12-09)

The nearest-facility fixes of 2026-12-09 move walk scores and the places the
payload names, so they are v2 only. v1 reads exactly what it read before.

1. **Location-consistency sidecar** (`overture_pois_misplaced.parquet`,
   `common/poi_location_filter.py`): Overture places whose coordinate
   contradicts their own address are left out (`drop_misplaced`).
2. **AllThePlaces brand names**: a branch named only by its location
   ("Parramatta CBD") is shown with its brand ("Guzman y Gomez Parramatta
   CBD") (`brand_names`).
3. **Category tightening and vetoes** (`walkability/score.py`,
   `_NAME_BLACKLIST_V2`, `_FALSE_POSITIVES_V2`, `_match_category_v2`): head
   offices, school / GP / hospital / gym / pool name rules, sports clubs only
   at a ground, and the vetoes that read Overture's alternate categories and
   address line (`with_context`).
4. The sidecar is a v2 stamp component (`poi_misplaced_sidecar`, size and
   mtime, `absent` when missing). A v1 process does not read it and leaves it
   out of its stamp, so rebuilding it never flushes v1 caches.

Tests: `tests/test_walkability_v1_frozen.py` checks that the v1 walkability
payload on the real-record fixtures, with a sidecar deployed, is byte-identical
to the one recorded from the code before these changes (f43333c), that the
v1 query asks for none of the three options, and that each v2 rule is off in
v1. It also checks that v2 moves on the same fixtures. Offline, over all
231,645 records of the 2026-04 Overture file in a walkability category,
`_match_category` gives the pre-change answer in v1 for every one of them
(v2 differs on 7,721).

## v2 changes (view quality and heat island parks, 2026-12-12)

The green-space signal of view quality and the heat island greenspace
fallback (used only when WorldCover is unavailable) used to count every
Overture place within 1 km whose category contains a green word: Meta pages
pinned to their owner's typed address ("Loftus, Royal National Park" 25 m from
Crows Nest) and car parks ("parking" contains "park"). In v2, when
`au_osm_parks.parquet` is deployed, both read `overture.green_places_near`:
named OSM park polygons (distance to the park edge) plus non-Meta Overture
park-class places, one row per park name. v1 is unchanged. View quality adds
`osm_parks` to `green_space.signals_used` and an OpenStreetMap (ODbL) source
row. Tests: `tests/test_green_space_parks_v2.py`.

## v2 changes (NSW statewide flood categories, 2026-12-18)

`nsw_hazard_flood` (Planning Portal Flood Planning Map, layer 230) scores
unlisted categories as `moderate`. Three of them are overridden.

1. **Not flood, no longer a hit** (`_NSW_NOT_FLOOD`; both versions since the
   v1 change listed above): "Transitional Land" (SEPP Western Parkland City
   2021 s 3.2, 30 polygons) and "Cultural Heritage Landscape Area" (SEPP
   Central River City 2021 s 3.32, 12 polygons). The row adds no zone and no
   severity; another flood layer at the same point scores as it would alone.
2. **Forbes "Area 1"** (v2 only, `_NSW_CATEGORY_KIND_V2`) (Forbes LEP 2013 cl 7.9, high flood risk land) is named
   `flood`, not `floodway`. Every Area 1 point found also sits in a Flood
   Planning Area, so the worst class and the score do not change.
3. Other categories ("Land Identified in Section 3.27", "Level of Probable
   Maximum Flood") are unchanged in both versions.

Tests: `tests/test_flood_nsw_nonflood_categories.py`, on real rows of the
production shard. v1 must equal `tests/fixtures/nsw_nonflood_v1_golden.json`
byte for byte (recorded from 7f4bdc4; the v1 change re-recorded only the two
non-flood categories' entries).

## v2 changes (bushfire per address, 2026-12-23)

v1 keeps one whole bushfire result per ~330 m cell in process memory, so an
address can get the official zone, score and BAL of whichever neighbour asked
first after a restart. v2:

1. **Official zone, fuel, slope, score and BAL are worked out for the address**
   on every call. The payload no longer carries `cached`.
2. **Only fire history (VIC, NSW) is shared by the cell**, read around the cell
   centre so the answer does not depend on who asked first.
3. **A failed fire history read is not kept**, and HTTP 200 with an `error`
   body (or no `features`) is `unavailable`, not zero fires.

Tests: `tests/test_bushfire_cell_cache.py`. v1 must equal
`tests/fixtures/bushfire_v1/golden.json` (recorded from 89bafb2) on a request
sequence that includes two neighbours in one cell, in both orders.

## Deploying

1. Deploy the code to the existing `:8099` unit as usual, with no new env.
   It stays v1. Offline replay reproduced the production score at 716/716
   validation points and 51/51 council sample points. The stamp moves once,
   because the code hash and the new `score_model` component both change, so
   downstream v1 caches recompute once with identical values.
2. Create the v2 unit, which needs Bo's approval (new service and resources):
   `property-scores-v2.service`, a copy of the v1 unit with `API_PORT=8100`,
   `Environment=PROPERTY_SCORES_MODEL_VERSION=v2`, 1 worker,
   `MemoryHigh=1.5G` / `MemoryMax=2G`, and the same read-only data. Check
   `curl 127.0.0.1:8100/version` shows `components.score_model == "v2"` and
   `:8099` shows `"v1"`.
3. da_leads env: set `PROPERTY_SCORES_VERSION_BASES={"v1":"http://127.0.0.1:8099","v2":"http://127.0.0.1:8100"}`.
   Keep `PROPERTY_SCORES_DEFAULT_VERSION=v1` until Bo decides which keys and
   surfaces move. The website proxy reads `PROPERTY_SCORES_API_BASE`, which
   is :8099 today. Changing it is a separate decision. Run
   `pi_v1_contract.py check` and the Foundit 12-address acceptance afterwards.
4. Smoke test (both ports, `nocache=true`): 42 Romeo Crescent Rosemeadow
   (-34.1018, 150.7934) gives 95 on v1 and 40 on v2. 15 Flinders Street
   Mentone gives 60 on both since 2026-12-03 (it gave 80 on v1 before).
5. Rollback: stop the v2 unit and remove `v2` from the mapping. v1 is untouched.

Note: two units running from one checkout means a later deploy updates both.
v1 stays stable because every change is gated on the version, plus the v1
equality tests. Any new change that moves numbers must be gated the same way,
unless it is a deliberate v1 methodology change (as SBO on 2026-12-03), which
is listed under "Changes applied to both v1 and v2" and goes through the
customer notice the licence requires.

## v2 changes (aircraft noise, 2026-12-23)

The official airport contours are read at the address rounded to five decimals
(about 1 m). v1 keeps three decimals, which moves the point by up to about 70 m.
The v2 noise result cache has its own slot for this (`:ax5`).
Tests: `tests/test_aircraft_exact_address.py`.
