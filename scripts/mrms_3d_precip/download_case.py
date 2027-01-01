#!/usr/bin/env python3
"""Download and subset 72-hourly MRMS MultiSensor QPE 01H Pass2 GRIB2 data.

The end time is exclusive. Example:
  python scripts/mrms_3d_precip/download_case.py \
    --start 2026-12-28T00:00:00Z --end 2026-12-31T00:00:00Z
"""
from __future__ import annotations

import argparse
import gzip
import json
import logging
import re
import shutil
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable
from urllib.parse import urljoin

import geopandas as gpd
import numpy as np
import requests
import shapely
import xarray as xr

PRODUCT = "MultiSensor_QPE_01H_Pass2"
ARCHIVE_ROOT = "https://mtarchive.geol.iastate.edu"
COUNTIES = {
    "50": {
        "Addison", "Bennington", "Caledonia", "Chittenden", "Essex",
        "Franklin", "Grand Isle", "Lamoille", "Orange", "Orleans",
        "Rutland", "Washington", "Windham", "Windsor",
    },
    "36": {"Clinton", "Essex", "Franklin", "St. Lawrence"},
}
LOG = logging.getLogger("mrms_case")


def parse_utc(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError(f"Timestamp must include timezone: {value}")
    return dt.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


def hourly_times(start: datetime, end: datetime) -> list[datetime]:
    if end <= start:
        raise ValueError("End time must be after start time.")
    seconds = (end - start).total_seconds()
    if seconds % 3600:
        raise ValueError("Start/end must define an exact whole-hour interval.")
    return [start + timedelta(hours=i) for i in range(int(seconds // 3600))]


def archive_directory(valid_time: datetime) -> str:
    day = valid_time.strftime("%Y/%m/%d")
    return f"{ARCHIVE_ROOT}/{day}/mrms/ncep/{PRODUCT}/"


def find_archive_file(session: requests.Session, valid_time: datetime) -> str:
    """Resolve the archive's actual filename from its directory index."""
    directory = archive_directory(valid_time)
    response = session.get(directory, timeout=(20, 60))
    response.raise_for_status()
    stamp = valid_time.strftime("%Y%m%d-%H0000")
    links = re.findall(r"href=[\"']([^\"'?#]+)", response.text, flags=re.IGNORECASE)
    candidates = []
    for link in links:
        name = link.rsplit("/", 1)[-1]
        lower = name.lower()
        if PRODUCT.lower() in lower and stamp in name and (
            lower.endswith(".grib2.gz") or lower.endswith(".grib2")
            or lower.endswith(".grb2.gz") or lower.endswith(".grb2")
        ):
            candidates.append(urljoin(directory, link))
    if not candidates:
        product_files = [link.rsplit("/", 1)[-1] for link in links if PRODUCT.lower() in link.lower()]
        raise FileNotFoundError(
            f"No {PRODUCT} archive file for {stamp} in {directory}. "
            f"Matching product entries seen: {product_files[:8]}"
        )
    candidates.sort(key=lambda url: (not url.lower().endswith(".gz"), url))
    return candidates[0]


def download_file(session: requests.Session, valid_time: datetime, raw_dir: Path) -> dict:
    url = find_archive_file(session, valid_time)
    target = raw_dir / url.rsplit("/", 1)[-1]
    if target.exists() and target.stat().st_size > 0:
        return {"valid_time": valid_time.isoformat(), "file": target.name,
                "url": url, "status": "cached", "bytes": target.stat().st_size}
    last_error = None
    for attempt in range(1, 5):
        try:
            response = session.get(url, timeout=(20, 120))
            response.raise_for_status()
            target.write_bytes(response.content)
            if target.stat().st_size < 100:
                target.unlink(missing_ok=True)
                raise IOError("Downloaded file is unexpectedly small.")
            return {"valid_time": valid_time.isoformat(), "file": target.name,
                    "url": url, "status": "downloaded", "bytes": target.stat().st_size}
        except Exception as exc:
            last_error = exc
            if attempt < 4:
                time.sleep(attempt * 3)
    raise RuntimeError(f"Failed to download {url}: {last_error}")

def county_mask(lat: np.ndarray, lon: np.ndarray, work: Path) -> tuple[np.ndarray, list[str]]:
    """Build an exact county polygon mask for all VT counties + four northern NY counties."""
    work.mkdir(parents=True, exist_ok=True)
    shapes = []
    selected_names: list[str] = []
    session = requests.Session()
    session.headers.update({"User-Agent": "NWS-BTV-MRMS-Case-Review/1.0"})
    # Census publishes the 2024 county layer as one national archive,
    # not separate state archives in this directory.
    zip_path = work / "tl_2024_us_county.zip"
    if not zip_path.exists():
        url = "https://www2.census.gov/geo/tiger/TIGER2024/COUNTY/tl_2024_us_county.zip"
        response = session.get(url, timeout=(30, 300))
        response.raise_for_status()
        zip_path.write_bytes(response.content)
    extract_dir = work / "tiger_us_county"
    shp = list(extract_dir.rglob("tl_2024_us_county.shp")) if extract_dir.exists() else []
    if not shp:
        extract_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path) as archive:
            archive.extractall(extract_dir)
        shp = list(extract_dir.rglob("tl_2024_us_county.shp"))
    if not shp:
        raise RuntimeError(f"No national county shapefile found in {zip_path}")
    frame = gpd.read_file(shp[0])
    for statefp, expected in COUNTIES.items():
        chosen = frame[(frame["STATEFP"] == statefp) & frame["NAME"].isin(expected)]
        found = set(chosen["NAME"].tolist())
        if found != expected:
            raise RuntimeError(f"County boundary mismatch for state {statefp}: missing {sorted(expected-found)}")
        shapes.extend(chosen.geometry.tolist())
        selected_names.extend(f"{statefp}:{name}" for name in sorted(found))

    # MRMS longitude coordinates can be represented in either -180..180 or 0..360.
    lon_norm = np.where(lon > 180.0, lon - 360.0, lon)
    union = shapely.union_all(shapes)
    mask = shapely.intersects_xy(union, lon_norm, lat)
    return np.asarray(mask, dtype=bool), selected_names


def decode_grib(path: Path) -> tuple[np.ndarray, np.ndarray, np.ndarray, str, str]:
    """Return 2-D QPE, latitude, longitude, units and GRIB variable name."""
    # GRIB files are kept gzip-compressed in raw/. Decode to a temporary GRIB2 file.
    temp = path.with_suffix("") if path.suffix == ".gz" else path.with_name(path.name + ".decode")
    with path.open("rb") as probe:
        is_gzip = probe.read(2) == bytes.fromhex("1f8b")
    opener = gzip.open if is_gzip else open
    with opener(path, "rb") as src, temp.open("wb") as dst:
        shutil.copyfileobj(src, dst)
    try:
        with xr.open_dataset(temp, engine="cfgrib",
                             backend_kwargs={"indexpath": "", "errors": "raise"}) as ds:
            data_vars = list(ds.data_vars)
            if not data_vars:
                raise RuntimeError(f"No data variables found in {path.name}")
            variable = data_vars[0]
            da = ds[variable].squeeze(drop=True)
            values = np.asarray(da.values, dtype=np.float32)
            lat = np.asarray(ds["latitude"].values, dtype=np.float32)
            lon = np.asarray(ds["longitude"].values, dtype=np.float32)
            units = str(da.attrs.get("units", "unknown"))
            if values.ndim != 2:
                raise RuntimeError(f"Expected a 2-D QPE field; found {values.shape}")
            # cfgrib exposes regular-grid coordinates as 1-D axes. Expand them
            # in the same row/column order as the 2-D data field.
            if lat.ndim == 1 and lon.ndim == 1:
                if (lat.size, lon.size) != values.shape:
                    raise RuntimeError(
                        f"Coordinate axes do not match QPE grid: values={values.shape}, "
                        f"latitude={lat.shape}, longitude={lon.shape}"
                    )
                lon, lat = np.meshgrid(lon, lat)
            elif lat.shape != values.shape or lon.shape != values.shape:
                raise RuntimeError(
                    f"Unexpected GRIB grid shapes: values={values.shape}, lat={lat.shape}, lon={lon.shape}"
                )
            return values, lat, lon, units, variable
    finally:
        temp.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default="2026-12-28T00:00:00Z")
    parser.add_argument("--end", default="2026-12-31T00:00:00Z",
                        help="Exclusive end time; 00Z on Dec 31 closes the Dec 28-30 72-hour period.")
    parser.add_argument("--output", default="mrms_3d_case")
    args = parser.parse_args()

    start, end = parse_utc(args.start), parse_utc(args.end)
    times = hourly_times(start, end)
    if len(times) != 72:
        LOG.warning("Requested %d hourly files (not 72).", len(times))

    root = Path(args.output)
    raw_dir = root / "raw_grib2"
    processed_dir = root / "processed"
    work_dir = root / "boundary_cache"
    raw_dir.mkdir(parents=True, exist_ok=True)
    processed_dir.mkdir(parents=True, exist_ok=True)

    session = requests.Session()
    session.headers.update({"User-Agent": "NWS-BTV-MRMS-Case-Review/1.0"})
    downloads = []
    for index, valid_time in enumerate(times, start=1):
        stamp = valid_time.strftime("%Y%m%d-%H0000")
        result = download_file(session, valid_time, raw_dir)
        downloads.append(result)
        LOG.info("[%d/%d] %s (%s, %s bytes)", index, len(times), stamp,
                 result["status"], result["bytes"])

    qpe_fields = []
    mask = None
    reference_lat = reference_lon = None
    units_seen, variables_seen = set(), set()
    for index, (valid_time, record) in enumerate(zip(times, downloads), start=1):
        path = raw_dir / record["file"]
        values, lat, lon, units, variable = decode_grib(path)
        if mask is None:
            mask, selected_counties = county_mask(lat, lon, work_dir)
            reference_lat = lat[mask].astype(np.float32)
            reference_lon = lon[mask].astype(np.float32)
            if reference_lat.size == 0:
                raise RuntimeError("County mask selected zero MRMS grid cells.")
            LOG.info("Selected %d MRMS grid cells across %d counties.",
                     reference_lat.size, len(selected_counties))
        else:
            if values.shape != mask.shape or not np.allclose(lat[mask], reference_lat, atol=1e-4) or not np.allclose(lon[mask], reference_lon, atol=1e-4):
                raise RuntimeError(f"MRMS grid changed unexpectedly at {valid_time.isoformat()}")

        # MRMS missing/no-coverage sentinels are negative. Preserve them as NaN,
        # rather than interpreting them as zero rainfall.
        selected = values[mask].astype(np.float32)
        selected[selected < 0] = np.nan
        qpe_fields.append(selected)
        units_seen.add(units)
        variables_seen.add(variable)
        LOG.info("[%d/%d] Decoded %s; valid bins=%d",
                 index, len(times), valid_time.isoformat(), int(np.isfinite(selected).sum()))

    hourly = np.stack(qpe_fields, axis=0).astype(np.float32)
    # Build a cumulative snapshot after EVERY hourly QPE field. This is the
    # animation time dimension: cumulative_qpe_mm_by_hour[k, cell] is the
    # running storm total after processing hour k. Missing bins are treated as
    # zero only for the arithmetic; cumulative_valid_hour_count records data
    # availability so cells with no valid samples remain NaN.
    hourly_valid = np.isfinite(hourly)
    valid_count = hourly_valid.sum(axis=0).astype(np.uint8)
    cumulative_valid_count = np.cumsum(hourly_valid, axis=0).astype(np.uint8)
    cumulative_mm = np.cumsum(np.where(hourly_valid, hourly, 0.0), axis=0, dtype=np.float64).astype(np.float32)
    cumulative_mm[cumulative_valid_count == 0] = np.nan
    total_mm = cumulative_mm[-1].copy()

    # Store all cumulative frames in one compressed array so the renderer can
    # animate without reopening or decoding 72 GRIB2 files.
    np.savez_compressed(
        processed_dir / "mrms_qpe_1h_pass2_vt_northern_ny_72h.npz",
        valid_times=np.array([t.strftime("%Y-%m-%dT%H:%M:%SZ") for t in times]),
        latitude=reference_lat,
        longitude=reference_lon,
        hourly_qpe_mm=hourly,
        cumulative_qpe_mm_by_hour=cumulative_mm,
        cumulative_valid_hour_count=cumulative_valid_count,
        accumulated_qpe_mm=total_mm,
        valid_hour_count=valid_count,
    )
    metadata = {
        "product": PRODUCT,
        "description": "Hourly MRMS MultiSensor QPE Pass 2, subset to all Vermont counties and four northern New York counties.",
        "start_utc_inclusive": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "end_utc_exclusive": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "hours_requested": len(times),
        "hours_downloaded": len(downloads),
        "grid_cells_retained": int(reference_lat.size),
        "counties": selected_counties,
        "grib_variables": sorted(variables_seen),
        "grib_units": sorted(units_seen),
        "accumulation": "cumulative running sum after each hourly QPE field; missing/no-coverage values do not add rainfall and are tracked separately",
        "animation_frames": len(times),
        "animation_array": "cumulative_qpe_mm_by_hour[frame, grid_cell]",
        "frame_semantics": "frame k is the cumulative QPE total after hourly file k; the time label is the MRMS file valid time",
        "download_records": downloads,
    }
    (processed_dir / "metadata.json").write_text(json.dumps(metadata, indent=2))
    LOG.info("Completed: %d hours, %d cells; output=%s",
             len(times), reference_lat.size, processed_dir)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    main()
