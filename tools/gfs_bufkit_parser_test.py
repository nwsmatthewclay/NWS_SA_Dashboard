#!/usr/bin/env python3
"""Isolated diagnostic for the Iowa State GFS-MOS BUFKIT feed (v2).

This intentionally does not import main.py, write dashboard outputs, or touch
Google Sheets. It reports raw numeric record shapes and tests the proposed
8-fields-plus-height parser against every available KBTV forecast block.
"""
import argparse
import collections
import math
import re
import urllib.request

BASE_URL = "https://meteor.geol.iastate.edu/data/bufkit/gfsm/gfs3_{site}.buf"
DATE_RE = re.compile(r"\b\d{6}/\d{4}\b")
FIELDS = ("PRES", "TMPC", "TMWC", "DWPC", "THTE", "DRCT", "SKNT", "OMEG", "HGHT")


def fetch(site):
    url = BASE_URL.format(site=site.lower())
    request = urllib.request.Request(url, headers={"User-Agent": "BTV-GFS-BUFKIT-Diagnostic/1.0"})
    with urllib.request.urlopen(request, timeout=45) as response:
        return response.read().decode("utf-8", errors="replace").splitlines(), url


def numeric_values(line):
    parts = line.split()
    if not parts:
        return None
    try:
        return [float(part) for part in parts]
    except ValueError:
        return None


def parse_block(block):
    header = next((i for i, line in enumerate(block) if line.strip().startswith("PRES TMPC")), None)
    if header is None:
        return None, None, collections.Counter()

    shapes = collections.Counter()
    rows = []
    pending = None
    for line in block[header + 1:]:
        values = numeric_values(line)
        if values is None:
            continue
        shapes[len(values)] += 1
        if len(values) == 8:
            pending = values
        elif len(values) == 1 and pending is not None:
            rows.append(pending + [values[0]])
            pending = None
        else:
            # Preserve the diagnostic: unexpected numeric records may be the
            # reason a simplistic pair parser is misaligning the profile.
            pending = None
    return rows, header, shapes


def validate(rows):
    if len(rows) < 10:
        return False, f"only {len(rows)} levels"
    cols = list(zip(*rows))
    p, t, tw, td, z = cols[0], cols[1], cols[2], cols[3], cols[8]
    if not all(math.isfinite(v) for col in (p, t, tw, td, z) for v in col):
        return False, "non-finite required value"
    if min(p) < 100 or max(p) > 1100:
        return False, f"pressure range {min(p):.2f}..{max(p):.2f} hPa"
    if min(z) < -500 or max(z) > 30000:
        return False, f"height range {min(z):.2f}..{max(z):.2f} m"
    if min(t) < -110 or max(t) > 65 or min(tw) < -110 or max(tw) > 65 or min(td) < -120 or max(td) > 60:
        return False, "temperature outside physical bounds"
    if sum(b < a for a, b in zip(p, p[1:])) / (len(p) - 1) < .90:
        return False, "pressure not predominantly decreasing"
    if sum(b > a for a, b in zip(z, z[1:])) / (len(z) - 1) < .90:
        return False, "height not predominantly increasing"
    return True, "ok"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--site", default="kbtv")
    parser.add_argument("--max-hours", type=int, default=12)
    args = parser.parse_args()

    lines, url = fetch(args.site)
    starts = [i for i, line in enumerate(lines) if line.strip().startswith("STIM =")]
    print(f"SOURCE: {url}")
    print(f"FILE LINES: {len(lines)} | FORECAST BLOCKS: {len(starts)}")
    if not starts:
        raise SystemExit("FAIL: no STIM records found")

    tested = passed = 0
    for hour, start in enumerate(starts[:args.max_hours]):
        end = starts[hour + 1] if hour + 1 < len(starts) else len(lines)
        block = lines[start:end]
        stamp_match = DATE_RE.search(block[0])
        stamp = stamp_match.group(0) if stamp_match else "unknown"
        rows, header, shapes = parse_block(block)
        if header is None:
            print(f"FH{hour:03d} {stamp}: NO PROFILE HEADER")
            continue
        tested += 1
        rows = rows or []
        ok, reason = validate(rows)
        passed += int(ok)
        print(f"\nFH{hour:03d} {stamp}: levels={len(rows)} numeric_line_widths={dict(sorted(shapes.items()))} result={'PASS' if ok else 'FAIL'} ({reason})")
        if hour == 0:
            print("RAW PROFILE SAMPLE:")
            for raw in block[header:header + 26]:
                print("  " + raw)
        if rows:
            print("PARSED FIRST 8 LEVELS (PRES TMPC TMWC DWPC THTE DRCT SKNT OMEG HGHT):")
            for row in rows[:8]:
                print("  " + " ".join(f"{value:9.2f}" for value in row))
            print("COLUMN RANGES:")
            for name, values in zip(FIELDS, zip(*rows)):
                print(f"  {name}: {min(values):.2f} .. {max(values):.2f}")

    print(f"\nSUMMARY: {passed}/{tested} forecast blocks passed the current candidate parser.")
    if tested == 0 or passed != tested:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
