#!/usr/bin/env python3
"""Build separate Vermont and northern New York MRMS browser payloads."""
from __future__ import annotations
import argparse, gzip, json, zipfile, base64, zlib
from pathlib import Path
import numpy as np
import math
import geopandas as gpd
import requests
import shapely
from pyproj import Transformer
from scipy.spatial import cKDTree\nfrom scipy.interpolate import RegularGridInterpolator\nfrom scipy.ndimage import distance_transform_edt

MM_TO_IN=1/25.4
BIAS_FACTOR=0.80
# Known MRMS wind-farm contamination near Altona, Clinton County, NY.
ALTONA_WIND_CENTER=(44.8216,-73.6509)
ALTONA_MASK_RADIUS_KM=5.0
ALTONA_OUTLIER_MIN_MM=5.0
ALTONA_OUTLIER_MAD_FACTOR=4.0
VT_COUNTIES={"Addison","Bennington","Caledonia","Chittenden","Essex","Franklin","Grand Isle","Lamoille","Orange","Orleans","Rutland","Washington","Windham","Windsor"}
NY_COUNTIES={"Clinton","Essex","Franklin","St. Lawrence"}
CITIES={
 "vt":[
  ("Burlington",44.4759,-73.2121),("St. Albans",44.8107,-73.0832),
  ("Middlebury",44.0153,-73.1673),("Montpelier",44.2601,-72.5754),
  ("St. Johnsbury",44.4193,-72.0151),("Newport",44.9364,-72.2051),
  ("Rutland",43.6106,-72.9726),("Bennington",42.8781,-73.1968),
 ],
 "ny":[
  ("Plattsburgh",44.6995,-73.4529),("Ticonderoga",43.8487,-73.4235),
  ("Lake Placid",44.2795,-73.9799),("Tupper Lake",44.2239,-74.4631),
  ("Malone",44.8487,-74.2949),("Massena",44.9281,-74.8919),
 ],
 "combined":[
  ("Burlington",44.4759,-73.2121),("St. Albans",44.8107,-73.0832),
  ("Middlebury",44.0153,-73.1673),("Montpelier",44.2601,-72.5754),
  ("St. Johnsbury",44.4193,-72.0151),("Newport",44.9364,-72.2051),
  ("Rutland",43.6106,-72.9726),("Bennington",42.8781,-73.1968),
  ("Plattsburgh",44.6995,-73.4529),("Ticonderoga",43.8487,-73.4235),
  ("Lake Placid",44.2795,-73.9799),("Tupper Lake",44.2239,-74.4631),
  ("Malone",44.8487,-74.2949),("Massena",44.9281,-74.8919)
 ]
}
def county_masks(lat,lon,cache):
 cache.mkdir(parents=True,exist_ok=True)
 z=cache/"tl_2024_us_county.zip"
 if not z.exists():
  r=requests.get("https://www2.census.gov/geo/tiger/TIGER2024/COUNTY/tl_2024_us_county.zip",timeout=300);r.raise_for_status();z.write_bytes(r.content)
 shpdir=cache/"tiger_us_county"
 shp=list(shpdir.rglob("tl_2024_us_county.shp")) if shpdir.exists() else []
 if not shp:
  shpdir.mkdir(parents=True,exist_ok=True)
  with zipfile.ZipFile(z) as f:f.extractall(shpdir)
  shp=list(shpdir.rglob("tl_2024_us_county.shp"))
 counties=gpd.read_file(shp[0])
 vt=counties[(counties.STATEFP=="50") & counties.NAME.isin(VT_COUNTIES)]
 ny=counties[(counties.STATEFP=="36") & counties.NAME.isin(NY_COUNTIES)]
 if set(vt.NAME)!=VT_COUNTIES or set(ny.NAME)!=NY_COUNTIES: raise RuntimeError("County boundary selection incomplete")
 lon=np.where(lon>180,lon-360,lon)
 masks={
  "vt":np.asarray(shapely.intersects_xy(shapely.union_all(vt.geometry.tolist()),lon,lat)),
  "ny":np.asarray(shapely.intersects_xy(shapely.union_all(ny.geometry.tolist()),lon,lat))
 }
 masks["combined"]=masks["vt"]|masks["ny"]
 return masks, {"vt":vt.geometry.tolist(),"ny":ny.geometry.tolist(),"combined":vt.geometry.tolist()+ny.geometry.tolist()}
def tile_lon(x,z): return x / (2**z) * 360.0 - 180.0
def tile_lat(y,z):
 n=math.pi*(1-2*y/(2**z))
 return math.degrees(math.atan(math.sinh(n)))
def basemap_tiles(bounds,key,transformer,cx,cy):
 z=7 if key=='vt' else 8
 west,east,south,north=bounds
 x0=int(math.floor((west+180)/360*(2**z))); x1=int(math.floor((east+180)/360*(2**z)))
 def ty(lat):
  r=math.radians(max(-85.0511,min(85.0511,lat)))
  return (1-math.asinh(math.tan(r))/math.pi)/2*(2**z)
 y0=int(math.floor(ty(north))); y1=int(math.floor(ty(south)))
 tiles=[]
 for tx in range(x0,x1+1):
  for yy in range(y0,y1+1):
   corners=[(tile_lon(tx,z),tile_lat(yy,z)),(tile_lon(tx+1,z),tile_lat(yy,z)),(tile_lon(tx,z),tile_lat(yy+1,z)),(tile_lon(tx+1,z),tile_lat(yy+1,z))]
   xy=[]
   for lon0,lat0 in corners:
    px,py=transformer.transform(lon0,lat0); xy.append([round((px-cx)/1000,5),round((py-cy)/1000,5)])
   tiles.append({'url':f'https://basemaps.cartocdn.com/rastertiles/voyager/{z}/{tx}/{yy}.png','xy':xy})
 return tiles
def projected_boundary_lines(geometries,transformer,cx,cy):
 lines=[]
 for geom in geometries:
  boundary=geom.boundary
  parts=list(boundary.geoms) if hasattr(boundary,"geoms") else [boundary]
  for part in parts:
   coords=list(part.coords)
   if len(coords)<2: continue
   xs,ys=transformer.transform([c[0] for c in coords],[c[1] for c in coords])
   lines.append([[round((float(x)-cx)/1000,4),round((float(y)-cy)/1000,4)] for x,y in zip(xs,ys)])
 return lines

def clean_altona_wind_artifact(lat,lon,hourly_mm,transformer):
 """Replace every hourly grid cell in the Altona footprint using IDW interpolation."""
 lat=np.asarray(lat,dtype=float);lon=np.where(np.asarray(lon,dtype=float)>180,np.asarray(lon,dtype=float)-360,np.asarray(lon,dtype=float))
 x,y=transformer.transform(lon,lat);xy=np.column_stack([x,y])
 center_lat,center_lon=ALTONA_WIND_CENTER
 center_x,center_y=transformer.transform(center_lon,center_lat)
 tree=cKDTree(xy)
 region=np.asarray(tree.query_ball_point([center_x,center_y],ALTONA_MASK_RADIUS_KM*1000),dtype=int)
 if region.size==0:return np.asarray(hourly_mm,dtype=np.float32),0
 outside=np.ones(len(xy),dtype=bool);outside[region]=False
 outside_idx=np.flatnonzero(outside);outside_tree=cKDTree(xy[outside_idx])
 cleaned=np.asarray(hourly_mm,dtype=np.float32).copy();replacements=0
 for cell in region:
  distances,neighbors=outside_tree.query(xy[cell],k=min(24,len(outside_idx)))
  neighbors=outside_idx[np.atleast_1d(neighbors)];distances=np.atleast_1d(distances)
  for hour in range(cleaned.shape[0]):
   vals=cleaned[hour,neighbors];good=np.isfinite(vals);vals=vals[good];dd=distances[good]
   if len(vals)<6:continue
   weights=1.0/np.maximum(dd,100.0)**2
   cleaned[hour,cell]=float(np.sum(vals*weights)/np.sum(weights));replacements+=1
 return cleaned,replacements


def load_ratio_fields(lat, lon):
 """Sample image-digitized ratio maps on MRMS points using an approximate lon/lat raster georeference."""
 cfg=json.loads((Path(__file__).with_name("snow_ratio_fields.json")).read_text())
 g=cfg["grid"]; w=int(g["width"]); h=int(g["height"])
 lons=np.linspace(g["west_lon"],g["east_lon"],w)
 lats=np.linspace(g["south_lat"],g["north_lat"],h)
 fields=[]
 for encoded in cfg["fields_b64"]:
  a=np.frombuffer(zlib.decompress(base64.b64decode(encoded)),dtype=np.uint8).reshape(h,w).astype(float)/2.0
  a[a>=127.5]=np.nan
  # Fill map-label/line gaps from nearest valid color-classified pixel.
  missing=~np.isfinite(a)
  if missing.any():
   nearest=distance_transform_edt(missing,return_distances=False,return_indices=True)
   a=a[tuple(nearest)]
  fields.append(a[::-1,:])
 points=np.column_stack([np.asarray(lat,dtype=float),np.where(np.asarray(lon)>180,np.asarray(lon)-360,np.asarray(lon))])
 sampled=[]
 for a in fields:
  interp=RegularGridInterpolator((lats,lons),a,bounds_error=False,fill_value=np.nan)
  vals=interp(points)
  # Outside the estimated image footprint use a conservative 10:1 fallback.
  vals=np.where(np.isfinite(vals),vals,10.0)
  sampled.append(np.clip(vals,0,45).astype(np.float32))
 return np.stack(sampled),cfg
\ndef build(d,mask,key,outdir,max_cells,boundaries):
 sel=np.flatnonzero(mask)
 if not len(sel): raise RuntimeError(f"No MRMS grid cells selected for {key}")
 idx=sel[np.unique(np.linspace(0,len(sel)-1,min(len(sel),max_cells),dtype=np.int64))]
 lat=d["latitude"].astype(float);lon=d["longitude"].astype(float)
 tr=Transformer.from_crs("EPSG:4326","EPSG:26918",always_xy=True)
 x,y=tr.transform(lon[idx],lat[idx]);cx=float(np.mean(x));cy=float(np.mean(y))
 xx=np.asarray(x-cx,dtype=np.float32)/1000; yy=np.asarray(y-cy,dtype=np.float32)/1000
 probe=np.column_stack([xx,yy]); probe=probe[np.linspace(0,len(probe)-1,min(5000,len(probe)),dtype=int)]
 dist,_=cKDTree(probe).query(probe,k=2); spacing=float(np.median(dist[:,1]))
 hourly_mm=d["hourly_qpe_mm"].astype(np.float32)
 altona_replacements=0
 if key in ("ny","combined"):
  hourly_mm,altona_replacements=clean_altona_wind_artifact(lat,lon,hourly_mm,tr)
 cumulative_mm=np.cumsum(np.where(np.isfinite(hourly_mm),hourly_mm,0.0),axis=0)
 raw_frames=cumulative_mm[:,idx]*MM_TO_IN
 corrected_frames=raw_frames*BIAS_FACTOR
 ratio_periods,_ratio_meta=load_ratio_fields(lat[idx],lon[idx])
 snow_hourly=np.zeros_like(hourly_mm[:,idx],dtype=np.float32)
 ratio_frames=np.zeros_like(snow_hourly,dtype=np.float32)
 for hour in range(hourly_mm.shape[0]):
  if hour < 12:
   continue
  period=min((hour-12)//24,2)
  ratio_frames[hour]=ratio_periods[period]
  snow_hourly[hour]=np.where(np.isfinite(hourly_mm[hour,idx]),hourly_mm[hour,idx]*MM_TO_IN*BIAS_FACTOR*ratio_periods[period],0.0)
 snow_frames=np.cumsum(snow_hourly,axis=0)
 snow_peak=float(np.nanmax(snow_frames))
 peak=float(np.nanmax(corrected_frames))
 raw_peak=float(np.nanmax(raw_frames))
 tree=cKDTree(np.column_stack([x,y])); cityrows=[]
 for name,clat,clon in CITIES[key]:
  ux,uy=tr.transform(clon,clat); _,nearest=tree.query([ux,uy])
  cityrows.append({"name":name,"lat":clat,"lon":clon,"x_km":round((ux-cx)/1000,3),"y_km":round((uy-cy)/1000,3),"cell_index":int(nearest)})
 out={"perspective":key,"perspective_title":"Vermont" if key=="vt" else ("Northern New York" if key=="ny" else "Vermont + Northern New York"),
  "counties":14 if key=="vt" else (4 if key=="ny" else 18),"product":"MRMS MultiSensor QPE 01H Pass2","projection":"EPSG:26918",
  "times":d["valid_times"].astype(str).tolist(),"x_km":np.round(xx,3).tolist(),"y_km":np.round(yy,3).tolist(),
  "frames_in":[[None if not np.isfinite(v) else round(float(v),3) for v in row] for row in corrected_frames],
  "raw_frames_in":[[None if not np.isfinite(v) else round(float(v),3) for v in row] for row in raw_frames],
  "snow_frames_in":[[round(float(v),3) for v in row] for row in snow_frames],
  "ratio_frames":[[round(float(v),1) for v in row] for row in ratio_frames],
  "snow_max_in":round(snow_peak,3),"snow_ratio_periods":[{"start":"2026-12-28T12:00:00Z","end":"2026-12-29T12:00:00Z"},{"start":"2026-12-29T12:00:00Z","end":"2026-12-30T12:00:00Z"},{"start":"2026-12-30T12:00:00Z","end":"2026-12-31T12:00:00Z"}],
  "snowfall_method":"Experimental image-derived spatial snow ratio × bias-corrected hourly liquid QPE; first 12 frames forced to zero.",
  "snow_ratio_georeference":"Approximate linear lon/lat extent; not GIS georeferenced. Validate visually before operational use.",
  "bias_correction_factor":BIAS_FACTOR,"bias_correction_percent":20,
  "raw_max_in":round(raw_peak,3),"max_in":round(peak,3),"peak_in":round(peak,3),"grid_spacing_km":round(spacing,3),"hex_radius_km":round(spacing*.57,3),
  "source_grid_cells":int(len(sel)),"display_grid_cells":int(len(idx)),"altona_windfarm_cells_interpolated":int(altona_replacements),"altona_windfarm_mask_radius_km":ALTONA_MASK_RADIUS_KM if key in ("ny","combined") else 0,"basemap_tiles":[],"basemap_lines":[],"map_bounds":{"west":float(np.min(lon[idx])),"east":float(np.max(lon[idx])),"south":float(np.min(lat[idx])),"north":float(np.max(lat[idx]))},"cities":cityrows,
  "display_units":"inches","frame_semantics":"cumulative running sum after each hourly MRMS QPE field"}
 target=outdir/f"{key}_qpe_visualization.json.gz"
 with target.open("wb") as f:
  with gzip.GzipFile(fileobj=f,mode="wb",compresslevel=6,mtime=0) as gz:gz.write(json.dumps(out,separators=(",",":"),allow_nan=False).encode())
 print(f"{key}: {len(sel)} source cells, {len(idx)} display cells, {len(cityrows)} cities, corrected peak {peak:.3f} in (raw {raw_peak:.3f} in)")
def main():
 p=argparse.ArgumentParser();p.add_argument("--input",default="mrms_3d_case/processed/mrms_qpe_1h_pass2_vt_northern_ny_72h.npz");p.add_argument("--output-dir",default="mrms-3d/data");p.add_argument("--boundary-cache",default="mrms_3d_case/boundary_cache");p.add_argument("--max-cells",type=int,default=18000);a=p.parse_args()
 d=np.load(a.input);masks,boundaries=county_masks(d["latitude"],d["longitude"],Path(a.boundary_cache));out=Path(a.output_dir);out.mkdir(parents=True,exist_ok=True)
 for key in ("vt","ny","combined"):build(d,masks[key],key,out,a.max_cells,boundaries[key])
if __name__=="__main__":main()
