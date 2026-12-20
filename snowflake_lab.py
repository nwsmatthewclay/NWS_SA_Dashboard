"""BUFKIT-based snow crystal growth diagnostics (experimental guidance).

This module intentionally estimates favored crystal-growth environments, not
individual crystal trajectories or guaranteed surface snow ratios. BUFKIT
profiles do not directly provide ice supersaturation or supercooled liquid
water content; RH_ice is diagnosed from temperature/dewpoint and riming is
only flagged as a proxy when cloud fraction is available.
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path


def _es_water_hpa(t_c: float) -> float:
    return 6.112 * math.exp((17.67 * t_c) / (t_c + 243.5))


def _es_ice_hpa(t_c: float) -> float:
    return 6.112 * math.exp((22.46 * t_c) / (t_c + 272.62))


def _number(value):
    try:
        x = float(value)
        return x if math.isfinite(x) and x > -900 else None
    except (TypeError, ValueError):
        return None


def _diagnose_level(level):
    t = _number(level.get("temperature_C"))
    td = _number(level.get("dewpoint_C"))
    if t is None or td is None:
        return None
    e = _es_water_hpa(td)
    esi = _es_ice_hpa(t)
    rhw = 100.0 * e / _es_water_hpa(t)
    rhi = 100.0 * e / esi if esi > 0 else None
    return {
        "temperature_C": t,
        "dewpoint_C": td,
        "rh_water_pct": round(rhw, 1),
        "rh_ice_pct": round(rhi, 1) if rhi is not None else None,
    }


def _habit_for_temperature(t):
    # Broad, deliberately overlapping habit families based on the Nakaya
    # morphology regimes. Supersaturation and growth history remain important.
    if -4.0 <= t <= 0.0:
        return "plates / compact crystals"
    if -8.0 <= t < -4.0:
        return "needles / columns"
    if -18.0 <= t < -8.0:
        return "stellar plates / dendrites"
    if -22.0 <= t < -18.0:
        return "plates / sectors"
    return "columns / plates"


def _ratio_guidance(dgz_depth_m, saturated_dgz_fraction, ascent_fraction, riming_proxy):
    # Heuristic starting ranges only; not an empirically calibrated BTV model.
    if riming_proxy:
        return {"min": 6, "max": 12, "label": "rimed / denser snow"}
    if dgz_depth_m >= 1000 and saturated_dgz_fraction >= 0.75 and ascent_fraction >= 0.35:
        return {"min": 20, "max": 30, "label": "high-ratio dendritic potential"}
    if dgz_depth_m >= 600 and saturated_dgz_fraction >= 0.60:
        return {"min": 15, "max": 22, "label": "above-normal ratio potential"}
    if saturated_dgz_fraction >= 0.40:
        return {"min": 10, "max": 16, "label": "moderate ratio potential"}
    return {"min": 7, "max": 12, "label": "lower / uncertain ratio potential"}


def analyze_profile(profile):
    levels = []
    for raw in profile.get("levels", []):
        z = _number(raw.get("height_m"))
        p = _number(raw.get("pressure_hPa"))
        diag = _diagnose_level(raw)
        if z is None or p is None or diag is None:
            continue
        diag.update({
            "height_m": z,
            "pressure_hPa": p,
            "wetbulb_C": _number(raw.get("wetbulb_C")),
            "omega_Pa_s": _number(raw.get("omega_Pa_s")),
            "cloud_fraction": _number(raw.get("cloud_fraction")),
        })
        levels.append(diag)
    levels.sort(key=lambda x: x["height_m"])
    if len(levels) < 3:
        return None

    dgz = [x for x in levels if -18.0 <= x["temperature_C"] <= -12.0]
    if len(dgz) >= 2:
        dgz_depth = max(x["height_m"] for x in dgz) - min(x["height_m"] for x in dgz)
        sat = [x for x in dgz if x["rh_ice_pct"] is not None and x["rh_ice_pct"] >= 85.0]
        saturated_fraction = len(sat) / len(dgz)
        asc = [x for x in dgz if x["omega_Pa_s"] is not None and x["omega_Pa_s"] < 0]
        ascent_fraction = len(asc) / len(dgz)
        mean_omega = (sum(x["omega_Pa_s"] for x in asc) / len(asc)) if asc else None
    else:
        dgz_depth, saturated_fraction, ascent_fraction, mean_omega = 0.0, 0.0, 0.0, None

    growth = [x for x in levels if -22.0 <= x["temperature_C"] <= -3.0
              and x["rh_ice_pct"] is not None and x["rh_ice_pct"] >= 80.0]
    habits = {}
    for x in growth:
        habit = _habit_for_temperature(x["temperature_C"])
        habits[habit] = habits.get(habit, 0) + 1
    dominant = max(habits, key=habits.get) if habits else "limited saturated growth-zone signal"

    # Proxy only: cloud fraction plus a plausible supercooled-cloud temperature.
    riming_levels = [x for x in levels if -15 <= x["temperature_C"] <= -3
                     and x["cloud_fraction"] is not None
                     and (x["cloud_fraction"] / 100.0 if x["cloud_fraction"] > 1.0 else x["cloud_fraction"]) >= 0.7]
    riming_proxy = len(riming_levels) >= 2
    ratio = _ratio_guidance(dgz_depth, saturated_fraction, ascent_fraction, riming_proxy)

    return {
        "dominant_habit": dominant,
        "habit_level_counts": habits,
        "growth_zone_level_count": len(growth),
        "dgz": {
            "depth_m": round(dgz_depth),
            "temperature_range_C": [-18, -12],
            "ice_saturated_fraction": round(saturated_fraction, 2),
            "ascent_fraction": round(ascent_fraction, 2),
            "mean_ascending_omega_Pa_s": round(mean_omega, 3) if mean_omega is not None else None,
        },
        "riming_proxy": {
            "flag": riming_proxy,
            "description": "Cloud-fraction proxy only; BUFKIT does not provide liquid water content.",
        },
        "snow_ratio_guidance": {
            "range": f'{ratio["min"]}:1–{ratio["max"]}:1',
            "min": ratio["min"],
            "max": ratio["max"],
            "category": ratio["label"],
            "status": "experimental heuristic; not locally calibrated",
        },
        "levels": levels,
    }


def build_snowflake_lab_json(archive_dir, output_path):
    archive_dir = Path(archive_dir)
    output_path = Path(output_path)
    sites = {}
    for path in sorted(archive_dir.glob("*.json")):
        try:
            archive = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        model = str(archive.get("model", path.stem.split("_")[0])).upper()
        site = str(archive.get("site", path.stem.split("_")[-1])).upper()
        if not archive.get("runs"):
            continue
        run = archive["runs"][0]
        hours = []
        for profile in run.get("forecast_hours", []):
            result = analyze_profile(profile)
            if result is None:
                continue
            hours.append({
                "forecast_hour": profile.get("forecast_hour"),
                "valid_time": profile.get("valid_time"),
                **result,
            })
        if hours:
            sites.setdefault(site, {})[model] = {
                "run": run.get("run"),
                "forecast_hours": hours,
            }

    payload = {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": "Iowa Environmental Mesonet BUFKIT model soundings",
        "method": "Temperature-habit regimes with diagnosed RH over ice, DGZ depth, and ascent proxies.",
        "caveats": [
            "Crystal habit is an environmental estimate, not a direct microphysical prediction.",
            "BUFKIT dewpoint-derived RH_ice is a diagnostic approximation.",
            "Riming is a cloud-fraction proxy; supercooled liquid water content is unavailable.",
            "Snow-ratio ranges are experimental heuristics and are not locally calibrated.",
            "Surface snow ratio also depends on aggregation, melting, compaction, and near-surface conditions."
        ],
        "sites": sites,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp = output_path.with_suffix(output_path.suffix + ".tmp")
    temp.write_text(json.dumps(payload, separators=(",", ":"), allow_nan=False), encoding="utf-8")
    temp.replace(output_path)
    n_models = sum(len(v) for v in sites.values())
    n_hours = sum(len(m["forecast_hours"]) for v in sites.values() for m in v.values())
    print(f"  SNOWFLAKE LAB: wrote {len(sites)} sites, {n_models} model/site profiles, {n_hours} forecast hours -> {output_path}", flush=True)
    return payload
