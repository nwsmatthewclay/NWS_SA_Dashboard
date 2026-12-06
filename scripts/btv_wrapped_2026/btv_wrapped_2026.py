#!/usr/bin/env python3
"""Build a focused WFO Burlington 2026 Wrapped count set from IEM archives.

Counts:
- VTEC event IDs (not text-product updates) for winter, wind, flood, and severe.
- LSR, FWF, AFD, and SPS text-product issuances from the IEM AFOS listing.
- TAFs as four scheduled issuances per local calendar day in the selected period.
- Spot forecast requests are supplied manually (39 for 2026).

IEM VTEC API documentation: https://mesonet.agron.iastate.edu/json/vtec_events_bywfo.py?help=
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
import io
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path

BASE = "https://mesonet.agron.iastate.edu/wx/afos/list.phtml"
VTEC_BASE = "https://mesonet.agron.iastate.edu/json/vtec_events_bywfo.py"
USER_AGENT = "BTV-2026-Wrapped-Research/2.0 (historical product-count project)"
ENTRY_RE = re.compile(r"\\b([A-Z0-9]{3,6}BTV)\\s*@\\s*(\\d{2}:\\d{2})\\b")
VTEC_RE = re.compile(r"/([A-Z]{3})/([A-Z]{2})\\.([A-Z])/([A-Z])\\.(\\d{4})")

# VTEC phenomena/significance combinations requested for the Wrapped categories.
VTEC_GROUPS = {
    "Winter Weather": [("WS", "W"), ("WS", "A"), ("WW", "Y"),
                       ("IS", "W"), ("IS", "A"), ("IS", "Y"),
                       ("SQ", "W")],
    "Wind": [("WI", "Y"), ("WI", "A"), ("HW", "W"), ("HW", "A")],
    "Flood": [("FL", "W"), ("FL", "A"), ("FL", "Y"),
              ("FA", "W"), ("FA", "A"), ("FA", "Y"),
              ("FF", "W"), ("FF", "A")],
    "Severe": [("SV", "W"), ("TO", "W")],
}
TEXT_PREFIXES = {
    "Local Storm Reports": ("LSR",),
    "Fire Weather Forecasts": ("FWF",),
    "AFD": ("AFD",),
    "SPS": ("SPS",),
}


def daterange(start: dt.date, end: dt.date):
    day = start
    while day <= end:
        yield day
        day += dt.timedelta(days=1)


def request_text(url: str, timeout: int = 60) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        return response.read().decode(charset, errors="replace")


def fetch_day(day: dt.date) -> str:
    params = urllib.parse.urlencode({
        "source": "KBTV", "year": day.year, "month": day.month, "day": day.day
    })
    return request_text(f"{BASE}?{params}")


def fetch_vtec_events(start: dt.date, end: dt.date, phenomena: str, significance: str):
    # End is exclusive for the API so include the entire requested final day.
    params = urllib.parse.urlencode({
        "wfo": "BTV",
        "start": f"{start.isoformat()}T00:00:00",
        "end": f"{(end + dt.timedelta(days=1)).isoformat()}T00:00:00",
        "phenomena": phenomena,
        "significance": significance,
        "fmt": "csv",
    })
    raw = request_text(f"{VTEC_BASE}?{params}")
    reader = csv.DictReader(io.StringIO(raw))
    rows = list(reader)
    return rows


def row_event_key(row: dict) -> tuple:
    # IEM's schema has evolved; prefer a unique VTEC identity when available.
    lower = {str(k).lower(): v for k, v in row.items()}
    wfo = lower.get("wfo", "BTV")
    phen = lower.get("phenomena", "")
    sig = lower.get("significance", "")
    etn = lower.get("eventid") or lower.get("etn") or lower.get("event_number")
    if etn:
        return (wfo, phen, sig, str(etn).strip())
    # Fallback to issue time + event number-like fields; never count duplicate rows.
    return tuple((k, str(v).strip()) for k, v in sorted(lower.items())
                 if k in {"wfo", "phenomena", "significance", "issue", "init_exp", "eventid", "etn"})


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-date", default="2026-01-01")
    parser.add_argument("--end-date", default="2026-12-06")
    parser.add_argument("--spot-requests", type=int, default=39)
    parser.add_argument("--outdir", default=".")
    parser.add_argument("--delay", type=float, default=0.20)
    args = parser.parse_args()
    start = dt.date.fromisoformat(args.start_date)
    end = dt.date.fromisoformat(args.end_date)
    if end < start:
        parser.error("--end-date must be on or after --start-date")

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    daily_rows = []
    errors = []
    for index, day in enumerate(daterange(start, end), 1):
        try:
            page = fetch_day(day)
            text = html.unescape(re.sub(r"<[^>]+>", " ", page))
            text = re.sub(r"\\s+", " ", text)
            for pil, hhmm in ENTRY_RE.findall(text):
                daily_rows.append({
                    "issue_date_utc": day.isoformat(),
                    "issue_time_utc": hhmm,
                    "pil": pil,
                })
            print(f"[AFOS {index}] {day}: collected", flush=True)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            errors.append({"source": "AFOS", "date": day.isoformat(), "error": str(exc)})
            print(f"WARNING AFOS {day}: {exc}", file=sys.stderr, flush=True)
        if args.delay > 0 and index < (end - start).days + 1:
            time.sleep(args.delay)

    # Exact duplicate listing rows are collapsed.
    dedup = {(r["issue_date_utc"], r["issue_time_utc"], r["pil"]): r for r in daily_rows}
    daily_rows = sorted(dedup.values(), key=lambda r: (r["issue_date_utc"], r["issue_time_utc"], r["pil"]))
    pil_counts = Counter(r["pil"] for r in daily_rows)

    # Text issuance counts: only the product families explicitly requested.
    counts = {
        category: sum(n for pil, n in pil_counts.items()
                      if pil.startswith(prefixes))
        for category, prefixes in TEXT_PREFIXES.items()
    }

    # VTEC event counts: each event is identified once, regardless of updates,
    # continuations, cancellations, or multiple county segments.
    vtec_details = {}
    for category, pairs in VTEC_GROUPS.items():
        keys = set()
        pair_counts = {}
        for phenomena, significance in pairs:
            try:
                rows = fetch_vtec_events(start, end, phenomena, significance)
                pair_keys = {row_event_key(row) for row in rows}
                keys.update(pair_keys)
                pair_counts[f"{phenomena}.{significance}"] = len(pair_keys)
                print(f"[VTEC {category} {phenomena}.{significance}] {len(pair_keys)} events", flush=True)
                time.sleep(0.15)
            except (urllib.error.URLError, TimeoutError, OSError, csv.Error) as exc:
                errors.append({"source": "VTEC", "category": category,
                               "phenomena": phenomena, "significance": significance,
                               "error": str(exc)})
                print(f"WARNING VTEC {phenomena}.{significance}: {exc}", file=sys.stderr, flush=True)
        counts[category] = len(keys)
        vtec_details[category] = {"event_count": len(keys), "by_vtec_code": pair_counts}

    # TAF count is intentionally a simple operational estimate: 4 scheduled
    # issuance cycles per local calendar day, not the number of correction/amendment products.
    days = (end - start).days + 1
    counts["TAFs"] = days * 4
    counts["Spot Forecast Requests"] = args.spot_requests
    counts["Fire Weather Total (FWF + spots)"] = counts["Fire Weather Forecasts"] + args.spot_requests

    ordered = [
        "Winter Weather", "Wind", "Fire Weather Forecasts",
        "Spot Forecast Requests", "Fire Weather Total (FWF + spots)",
        "Local Storm Reports", "Flood", "Severe", "AFD", "TAFs", "SPS",
    ]
    summary = [{"category": name, "count": counts.get(name, 0)} for name in ordered]
    (outdir / "btv_2026_wrapped_summary.json").write_text(json.dumps({
        "office": "WFO Burlington (BTV)",
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "days_in_period": days,
        "counts": counts,
        "summary": summary,
        "vtec_details": vtec_details,
        "spot_forecast_requests_user_supplied": args.spot_requests,
        "taf_method": "4 scheduled issuances per local calendar day",
        "errors": errors,
        "caveats": [
            "VTEC totals count unique event identifiers, not product update statements.",
            "VTEC event totals depend on IEM's parsed VTEC archive and should be spot-checked against office records.",
            "AFD, SPS, FWF, and LSR totals count matching IEM AFOS text-product issuances.",
            "LSR means LSR products issued, not individual reports contained in those products.",
            "TAFs are estimated as four scheduled issuances per day; amendments/corrections are not counted separately.",
            "Spot forecast requests are manually supplied and are not inferred from IEM text products.",
        ],
    }, indent=2), encoding="utf-8")

    with (outdir / "btv_2026_wrapped_summary.csv").open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=["category", "count"])
        writer.writeheader()
        writer.writerows(summary)

    with (outdir / "btv_2026_wrapped_vtec_detail.csv").open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["category", "vtec_code", "unique_event_count"])
        for category, detail in vtec_details.items():
            for code, count in detail["by_vtec_code"].items():
                writer.writerow([category, code, count])

    with (outdir / "btv_2026_wrapped_afos_detail.csv").open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["category", "pil", "issuance_count"])
        for category, prefixes in TEXT_PREFIXES.items():
            for pil, count in sorted(pil_counts.items()):
                if pil.startswith(prefixes):
                    writer.writerow([category, pil, count])

    # Keep the raw listing as an audit trail, but no longer classify every routine product.
    with (outdir / "btv_2026_all_products.csv").open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=["issue_date_utc", "issue_time_utc", "pil"])
        writer.writeheader()
        writer.writerows(daily_rows)

    print("\\nWRAPPED COUNTS")
    for item in summary:
        print(f"{item['category']}: {item['count']:,}")
    if errors:
        print(f"WARNING: {len(errors)} retrieval errors; inspect summary JSON before using totals.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
