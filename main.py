import re
import hashlib
import gzip
import shutil
import io
import requests
import pandas as pd
import numpy as np
import gspread
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from metpy.units import units
import metpy.calc as mpcalc
from snowflake_lab import build_snowflake_lab_json
from metpy.calc import (
    precipitable_water,
    mixed_layer_cape_cin,
    most_unstable_cape_cin,
)

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.path as mpath
import matplotlib.dates as mdates
from matplotlib.offsetbox import OffsetImage, AnnotationBbox
import cartopy
import cartopy.crs as ccrs
import cartopy.feature as cfeature
import pygrib
from PIL import Image

# ============================================================
# GOOGLE SHEETS AUTH
# ============================================================

# Primary Google credentials — used for the forecast/current Sheets outputs.
creds_dict = json.loads(os.environ["GOOGLE_CREDENTIALS"])

scopes = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

creds = Credentials.from_service_account_info(creds_dict, scopes=scopes)
gc = gspread.authorize(creds)
drive_service = build("drive", "v3", credentials=creds)

# GLWU products publish directly to this repository using a scoped GitHub
# token. Google Drive is no longer part of the GLWU output path.

# ============================================================
# MODELS + FORECAST-HOUR CAP
# ============================================================
# IEM/mtarchive BUFKIT layout: .../data/bufkit/{model}/{model}_{site}.buf
# IEM BUFKIT model folders; operational set below excludes retired NAM.
# ============================================================

MODELS = ["rap", "hrrr", "gfs", "rrfs"]
MAX_FORECAST_HOURS = 60  # default cap per model; GFS otherwise runs out to longer forecast ranges

# Per-model overrides of MAX_FORECAST_HOURS. Any model not listed here falls
# back to the default above.
MODEL_MAX_FORECAST_HOURS = {
    "gfs": 141,
    "rrfs": 84,
}
REPO_OUTPUT_DIR = Path("outputs")
WIND_PROFILE_TOP_PRES_HPA = 500.0  # well above any realistic critical level

# ============================================================
# SITE METADATA
# lat/lon for each BUFKIT site — used for gridded data lookups.
# These are the approximate airport/station coordinates.
# ============================================================

SITE_COORDS = {
    "kbtv": (44.4719, -73.1503),   # Burlington, VT
    "kpbg": (44.6508, -73.4681),   # Plattsburgh, NY
    "kmss": (44.9353, -74.8456),   # Massena, NY
    "kslk": (44.3850, -74.2062),   # Saranac Lake, NY
    "rut":  (43.5294, -72.9497),   # Rutland, VT
    "kmpv": (44.2035, -72.5623),   # Montpelier, VT
    "1v4":  (44.8956, -72.8229),   # Hyde Park, VT  (approximate)
    "kefk": (44.8885, -72.0222),   # Newport, VT
}

# NCEI GHCND station IDs that correspond to each BUFKIT site.
SITE_GHCND = {
    "kbtv": "GHCND:USW00014742",
    "kpbg": "GHCND:USW00094725",
    "kmss": "GHCND:USW00014733",
    "kslk": "GHCND:USW00004745",
    "rut":  "GHCND:USW00014745",
    "kmpv": "GHCND:USW00014742",
    "1v4":  "GHCND:USW00014742",
    "kefk": "GHCND:USW00094746",
}

# ============================================================
# OPEN-METEO SOIL MOISTURE
# ============================================================

def export_wind_profile_json(sounding, model, site, run, valid_time):
    """Publish the full RAP thermodynamic and kinematic profile for Champlain diagnostics."""
    required = ["PRES", "HGHT", "DRCT", "SKNT", "TMPC", "DWPC"]
    if not all(col in sounding.columns for col in required):
        print(f"  WARNING: incomplete sounding columns; cannot export Champlain profile")
        return
    clean = sounding.copy()
    clean = clean[(clean["PRES"] > 0) & (clean["PRES"] >= WIND_PROFILE_TOP_PRES_HPA)]
    levels = []
    for _, row in clean.iterrows():
        def val(key):
            try:
                x = float(row[key])
                return round(x, 1) if np.isfinite(x) and x > -900 else None
            except (TypeError, ValueError):
                return None
        temp_c, dew_c = val("TMPC"), val("DWPC")
        rh_pct = None
        if temp_c is not None and dew_c is not None:
            try:
                rh_pct = round(float(mpcalc.relative_humidity_from_dewpoint(
                    temp_c * units.degC, dew_c * units.degC
                ).magnitude) * 100, 1)
            except Exception:
                pass
        levels.append({
            "pressure_hPa": val("PRES"),
            "height_m": val("HGHT"),
            "wind_speed_kt": val("SKNT"),
            "wind_dir_deg": val("DRCT"),
            "temperature_C": temp_c,
            "dewpoint_C": dew_c,
            "relative_humidity_pct": rh_pct,
            "omega_Pa_s": val("OMEG"),
            "cloud_fraction": val("CFRL"),
        })
    levels = [x for x in levels if x["pressure_hPa"] is not None]
    if not levels:
        print(f"  WARNING: RAP profile export for {site.upper()} produced no levels.")
        return
    payload = {
        "model": model.upper(), "site": site.upper(), "run": run,
        "valid_time": valid_time, "top_pressure_hPa": WIND_PROFILE_TOP_PRES_HPA,
        "levels": levels, "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": "Iowa Environmental Mesonet BUFKIT model profile",
        "note": "Model guidance; thermodynamic fields are not direct observations."
    }
    REPO_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = REPO_OUTPUT_DIR / f"{site.lower()}_rap_wind_profile.json"
    with open(out_path, "w") as f:
        json.dump(payload, f, indent=2)
    print(f"  Saved full RAP profile: {out_path} ({len(levels)} levels)")


# ============================================================
# FOUR-RUN MODEL SOUNDING ARCHIVE (WINTER / D-PROG D-TIME)
# ============================================================
WINTER_SOUNDING_DIR = REPO_OUTPUT_DIR / "winter_soundings"
WINTER_SOUNDING_RUNS_TO_KEEP = 4
WINTER_SOUNDING_FIELDS = [
    "PRES", "HGHT", "TMPC", "TMWC", "DWPC",
    "DRCT", "SKNT", "OMEG", "CFRL",
]


def validate_winter_profile(sounding):
    """Reject malformed BUFKIT profiles before diagnostics or archival."""
    required = ["PRES", "HGHT", "TMPC", "TMWC", "DWPC"]
    if not all(col in sounding.columns for col in required) or len(sounding) < 10:
        return False, "missing fields or too few levels"

    p = pd.to_numeric(sounding["PRES"], errors="coerce").to_numpy()
    z = pd.to_numeric(sounding["HGHT"], errors="coerce").to_numpy()
    t = pd.to_numeric(sounding["TMPC"], errors="coerce").to_numpy()
    tw = pd.to_numeric(sounding["TMWC"], errors="coerce").to_numpy()
    td = pd.to_numeric(sounding["DWPC"], errors="coerce").to_numpy()

    if not all(np.isfinite(x).all() for x in (p, z, t, tw, td)):
        return False, "non-finite thermodynamic/vertical values"
    if np.any((p < 100) | (p > 1100)):
        return False, "pressure outside 100-1100 hPa"
    if np.any((z < -500) | (z > 30000)):
        return False, "height outside -500 to 30000 m"
    if np.any((t < -110) | (t > 65) | (tw < -110) | (tw > 65) | (td < -120) | (td > 60)):
        return False, "temperature outside physical bounds"
    if np.nanmedian(np.diff(p)) >= 0 or np.nanmedian(np.diff(z)) <= 0:
        return False, "pressure/height ordering is not physically consistent"
    if np.mean(np.diff(p) < 0) < 0.90 or np.mean(np.diff(z) > 0) < 0.90:
        return False, "profile is not predominantly monotonic"
    return True, "ok"


def archive_winter_sounding_run(model, site, run, forecast_profiles):
    """
    Retain the latest four distinct BUFKIT model cycles for each model/site.
    Each archived cycle contains every parsed forecast hour and every valid
    vertical level, including wet-bulb temperature for precip-type analysis.
    Existing cycles are not rewritten on every 30-minute dashboard refresh.
    """
    if not run or not forecast_profiles:
        print(f"  WINTER ARCHIVE: no run/profile data for {model.upper()} {site.upper()}")
        return

    WINTER_SOUNDING_DIR.mkdir(parents=True, exist_ok=True)
    out_path = WINTER_SOUNDING_DIR / f"{model.lower()}_{site.lower()}.json"

    try:
        with out_path.open("r", encoding="utf-8") as handle:
            archive = json.load(handle)
        if not isinstance(archive, dict) or not isinstance(archive.get("runs"), list):
            archive = {"schema_version": 1, "model": model.upper(),
                       "site": site.upper(), "runs": []}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        archive = {"schema_version": 1, "model": model.upper(),
                   "site": site.upper(), "runs": []}

    # The same model cycle can gain forecast hours as BUFKIT is refreshed.
    # Rebuild this run from the latest complete response and merge by lead hour;
    # never freeze an early, partial snapshot.
    archived_hours = []
    for profile in forecast_profiles:
        sounding = profile["sounding"]
        levels = []
        for _, row in sounding.iterrows():
            level = {}
            for field in WINTER_SOUNDING_FIELDS:
                try:
                    value = float(row[field])
                    level[field_map[field]] = round(value, 2) if np.isfinite(value) and value > -900 else None
                except (KeyError, TypeError, ValueError):
                    level[field_map[field]] = None

            # Keep only levels with a usable pressure coordinate.
            if level["pressure_hPa"] is not None:
                temp_c = level["temperature_C"]
                dew_c = level["dewpoint_C"]
                if temp_c is not None and dew_c is not None:
                    try:
                        level["relative_humidity_pct"] = round(
                            float(mpcalc.relative_humidity_from_dewpoint(
                                temp_c * units.degC, dew_c * units.degC
                            ).magnitude) * 100, 1
                        )
                    except Exception:
                        level["relative_humidity_pct"] = None
                else:
                    level["relative_humidity_pct"] = None
                levels.append(level)

        if levels:
            archived_hours.append({
                "forecast_hour": int(profile["forecast_hour"]),
                "valid_time": profile.get("valid_time"),
                "levels": levels,
            })

    if not archived_hours:
        print(f"  WINTER ARCHIVE: no valid vertical levels for {model.upper()} {site.upper()} {run}")
        return

    # Sort cycles newest-first; BUFKIT TIME values use YYMMDD/HHMM.
    run_entry = {
        "run": str(run),
        "forecast_hour_count": len(archived_hours),
        "forecast_hours": archived_hours,
        "archived_at": datetime.now(timezone.utc).isoformat(),
    }
    archive["schema_version"] = 1
    archive["model"] = model.upper()
    archive["site"] = site.upper()
    archive["source"] = "Iowa Environmental Mesonet BUFKIT"
    prior_run = next(
        (item for item in archive["runs"] if str(item.get("run")) == str(run)),
        None,
    )
    if prior_run:
        merged = {
            int(item["forecast_hour"]): item
            for item in prior_run.get("forecast_hours", [])
            if item.get("forecast_hour") is not None
        }
        # New data for a lead hour replaces the old copy; retained hours are
        # preserved if a later BUFKIT response temporarily omits one.
        merged.update({
            int(item["forecast_hour"]): item
            for item in archived_hours
            if item.get("forecast_hour") is not None
        })
        run_entry["forecast_hours"] = [merged[key] for key in sorted(merged)]
        run_entry["forecast_hour_count"] = len(run_entry["forecast_hours"])
        print(
            f"  WINTER ARCHIVE: refreshed existing {model.upper()} {site.upper()} "
            f"run {run} ({run_entry['forecast_hour_count']} forecast hours)"
        )
        archive["runs"] = [
            item for item in archive["runs"] if str(item.get("run")) != str(run)
        ]
    archive["runs"] = [run_entry] + archive["runs"]

    def _run_sort_key(item):
        try:
            return datetime.strptime(str(item.get("run")), "%y%m%d/%H%M")
        except (TypeError, ValueError):
            return datetime.min.replace(tzinfo=None)

    archive["runs"].sort(key=_run_sort_key, reverse=True)
    archive["runs"] = archive["runs"][:WINTER_SOUNDING_RUNS_TO_KEEP]

    temp_path = out_path.with_suffix(".json.tmp")
    with temp_path.open("w", encoding="utf-8") as handle:
        json.dump(archive, handle, separators=(",", ":"), allow_nan=False)
    temp_path.replace(out_path)
    level_count = sum(len(item["levels"]) for item in archived_hours)
    print(
        f"  WINTER ARCHIVE: saved {model.upper()} {site.upper()} run {run} "
        f"({len(archived_hours)} forecast hours, {level_count} vertical levels; "
        f"retaining {len(archive['runs'])} runs)"
    )


# Explicit field-name mapping keeps the JSON schema readable and stable.
field_map = {
    "PRES": "pressure_hPa",
    "HGHT": "height_m",
    "TMPC": "temperature_C",
    "TMWC": "wetbulb_C",
    "DWPC": "dewpoint_C",
    "DRCT": "wind_direction_deg",
    "SKNT": "wind_speed_kt",
    "OMEG": "omega_Pa_s",
    "CFRL": "cloud_fraction",
}


OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"


def fetch_open_meteo_soil_moisture(site_coords: dict) -> dict:
    """
    Fetch Open-Meteo volumetric soil moisture at three depth layers
    for each site lat/lon. Uses the most recent available hourly value.
    Site-based only — not model-dependent, so fetched once per run.
    """
    results = {site.upper(): {
        "SM_SURFACE_PCT": None,
        "SM_ROOTZONE_PCT": None,
        "SM_VALID_UTC": None,
    } for site in site_coords}

    for site, (lat, lon) in site_coords.items():
        params = {
            "latitude": lat,
            "longitude": lon,
            "hourly":
                "soil_moisture_0_to_1cm,"
                "soil_moisture_1_to_3cm,"
                "soil_moisture_3_to_9cm,"
                "soil_moisture_9_to_27cm,"
                "soil_moisture_27_to_81cm",
            "timezone": "UTC",
            "forecast_days": 1,
        }
        try:
            resp = requests.get(OPEN_METEO_URL, params=params, timeout=20)
            resp.raise_for_status()
            data = resp.json()

            hourly = data.get("hourly", {})
            times  = hourly.get("time", [])
            sm_0_1   = hourly.get("soil_moisture_0_to_1cm", [])
            sm_1_3   = hourly.get("soil_moisture_1_to_3cm", [])
            sm_3_9   = hourly.get("soil_moisture_3_to_9cm", [])
            sm_9_27  = hourly.get("soil_moisture_9_to_27cm", [])
            sm_27_81 = hourly.get("soil_moisture_27_to_81cm", [])

            now_utc = datetime.now(timezone.utc)
            best_idx = None
            for i, t_str in enumerate(times):
                t = datetime.fromisoformat(t_str).replace(tzinfo=timezone.utc)
                if t <= now_utc:
                    best_idx = i

            if best_idx is not None:
                valid_str = times[best_idx] + "Z"

                def safe_float(arr, idx):
                    try:
                        v = arr[idx]
                        return round(float(v), 4) if v is not None else None
                    except Exception:
                        return None

                surface_sm = np.mean([
                    safe_float(sm_0_1, best_idx),
                    safe_float(sm_1_3, best_idx),
                    safe_float(sm_3_9, best_idx)
                ])

                rootzone_sm = np.mean([
                    safe_float(sm_9_27, best_idx),
                    safe_float(sm_27_81, best_idx)
                ])

                results[site.upper()] = {
                    "SM_SURFACE_PCT": round(surface_sm * 100, 1),
                    "SM_ROOTZONE_PCT": round(rootzone_sm * 100, 1),
                    "SM_VALID_UTC": valid_str,
                }
                print(
                    f"  Open-Meteo SM {site.upper()}: "
                    f"Surface={results[site.upper()]['SM_SURFACE_PCT']}% "
                    f"Root={results[site.upper()]['SM_ROOTZONE_PCT']}%"
                )
            else:
                print(f"  WARNING: No valid Open-Meteo SM time found for {site.upper()}")

        except Exception as e:
            print(f"  WARNING: Open-Meteo SM fetch failed for {site.upper()}: {e}")

    return results


# ============================================================
# RFC FLASH FLOOD GUIDANCE
# ============================================================

FFG_BASE = (
    "https://mapservices.weather.noaa.gov/raster/rest/services/"
    "precip/rfc_gridded_ffg/MapServer/identify"
)

FFG_LAYERS = {
    "01hr": 3,
    "03hr": 7,
    "06hr": 11,
    "12hr": 15
}


def fetch_ffg(site_coords: dict) -> dict:
    """
    Query the NWS WPC RFC Gridded Flash Flood Guidance for each site.
    Site-based only — not model-dependent, so fetched once per run.
    """
    results = {site.upper(): {
        "FFG_01HR_IN": None,
        "FFG_03HR_IN": None,
        "FFG_06HR_IN": None,
        "FFG_12HR_IN": None,
    } for site in site_coords}

    all_layer_ids = ",".join(str(v) for v in FFG_LAYERS.values())

    OFFSETS = [
        (0.00, 0.00),
        (0.05, 0.00),
        (-0.05, 0.00),
        (0.00, 0.05),
        (0.00, -0.05),
    ]

    for site, (lat, lon) in site_coords.items():
        site_result = {}

        for dlon, dlat in OFFSETS:
            test_lon = lon + dlon
            test_lat = lat + dlat

            params = {
                "geometry": f"{test_lon},{test_lat}",
                "geometryType": "esriGeometryPoint",
                "sr": "4326",
                "layers": f"all:{all_layer_ids}",
                "tolerance": 1,
                "mapExtent": (
                    f"{test_lon-0.01},{test_lat-0.01},"
                    f"{test_lon+0.01},{test_lat+0.01}"
                ),
                "imageDisplay": "100,100,96",
                "returnGeometry": "false",
                "f": "json",
            }

            try:
                resp = requests.get(FFG_BASE, params=params, timeout=20)
                resp.raise_for_status()
                data = resp.json()

                if len(data.get("results", [])) == 0:
                    continue

                layer_map = {str(v): k for k, v in FFG_LAYERS.items()}

                for result in data.get("results", []):
                    lid = str(result.get("layerId", ""))
                    dur = layer_map.get(lid)
                    if dur is None:
                        continue

                    pv = (
                        result.get("attributes", {})
                        .get("Service Pixel Value")
                    )

                    try:
                        val_mm = float(pv)
                        val_in = round(val_mm / 25.4, 2)
                    except Exception:
                        val_in = None

                    site_result[f"FFG_{dur.upper()}_IN"] = val_in

                if site_result:
                    print(f"{site.upper()} FOUND using offset {dlon},{dlat}")
                    break

            except Exception:
                pass

        results[site.upper()].update(site_result)
        print(f"FFG {site.upper()}: {results[site.upper()]}")

    return results


# ============================================================
# MULTI-DAY RAINFALL TOTALS (NCEI GHCND)
# ============================================================

NCEI_BASE = "https://www.ncei.noaa.gov/cdo-web/api/v2/data"


def fetch_rainfall_totals(site_ghcnd: dict) -> dict:
    """
    Fetch 24 h, 72 h, and 7-day precipitation totals from NCEI GHCND.
    Site-based only — not model-dependent, so fetched once per run.
    """
    token = os.environ.get("NCEI_CDO_TOKEN", "")
    if not token:
        print("  WARNING: NCEI_CDO_TOKEN not set; skipping rainfall totals.")
        return {
            site.upper(): {
                "PRECIP_24HR_IN": None,
                "PRECIP_72HR_IN": None,
                "PRECIP_7DAY_IN": None,
            }
            for site in site_ghcnd
        }

    headers = {"token": token}
    results = {}

    today      = datetime.now(timezone.utc).date()
    end_date   = today - timedelta(days=1)
    start_date = today - timedelta(days=7)

    ghcnd_to_sites: dict[str, list[str]] = {}
    for site, ghcnd_id in site_ghcnd.items():
        ghcnd_to_sites.setdefault(ghcnd_id, []).append(site.upper())

    for site in site_ghcnd:
        results[site.upper()] = {
            "PRECIP_24HR_IN": None,
            "PRECIP_72HR_IN": None,
            "PRECIP_7DAY_IN": None,
        }

    for ghcnd_id, sites in ghcnd_to_sites.items():
        params = {
            "datasetid":  "GHCND",
            "stationid":  ghcnd_id,
            "datatypeid": "PRCP",
            "startdate":  start_date.isoformat(),
            "enddate":    end_date.isoformat(),
            "units":      "metric",
            "limit":      10,
        }
        try:
            resp = requests.get(NCEI_BASE, headers=headers, params=params, timeout=20)
            resp.raise_for_status()
            data = resp.json()

            daily: dict[str, float] = {}
            for rec in data.get("results", []):
                date_str      = rec["date"][:10]
                val_tenth_mm  = float(rec.get("value", 0) or 0)
                val_in        = round(val_tenth_mm / 10.0 / 25.4, 3)
                daily[date_str] = daily.get(date_str, 0) + val_in

            sorted_dates = sorted(daily.keys(), reverse=True)

            p24 = daily.get(sorted_dates[0], 0.0) if len(sorted_dates) >= 1 else None
            p72 = sum(daily.get(d, 0.0) for d in sorted_dates[:3]) if len(sorted_dates) >= 1 else None
            p7d = sum(daily.get(d, 0.0) for d in sorted_dates[:7]) if len(sorted_dates) >= 1 else None

            record = {
                "PRECIP_24HR_IN": round(p24, 3) if p24 is not None else None,
                "PRECIP_72HR_IN": round(p72, 3) if p72 is not None else None,
                "PRECIP_7DAY_IN": round(p7d, 3) if p7d is not None else None,
            }
            print(f"  Precip {ghcnd_id}: {record}")
            for site in sites:
                results[site] = record

        except Exception as e:
            print(f"  WARNING: NCEI precip fetch failed for {ghcnd_id}: {e}")

    return results


# ============================================================
# GLWU WAVE HEIGHT + WIND BARBS (Lake Champlain operational GLWU output)
# ============================================================
# Not site-dependent and not part of the BUFKIT model loop — this is a
# standalone NOMADS pull + plot, run once per script execution. Wrapped
# so that a failure here never takes down the Sheets pipeline above.
# ============================================================

GLWU_BASE_URL = "https://nomads.ncep.noaa.gov/pub/data/nccf/com/glwu/prod"
GLWU_GRID = "grlr_500m_lc"          # Lake Champlain GLWU output grid
GLWU_MODEL = "NCEP/NOAA GLWU v2.0"  # Operational WAVEWATCH III configuration
GLWU_MODEL_SOLVER = "explicit"
GLWU_NATIVE_MESH = "unstructured"
GLWU_WAVE_PERIOD_SHORTNAME = "mwp"  # Mean wave period, seconds
GLWU_WAVE_DIRECTION_SHORTNAME = "mwd"  # Mean wave direction, degrees true
GLWU_OUTPUT_DIR = Path("./glwu_output")
GLWU_DOWNLOAD_DIR = Path("./glwu_downloads")
GLWU_BARB_SKIP_ROW = 8                # ~15% density reduction from the original
GLWU_BARB_SKIP_COL = 10               # single skip=8 (864 barbs -> 720, -16.7%);
                                       # an integer-only skip can't hit exactly 15%
                                       # (skip=9 both directions is -18.5%), this
                                       # split gets closest while keeping the change
                                       # small — see conversation notes for the math
GLWU_N_HOURS = 24                    # analysis hour + 23 forecast hours
GLWU_FRAME_DURATION_MS = 900          # time each frame is shown in the GIF

# GRIB2 stores these in meters and m/s (WMO convention); convert for display
# since staff work in feet/knots, not metric.
GLWU_M_TO_FT = 3.28084
GLWU_MS_TO_KT = 1.94384

# Fixed color scale instead of a per-run dynamic max — a dynamic scale means
# the same color could represent 0.5ft on a calm day and 3ft on a rough one,
# which is misleading at a glance from across the ops floor. Values above
# this just saturate at the top color (extend="max" in contourf below)
# rather than being hidden/blank.
GLWU_WAVE_HEIGHT_MAX_FT = 5.0

# Tighter map framing to kill the left/right whitespace: the raw grid spans
# the full ~2.0 degrees of latitude from South Bay up into Missisquoi
# Bay/Quebec, far more than the main operational lake body needs, and the
# narrow (~0.45 deg wide) lake ends up tiny in a tall, mostly-empty figure.
# Trimming north/south zooms in on the main body; the figure width is also
# computed FROM the resulting aspect ratio (see glwu_render_frame) instead
# of a fixed 8in — that's what actually eliminates the empty margins,
# clipping alone can't fully fix it on its own.
GLWU_LAT_CLIP_SOUTH_DEG = 0.15
GLWU_LAT_CLIP_NORTH_DEG = 0.35

BTV_LAT, BTV_LON = 44.4719, -73.1503   # Burlington, VT
PBG_LAT, PBG_LON = 44.6508, -73.4681   # Plattsburgh, NY

# NWS-specific seal, NOT the NOAA "meatball". weather.gov's own favicon.ico
# is actually the NOAA logo — the two are distinct, separately-trademarked
# marks. The correct NWS seal is the second of two badges in weather.gov's
# own page-header banner image; NWS_LOGO_CROP_BOX is the pixel-precise crop
# for it (found by scanning the banner for non-white column runs).
NWS_LOGO_URL = "https://www.weather.gov/bundles/templating/images/header/header.png"
NWS_LOGO_CROP_BOX = (56, 0, 104, 60)  # (left, top, right, bottom) in source pixels

# Simple top-down airplane silhouette for the KPBG marker — a hand-built
# vector path rather than a Unicode symbol (e.g. "✈") or a fetched image.
# Deliberate: this runs unattended on a GitHub Actions runner that may not
# share the same font/glyph coverage as wherever it's tested — a vector
# path renders identically everywhere, no font dependency at all.
AIRPLANE_PATH = mpath.Path([
    (0, 1.0), (0.08, 0.55), (0.5, 0.15), (0.5, 0.02), (0.1, 0.12),
    (0.1, -0.35), (0.28, -0.55), (0.28, -0.65), (0, -0.5),
    (-0.28, -0.65), (-0.28, -0.55), (-0.1, -0.35), (-0.1, 0.12),
    (-0.5, 0.02), (-0.5, 0.15), (-0.08, 0.55), (0, 1.0),
])

# Published GLWU products live in the repository's tracked outputs/ folder.
GITHUB_REPOSITORY = os.environ.get("GITHUB_REPOSITORY", "nwsmatthewclay/NWS_SA_Dashboard")
GITHUB_BRANCH = os.environ.get("GITHUB_BRANCH", os.environ.get("GITHUB_REF_NAME", "main"))
GITHUB_API_BASE = "https://api.github.com"
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()

# ============================================================
# 8-STATION WAVE HEIGHT FORECAST (vertical stacked chart)
# ============================================================
# Forward forecast only, no observed history — the GRIB2 already gives us
# up to 48h forward from a single already-downloaded cycle, no need to
# accumulate data across runs the way a 10-day observed+forecast chart
# (like GLERL's own site) would require.
#
# Coordinates are the nearest-water-grid-point approximation of each named
# location; two (the NDBC/CDIP buoys) are exact station coordinates, the
# rest are well-known lake landmarks. All landed within ~1km of the actual
# grid point actually used EXCEPT Whitehall, NY (~18km off) — that narrow
# southernmost channel isn't well-resolved by this grid, consistent with
# it showing near-zero wave heights in GLERL's own chart too.
GLWU_STATIONS = [
    ("Burlington, VT", 44.476, -73.221),
    ("Rouses Point, NY", 44.994, -73.367),
    ("Port Henry, NY", 44.048, -73.458),
    ("Essex-Charlotte Ferry", 44.297, -73.320),
    ("Whitehall, NY", 43.554, -73.404),
    ("Philipsburg, QC", 45.033, -73.083),
    ("Inland Sea, Buoy 45166", 44.785, -73.258),
    ("Schuyler Reef, Buoy 251", 44.4877, -73.3391),
]
GLWU_STATION_FORECAST_MAX_HOUR = 48  # keep the 8-station panel to 0-48h


def _great_circle_distance_km(lat1, lon1, lat2, lon2):
    """Vectorized great-circle distance using the haversine formula."""
    earth_radius_km = 6371.0088
    lat1 = np.radians(lat1)
    lat2 = np.radians(lat2)
    dlat = lat2 - lat1
    dlon = np.radians((np.asarray(lon2) - np.asarray(lon1) + 180.0) % 360.0 - 180.0)
    a = (
        np.sin(dlat / 2.0) ** 2
        + np.cos(lat1) * np.cos(lat2) * np.sin(dlon / 2.0) ** 2
    )
    return 2.0 * earth_radius_km * np.arcsin(np.sqrt(np.clip(a, 0.0, 1.0)))


def find_nearest_water_gridpoints(lats, lons, valid_mask, stations):
    """Find the nearest valid water node using true geographic distance.

    The GLWU Lake Champlain product is based on an unstructured wave-model
    mesh. We therefore retain the model's own nearest-water-node approach,
    but use great-circle distance rather than treating latitude/longitude
    degrees as Cartesian distances. The selected node metadata is returned
    so every extracted time series can be traced back to the actual model
    location used.
    """
    lat_grid = np.asarray(lats, dtype=float)
    lon_grid = np.asarray(lons, dtype=float)
    valid = np.asarray(valid_mask, dtype=bool)

    valid_positions = np.where(valid)
    if len(valid_positions[0]) == 0:
        raise RuntimeError("GLWU grid contains no valid water nodes.")

    water_lats = lat_grid[valid]
    water_lons = lon_grid[valid]

    nodes = []

    for name, slat, slon in stations:
        distances_km = _great_circle_distance_km(
            water_lats,
            water_lons,
            slat,
            slon,
        )
        local_idx = int(np.argmin(distances_km))

        grid_idx = (
            int(valid_positions[0][local_idx]),
            int(valid_positions[1][local_idx]),
        )

        nodes.append({
            "name": name,
            "target_lat": float(slat),
            "target_lon": float(slon),
            "node_lat": float(water_lats[local_idx]),
            "node_lon": float(water_lons[local_idx]),
            "distance_km": float(distances_km[local_idx]),
            "index": grid_idx,
        })

    return nodes


def _select_wave_message(grbs, forecast_time, short_names):
    """Return the first available wave field from a list of GRIB shortNames."""
    for short_name in short_names:
        try:
            matches = grbs.select(
                shortName=short_name,
                forecastTime=forecast_time,
            )
            if matches:
                return matches[0]
        except Exception:
            continue
    return None


def glwu_render_station_forecast_panel(
    grib_path: Path,
    cycle_date: str = None,
    cycle_hour: str = None,
):
    """
    Extract significant wave-height forecasts at GLWU_STATIONS and render
    a dashboard-style 2-column x 4-row forecast panel.

    The panel extracts the operational NCEP/NOAA GLWU v2.0 WAVEWATCH III
    fields directly from GRIB2. Station values follow the GLERL-described
    nearest-wet-node methodology, using the nearest valid water node to
    each target coordinate. No empirical bias correction is applied.
    """

    # ============================================================
    # EXTRACT STATION TIME SERIES FROM GRIB2
    # ============================================================

    grbs = pygrib.open(str(grib_path))

    swh0 = grbs.select(shortName="swh", forecastTime=0)[0]
    wave0, lats, lons = swh0.data()

    lons = np.where(lons > 180, lons - 360, lons)

    valid_mask = (
        ~np.ma.getmaskarray(wave0)
        if np.ma.is_masked(wave0)
        else np.ones_like(wave0, dtype=bool)
    )

    station_nodes = find_nearest_water_gridpoints(
        lats,
        lons,
        valid_mask,
        GLWU_STATIONS,
    )

    all_fhours = sorted(
        set(m.forecastTime for m in grbs.select(shortName="swh"))
    )

    fhours = [
        h for h in all_fhours
        if h <= GLWU_STATION_FORECAST_MAX_HOUR
    ]

    times = []
    series = {name: [] for name, _, _ in GLWU_STATIONS}
    period_series = {name: [] for name, _, _ in GLWU_STATIONS}
    direction_series = {name: [] for name, _, _ in GLWU_STATIONS}

    for hour_index, h in enumerate(fhours):
        if hour_index % 6 == 0 or hour_index == len(fhours) - 1:
            print(f"  GLWU station panel: extracting forecast hour {h} ({hour_index + 1}/{len(fhours)})", flush=True)
        msg = grbs.select(shortName="swh", forecastTime=h)[0]
        wave_h, _, _ = msg.data()

        period_msg = _select_wave_message(
            grbs, h, [GLWU_WAVE_PERIOD_SHORTNAME]
        )
        direction_msg = _select_wave_message(
            grbs, h, [GLWU_WAVE_DIRECTION_SHORTNAME]
        )

        period_h = period_msg.data()[0] if period_msg is not None else None
        direction_h = direction_msg.data()[0] if direction_msg is not None else None

        times.append(msg.validDate.replace(tzinfo=timezone.utc))

        for node in station_nodes:
            name = node["name"]
            idx = node["index"]

            val = wave_h[idx]
            if np.ma.is_masked(val):
                series[name].append(float("nan"))
            else:
                series[name].append(float(val) * GLWU_M_TO_FT)

            if period_h is None or np.ma.is_masked(period_h[idx]):
                period_series[name].append(float("nan"))
            else:
                period_series[name].append(float(period_h[idx]))

            if direction_h is None or np.ma.is_masked(direction_h[idx]):
                direction_series[name].append(float("nan"))
            else:
                direction_series[name].append(float(direction_h[idx]))

    grbs.close()

    if not times:
        raise RuntimeError("No GLWU forecast times found for station panel.")

    # Persist the scientific extraction metadata alongside the PNG. Each
    # row identifies the target location, the actual operational GLWU model
    # node selected, the node separation, and the wave parameters extracted
    # directly from the GRIB2 file.
    station_data_rows = []
    for node in station_nodes:
        name = node["name"]
        for i, valid_time in enumerate(times):
            wave_val = series[name][i]
            period_val = period_series[name][i]
            direction_val = direction_series[name][i]

            station_data_rows.append({
                "MODEL": GLWU_MODEL,
                "SOLVER": GLWU_MODEL_SOLVER,
                "MESH": GLWU_NATIVE_MESH,
                "GRID": GLWU_GRID,
                "CYCLE_UTC": (
                    f"{cycle_date}{cycle_hour}Z"
                    if cycle_date and cycle_hour
                    else None
                ),
                "VALID_TIME_UTC": valid_time.isoformat(),
                "STATION": name,
                "TARGET_LAT": round(node["target_lat"], 6),
                "TARGET_LON": round(node["target_lon"], 6),
                "MODEL_NODE_LAT": round(node["node_lat"], 6),
                "MODEL_NODE_LON": round(node["node_lon"], 6),
                "NODE_DISTANCE_KM": round(node["distance_km"], 3),
                "SWH_FT": round(float(wave_val), 3) if np.isfinite(wave_val) else None,
                "MWP_S": round(float(period_val), 3) if np.isfinite(period_val) else None,
                "MWD_DEG_TRUE": round(float(direction_val), 1) if np.isfinite(direction_val) else None,
            })

    station_csv_path = GLWU_OUTPUT_DIR / "stations_latest.csv"
    GLWU_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(station_data_rows).to_csv(station_csv_path, index=False)
    print(f"  Saved {station_csv_path} ({len(station_data_rows)} station-time records)")

    # ============================================================
    # TIME HANDLING
    # ============================================================

    local_tz = ZoneInfo("America/New_York")

    local_times = [
        t.astimezone(local_tz)
        for t in times
    ]

    start_local = local_times[0]
    end_local = local_times[-1]

    # Matplotlib works well with timezone-aware datetimes, but converting
    # them to numeric values makes card positioning / vertical guides easy.
    xnums = mdates.date2num(local_times)

    # ============================================================
    # COMMON WAVE SCALE
    # ============================================================

    all_vals = [
        v
        for vals in series.values()
        for v in vals
        if not np.isnan(v)
    ]

    data_max = max(all_vals) if all_vals else 1.0

    # Keep a minimum 2.5-ft scale so calm days don't exaggerate tiny waves.
    # Above that, expand in 0.5-ft increments.
    ymax = max(
        2.5,
        np.ceil(data_max * 1.10 * 2.0) / 2.0
    )

    # ============================================================
    # DASHBOARD COLORS
    # ============================================================

    NAVY = "#071d49"
    BLUE = "#1455d9"
    BLUE_FILL = "#dce8ff"

    TEXT = "#16213a"
    MUTED = "#657087"

    BORDER = "#cfd7e6"
    GRID = "#dfe5ef"

    DAY_SHADE = "#fff8e8"
    NIGHT_SHADE = "#eef3ff"

    PEAK_LINE = "#2c63c7"

    # ============================================================
    # CREATE FIGURE
    # ============================================================

    fig = plt.figure(
    figsize=(11.5, 13.5),
    facecolor="#f7f9fc",
    )

    gs = fig.add_gridspec(
        nrows=4,
        ncols=2,
        left=0.085,
        right=0.985,
        bottom=0.065,
        top=0.865,
        hspace=0.10,
        wspace=0.08,
    )

    axes = []

    # ============================================================
    # MAIN TITLE
    # ============================================================

    fig.text(
        0.5,
        0.965,
        "LAKE CHAMPLAIN WAVE FORECAST",
        ha="center",
        va="center",
        fontsize=19,
        fontweight="bold",
        color=NAVY,
    )

    fig.text(
        0.5,
        0.938,
        (
            f"Forecast through +{GLWU_STATION_FORECAST_MAX_HOUR}h"
            f"  \u2022  Valid: "
            f"{start_local:%a %b %d, %-I:%M %p %Z}"
        ),
        ha="center",
        va="center",
        fontsize=11.5,
        color=TEXT,
    )

    # ============================================================
    # DAY / NIGHT SHADING HELPER
    # ============================================================

    def shade_day_night(ax):
        """
        Simple local-time day/night background:
          daytime = 7 AM through 7 PM
          nighttime = 7 PM through 7 AM

        This is deliberately simple rather than pretending to calculate
        exact astronomical sunrise/sunset.
        """

        cursor = start_local.replace(
            minute=0,
            second=0,
            microsecond=0,
        ) - timedelta(hours=12)

        finish = end_local + timedelta(hours=12)

        while cursor < finish:

            next_hour = cursor + timedelta(hours=1)

            midpoint = cursor + timedelta(minutes=30)

            is_day = 7 <= midpoint.hour < 19

            ax.axvspan(
                mdates.date2num(cursor),
                mdates.date2num(next_hour),
                facecolor=DAY_SHADE if is_day else NIGHT_SHADE,
                alpha=0.55 if is_day else 0.48,
                edgecolor="none",
                zorder=0,
            )

            cursor = next_hour

    # ============================================================
    # INDIVIDUAL STATION CARDS
    # ============================================================

    for i, (name, _, _) in enumerate(GLWU_STATIONS):

        row, col = divmod(i, 2)

        ax = fig.add_subplot(gs[row, col])
        axes.append(ax)

        vals = np.asarray(series[name], dtype=float)

        # --------------------------------------------------------
        # CARD APPEARANCE
        # --------------------------------------------------------

        ax.set_facecolor("white")

        for spine in ax.spines.values():
            spine.set_color(BORDER)
            spine.set_linewidth(0.9)

        shade_day_night(ax)

        # --------------------------------------------------------
        # WAVE CURVE
        # --------------------------------------------------------

        ax.plot(
            local_times,
            vals,
            color=BLUE,
            linewidth=1.8,
            zorder=4,
        )

        ax.fill_between(
            local_times,
            vals,
            0,
            color=BLUE_FILL,
            alpha=0.60,
            zorder=2,
        )

        # --------------------------------------------------------
        # PEAK
        # --------------------------------------------------------

        finite = np.isfinite(vals)

        if finite.any():

            peak_idx = int(np.nanargmax(vals))
            peak_val = float(vals[peak_idx])
            peak_time = local_times[peak_idx]

            ax.scatter(
                [peak_time],
                [peak_val],
                s=36,
                color=BLUE,
                edgecolor="white",
                linewidth=1.0,
                zorder=7,
            )

            ax.vlines(
                peak_time,
                0,
                peak_val,
                color=PEAK_LINE,
                linestyle="--",
                linewidth=1.0,
                alpha=0.85,
                zorder=3,
            )

            peak_time_string = peak_time.strftime(
                "%a %-I %p %Z"
            )

        else:

            peak_val = float("nan")
            peak_time_string = "--"

        # --------------------------------------------------------
        # STATION NUMBER
        # --------------------------------------------------------

        ax.text(
            0.018,
            0.88,
            str(i + 1),
            transform=ax.transAxes,
            ha="center",
            va="center",
            fontsize=8.5,
            fontweight="bold",
            color="white",
            bbox=dict(
                boxstyle="circle,pad=0.35",
                facecolor=NAVY,
                edgecolor=NAVY,
                linewidth=0,
            ),
            zorder=10,
        )

        # --------------------------------------------------------
        # STATION NAME
        # --------------------------------------------------------

        ax.text(
            0.06,
            0.88,
            name.upper(),
            transform=ax.transAxes,
            ha="left",
            va="center",
            fontsize=11.5,
            fontweight="bold",
            color=NAVY,
            zorder=10,
        )

        # --------------------------------------------------------
        # PEAK VALUE BLOCK
        # --------------------------------------------------------

        ax.text(
            0.965,
            0.88,
            "PEAK",
            transform=ax.transAxes,
            ha="right",
            va="center",
            fontsize=8.5,
            color=MUTED,
            zorder=10,
        )

        if np.isfinite(peak_val):

            station_periods = np.asarray(period_series[name], dtype=float)
            station_directions = np.asarray(direction_series[name], dtype=float)

            peak_period = (
                float(station_periods[peak_idx])
                if peak_idx < len(station_periods) and np.isfinite(station_periods[peak_idx])
                else float("nan")
            )
            peak_direction = (
                float(station_directions[peak_idx])
                if peak_idx < len(station_directions) and np.isfinite(station_directions[peak_idx])
                else float("nan")
            )

            ax.text(
                0.965,
                0.70,
                f"{peak_val:.1f} ft",
                transform=ax.transAxes,
                ha="right",
                va="center",
                fontsize=17,
                fontweight="bold",
                color=NAVY,
                zorder=10,
            )

            wave_detail = []
            if np.isfinite(peak_period):
                wave_detail.append(f"{peak_period:.1f} s MWP")
            if np.isfinite(peak_direction):
                wave_detail.append(f"{peak_direction:.0f}° MWD")

            if wave_detail:
                ax.text(
                    0.965,
                    0.51,
                    "  •  ".join(wave_detail),
                    transform=ax.transAxes,
                    ha="right",
                    va="center",
                    fontsize=8.0,
                    color=TEXT,
                    zorder=10,
                )

            ax.text(
                0.965,
                0.34,
                peak_time_string,
                transform=ax.transAxes,
                ha="right",
                va="center",
                fontsize=8.5,
                color=TEXT,
                zorder=10,
            )

        else:

            ax.text(
                0.965,
                0.66,
                "--",
                transform=ax.transAxes,
                ha="right",
                va="center",
                fontsize=17,
                fontweight="bold",
                color=MUTED,
                zorder=10,
            )

        # --------------------------------------------------------
        # AXIS LIMITS
        #
        # Reserve ~18% of the right side visually for the PEAK block.
        # --------------------------------------------------------

        time_span = xnums[-1] - xnums[0]

        ax.set_xlim(
            xnums[0],
            xnums[-1] + time_span * 0.19,
        )

        ax.set_ylim(
            0,
            ymax,
        )

        # --------------------------------------------------------
        # HORIZONTAL GRID
        # --------------------------------------------------------

        yticks = np.arange(
            0,
            ymax + 0.01,
            0.5,
        )

        ax.set_yticks(yticks)

        ax.grid(
            axis="y",
            color=GRID,
            linewidth=0.7,
            alpha=0.75,
            zorder=1,
        )

        # --------------------------------------------------------
        # VERTICAL TIME GUIDES
        # --------------------------------------------------------

        guide_time = start_local.replace(
            minute=0,
            second=0,
            microsecond=0,
        )

        while guide_time <= end_local:

            if guide_time.hour in (0, 6, 12, 18):

                ax.axvline(
                    guide_time,
                    color=GRID,
                    linewidth=0.6,
                    linestyle=":",
                    zorder=1,
                )

            guide_time += timedelta(hours=1)

        # --------------------------------------------------------
        # MIDNIGHT / DAY BOUNDARIES
        # --------------------------------------------------------

        midnight = start_local.replace(
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
        )

        if midnight <= start_local:
            midnight += timedelta(days=1)

        while midnight < end_local:

            ax.axvline(
                midnight,
                color="#aeb8c8",
                linewidth=1.0,
                linestyle="-",
                alpha=0.85,
                zorder=2,
            )

            midnight += timedelta(days=1)

        # --------------------------------------------------------
        # AXIS LABELS
        # --------------------------------------------------------

        ax.tick_params(
            axis="y",
            labelsize=8.5,
            colors=TEXT,
            length=0,
            pad=5,
        )

        # Don't repeat timestamps on every chart.
        ax.set_xticks([])

        # Small baseline.
        ax.axhline(
            0,
            color=BORDER,
            linewidth=0.8,
            zorder=3,
        )

    # ============================================================
    # COLUMN TIME HEADERS
    # ============================================================

    # Each chart reserves 19% of its width on the right for the PEAK
    # information block. The actual forecast curve occupies the
    # original xnums[0] -> xnums[-1] range.
    #
    # Build one independent timeline header for each chart column.

    header_axes = []

    for column_ax in (axes[0], axes[1]):

        pos = column_ax.get_position()

        # Match the header width to the actual forecast-time portion
        # of the subplot, excluding the PEAK information area.
        time_fraction = 1.0 / 1.19

        header_left = pos.x0
        header_width = pos.width * time_fraction

        # Place directly above the first chart row.
        header_bottom = pos.y1 + 0.006
        header_height = 0.022

        hax = fig.add_axes([
            header_left,
            header_bottom,
            header_width,
            header_height,
        ])

        hax.set_xlim(
            xnums[0],
            xnums[-1],
        )

        hax.set_ylim(0, 1)

        hax.set_facecolor("none")
        hax.patch.set_alpha(0)

        hax.set_yticks([])

        for spine in hax.spines.values():
            spine.set_visible(False)

        # --------------------------------------------------------
        # DYNAMIC 6-HOUR TIME LABELS
        # --------------------------------------------------------
        #
        # Draw these ourselves instead of using normal x tick
        # labels. This keeps labels centered over their actual
        # forecast times while preventing the first/last labels
        # from hanging outside the usable timeline area.

        hax.set_xticks([])

        first_x = xnums[0]
        last_x = xnums[-1]
        span_x = last_x - first_x

        # Small inset used only when a label falls right against
        # one of the timeline boundaries.
        edge_pad = span_x * 0.018

        label_time = start_local.replace(
            minute=0,
            second=0,
            microsecond=0,
        )

        # Advance to the first 00/06/12/18 local-time boundary
        # at or after the forecast start.
        while label_time.hour not in (0, 6, 12, 18):
            label_time += timedelta(hours=1)

        while label_time <= end_local:

            label_x = mdates.date2num(label_time)

            # Keep the text safely inside the timeline.
            draw_x = min(
                max(label_x, first_x + edge_pad),
                last_x - edge_pad,
            )

            hax.text(
                draw_x,
                0.08,
                label_time.strftime("%-I %p"),
                transform=hax.transData,
                ha="center",
                va="bottom",
                fontsize=7.5,
                color=TEXT,
                clip_on=False,
            )

            label_time += timedelta(hours=6)
        
        header_axes.append(hax)


    # ============================================================
    # DAY-OF-WEEK LABELS FOR EACH COLUMN
    # ============================================================

    represented_days = []

    cursor_date = start_local.date()

    while cursor_date <= end_local.date():
        represented_days.append(cursor_date)
        cursor_date += timedelta(days=1)


    for hax in header_axes:

        for day in represented_days:

            day_start = datetime(
                day.year,
                day.month,
                day.day,
                tzinfo=local_tz,
            )

            day_end = day_start + timedelta(days=1)

            # Only use the portion of this calendar day that actually
            # falls within the 48-hour forecast.
            visible_start = max(
                mdates.date2num(day_start),
                xnums[0],
            )

            visible_end = min(
                mdates.date2num(day_end),
                xnums[-1],
            )

            if visible_end <= visible_start:
                continue

            # Center the weekday label over the portion of the
            # forecast belonging to that calendar day.
            center = (
                visible_start + visible_end
            ) / 2.0

            # Convert that location from the header's data coordinates
            # into overall figure coordinates.
            display_xy = hax.transData.transform(
                (center, 1)
            )

            figure_xy = fig.transFigure.inverted().transform(
                display_xy
            )

            fig.text(
                figure_xy[0],
                hax.get_position().y1 + 0.012,
                day_start.strftime("%a").upper(),
                ha="center",
                va="bottom",
                fontsize=8,
                fontweight="bold",
                color=NAVY,
            )

    # ============================================================
    # SHARED Y LABEL
    # ============================================================

    fig.text(
        0.025,
        0.445,
        "Wave Height (ft)",
        rotation=90,
        ha="center",
        va="center",
        fontsize=11,
        fontweight="bold",
        color=NAVY,
    )

    # ============================================================
    # FOOTER
    # ============================================================

    footer_text = (
        f"{GLWU_MODEL}  •  WAVEWATCH III  •  "
        f"{GLWU_NATIVE_MESH} mesh  •  Output: {GLWU_GRID}  •  "
        f"SWH + MWP + MWD  •  "
        f"Forecast through +{GLWU_STATION_FORECAST_MAX_HOUR}h"
    )

    if cycle_date and cycle_hour:

        try:
            cycle_dt = datetime.strptime(
                cycle_date + cycle_hour,
                "%Y%m%d%H",
            ).replace(tzinfo=timezone.utc)

            cycle_local = cycle_dt.astimezone(local_tz)

            footer_text += (
                f"  \u2022  Model cycle "
                f"{cycle_local:%b %d %-I %p %Z}"
            )

        except Exception:
            pass

    fig.text(
        0.075,
        0.045,
        footer_text,
        ha="left",
        va="center",
        fontsize=8,
        color=MUTED,
    )

    fig.text(
        0.985,
        0.045,
        "NOAA / NCEP GLWU",
        ha="right",
        va="center",
        fontsize=8,
        fontweight="bold",
        color=NAVY,
    )

    # ============================================================
    # SAVE TO PIL IMAGE
    # ============================================================

    buf = io.BytesIO()

    plt.savefig(
        buf,
        format="png",
        dpi=140,
        facecolor=fig.get_facecolor(),
    )

    plt.close(fig)

    buf.seek(0)

    return Image.open(buf).convert("RGB")


def glwu_find_latest_cycle():
    """
    Check today's (and if needed yesterday's) GLWU directory for the
    newest posted cycle of GLWU_GRID. Cycles don't post at a fixed lag
    (some land ~1 min after the hour, others 27+ min late), so this
    scans the actual directory listing rather than assuming a file
    exists for the current hour.
    """
    now = datetime.now(timezone.utc)
    for day_offset in (0, 1):
        day = now - timedelta(days=day_offset)
        date_str = day.strftime("%Y%m%d")
        dir_url = f"{GLWU_BASE_URL}/glwu.{date_str}/"
        try:
            resp = requests.get(dir_url, timeout=30)
            resp.raise_for_status()
            html = resp.text
        except requests.RequestException:
            continue
        pattern = rf'glwu\.{re.escape(GLWU_GRID)}\.t(\d{{2}})z\.grib2(?!\.idx)"'
        hours = sorted(set(re.findall(pattern, html)))
        if hours:
            latest_hour = hours[-1]
            fname = f"glwu.{GLWU_GRID}.t{latest_hour}z.grib2"
            return date_str, latest_hour, f"{dir_url}{fname}"
    raise RuntimeError("Could not find a recent GLWU cycle for this grid.")


def glwu_download(url, dest: Path):
    dest.parent.mkdir(parents=True, exist_ok=True)
    resp = requests.get(url, timeout=120)
    resp.raise_for_status()
    dest.write_bytes(resp.content)
    return dest


_nws_icon_cache = None


def get_nws_icon():
    """Fetch the official NWS seal — cropped from weather.gov's own page
    header banner, not the favicon (that's the NOAA "meatball" instead) —
    once per script run and cache it in memory. Returns None (marker falls
    back to a plain dot) if the fetch ever fails, so a network hiccup here
    can't take down the whole plot."""
    global _nws_icon_cache
    if _nws_icon_cache is not None:
        return _nws_icon_cache
    try:
        resp = requests.get(NWS_LOGO_URL, timeout=15)
        resp.raise_for_status()
        banner = Image.open(io.BytesIO(resp.content))
        badge = banner.crop(NWS_LOGO_CROP_BOX)
        _nws_icon_cache = np.array(badge.convert("RGBA"))
        return _nws_icon_cache
    except Exception as e:
        print(f"  WARNING: could not fetch NWS icon for BTV marker: {e}")
        return None


def recenter_map_horizontally(img, title_height_px=100):
    """The tight-bbox crop centers the OVERALL canvas (map + colorbar +
    labels combined), which isn't the same as centering the map/lake itself
    — the colorbar's asymmetric footprint on the right was measurably
    shifting the lake ~6.5px left of true center. This measures exactly
    where the map's own content sits (the first contiguous non-white block
    below the title, since the colorbar is a separate block further right)
    and pads whichever side is short so the map itself ends up centered,
    rather than fighting matplotlib's internal subplot margins indirectly."""
    arr = np.array(img.convert("RGB"))
    h, w = arr.shape[:2]
    body = arr[title_height_px:, :]
    is_white = np.all(body > 245, axis=2)
    col_has_content = ~np.all(is_white, axis=0)
    content_cols = np.where(col_has_content)[0]
    if len(content_cols) == 0:
        return img

    gaps = np.where(np.diff(content_cols) > 3)[0]
    segments = []
    start = content_cols[0]
    for g in gaps:
        segments.append((start, content_cols[g]))
        start = content_cols[g + 1]
    segments.append((start, content_cols[-1]))

    map_left, map_right = segments[0]  # first block = the map itself
    map_center = (map_left + map_right) / 2

    # Solve for the padding that makes the map's center land exactly on the
    # new canvas's center: pad > 0 goes on the left, pad < 0 (abs value) on
    # the right — see conversation notes for the derivation.
    signed_pad = w - 2 * map_center
    pad = int(round(abs(signed_pad)))
    if pad < 1:
        return img

    canvas = Image.new("RGB", (w + pad, h), (255, 255, 255))
    canvas.paste(img, (pad if signed_pad > 0 else 0, 0))
    return canvas


def glwu_export_champlain_wind_forecast(grib_path: Path, out_path: Path, max_hour: int = 24, stride: int = 4):
    """Export the browser-ready Lake Champlain GLWU surface-wind vectors.

    Use the exact GRIB selectors already proven by glwu_build_animation:
    shortName='u'/'v' and forecastTime=<lead hour>. This avoids relying on
    inconsistent stepRange/endStep metadata in the GLWU GRIB messages.
    """
    grbs = pygrib.open(str(grib_path))
    try:
        u_messages = grbs.select(shortName="u")
        v_messages = grbs.select(shortName="v")
        if not u_messages or not v_messages:
            raise RuntimeError(
                f"GLWU GRIB is missing wind components: u={len(u_messages)}, v={len(v_messages)}"
            )

        u_by_hour = {int(msg.forecastTime): msg for msg in u_messages}
        v_by_hour = {int(msg.forecastTime): msg for msg in v_messages}
        available = sorted(set(u_by_hour) & set(v_by_hour))
        selected_hours = [hour for hour in available if 0 <= hour <= max_hour]
        if not selected_hours:
            raise RuntimeError(
                f"No matching GLWU U/V forecast hours in 0–{max_hour}; "
                f"U hours={sorted(u_by_hour)}, V hours={sorted(v_by_hour)}"
            )

        frames = []
        for hour in selected_hours:
            umsg, vmsg = u_by_hour[hour], v_by_hour[hour]
            uu_raw, lats, lons = umsg.data()
            vv_raw, _, _ = vmsg.data()
            uu = np.ma.asarray(uu_raw, dtype=float)
            vv = np.ma.asarray(vv_raw, dtype=float)
            speed = np.ma.sqrt(uu * uu + vv * vv)
            # Meteorological direction FROM which the wind blows.
            direction = (270.0 - np.degrees(np.ma.arctan2(vv, uu))) % 360.0

            lats = np.asarray(lats, dtype=float)
            lons = np.where(np.asarray(lons, dtype=float) > 180,
                            np.asarray(lons, dtype=float) - 360,
                            np.asarray(lons, dtype=float))
            speed_data = np.ma.asarray(speed)
            direction_data = np.ma.asarray(direction)
            valid = (
                np.isfinite(np.ma.filled(speed_data, np.nan))
                & np.isfinite(np.ma.filled(direction_data, np.nan))
                & ~np.ma.getmaskarray(speed_data)
                & ~np.ma.getmaskarray(direction_data)
                & (lats >= 43.55) & (lats <= 45.05)
                & (lons >= -73.55) & (lons <= -73.05)
            )
            rows, cols = np.where(valid)
            points = []
            step = max(1, int(stride))
            for rr, cc in zip(rows[::step], cols[::step]):
                spd = float(speed_data[rr, cc])
                direc = float(direction_data[rr, cc]) % 360.0
                points.append({
                    "lat": round(float(lats[rr, cc]), 4),
                    "lon": round(float(lons[rr, cc]), 4),
                    "speed_ms": round(spd, 2),
                    "speed_kt": round(spd * 1.94384, 1),
                    "direction": round(direc, 0),
                    "u_ms": round(float(uu[rr, cc]), 2),
                    "v_ms": round(float(vv[rr, cc]), 2),
                })

            valid_date = getattr(umsg, "validDate", None)
            frames.append({
                "forecast_hour": hour,
                "valid_time": valid_date.astimezone(timezone.utc).isoformat() if valid_date else None,
                "points": points,
            })

        total = sum(len(frame["points"]) for frame in frames)
        if len(frames) < 2 or total < 100:
            raise RuntimeError(
                f"GLWU wind export validation failed: frames={len(frames)}, vectors={total}"
            )

        missing_hours = sorted(set(range(0, min(max_hour, max(selected_hours)) + 1)) - set(selected_hours))
        payload = {
            "schema_version": 3,
            "source": "NOAA/NCEP GLWU Lake Champlain 500-m GRIB2",
            "grid": GLWU_GRID,
            "cycle": getattr(u_by_hour[selected_hours[0]], "analDate", None).astimezone(timezone.utc).isoformat()
                     if getattr(u_by_hour[selected_hours[0]], "analDate", None) else None,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "max_forecast_hour": max(selected_hours),
            "forecast_hours_present": selected_hours,
            "forecast_hours_missing": missing_hours,
            "frame_count": len(frames),
            "total_vectors": total,
            "stride": stride,
            "units": {"wind_speed": "kt", "wind_direction": "degrees"},
            "wind_direction_convention": "meteorological direction FROM",
            "spatial_bounds": {"north": 45.05, "south": 43.55, "west": -73.55, "east": -73.05},
            "note": "Surface wind field only. Cloud and snow potential require atmospheric model fields and are not predicted by this wind product.",
            "frames": frames,
        }

        out_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = out_path.with_suffix(out_path.suffix + ".tmp")
        with open(temp_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, separators=(",", ":"))
        temp_path.replace(out_path)

        canonical_path = REPO_OUTPUT_DIR / "champlain_wind_forecast.json"
        canonical_path.parent.mkdir(parents=True, exist_ok=True)
        canonical_tmp = canonical_path.with_suffix(canonical_path.suffix + ".tmp")
        with open(canonical_tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, separators=(",", ":"))
        canonical_tmp.replace(canonical_path)

        print(
            f"  GLWU vector export: cycle={payload['cycle']}, "
            f"hours={selected_hours}, missing={missing_hours}, "
            f"vectors={total}, output={canonical_path}",
            flush=True,
        )
    finally:
        grbs.close()

def glwu_render_frame(swh, u, v, forecast_hour):
    """Render one frame (one forecast hour) as a PIL Image. Converts GRIB2's
    native meters/m-s to feet/knots for display. Uses a fixed color scale
    (GLWU_WAVE_HEIGHT_MAX_FT) rather than a per-run dynamic max, so frames
    are also directly comparable day to day, not just within one animation."""
    wave, lats, lons = swh.data()
    uu, _, _ = u.data()
    vv, _, _ = v.data()
    lons = np.where(lons > 180, lons - 360, lons)
    valid = swh.validDate

    wave_ft = wave * GLWU_M_TO_FT
    uu_kt = uu * GLWU_MS_TO_KT
    vv_kt = vv * GLWU_MS_TO_KT

    # Clip north/south to zoom in on the main lake body (GLWU_LAT_CLIP_*
    # above), then size the figure to actually match the resulting aspect
    # ratio — that's what fills the left/right whitespace, not the clip by
    # itself. The *1.8 leaves a little breathing room rather than a
    # razor-tight fit.
    lon_min, lon_max = lons.min() - 0.05, lons.max() + 0.05
    lat_min = lats.min() + GLWU_LAT_CLIP_SOUTH_DEG - 0.05
    lat_max = lats.max() - GLWU_LAT_CLIP_NORTH_DEG + 0.05
    extent = [lon_min, lon_max, lat_min, lat_max]
    lat_span = lat_max - lat_min
    lon_span = lon_max - lon_min
    # Make the exported animation taller so it fills more of the
    # dashboard's vertical space.  Width scales with the map aspect ratio.
    fig_h = 12.5
    fig_w = max(3.5, fig_h * (lon_span / lat_span) * 1.8)

    fig = plt.figure(figsize=(fig_w, fig_h))
    ax = plt.axes(projection=ccrs.PlateCarree())
    ax.set_extent(extent, crs=ccrs.PlateCarree())

    # Land goes down FIRST as background. Drawing it after the contour
    # (with a higher zorder) paints solid gray over the whole domain,
    # including the water - which is what was hiding the wave data.
    ax.add_feature(cfeature.LAND, facecolor="0.85", zorder=0)
    # cfeature has no built-in COUNTIES constant (unlike STATES/BORDERS) —
    # Natural Earth does have this layer, just accessed via
    # NaturalEarthFeature directly. Dotted + thin + gray so it reads as
    # reference detail without competing with state/border lines.
    counties = cfeature.NaturalEarthFeature("cultural", "admin_2_counties", "10m",
                                              facecolor="none", edgecolor="gray")
    ax.add_feature(counties, linewidth=0.4, linestyle=":", zorder=2)
    ax.add_feature(cfeature.STATES, edgecolor="black", linewidth=0.6, zorder=4)
    ax.add_feature(cfeature.BORDERS, edgecolor="black", linewidth=0.9, zorder=4)
    ax.add_feature(cfeature.COASTLINE, zorder=4, linewidth=0.5)

    wave_masked = np.ma.masked_invalid(wave_ft)
    levels = np.linspace(0, GLWU_WAVE_HEIGHT_MAX_FT, 21)
    cf = ax.contourf(lons, lats, wave_masked, levels=levels, cmap="turbo",
                      extend="max", transform=ccrs.PlateCarree(), zorder=3)
    cb = plt.colorbar(cf, ax=ax, orientation="vertical", pad=0.05, shrink=0.7)
    cb.set_label(f"Significant wave height (ft, fixed 0-{GLWU_WAVE_HEIGHT_MAX_FT:.0f}ft scale)")

    sr, sc = GLWU_BARB_SKIP_ROW, GLWU_BARB_SKIP_COL
    ax.barbs(lons[::sr, ::sc], lats[::sr, ::sc], uu_kt[::sr, ::sc], vv_kt[::sr, ::sc],
              length=5, linewidth=0.6, color="white",
              transform=ccrs.PlateCarree(), zorder=5)

    # BTV marker: NWS seal icon if the fetch succeeds, otherwise a plain
    # dot so the marker+label still show up rather than silently vanishing.
    icon = get_nws_icon()
    if icon is not None:
        imagebox = OffsetImage(icon, zoom=0.35)
        ab = AnnotationBbox(imagebox, (BTV_LON, BTV_LAT), frameon=False,
                             box_alignment=(0.5, 0.5), zorder=6)
        ax.add_artist(ab)
    else:
        ax.plot(BTV_LON, BTV_LAT, marker="o", color="black", markersize=5,
                 transform=ccrs.PlateCarree(), zorder=6)
    ax.text(BTV_LON + 0.025, BTV_LAT, "BTV", fontsize=9, fontweight="bold",
            color="black", transform=ccrs.PlateCarree(), zorder=6,
            va="center", ha="left")

    # PBG marker: vector airplane silhouette (see AIRPLANE_PATH above for
    # why this isn't a Unicode symbol or fetched image).
    ax.plot(PBG_LON, PBG_LAT, marker=AIRPLANE_PATH, markersize=16, color="black",
            transform=ccrs.PlateCarree(), zorder=6)
    # Left-aligned (extends west of the marker) rather than right — PBG sits
    # close enough to the shore that offsetting the label east/right (like
    # BTV's) landed the text over the water instead of on solid ground.
    ax.text(PBG_LON - 0.025, PBG_LAT, "PBG", fontsize=9, fontweight="bold",
            color="black", transform=ccrs.PlateCarree(), zorder=6,
            va="center", ha="right")

    # ============================================================
    # FRAME TITLE / VALID TIME
    # ============================================================
    # Keep the title identical on every animation frame. The second
    # line shows the valid time in both Eastern local time and UTC.
    # No "Analysis" or "+Xh forecast" wording is used.
    local_tz = ZoneInfo("America/New_York")
    valid_local = valid.astimezone(local_tz)

    title_line = "LAKE CHAMPLAIN WAVE HEIGHT AND WIND FORECAST"
    time_line = (
        f"{valid_local.month}/{valid_local.day}/{valid_local:%y} "
        f"{valid_local:%-I %p %Z}  |  "
        f"{valid.month}/{valid.day}/{valid:%y} "
        f"{valid:%-I %p UTC}"
    )

    ax.set_title(
        f"{title_line}\n{time_line}",
        fontsize=15,
        fontweight="bold",
        pad=12,
    )

    buf = io.BytesIO()
    plt.savefig(buf, format="png", dpi=110, bbox_inches="tight")
    plt.close(fig)
    buf.seek(0)
    frame_img = Image.open(buf).convert("RGB")
    frame_img = recenter_map_horizontally(frame_img)

    # Sanity check: confirm the map itself actually rendered, not just the
    # colorbar — added after a run produced a GIF with a real colorbar but a
    # completely blank map area, with no exception anywhere in the log.
    # Restricted to the LEFT portion of the frame to exclude the colorbar,
    # which trivially contains lots of non-white color regardless of
    # whether the map itself drew anything.
    frame_arr = np.array(frame_img)
    map_region = frame_arr[:, :int(frame_img.width * 0.55), :]
    non_white_frac = float(np.mean(np.any(map_region < 240, axis=2)))
    if non_white_frac < 0.05:
        print(f"  WARNING: forecast hour {forecast_hour} frame's map area is "
              f"almost entirely blank ({non_white_frac:.1%} non-white) — the "
              f"map likely failed to render even though no exception was "
              f"raised. matplotlib={matplotlib.__version__}, "
              f"cartopy={cartopy.__version__}")

    return frame_img


def glwu_build_animation(grib_path: Path, out_gif: Path, n_hours: int = GLWU_N_HOURS):
    """
    Build an animated GIF covering the analysis hour plus the next
    (n_hours - 1) forecast hours, all from the single already-downloaded
    GRIB2 (the file already contains a forecast sequence out to 48h, so
    no extra download is needed to get future hours).
    """
    grbs = pygrib.open(str(grib_path))

    frame_msgs = []
    for h in range(n_hours):
        swh = grbs.select(shortName="swh", forecastTime=h)[0]
        u = grbs.select(shortName="u", forecastTime=h)[0]
        v = grbs.select(shortName="v", forecastTime=h)[0]
        frame_msgs.append((h, swh, u, v))

    pil_frames = []
    for frame_index, (h, swh, u, v) in enumerate(frame_msgs):
        pil_frames.append(glwu_render_frame(swh, u, v, h))
        if (frame_index + 1) % 4 == 0 or frame_index == len(frame_msgs) - 1:
            print(f"  GLWU animation: rendered {frame_index + 1}/{len(frame_msgs)} frames", flush=True)
    grbs.close()

    out_gif.parent.mkdir(parents=True, exist_ok=True)
    pil_frames[0].save(
        out_gif,
        save_all=True,
        append_images=pil_frames[1:],
        duration=GLWU_FRAME_DURATION_MS,
        loop=0,  # loop forever
    )


def glwu_publish_to_github(local_path: Path, repo_path: str, mimetype: str):
    """Create or replace a generated GLWU product in this repository.

    Requires GITHUB_TOKEN with Contents: read/write permission for the repo.
    GitHub Actions provides this token when the workflow passes `github.token`;
    Oracle can use a fine-grained token stored in its environment.
    """
    if not GITHUB_TOKEN:
        raise RuntimeError(
            "GITHUB_TOKEN is not set; cannot publish GLWU outputs to GitHub."
        )

    api_url = f"{GITHUB_API_BASE}/repos/{GITHUB_REPOSITORY}/contents/{repo_path}"
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    existing = requests.get(
        api_url, headers=headers, params={"ref": GITHUB_BRANCH}, timeout=30
    )
    if existing.status_code == 200:
        sha = existing.json().get("sha")
    elif existing.status_code == 404:
        sha = None
    else:
        existing.raise_for_status()
        sha = None

    import base64
    with open(local_path, "rb") as handle:
        encoded_content = base64.b64encode(handle.read()).decode("ascii")

    payload = {
        "message": f"Update generated GLWU product: {Path(repo_path).name}",
        "content": encoded_content,
        "branch": GITHUB_BRANCH,
    }
    if sha:
        payload["sha"] = sha

    response = requests.put(api_url, headers=headers, json=payload, timeout=120)
    response.raise_for_status()
    print(f"  Published {local_path} -> {GITHUB_REPOSITORY}/{repo_path} ({mimetype})")


def run_glwu_plot():
    """Pull the latest GLWU cycle and render an animated GIF looping
    through the analysis hour plus the next GLWU_N_HOURS-1 forecast
    hours. Any failure here is caught so it can't break the rest of
    the pipeline (Sheets writes, etc.)."""
    try:
        print("\n=== GLWU wave height + wind barbs (animated loop) ===")
        print(f"  matplotlib={matplotlib.__version__}, cartopy={cartopy.__version__}, "
              f"pygrib={pygrib.__version__ if hasattr(pygrib, '__version__') else 'unknown'}")
        date_str, hour_str, url = glwu_find_latest_cycle()
        print(f"  Latest cycle found: {date_str} t{hour_str}z -> {url}")

        grib_dest = GLWU_DOWNLOAD_DIR / f"glwu.{GLWU_GRID}.{date_str}.t{hour_str}z.grib2"
        if not grib_dest.exists():
            glwu_download(url, grib_dest)
            print(f"  Downloaded to {grib_dest}")
        else:
            print("  Already have this cycle locally, skipping download.")

        # Publish the browser-ready lake wind field before the optional,
        # comparatively expensive GIF render. A plotting failure must not
        # prevent the forecast-hour dashboard from receiving the new GRIB cycle.
        try:
            wind_json = GLWU_OUTPUT_DIR / "champlain_wind_forecast.json"
            glwu_export_champlain_wind_forecast(grib_dest, wind_json, max_hour=24, stride=4)
            glwu_publish_to_github(
                wind_json,
                "outputs/champlain_wind_forecast.json",
                mimetype="application/json",
            )
        except Exception as e:
            print(f"  WARNING: Champlain wind-field export/publish failed: {e}")

        timestamped_gif = GLWU_OUTPUT_DIR / f"glwu_{date_str}_t{hour_str}z.gif"
        latest_gif = GLWU_OUTPUT_DIR / "latest.gif"
        glwu_build_animation(grib_dest, timestamped_gif)
        # Both public filenames represent the same cycle. Render once, then
        # copy the finished GIF; rendering it twice doubled the expensive map work.
        shutil.copy2(timestamped_gif, latest_gif)
        print(f"  Saved {timestamped_gif} and {latest_gif} "
              f"({GLWU_N_HOURS} frames: analysis + {GLWU_N_HOURS - 1}h forecast)")

        # Publish stable filenames to GitHub so the static dashboard can load
        # them directly. Keep the timestamped animation local for diagnostics;
        # only the latest products are committed, avoiding repository growth.
        glwu_publish_to_github(latest_gif, "outputs/glwu_latest.gif", mimetype="image/gif")

        # 8-station vertical forecast chart — reuses the same already-downloaded
        # grib_dest, no extra fetch. Wrapped in its own try/except so a failure
        # here (e.g. a station coordinate landing somewhere unexpected) can't
        # take down the already-working map animation above.
        try:
            station_panel = glwu_render_station_forecast_panel(
                grib_dest,
                cycle_date=date_str,
                cycle_hour=hour_str,
            )
            station_panel_path = GLWU_OUTPUT_DIR / "stations_latest.png"
            station_panel.save(station_panel_path)
            print(f"  Saved {station_panel_path} (8-station forecast, "
                  f"+{GLWU_STATION_FORECAST_MAX_HOUR}h forward)")
            glwu_publish_to_github(
                station_panel_path,
                "outputs/glwu_stations_latest.png",
                mimetype="image/png",
            )

            station_csv_path = GLWU_OUTPUT_DIR / "stations_latest.csv"
            glwu_publish_to_github(
                station_csv_path,
                "outputs/glwu_stations_latest.csv",
                mimetype="text/csv",
            )
        except Exception as e:
            print(f"  WARNING: 8-station forecast panel failed: {e}")

    except Exception as e:
        print(f"  WARNING: GLWU plot step failed: {e}")


# ============================================================
# PARAMETER FUNCTION (unchanged — BUFKIT format is generic
# across models, so this needs no per-model modification)
# ============================================================

def calculate_parameters(sounding):
    results = {}

    sounding = sounding[sounding["DWPC"] > -9000].copy().reset_index(drop=True)

    pressure    = sounding["PRES"].values * units.hPa
    temperature = sounding["TMPC"].values * units.degC
    dewpoint    = sounding["DWPC"].values * units.degC
    heights     = sounding["HGHT"].values * units.meter

    u, v = mpcalc.wind_components(
        sounding["SKNT"].values * units.knots,
        sounding["DRCT"].values * units.degrees,
    )

    sfc_temp = sounding.iloc[0]["TMPC"]
    sfc_hgt  = sounding.iloc[0]["HGHT"]
    sfc_dwpc = sounding.iloc[0]["DWPC"]

    pwat          = precipitable_water(pressure, dewpoint)
    mucape, mucin = most_unstable_cape_cin(pressure, temperature, dewpoint)
    mlcape, mlcin = mixed_layer_cape_cin(pressure, temperature, dewpoint)
    parcel_prof   = mpcalc.parcel_profile(pressure, temperature[0], dewpoint[0])
    sbcape, sbcin = mpcalc.cape_cin(pressure, temperature, dewpoint, parcel_prof)
    dcape         = mpcalc.downdraft_cape(pressure, temperature, dewpoint)[0]

    results["PWAT_MM"]    = round(float(pwat.magnitude), 1)
    results["MUCAPE_JKG"] = round(float(mucape.magnitude), 1)
    results["MLCAPE_JKG"] = round(float(mlcape.magnitude), 1)
    results["MLCIN_JKG"]  = round(float(mlcin.magnitude), 1)
    results["SBCAPE_JKG"] = round(float(sbcape.magnitude), 1)
    results["SBCIN_JKG"]  = round(float(sbcin.magnitude), 1)
    results["DCAPE_JKG"]  = round(float(dcape.magnitude), 1)

    lcl_pressure, _ = mpcalc.lcl(pressure[0], temperature[0], dewpoint[0])
    lcl_idx = np.argmin(np.abs(sounding["PRES"] - lcl_pressure.magnitude))
    results["LCL_M"] = round(float(sounding.iloc[lcl_idx]["HGHT"]), 0)

    idx3 = np.argmin(np.abs(sounding["HGHT"] - (sfc_hgt + 3000)))
    lr03 = (sfc_temp - sounding.iloc[idx3]["TMPC"]) / ((sounding.iloc[idx3]["HGHT"] - sfc_hgt) / 1000)
    results["LR03_CKM"] = round(float(lr03), 2)

    idx700 = np.argmin(np.abs(sounding["PRES"] - 700))
    idx500 = np.argmin(np.abs(sounding["PRES"] - 500))
    lr75 = (
        (sounding.iloc[idx700]["TMPC"] - sounding.iloc[idx500]["TMPC"])
        / ((sounding.iloc[idx500]["HGHT"] - sounding.iloc[idx700]["HGHT"]) / 1000)
    )
    results["LR75_CKM"] = round(float(lr75), 2)

    idx6 = np.argmin(np.abs(sounding["HGHT"] - (sfc_hgt + 6000)))
    bs06 = np.sqrt((u[idx6] - u[0])**2 + (v[idx6] - v[0])**2)
    results["BS06_KT"] = round(float(bs06.to("knots").magnitude), 1)

    rm, lm, mw = mpcalc.bunkers_storm_motion(pressure, u, v, heights)

    _, _, srh_total = mpcalc.storm_relative_helicity(
        heights, u, v, depth=1000 * units.meter,
        storm_u=rm[0], storm_v=rm[1],
    )
    results["SRH01_M2S2"] = round(float(srh_total.magnitude), 1)

    _, _, srh03 = mpcalc.storm_relative_helicity(
        heights, u, v, depth=3000 * units.meter,
        storm_u=rm[0], storm_v=rm[1],
    )
    results["SRH03_M2S2"] = round(float(srh03.magnitude), 1)

    scp = (
        (results["MUCAPE_JKG"] / 1000.0)
        * (results["SRH01_M2S2"] / 50.0)
        * (results["BS06_KT"] / 20.0)
    )
    results["SCP"] = round(scp, 2)

    results["SFC_DWPC"] = round(float(sfc_dwpc), 1)

    idx850 = np.argmin(np.abs(sounding["PRES"] - 850))
    results["DWPC_850"] = round(float(sounding.iloc[idx850]["DWPC"]), 1)

    freezing_level_m = None
    for i in range(len(sounding) - 1):
        t0 = sounding.iloc[i]["TMPC"]
        t1 = sounding.iloc[i + 1]["TMPC"]
        h0 = sounding.iloc[i]["HGHT"]
        h1 = sounding.iloc[i + 1]["HGHT"]
        if t0 >= 0 >= t1:
            frac = t0 / (t0 - t1)
            freezing_level_m = h0 + frac * (h1 - h0)
            break

    if freezing_level_m is not None:
        results["FRZ_LVL_M"] = round(freezing_level_m, 0)
        results["WCD_M"]     = round(freezing_level_m - sfc_hgt, 0)
    else:
        results["FRZ_LVL_M"] = None
        results["WCD_M"]     = None

    try:
        wb_temps = mpcalc.wet_bulb_temperature(pressure, temperature, dewpoint)
        wb_c = wb_temps.to("degC").magnitude
        wbz_m = None
        for i in range(len(sounding) - 1):
            wb0 = wb_c[i]; wb1 = wb_c[i + 1]
            h0  = sounding.iloc[i]["HGHT"]; h1 = sounding.iloc[i + 1]["HGHT"]
            if wb0 >= 0 >= wb1:
                frac  = wb0 / (wb0 - wb1)
                wbz_m = h0 + frac * (h1 - h0)
                break
        results["WBZ_M"] = round(wbz_m, 0) if wbz_m is not None else None
    except Exception:
        results["WBZ_M"] = None

    try:
        li = mpcalc.lifted_index(pressure, temperature, parcel_prof)
        results["LI"] = round(float(li.magnitude), 1)
    except Exception:
        results["LI"] = None

    try:
        rm_spd = np.sqrt(float(rm[0].magnitude)**2 + float(rm[1].magnitude)**2)
        results["RM_SPD_KT"] = round(float((rm_spd * units("m/s")).to("knots").magnitude), 1)
    except Exception:
        results["RM_SPD_KT"] = None

    try:
        idx3km = np.argmin(np.abs(sounding["HGHT"] - (sfc_hgt + 3000)))
        u_03 = float(np.mean(u[:idx3km + 1].magnitude))
        v_03 = float(np.mean(v[:idx3km + 1].magnitude))
        mean_03_spd = np.sqrt(u_03**2 + v_03**2) * units("m/s")
        results["MEAN_WIND_03KM_KT"] = round(float(mean_03_spd.to("knots").magnitude), 1)
    except Exception:
        results["MEAN_WIND_03KM_KT"] = None

    results["WIND_SPD_850_KT"]  = round(float(sounding.iloc[idx850]["SKNT"]), 1)
    results["WIND_DIR_850_DEG"] = round(float(sounding.iloc[idx850]["DRCT"]), 0)
    results["WIND_SPD_500_KT"]  = round(float(sounding.iloc[idx500]["SKNT"]), 1)
    results["WIND_DIR_500_DEG"] = round(float(sounding.iloc[idx500]["DRCT"]), 0)

    cape_pwat = float(mlcape.magnitude) * float(pwat.to("inches").magnitude)
    results["CAPE_PWAT"] = round(cape_pwat, 1)

    if results["WCD_M"] and results["WCD_M"] > 0:
        rrp = (float(mucape.magnitude) * float(pwat.to("mm").magnitude)) / results["WCD_M"]
        results["RRP"] = round(rrp, 3)
    else:
        results["RRP"] = None

    results["SFC_TMPC"]    = round(float(sfc_temp), 1)
    results["SFC_WIND_KT"] = round(float(sounding.iloc[0]["SKNT"]), 1)
    results["T700_TMPC"]   = round(float(sounding.iloc[idx700]["TMPC"]), 1)

    try:
        idx3km_pres = np.argmin(np.abs(sounding["HGHT"] - (sfc_hgt + 3000)))
        pres_03  = pressure[:idx3km_pres + 1]
        temp_03  = temperature[:idx3km_pres + 1]
        dew_03   = dewpoint[:idx3km_pres + 1]
        prof_03  = mpcalc.parcel_profile(pres_03, temp_03[0], dew_03[0])
        llcape, llcin = mpcalc.cape_cin(pres_03, temp_03, dew_03, prof_03)
        results["LLCAPE_JKG"] = round(float(llcape.magnitude), 1)
        results["LLCIN_JKG"]  = round(float(llcin.magnitude), 1)
    except Exception:
        results["LLCAPE_JKG"] = None
        results["LLCIN_JKG"]  = None

    try:
        dgz_top_m    = None
        dgz_bot_m    = None
        dgz_rh_vals  = []

        for i in range(len(sounding) - 1):
            t0   = sounding.iloc[i]["TMPC"]
            t1   = sounding.iloc[i + 1]["TMPC"]
            h0   = sounding.iloc[i]["HGHT"]
            h1   = sounding.iloc[i + 1]["HGHT"]
            td0  = sounding.iloc[i]["DWPC"]

            if t0 >= -12 >= t1 and dgz_top_m is None:
                frac       = (t0 - (-12)) / (t0 - t1)
                dgz_top_m  = h0 + frac * (h1 - h0)

            if t0 >= -18 >= t1 and dgz_bot_m is None:
                frac       = (t0 - (-18)) / (t0 - t1)
                dgz_bot_m  = h0 + frac * (h1 - h0)

            if -18 <= t0 <= -12:
                rh = mpcalc.relative_humidity_from_dewpoint(
                    t0 * units.degC, td0 * units.degC
                )
                dgz_rh_vals.append(float(rh.magnitude) * 100)

        if dgz_top_m is not None and dgz_bot_m is not None:
            results["DGZ_DEPTH_M"]  = round(dgz_bot_m - dgz_top_m, 0)
        else:
            results["DGZ_DEPTH_M"]  = None

        results["DGZ_MEAN_RH_PCT"] = round(float(np.mean(dgz_rh_vals)), 1) if dgz_rh_vals else None

    except Exception:
        results["DGZ_DEPTH_M"]     = None
        results["DGZ_MEAN_RH_PCT"] = None

    try:
        rh850 = mpcalc.relative_humidity_from_dewpoint(
            sounding.iloc[idx850]["TMPC"] * units.degC,
            sounding.iloc[idx850]["DWPC"] * units.degC,
        )
        results["RH850_PCT"] = round(float(rh850.magnitude) * 100, 1)
    except Exception:
        results["RH850_PCT"] = None

    try:
        idx1km = np.argmin(np.abs(sounding["HGHT"] - (sfc_hgt + 1000)))
        bs01   = np.sqrt((u[idx1km] - u[0])**2 + (v[idx1km] - v[0])**2)
        results["BS01_KT"] = round(float(bs01.to("knots").magnitude), 1)
    except Exception:
        results["BS01_KT"] = None

    try:
        bs03 = np.sqrt((u[idx3] - u[0])**2 + (v[idx3] - v[0])**2)
        results["BS03_KT"] = round(float(bs03.to("knots").magnitude), 1)
    except Exception:
        results["BS03_KT"] = None

    try:
        dir_sfc  = float(sounding.iloc[0]["DRCT"])
        dir_850  = float(sounding.iloc[idx850]["DRCT"])
        dir_diff = (dir_850 - dir_sfc + 360) % 360
        if dir_diff > 180:
            dir_diff -= 360
        results["DIR_SHR_SFC_850"] = round(dir_diff, 0)
    except Exception:
        results["DIR_SHR_SFC_850"] = None

    try:
        sbcape_val = float(sbcape.magnitude)
        sbcin_val  = abs(float(sbcin.magnitude))
        bs01_val   = results["BS01_KT"] if results["BS01_KT"] is not None else 0.0

        if sfc_temp <= -4.0:
            t_factor = 1.0
        elif sfc_temp < 0.0:
            t_factor = max(0.0, (0.0 - sfc_temp) / 4.0)
        else:
            t_factor = 0.0

        cin_term = max(0.0, (2000.0 - sbcin_val) / 2000.0)
        ssp = (sbcape_val / 100.0) * (bs01_val / 10.0) * cin_term * t_factor
        results["SSP"] = round(ssp, 2)

    except Exception:
        results["SSP"] = None

    return results


# ============================================================
# SITES
# ============================================================

sites = ["kbtv", "kpbg", "kmss", "kslk", "rut", "kmpv", "1v4", "kefk"]

# ============================================================
# GLWU WAVE + WIND PLOT  (standalone, not site/model-dependent)
# ============================================================

run_glwu_plot()

# ============================================================
# PRE-FETCH GRIDDED / STATION DATA  (once for all sites — not
# model-dependent, so no need to repeat per model)
# ============================================================

print("Fetching Open-Meteo soil moisture …")
sm_data = fetch_open_meteo_soil_moisture(SITE_COORDS)

print("Fetching RFC Flash Flood Guidance …")
ffg_data = fetch_ffg(SITE_COORDS)

print("Fetching NCEI rainfall totals …")
precip_data = fetch_rainfall_totals(SITE_GHCND)

# ============================================================
# SOUNDING LOOP  (now over MODELS x sites)
# ============================================================

# Fetch BUFKIT files concurrently and use HTTP validators so unchanged
# model/site files return 304 Not Modified without retransmitting the BUFKIT.
# Compressed raw files + validator metadata live under outputs/ and persist
# through the workflow's existing generated-output commit.
BUFKIT_CACHE_DIR = REPO_OUTPUT_DIR / "bufkit_cache"
BUFKIT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
BUFKIT_MANIFEST_PATH = REPO_OUTPUT_DIR / "bufkit_cache_manifest.json"
try:
    with BUFKIT_MANIFEST_PATH.open("r", encoding="utf-8") as handle:
        bufkit_cache_manifest = json.load(handle)
    if not isinstance(bufkit_cache_manifest, dict):
        bufkit_cache_manifest = {}
except (FileNotFoundError, json.JSONDecodeError, OSError):
    bufkit_cache_manifest = {}

def fetch_bufkit_payload(model, site):
    if model == "gfs":
        url = f"https://meteor.geol.iastate.edu/data/bufkit/gfsm/gfs3_{site}.buf"
    else:
        url = f"https://metfs1.agron.iastate.edu/data/bufkit/{model}/{model}_{site}.buf"

    cache_key = f"{model.lower()}_{site.lower()}"
    cache_path = BUFKIT_CACHE_DIR / f"{cache_key}.buf.gz"
    cached_meta = bufkit_cache_manifest.get(cache_key, {})
    cached_payload = None
    if cache_path.exists():
        try:
            with gzip.open(cache_path, "rt", encoding="utf-8", errors="replace") as handle:
                cached_payload = handle.read()
        except (OSError, EOFError):
            cached_payload = None

    headers = {}
    if cached_payload is not None:
        if cached_meta.get("etag"):
            headers["If-None-Match"] = cached_meta["etag"]
        if cached_meta.get("last_modified"):
            headers["If-Modified-Since"] = cached_meta["last_modified"]

    try:
        response = requests.get(url, headers=headers, timeout=(8, 20))
        if response.status_code == 304:
            if cached_payload is None:
                raise ValueError("server returned 304 but no valid local BUFKIT cache exists")
            return model, site, cached_payload, "unchanged"

        response.raise_for_status()
        payload = response.text
        if not payload.strip():
            raise ValueError("empty BUFKIT response")

        digest = hashlib.sha256(response.content).hexdigest()
        previous_digest = cached_meta.get("sha256")
        changed = digest != previous_digest or cached_payload is None
        if changed:
            with gzip.open(cache_path, "wt", encoding="utf-8") as handle:
                handle.write(payload)

        bufkit_cache_manifest[cache_key] = {
            "etag": response.headers.get("ETag") or cached_meta.get("etag"),
            "last_modified": response.headers.get("Last-Modified") or cached_meta.get("last_modified"),
            "sha256": digest,
            "bytes": len(response.content),
            "checked_utc": datetime.now(timezone.utc).isoformat(),
        }
        return model, site, payload, "updated" if changed else "same-content"
    except Exception as exc:
        # On a transient upstream outage, use the last known-good BUFKIT file
        # so the dashboard can still produce a coherent run. The initialization
        # time remains visible in the parsed data; it is not relabeled as fresh.
        if cached_payload is not None:
            return model, site, cached_payload, f"cache-fallback ({exc})"
        return model, site, None, str(exc)

bufkit_payloads = {}
bufkit_status_counts = {}
bufkit_jobs = [(model, site) for model in MODELS for site in sites]
print(f"Checking {len(bufkit_jobs)} BUFKIT model/site files (8 concurrent workers)...", flush=True)
with ThreadPoolExecutor(max_workers=8) as executor:
    for model, site, payload, status in executor.map(
        lambda item: fetch_bufkit_payload(*item), bufkit_jobs
    ):
        status_label = status.split(" (", 1)[0] if status else "failed"
        bufkit_status_counts[status_label] = bufkit_status_counts.get(status_label, 0) + 1
        if payload is None:
            print(f"  WARNING: {model.upper()} {site.upper()} fetch failed: {status}", flush=True)
        else:
            bufkit_payloads[(model, site)] = payload
            print(f"  {model.upper()} {site.upper()}: {status}; {len(payload):,} chars", flush=True)

with BUFKIT_MANIFEST_PATH.open("w", encoding="utf-8") as handle:
    json.dump(bufkit_cache_manifest, handle, indent=2, sort_keys=True)

print(f"BUFKIT retrieval complete: {len(bufkit_payloads)}/{len(bufkit_jobs)} files available; "
      f"status counts={bufkit_status_counts}; cache metadata saved to {BUFKIT_MANIFEST_PATH}.", flush=True)

all_forecast_results = []
all_current_results  = []

for model in MODELS:
    print(f"\n=== MODEL: {model.upper()} ===")

    for site in sites:
        print(f"Processing {model.upper()} {site.upper()}")

        payload = bufkit_payloads.get((model, site))
        if payload is None:
            continue

        lines = payload.splitlines()

        # BUFKIT files do not always place the initialization TIME record
        # within the first 50 lines (notably the GFS MOS feed). Search the
        # complete file, then fall back to a date-stamped STIM record.
        rap_run = None
        for line in lines:
            if "TIME =" in line:
                match = re.search(r"\b\d{6}/\d{4}\b", line.split("TIME =", 1)[1])
                if match:
                    rap_run = match.group(0)
                    break

        stim_locations = [i for i, line in enumerate(lines) if line.strip().startswith("STIM =")]
        if rap_run is None and stim_locations:
            stim_line = lines[stim_locations[0]]
            match = re.search(r"\b\d{6}/\d{4}\b", stim_line.split("STIM =", 1)[1])
            if match:
                rap_run = match.group(0)
        if rap_run is None:
            print(f"  WARNING: could not identify model initialization time for {model.upper()} {site.upper()}")
        print(f"  Found {len(stim_locations)} forecast hours")

        winter_forecast_profiles = []

        model_max_hours = MODEL_MAX_FORECAST_HOURS.get(model, MAX_FORECAST_HOURS)
        # GFS-MOS has a valid final forecast block extending to EOF; the
        # other BUFKIT feeds retain the existing sentinel-block convention.
        n_hours = len(stim_locations) if model == "gfs" else len(stim_locations) - 1
        if n_hours > model_max_hours:
            n_hours = model_max_hours

        for hour in range(n_hours):
            start = stim_locations[hour]
            end = stim_locations[hour + 1] if hour + 1 < len(stim_locations) else len(lines)
            block = lines[start:end]

            valid_time = None
            for line in block:
                if "TIME =" in line:
                    match = re.search(r"\b\d{6}/\d{4}\b", line.split("TIME =", 1)[1])
                    if match:
                        valid_time = match.group(0)
                        break
            if valid_time is None:
                stim_match = re.search(r"\b\d{6}/\d{4}\b", block[0])
                if stim_match:
                    valid_time = stim_match.group(0)

            header_idx = None
            for i, line in enumerate(block):
                if line.strip().startswith("PRES TMPC"):
                    header_idx = i
                    break

            if header_idx is None:
                continue

            if model == "gfs":
                # The IEM GFS-MOS feed uses a distinct layout: eight
                # meteorological values on one line, followed by height (m)
                # on its own line. "HGHT" may also appear as a second header.
                # Do not flatten these records into the 10-column layout used
                # by RAP/HRRR/RRFS; doing so shifts every level's values.
                data = []
                pending_fields = None
                for raw_line in block[header_idx + 1:]:
                    parts = raw_line.split()
                    if not parts:
                        continue
                    try:
                        values = [float(value) for value in parts]
                    except ValueError:
                        continue

                    if len(values) == 8:
                        pending_fields = values
                    elif len(values) == 1 and pending_fields is not None:
                        data.append(pending_fields + [values[0]])
                        pending_fields = None

                if not data:
                    print(f"  GFS FORMAT DIAGNOSTIC {site.upper()} FH{hour}: no 8-field/height record pairs")
                    continue

                sounding = pd.DataFrame(
                    data,
                    columns=["PRES", "TMPC", "TMWC", "DWPC", "THTE", "DRCT", "SKNT", "OMEG", "HGHT"],
                )
                # GFS-MOS does not provide cloud fraction. Normalize its
                # -9999 missing-value sentinels, remove upper-atmosphere
                # levels, and retain only levels usable by the common
                # thermodynamic + wind diagnostics.
                sounding["CFRL"] = np.nan
                sounding = sounding.replace([np.inf, -np.inf], np.nan)
                sounding = sounding.mask(sounding <= -9990)
                sounding = sounding[sounding["PRES"] >= 100].copy()
                sounding = sounding.dropna(
                    subset=["PRES", "TMPC", "TMWC", "DWPC", "HGHT", "DRCT", "SKNT"]
                ).reset_index(drop=True)

                profile_ok, profile_reason = validate_winter_profile(sounding)
                if not profile_ok:
                    print(
                        f"  GFS FORMAT DIAGNOSTIC {site.upper()} FH{hour}: "
                        f"{profile_reason}; usable_levels={len(sounding)}; "
                        f"header={block[header_idx].strip()!r}"
                    )
                    if hour == 0:
                        sample = block[header_idx + 1:header_idx + 13]
                        for sample_line in sample:
                            print(f"    GFS RAW: {sample_line!r}")
                    continue
            else:
                # RAP/HRRR/RRFS use the standard 10-field profile layout.
                numeric_values = []
                started_values = False
                for raw_line in block[header_idx + 1:]:
                    parts = raw_line.split()
                    if not parts:
                        continue
                    try:
                        values = [float(value) for value in parts]
                    except ValueError:
                        if started_values:
                            break
                        continue
                    numeric_values.extend(values)
                    started_values = True

                data = []
                for offset in range(0, len(numeric_values) - 9, 10):
                    data.append(numeric_values[offset:offset + 10])

                if not data:
                    continue

                sounding = pd.DataFrame(
                    data,
                    columns=["PRES", "TMPC", "TMWC", "DWPC", "THTE", "DRCT", "SKNT", "OMEG", "CFRL", "HGHT"],
                )

            # Preserve the complete vertical profile for the four-run winter archive.
            winter_forecast_profiles.append({
                "forecast_hour": hour,
                "valid_time": valid_time,
                "sounding": sounding.copy(),
            })

            if model == "rap" and site == "kbtv" and hour == 0:
                try:
                    export_wind_profile_json(sounding, model, site, rap_run, valid_time)
                except Exception as e:
                    print(f"  WARNING: wind profile export failed for {model.upper()} {site.upper()}: {e}")
            
            try:
                params = calculate_parameters(sounding)
                params["MODEL"]      = model.upper()
                params["SITE"]       = site.upper()
                params["FHOUR"]      = hour
                params["VALID_TIME"] = valid_time

                site_key = site.upper()

                sm = sm_data.get(site_key, {})
                params["SM_SURFACE_PCT"]  = sm.get("SM_SURFACE_PCT")
                params["SM_ROOTZONE_PCT"] = sm.get("SM_ROOTZONE_PCT")
                params["SM_VALID_UTC"]    = sm.get("SM_VALID_UTC")

                ffg = ffg_data.get(site_key, {})
                params["FFG_01HR_IN"] = ffg.get("FFG_01HR_IN")
                params["FFG_03HR_IN"] = ffg.get("FFG_03HR_IN")
                params["FFG_06HR_IN"] = ffg.get("FFG_06HR_IN")
                params["FFG_12HR_IN"] = ffg.get("FFG_12HR_IN")

                pr = precip_data.get(site_key, {})
                params["PRECIP_24HR_IN"] = pr.get("PRECIP_24HR_IN")
                params["PRECIP_72HR_IN"] = pr.get("PRECIP_72HR_IN")
                params["PRECIP_7DAY_IN"] = pr.get("PRECIP_7DAY_IN")

                all_forecast_results.append(params)

                if hour == 0:
                    current = params.copy()
                    current["RUN"] = rap_run
                    all_current_results.append(current)

            except Exception as e:
                print(f"  {model.upper()} {site.upper()} Hour {hour} failed: {e}")

        # Archive once per model/site after all forecast hours have been parsed.
        try:
            archive_winter_sounding_run(model, site, rap_run, winter_forecast_profiles)
        except Exception as e:
            print(f"  WARNING: winter sounding archive failed for {model.upper()} {site.upper()}: {e}")

# ============================================================
# SNOWFLAKE LAB — BUFKIT crystal-growth / SLR diagnostics
# ============================================================
try:
    build_snowflake_lab_json(
        WINTER_SOUNDING_DIR,
        REPO_OUTPUT_DIR / "snowflake_lab.json",
    )
except Exception as e:
    print(f"  WARNING: Snowflake Lab diagnostics/export failed: {e}", flush=True)

# ============================================================
# BUILD DATAFRAMES
# ============================================================

forecast_df = pd.DataFrame(all_forecast_results)
if forecast_df.empty or "VALID_TIME" not in forecast_df.columns:
    raise RuntimeError(
        "No usable BUFKIT forecast profiles were retrieved from any model/site. "
        "Google Sheets were not modified; existing data has been preserved. "
        "Check BUFKIT upstream connectivity and the fetch diagnostics above."
    )
forecast_df["DISPLAY_TIME"] = forecast_df["VALID_TIME"].str[-4:].str[:2] + "Z"

# put MODEL/SITE/FHOUR first for readability
lead_cols = [c for c in ["MODEL", "SITE", "FHOUR", "VALID_TIME", "DISPLAY_TIME"] if c in forecast_df.columns]
other_cols = [c for c in forecast_df.columns if c not in lead_cols]
forecast_df = forecast_df[lead_cols + other_cols]

current_df = pd.DataFrame(all_current_results)
lead_cols_cur = [c for c in ["MODEL", "SITE", "RUN", "VALID_TIME"] if c in current_df.columns]
other_cols_cur = [c for c in current_df.columns if c not in lead_cols_cur]
current_df = current_df[lead_cols_cur + other_cols_cur]

forecast_df = forecast_df.replace({np.nan: None})
current_df = current_df.replace({np.nan: None})
print(f"\nForecast rows : {len(forecast_df)}")
print(f"Current rows  : {len(current_df)}")

# ============================================================
# WRITE TO GOOGLE SHEETS  (same two tabs, now MODEL-tagged)
# ============================================================

spreadsheet = gc.open_by_key("11FjM4i1s0SpOE5y5_nPDRzLEsoAPA62keyS06a0G3Fo")

forecast_sheet = spreadsheet.worksheet("Forecast")
current_sheet = spreadsheet.worksheet("Current")

# Never replace a previously populated tab with an empty/partial result.
if forecast_df.empty or current_df.empty:
    raise RuntimeError(
        f"Refusing to publish incomplete BUFKIT output: "
        f"forecast_rows={len(forecast_df)}, current_rows={len(current_df)}. "
        "Existing Google Sheets data has been preserved."
    )

forecast_sheet.clear()
forecast_sheet.update(
    [forecast_df.columns.tolist()] + forecast_df.values.tolist()
)
print("Forecast sheet updated successfully")

current_sheet.clear()
current_sheet.update(
    [current_df.columns.tolist()] + current_df.values.tolist()
)
print("Current sheet updated successfully")

# ============================================================
# MOUNT MANSFIELD OBSERVED SLOPE SOUNDING + DIAGNOSTICS
# ============================================================
# Run the maintained sounding module as part of this single dashboard
# pipeline. Keeping its implementation in tempprofile.py avoids duplicating
# thousands of lines, while this orchestrator guarantees one output publisher.
print("\n=== MOUNT MANSFIELD SOUNDING / DIAGNOSTICS ===", flush=True)
_sounding_success = False
for _attempt in range(1, 3):
    print(f"Mount Mansfield generation attempt {_attempt}/2", flush=True)
    try:
        subprocess.run([sys.executable, "tempprofile.py"], check=True)
        _sounding_success = True
        break
    except subprocess.CalledProcessError as _exc:
        print(f"WARNING: Mount Mansfield generation attempt {_attempt} failed: {_exc}", flush=True)
        if _attempt < 2:
            import time
            time.sleep(10)
if not _sounding_success:
    raise RuntimeError("Mount Mansfield sounding/diagnostics failed after two attempts")
print("Mount Mansfield sounding and diagnostics completed successfully.", flush=True)
