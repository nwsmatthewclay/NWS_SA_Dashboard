# NWS Burlington 2026 Wrapped

Focused year-to-date counts for WFO Burlington (BTV), designed for the Wrapped graphic.

## Categories and counting rules

- **Winter Weather:** Winter Storm (WS), Winter Weather (WW), Ice Storm (IS), Snow Squall (SQ), Blizzard (BZ), Lake Effect Snow (LE), Snowfall (SN), Snow/Blowing Snow (SB), and Freezing Rain (ZR) warning/watch/advisory VTEC codes as applicable.
- **Wind:** Wind Advisories/Warnings (WI.Y/WI.W) and High Wind Warnings (HW.W).
- **Fire Weather:** FWF text-product issuances plus the manually supplied spot forecast request count. The two figures are also shown separately.
- **Local Storm Reports:** LSR text-product issuances, not the individual reports inside each product.
- **Flood:** River/areal flood watches, warnings, and advisories (FL and FA VTEC) plus Flash Flood Watches/Warnings (FF.A/FF.W).
- **Severe:** Severe Thunderstorm Warnings (SV.W) and Tornado Warnings (TO.W).
- **AFD:** AFD text-product issuances.
- **TAFs:** Four scheduled issuances per local calendar day. Amendments/corrections are not counted separately.
- **SPS:** SPS text-product issuances.

VTEC categories count unique event identifiers, not updates, continuations, cancellations, or individual county segments. The VTEC code mapping is defined in the script and exported to a detail CSV for auditing.

## Run in GitHub Actions

1. Open the repository's **Actions** tab.
2. Select **BTV 2026 Wrapped - Collect IEM Products**.
3. Choose **Run workflow**.
4. Set the date range and spot forecast request count (currently **39**).
5. Download the `btv-wrapped-2026-results` artifact after the run completes.

## Outputs

- `btv_2026_wrapped_summary.json` — final category counts, method notes, and retrieval errors.
- `btv_2026_wrapped_summary.csv` — compact category/count table.
- `btv_2026_wrapped_vtec_detail.csv` — event counts by VTEC code.
- `btv_2026_wrapped_afos_detail.csv` — AFOS issuance counts by PIL for FWF, LSR, AFD, and SPS.
- `btv_2026_all_products.csv` — raw AFOS listing audit trail for the period.

## Important notes

- IEM's VTEC archive is used for unique watch/warning/advisory event counts. Spot-check results against office records before external publication.
- Text-product counts are based on records visible in IEM's AFOS archive.
- Spot requests are manually entered; they are not inferred from the text archive.
- TAFs are an operational estimate based on four scheduled issuance cycles per day.
- The date range is inclusive. The default end date is 2026-12-06; extend it to 2026-12-31 after year-end.
