# NWS Burlington 2026 Wrapped — IEM collector

This folder contains the initial collector for an auditable WFO Burlington (KBTV) 2026 NWS text-product inventory.

## Run

From the repository root:

```bash
python scripts/btv_wrapped_2026/btv_wrapped_2026.py
```

The current default range is 2026-01-01 through 2026-12-06. To collect the full year after December 31:

```bash
python scripts/btv_wrapped_2026/btv_wrapped_2026.py --start-date 2026-01-01 --end-date 2026-12-31
```

Use `--outdir` to choose where the CSV and JSON outputs are written.

## Outputs

- `btv_2026_all_products.csv` — one row per listed issuance, with UTC date/time, PIL, and provisional category.
- `btv_2026_product_summary.csv` — counts by provisional category, PIL, and UTC month.
- `btv_2026_wrapped_stats.json` — machine-readable totals, coverage dates, request errors, and caveats.

## Categories

The initial prefix rules include Wind Hazards, Winter Hazards, SPS, Fire Weather, Severe, Flood, Tornado, Local Storm Reports, AFD, and Aviation. Unclassified products remain in Other / Review. NPW products are explicitly held for manual review because NPW alone does not identify the hazard type; product text/VTEC must be checked before assigning them to wind or winter.

## Important limitations

- This is an initial inventory, not a certified completeness claim.
- IEM has good historical coverage, but some high-volume product families may be purged after a short retention period.
- The daily listing uses UTC dates/times. Convert to America/New_York for local-calendar-day graphics.
- LSR count here means LSR product issuances, not the number of individual reports inside those products.
- Exact duplicate rows with the same UTC date, time, and PIL are collapsed; separate issue times remain separate issuances.
- Review category mappings and reconcile archive coverage before publishing final Wrapped totals.
