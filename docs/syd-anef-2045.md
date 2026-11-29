# Sydney Airport ANEF 2045 band file

The engine reads the Sydney Airport ANEF 2045 contours only when a request
passes `syd_anef_2045=true` (see `property_scores/noise/aircraft.py`,
`_query_syd_2045`). Without the parameter every answer is unchanged.

The contours belong to Sydney Airport Corporation Limited (SACL). This
repository is public, so **the band file and the delivered shapefile are
never committed here**. Tests use a synthetic file of the same shape
(`tests/test_syd_anef_2045.py`).

## Placing the file

1. In the private DA Leads repository, build the band file from the SACL
   delivery:
   `python tiles/scripts/import_syd_anef_2045.py import --zip <SYD_ANEF_2045_shape_files.zip> --out syd_anef_2045_bands.geojson`
   then `... verify --geojson syd_anef_2045_bands.geojson`.
2. Check its sha256 equals `_SYD_2045_SHA256` in `aircraft.py`. Any other
   bytes are refused at load and Sydney stays `not_assessed`.
3. Copy it to the engine's data directory (`$DATA_DIR`) as
   `syd_anef_2045_bands.geojson`, readable by the service user.
4. Restart the engine (the file is read once per process).
5. Verify on the engine host with the check point named in the DA Leads
   runbook (`docs/syd-anef-2045-go-live.md` there; no coordinates or band
   answers are written in this public repository):
   `curl '/scores/aircraft-noise?lat=<lat>&lng=<lng>&syd_anef_2045=true'`
   must return the band the runbook expects, `source` `"syd_anef_2045"` and
   `syd_anef_2045_data` equal to the first 12 hex digits of the pinned hash.
   The same call without `syd_anef_2045` must still return `not_assessed`.

Only after step 5 passes may DA Leads turn on `SYD_ANEF_2045_LIVE`.

## Failure behaviour

A missing file, a file whose hash differs, a file that fails the structural
check (four bands, non-empty MultiPolygons, closed rings of finite numbers),
or any error during a lookup all give `not_assessed` for points in the
Sydney box. None of them raises, and none reports a point as outside.
