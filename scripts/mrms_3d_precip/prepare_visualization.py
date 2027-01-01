#!/usr/bin/env python3
"""Prepare a compact, projected browser payload from the full MRMS case archive."""
from __future__ import annotations
import argparse, gzip, json
from pathlib import Path
import numpy as np
from pyproj import Transformer
from scipy.spatial import cKDTree

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--input",default="mrms_3d_case/processed/mrms_qpe_1h_pass2_vt_northern_ny_72h.npz")
    p.add_argument("--output",default="mrms-3d/data/qpe_visualization.json.gz")
    p.add_argument("--max-cells",type=int,default=18000)
    a=p.parse_args()
    d=np.load(a.input)
    lat=d["latitude"].astype(np.float64); lon=d["longitude"].astype(np.float64)
    # UTM zone 18N is appropriate for Vermont and the adjacent northern NY counties.
    tr=Transformer.from_crs("EPSG:4326","EPSG:26918",always_xy=True)
    x,y=tr.transform(lon,lat)
    n=len(lat)
    if n>a.max_cells:
        # Evenly distributed deterministic sample through the row-major county mask.
        idx=np.unique(np.linspace(0,n-1,a.max_cells,dtype=np.int64))
    else: idx=np.arange(n,dtype=np.int64)
    xx=np.asarray(x[idx],dtype=np.float32)/1000
    yy=np.asarray(y[idx],dtype=np.float32)/1000
    xx-=float(np.mean(xx)); yy-=float(np.mean(yy))
    # Estimate native grid spacing from a manageable sample of projected cell centers.
    probe=np.column_stack([xx,yy])
    if len(probe)>5000: probe=probe[np.linspace(0,len(probe)-1,5000,dtype=int)]
    dist,_=cKDTree(probe).query(probe,k=2)
    spacing=float(np.median(dist[:,1]))
    frames=d["cumulative_qpe_mm_by_hour"][:,idx]
    frames=np.where(np.isfinite(frames),frames,np.nan)
    maximum=float(np.nanpercentile(frames,99.7))
    # Keep actual peak for the legend/stat card while clipping visual scaling robustly.
    peak=float(np.nanmax(frames))
    out={
      "product":"MRMS MultiSensor QPE 01H Pass2",
      "projection":"EPSG:26918",
      "times":d["valid_times"].astype(str).tolist(),
      "x_km":np.round(xx,3).tolist(),
      "y_km":np.round(yy,3).tolist(),
      "frames_mm":[[None if not np.isfinite(v) else round(float(v),2) for v in row] for row in frames],
      "max_mm":round(maximum,2),
      "peak_mm":round(peak,2),
      "grid_spacing_km":round(spacing,3),
      "hex_radius_km":round(spacing*0.57,3),
      "source_grid_cells":int(n),
      "display_grid_cells":int(len(idx)),
      "sampling":"deterministic evenly distributed sample; full-resolution NPZ retained in workflow artifact",
      "frame_semantics":"cumulative running sum after each hourly MRMS QPE field; timestamp is the file valid time",
      "units_status":"VERIFY GRIB metadata before operational use; source metadata currently reports unknown"
    }
    target=Path(a.output); target.parent.mkdir(parents=True,exist_ok=True)
    with target.open("wb") as f:
      with gzip.GzipFile(fileobj=f,mode="wb",compresslevel=6,mtime=0) as gz:
        gz.write(json.dumps(out,separators=(",",":"),allow_nan=False).encode())
    print(f"Wrote {target}: {len(idx)} cells, {len(frames)} frames, peak={peak:.2f}, spacing={spacing:.3f} km")
if __name__=="__main__": main()
