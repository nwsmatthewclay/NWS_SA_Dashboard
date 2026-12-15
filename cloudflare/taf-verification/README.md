# BTV TAF Verification — Phase 1

This folder contains the first-stage data archive for the BTV TAF Verification project.

## Scope

Initial stations:
- KBTV — Burlington
- KPBG — Plattsburgh
- KEFK — Newport
- KMSS — Massena
- KRUT — Rutland
- KMPV — Montpelier
- KSLK — Saranac Lake

Verification scope for the first release is flight category only: VFR, MVFR, IFR, and LIFR.

## Data sources

### Observations

The Worker requests IEM's ASOS archive with `report_type=1`, the HFMETAR / five-minute ASOS report type. It requests a three-hour overlapping window and stores each returned observation with its original UTC valid time and complete source row.

IEM's standard archive is synchronized approximately every ten minutes. The scheduled Worker runs hourly, following IEM's guidance to avoid excessive polling. The three-hour overlap protects against delayed archive updates and missed scheduled runs.

Endpoint:
https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py

### TAFs

The database includes a `taf_products` table for original TAF text, issuance time, validity, amendment status, and source metadata. Historical and live TAF ingestion will be added after the observation feed is validated.

IEM TAF archive:
https://mesonet.agron.iastate.edu/request/taf.php

## Storage and retention

- **D1** is the fast, queryable working database. It retains the most recent 90 days of observations.
- **R2** is the durable observation archive. New observations are written as date-partitioned, gzip-compressed NDJSON under `taf-verification/observations/YYYY/MM/DD/`.
- The R2 binding reuses the existing `btv-observations` bucket but uses a separate prefix; existing observation objects are not modified.
- D1 rows are deleted only after their R2 archive write succeeds.
- TAF products and verification results remain in D1; they are much smaller than the high-frequency observation stream.
- No 90-day deletion is applied to R2.

## Database and bucket setup

The existing Cloudflare R2 bucket `btv-observations` is used by the new Worker under its own prefix.

Create the D1 database:

```bash
npx wrangler d1 create btv-taf-verification
```

Copy the returned database ID into `wrangler.toml`.

Apply the schema:

```bash
npx wrangler d1 execute btv-taf-verification --remote --file=cloudflare/taf-verification/schema.sql
```

Deploy the Worker:

```bash
npx wrangler deploy --config cloudflare/taf-verification/wrangler.toml
```

The Worker requires D1 binding `DB` and R2 binding `ARCHIVE`. Optionally configure `INGEST_SECRET` as a Worker secret to enable the authenticated manual ingestion endpoint:

```bash
npx wrangler secret put INGEST_SECRET --config cloudflare/taf-verification/wrangler.toml
```

## Endpoints

- `GET /health` — database and latest-ingestion status.
- `GET /stations` — initial station inventory and latest observation time.
- `GET /observations?station=KBTV&limit=500` — recent observations.
- `GET /observations?station=KBTV&start=2026-12-01T00:00:00Z&end=2026-12-02T00:00:00Z` — date-filtered observations.
- `POST /admin/ingest` — authenticated manual ingestion when `INGEST_SECRET` is configured.

Historical R2 query/re-hydration endpoints will be added before the dashboard is allowed to query periods older than 90 days.

## Important verification notes

- All timestamps are stored as Unix seconds in UTC.
- The complete IEM source row is retained in JSON in both the D1 working set and the R2 archive.
- Five-minute observations are not interpolated or fabricated.
- A missing visibility or ceiling value produces a null observed flight category rather than an assumed category.
- Duplicate source rows are ignored using a SHA-256 hash and a unique station/time/report/hash key. A changed source row at the same valid time is retained as a separate version.
- The ceiling parser checks up to six cloud layers and uses the lowest BKN, OVC, or VV layer. If a sky condition is explicitly reported but no ceiling layer exists (for example CLR, FEW, or SCT), it treats the ceiling as unlimited; if sky information is absent, ceiling remains unknown.
- Flight category thresholds are VFR (>5 SM and >3,000 ft), MVFR (3–5 SM or 1,000–3,000 ft), IFR (1 to <3 SM or 500–999 ft), and LIFR (<1 SM or <500 ft). Boundary and missing-data behavior will be covered by tests before production verification is enabled.

## Known limitations in this increment

- The IEM observation ingestion path is implemented; it must be deployed and validated against actual IEM responses before it is considered operational.
- The TAF table is present, but TAF retrieval and parsing are not yet enabled.
- The initial flight category calculation is intentionally conservative and requires both visibility and ceiling. We will validate sky-layer field names and edge cases against live station records before using scores operationally.
- Historical R2 re-hydration, TAF ingestion, automated tests, and the verification UI are still to come.
