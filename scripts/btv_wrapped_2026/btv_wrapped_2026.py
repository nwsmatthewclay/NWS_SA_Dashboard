#!/usr/bin/env python3
"""Build an auditable WFO Burlington 2026 NWS text-product inventory from IEM.

The script scrapes IEM's per-day AFOS listing for KBTV, then creates:
  - btv_2026_all_products.csv
  - btv_2026_product_summary.csv
  - btv_2026_wrapped_stats.json

It deliberately leaves ambiguous NPW products in REVIEW_NEEDED until their
text/VTEC event is inspected. This avoids misclassifying wind, winter, heat,
fog, and other non-precipitation products from the generic NPW PIL alone.

Usage:
  python btv_wrapped_2026.py
  python btv_wrapped_2026.py --start-date 2026-01-01 --end-date 2026-12-31

IEM archive pages are queried one UTC day at a time. Be polite to the service.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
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
USER_AGENT = "BTV-2026-Wrapped-Research/1.0 (historical product-count project)"
# IEM's day listing displays product identifiers followed by UTC issuance time.
ENTRY_RE = re.compile(r"\b([A-Z0-9]{3,6}BTV)\s*@\s*(\d{2}:\d{2})\b")

CATEGORY_RULES = [
    ("Tornado", re.compile(r"^(TOR)")),
    ("Severe", re.compile(r"^(SVR|SVS)")),
    ("Flood", re.compile(r"^(FFW|FFS|FFA|FLW|FLS)")),
    ("Local Storm Reports", re.compile(r"^LSR")),
    ("SPS", re.compile(r"^SPS")),
    ("Fire Weather", re.compile(r"^(FWF|FWS|FWW)")),
    ("AFD", re.compile(r"^AFD")),
    ("Aviation", re.compile(r"^(TAF|AWW|CWA|SIG|PIREP)")),
    ("Winter Hazards", re.compile(r"^WSW")),
    ("Wind Hazards", re.compile(r"^(HWW|EWW)")),
]


def daterange(start: dt.date, end: dt.date):
    day = start
    while day <= end:
        yield day
        day += dt.timedelta(days=1)


def fetch_day(day: dt.date, timeout: int = 45) -> str:
    params = urllib.parse.urlencode({
        "source": "KBTV", "year": day.year, "month": day.month, "day": day.day
    })
    req = urllib.request.Request(
        f"{BASE}?{params}", headers={"User-Agent": USER_AGENT}
    )
    with urllib.request.urlopen(req, timeout=timeout) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        return response.read().decode(charset, errors="replace")


def classify(pil: str) -> str:
    for category, pattern in CATEGORY_RULES:
        if pattern.match(pil):
            return category
    if pil.startswith("NPW"):
        return "REVIEW_NEEDED_NPW"
    return "Other / Review"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-date", default="2026-01-01")
    parser.add_argument("--end-date", default="2026-12-06",
                        help="Defaults to today's known project date; extend to Dec 31 after year-end")
    parser.add_argument("--outdir", default=".")
    parser.add_argument("--delay", type=float, default=0.20,
                        help="Seconds between daily requests (default: 0.20)")
    args = parser.parse_args()
    start = dt.date.fromisoformat(args.start_date)
    end = dt.date.fromisoformat(args.end_date)
    if end < start:
        parser.error("--end-date must be on or after --start-date")

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    rows = []
    errors = []
    total_days = (end - start).days + 1

    for index, day in enumerate(daterange(start, end), 1):
        try:
            page = fetch_day(day)
            # Strip tags, decode HTML entities, and normalize whitespace before matching.
            text = html.unescape(re.sub(r"<[^>]+>", " ", page))
            text = re.sub(r"\s+", " ", text)
            matches = ENTRY_RE.findall(text)
            # Keep repeated entries: two same-PIL products at different times are separate issuances.
            for pil, hhmm in matches:
                category = classify(pil)
                rows.append({
                    "issue_date_utc": day.isoformat(),
                    "issue_time_utc": hhmm,
                    "wfo": "KBTV",
                    "pil": pil,
                    "category_initial": category,
                    "source": "IEM daily AFOS listing",
                    "review_status": "needs text/VTEC review" if category.startswith("REVIEW") or category.startswith("Other") else "PIL-prefix classified",
                })
            print(f"[{index:03d}/{total_days}] {day}: {len(matches)} listed products", flush=True)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            errors.append({"date": day.isoformat(), "error": str(exc)})
            print(f"WARNING {day}: {exc}", file=sys.stderr, flush=True)
        if args.delay > 0 and index < total_days:
            time.sleep(args.delay)

    # Deduplicate only exact same date/time/PIL listing records; retain different issue times.
    unique = {}
    for row in rows:
        key = (row["issue_date_utc"], row["issue_time_utc"], row["pil"])
        unique[key] = row
    rows = sorted(unique.values(), key=lambda r: (r["issue_date_utc"], r["issue_time_utc"], r["pil"]))

    all_path = outdir / "btv_2026_all_products.csv"
    fields = ["issue_date_utc", "issue_time_utc", "wfo", "pil", "category_initial", "source", "review_status"]
    with all_path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)

    by_pil = Counter(r["pil"] for r in rows)
    by_category = Counter(r["category_initial"] for r in rows)
    by_month = Counter(r["issue_date_utc"][:7] for r in rows)
    summary_path = outdir / "btv_2026_product_summary.csv"
    with summary_path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["group_type", "group", "issuance_count"])
        for name, count in sorted(by_category.items()):
            writer.writerow(["category_initial", name, count])
        for name, count in sorted(by_pil.items()):
            writer.writerow(["PIL", name, count])
        for name, count in sorted(by_month.items()):
            writer.writerow(["month_utc", name, count])

    stats = {
        "office": "KBTV",
        "period_start_utc": start.isoformat(),
        "period_end_utc": end.isoformat(),
        "retrieved_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "total_listed_issuances_after_exact_dedup": len(rows),
        "unique_pils": len(by_pil),
        "category_counts_initial": dict(sorted(by_category.items())),
        "pil_counts": dict(sorted(by_pil.items())),
        "month_counts_utc": dict(sorted(by_month.items())),
        "days_with_request_errors": errors,
        "important_limitations": [
            "These are records visible in IEM's daily AFOS listing, not yet a certified complete count of every product sent by KBTV.",
            "IEM notes that some high-volume product families, especially SHEF and some other products, are purged after about seven days.",
            "The listing page is queried by UTC date; local-calendar-day visualizations should convert timestamps to America/New_York.",
            "NPW products are intentionally left for text/VTEC review because NPW covers multiple non-precipitation hazard types.",
            "PIL-prefix classification is provisional. Final categories should be validated against product text and event codes.",
            "Local Storm Reports are counted as LSR text-product issuances here, not the number of individual reports contained in those products.",
        ],
    }
    stats_path = outdir / "btv_2026_wrapped_stats.json"
    stats_path.write_text(json.dumps(stats, indent=2), encoding="utf-8")

    print("\nCOMPLETE")
    print(f"Issuances: {len(rows):,}")
    print(f"Unique PILs: {len(by_pil):,}")
    print(f"Output: {all_path}")
    print(f"Output: {summary_path}")
    print(f"Output: {stats_path}")
    if errors:
        print(f"WARNING: {len(errors)} day(s) failed; rerun those dates before using totals.")
    print("Review categories before treating counts as final:")
    for category, count in sorted(by_category.items()):
        print(f"  {category}: {count:,}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
