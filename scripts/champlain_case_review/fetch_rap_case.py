#!/usr/bin/env python3
"""One-time Lake Champlain case-review RAP profile extraction.

Fixed scope: 2026-12-29 18Z through 2026-12-30 06Z, hourly RAP CONUS 13-km
analysis cycles (f00 only). No scheduler, no rolling archive, no operational use.
"""
from __future__ import annotations
import json, math, os
from datetime import datetime, timezone, timedelta
from pathlib import Path

from herbie import Herbie
import numpy as np
import xarray as xr

OUT = Path("archive/champlain/2026-12-29_30/rap")
OUT.mkdir(parents=True, exist_ok=True)

SITES = {
    "Northern Lake": (44.98, -73.36),
    "Central Lake": (44.55, -73.33),
    "Burlington": (44.4759, -73.2121),
    "Southern Lake": (44.05, -73.42),
    "South Lake": (43.55, -73.40),
}
# Herbie currently validates dates against a timezone-naive UTC timestamp.
# Keep model-cycle inputs naive UTC; serialize all output explicitly as UTC (Z).
START = datetime(2026, 12, 29, 18)
END = datetime(2026, 12, 30, 6)
# Isobaric levels (hPa) useful for the lake-effect environment.
LEVELS = [1000, 975, 950, 925, 900, 875, 850, 825, 800, 775, 750,
          725, 700, 675, 650, 625, 600, 575, 550, 525, 500, 475, 450, 400]

def scalar(ds, candidates, level, iy, ix):
    for name in candidates:
        if name not in ds:
            continue
        da = ds[name]
        levdim = next((d for d in da.dims if "isobaric" in d.lower()), None)
        try:
            if levdim:
                levs = np.asarray(da[levdim].values, dtype=float)
                k = int(np.nanargmin(np.abs(levs - level)))
                val = float(da.isel({levdim:k, "y":iy, "x":ix}).values)
            else:
                val = float(da.isel(y=iy, x=ix).values)
            if math.isfinite(val) and abs(val) < 1e10:
                return val
        except Exception:
            continue
    return None

def nearest_grid(ds, lat, lon):
    lats = ds["latitude"].values
    lons = ds["longitude"].values
    # RAP longitude may be 0..360.
    target_lon = lon % 360
    dist = (lats-lat)**2 * math.cos(math.radians(lat))**2 + (((lons-target_lon+180)%360)-180)**2
    iy, ix = np.unravel_index(np.nanargmin(dist), dist.shape)
    return int(iy), int(ix), float(lats[iy,ix]), float(((lons[iy,ix]+180)%360)-180)

def main():
    cycles=[]
    t=START
    while t <= END:
        stamp=t.strftime("%Y%m%d_%H")
        print(f"Retrieving RAP analysis {t.isoformat()}", flush=True)
        h=Herbie(t, model="rap", product="awp130pgrb", fxx=0, priority=["aws","nomads"])
        # Read all isobaric analysis fields required for a complete point sounding.
        decoded=h.xarray(":TMP:|:DPT:|:RH:|:UGRD:|:VGRD:|:HGT:")
        # Herbie/cfgrib can return one Dataset per GRIB hypercube rather than
        # a single Dataset. Keep pressure-level groups and merge them by coords.
        if decoded is None:
            raise RuntimeError(f"No RAP fields decoded for {t.isoformat()}")
        if isinstance(decoded, list):
            parts=[part for part in decoded
                   if any("isobaric" in d.lower() for d in part.dims)]
            if not parts:
                raise RuntimeError(f"No isobaric fields decoded for {t.isoformat()}")
            ds=xr.merge(parts, compat="override", join="outer", combine_attrs="drop_conflicts")
        else:
            ds=decoded
        if not any("isobaric" in d.lower() for d in ds.dims):
            raise RuntimeError(f"No isobaric fields decoded for {t.isoformat()}")
        levels_dim=next(d for d in ds.dims if "isobaric" in d.lower())
        available=sorted(float(x) for x in ds[levels_dim].values)
        profiles={}
        for name,(lat,lon) in SITES.items():
            iy,ix,glat,glon=nearest_grid(ds,lat,lon)
            profile=[]
            for p in LEVELS:
                if not available or min(abs(x-p) for x in available)>1.1:
                    continue
                row={"pressure_hpa":p}
                for key,cands in {
                    "temperature_k":["t"], "dewpoint_k":["dpt"],
                    "relative_humidity_pct":["r"], "u_wind_ms":["u"],
                    "v_wind_ms":["v"], "height_m":["gh","z"]
                }.items():
                    row[key]=scalar(ds,cands,p,iy,ix)
                if any(v is not None for k,v in row.items() if k!="pressure_hpa"):
                    profile.append(row)
            profiles[name]={"requested_lat":lat,"requested_lon":lon,
                            "grid_lat":round(glat,4),"grid_lon":round(glon,4),
                            "grid_y":iy,"grid_x":ix,"levels":profile}
        cycles.append({"cycle":t.strftime("%Y-%m-%dT%H:%M:%SZ"),
                       "valid_time":t.strftime("%Y-%m-%dT%H:%M:%SZ"),
                       "model":"RAP","product":"awp130pgrb","forecast_hour":0,
                       "source_url":str(getattr(h,"grib",None) or getattr(h,"grib_source",None) or ""),
                       "sites":profiles})
        ds.close()
        t += timedelta(hours=1)
    payload={
      "schema_version":1,"case_id":"champlain_2026-12-29_30",
      "title":"Lake Champlain case review — December 29–30, 2026",
      "scope":{"start":"2026-12-29T18:00:00Z","end":"2026-12-30T06:00:00Z",
               "interval_hours":1,"cycles_expected":13,"forecast_hour":0},
      "source":"NOAA/NCEP RAP CONUS 13-km pressure-level analysis",
      "generated_at":datetime.now(timezone.utc).isoformat(),
      "notes":["Case-review dataset only; not an operational archive.",
               "Each file represents an hourly RAP f00 analysis valid at the listed UTC time.",
               "Profiles are nearest-gridpoint samples, not lake-scale resolved observations.",
               "Temperature/dewpoint are K, winds m s-1, height m, RH percent."],
      "cycles":cycles
    }
    target=OUT/"rap_case_review.json"
    target.write_text(json.dumps(payload,separators=(",",":")),encoding="utf-8")
    print(f"Wrote {target} with {len(cycles)} cycles",flush=True)

if __name__=="__main__":
    main()
