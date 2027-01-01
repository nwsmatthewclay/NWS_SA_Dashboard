#!/usr/bin/env python3
"""Prepare projected MRMS QPE frames and city readouts for the browser viewer."""
from __future__ import annotations
import argparse, gzip, json
from pathlib import Path
import numpy as np
from pyproj import Transformer
from scipy.spatial import cKDTree

CITIES = [
    {"name":"Burlington","lat":44.4759,"lon":-73.2121},
    {"name":"Plattsburgh","lat":44.6995,"lon":-73.4529},
    {"name":"St. Albans","lat":44.8107,"lon":-73.0832},
    {"name":"Middlebury","lat":44.0153,"lon":-73.1673},
    {"name":"Montpelier","lat":44.2601,"lon":-72.5754},
    {"name":"St. Johnsbury","lat":44.4193,"lon":-72.0151},
    {"name":"Newport","lat":44.9364,"lon":-72.2051},
    {"name":"Rutland","lat":43.6106,"lon":-72.9726},
    {"name":"Bennington","lat":42.8781,"lon":-73.1968},
    {"name":"Saranac Lake","lat":44.3295,"lon":-74.1313},
    {"name":"Lake Placid","lat":44.2795,"lon":-73.9799},
    {"name":"Tupper Lake","lat":44.2239,"lon":-74.4631},
    {"name":"Malone","lat":44.8487,"lon":-74.2949},
    {"name":"Massena","lat":44.9281,"lon":-74.8919},
]
MM_TO_IN = 1.0 / 25.4

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--input",default="mrms_3d_case/processed/mrms_qpe_1h_pass2_vt_northern_ny_72h.npz")
    p.add_argument("--output",default="mrms-3d/data/qpe_visualization.json.gz")
    p.add_argument("--max-cells",type=int,default=18000)
    a=p.parse_args()
    d=np.load(a.input)
    lat=d["latitude"].astype(np.float64); lon=d["longitude"].astype(np.float64)
    tr=Transformer.from_crs("EPSG:4326","EPSG:26918",always_xy=True)
    x,y=tr.transform(lon,lat)
    n=len(lat)
    idx=np.unique(np.linspace(0,n-1,min(n,a.max_cells),dtype=np.int64))
    xx=np.asarray(x[idx],dtype=np.float32)/1000
    yy=np.asarray(y[idx],dtype=np.float32)/1000
    cx=float(np.mean(xx)); cy=float(np.mean(yy))
    xx-=cx; yy-=cy
    probe=np.column_stack([xx,yy])
    if len(probe)>5000: probe=probe[np.linspace(0,len(probe)-1,5000,dtype=int)]
    dist,_=cKDTree(probe).query(probe,k=2)
    spacing=float(np.median(dist[:,1]))
    # MRMS QPE values are converted from millimeters to inches for display.
    frames=d["cumulative_qpe_mm_by_hour"][:,idx].astype(np.float32)*MM_TO_IN
    frames=np.where(np.isfinite(frames),frames,np.nan)
    peak=float(np.nanmax(frames))
    # Use the true data maximum for the color/height scale; no percentile clipping.
    city_xy=np.column_stack(tr.transform(
        np.array([c["lon"] for c in CITIES]),np.array([c["lat"] for c in CITIES])
    ))
    tree=cKDTree(np.column_stack([x[idx],y[idx]]))
    _, nearest=tree.query(city_xy,k=1)
    cities=[]
    for city, (ux,uy), cell in zip(CITIES,city_xy,nearest):
        cities.append({**city,"x_km":round(float(ux/1000-cx),3),
                       "y_km":round(float(uy/1000-cy),3),"cell_index":int(cell)})
    out={
      "product":"MRMS MultiSensor QPE 01H Pass2",
      "projection":"EPSG:26918",
      "times":d["valid_times"].astype(str).tolist(),
      "x_km":np.round(xx,3).tolist(),"y_km":np.round(yy,3).tolist(),
      "frames_in":[[None if not np.isfinite(v) else round(float(v),3) for v in row] for row in frames],
      "max_in":round(peak,3),"peak_in":round(peak,3),
      "grid_spacing_km":round(spacing,3),"hex_radius_km":round(spacing*0.57,3),
      "source_grid_cells":int(n),"display_grid_cells":int(len(idx)),
      "cities":cities,
      "sampling":"deterministic evenly distributed sample; full-resolution NPZ retained in workflow artifact",
      "frame_semantics":"cumulative running sum after each hourly MRMS QPE field; timestamp is the file valid time",
      "display_units":"inches (MRMS QPE millimeters converted by 1/25.4)"
    }
    target=Path(a.output); target.parent.mkdir(parents=True,exist_ok=True)
    with target.open("wb") as f:
      with gzip.GzipFile(fileobj=f,mode="wb",compresslevel=6,mtime=0) as gz:
        gz.write(json.dumps(out,separators=(",",":"),allow_nan=False).encode())
    print(f"Wrote {target}: {len(idx)} cells, {len(frames)} frames, peak={peak:.3f} in, spacing={spacing:.3f} km")
if __name__=="__main__": main()
