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
from scipy.spatial import cKDTree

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
  ("Barre",44.1970,-72.5020),("White River Junction",43.6480,-72.3193),
  ("Morrisville",44.5617,-72.5982),("Stowe",44.4654,-72.6874),
  ("Vergennes",44.1673,-73.2540),("Springfield",43.2984,-72.4829),
  ("Enosburg Falls",44.9070,-72.8054),("Derby",44.9500,-72.1200),
 ],
 "ny":[
  ("Plattsburgh",44.6995,-73.4529),("Ticonderoga",43.8487,-73.4235),
  ("Lake Placid",44.2795,-73.9799),("Tupper Lake",44.2239,-74.4631),
  ("Malone",44.8487,-74.2949),("Massena",44.9281,-74.8919),
  ("Au Sable Forks",44.4420,-73.6750),("Potsdam",44.6698,-74.9813),
  ("Canton",44.5956,-75.1691),("Ogdensburg",44.6942,-75.4863),
 ],
 "combined":[
  ("Burlington",44.4759,-73.2121),("St. Albans",44.8107,-73.0832),
  ("Middlebury",44.0153,-73.1673),("Montpelier",44.2601,-72.5754),
  ("St. Johnsbury",44.4193,-72.0151),("Newport",44.9364,-72.2051),
  ("Rutland",43.6106,-72.9726),("Bennington",42.8781,-73.1968),
  ("Barre",44.1970,-72.5020),("White River Junction",43.6480,-72.3193),
  ("Morrisville",44.5617,-72.5982),("Stowe",44.4654,-72.6874),
  ("Vergennes",44.1673,-73.2540),("Springfield",43.2984,-72.4829),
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


def load_daily_slr(lat, lon):
 """Bilinearly sample three geographically registered daily SLR grids."""
 import json
 from scipy.ndimage import map_coordinates
 root=Path(__file__).resolve().parents[2]
 grid_path=root/"scripts"/"mrms_3d_precip"/"daily_slr_grids.json"
 station_path=root/"scripts"/"mrms_3d_precip"/"DailySnowRatio.json"
 bias_path=root/"scripts"/"mrms_3d_precip"/"storm_bias_correction_grid.json"
 grid=json.loads(grid_path.read_text(encoding="utf-8"))
 bias=json.loads(bias_path.read_text(encoding="utf-8"))
 bounds=grid["bounds"]; width=int(grid["width"]); height=int(grid["height"])
 west,east,south,north=(float(bounds[k]) for k in ("west","east","south","north"))
 lon=np.where(np.asarray(lon,dtype=float)>180,np.asarray(lon,dtype=float)-360,np.asarray(lon,dtype=float))
 lat=np.asarray(lat,dtype=float)
 col=(lon-west)/(east-west)*(width-1); row=(north-lat)/(north-south)*(height-1)
 coords=np.vstack([row.ravel(),col.ravel()]); fields={}
 bgrid=bias["grid"]; bh=int(bgrid["height"]); bw=int(bgrid["width"])
 if (bh,bw)!=(height,width): raise RuntimeError("Storm bias-correction grid does not match daily SLR grid")
 bias_arr=np.asarray(bgrid["values"],dtype=np.float32)
 bias_field=map_coordinates(bias_arr,coords,order=1,mode="nearest").astype(np.float32)
 for day in ("day1","day2","day3"):
  arr=np.asarray(grid["days"][day],dtype=np.float32)
  if arr.shape!=(height,width): raise RuntimeError(f"{day} SLR grid shape {arr.shape} != {(height,width)}")
  fields[day]=(map_coordinates(arr,coords,order=1,mode="nearest")*bias_field).astype(np.float32)
 stations=json.loads(station_path.read_text(encoding="utf-8"))
 points=[]
 for feature in stations.get("features",[]):
  props=feature.get("properties",{}); geom=feature.get("geometry",{})
  if geom.get("type")=="Point" and len(geom.get("coordinates",[]))>=2:
   xy=geom["coordinates"]; points.append({"site":str(props.get("site","")),"lon":float(xy[0]),"lat":float(xy[1])})
 return fields,points,grid,bias


def spatial_triplet_groups(x_km, y_km):
 """Partition every point into spatially local groups of three using Morton order."""
 x=np.asarray(x_km,dtype=float); y=np.asarray(y_km,dtype=float); n=len(x)
 if n==0: return []
 # Quantize projected coordinates, then interleave x/y bits for a locality-preserving
 # Z-order curve. Consecutive points are spatial neighbors rather than arbitrary samples.
 qx=np.clip(np.rint((x-x.min())/max(np.ptp(x),1e-9)*65535),0,65535).astype(np.uint32)
 qy=np.clip(np.rint((y-y.min())/max(np.ptp(y),1e-9)*65535),0,65535).astype(np.uint32)
 def spread(v):
  v=(v|(v<<8))&0x00FF00FF
  v=(v|(v<<4))&0x0F0F0F0F
  v=(v|(v<<2))&0x33333333
  v=(v|(v<<1))&0x55555555
  return v
 order=np.argsort(spread(qx)|(spread(qy)<<1),kind="stable")
 group_count=max(1,int(round(n/3)))
 return [g.astype(int) for g in np.array_split(order,group_count)]

def build(d,mask,key,outdir,max_cells,boundaries):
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
 daily_slr,slr_stations,slr_grid_meta,bias_meta=load_daily_slr(lat[idx],lon[idx])
 snow_hourly=np.zeros_like(hourly_mm[:,idx],dtype=np.float32)
 raw_snow_hourly=np.zeros_like(hourly_mm[:,idx],dtype=np.float32)
 ratio_frames=np.zeros((hourly_mm.shape[0],len(idx)),dtype=np.float32)
 for hour in range(hourly_mm.shape[0]):
  day_key="day1" if hour<24 else ("day2" if hour<48 else "day3")
  slr_grid=daily_slr[day_key]; ratio_frames[hour]=slr_grid
  snow_hourly[hour]=np.where(np.isfinite(hourly_mm[hour,idx]),hourly_mm[hour,idx]*MM_TO_IN*BIAS_FACTOR*slr_grid,0.0)
  raw_snow_hourly[hour]=np.where(np.isfinite(hourly_mm[hour,idx]),hourly_mm[hour,idx]*MM_TO_IN*slr_grid,0.0)
 snow_frames=np.cumsum(snow_hourly,axis=0)
 raw_snow_frames=np.cumsum(raw_snow_hourly,axis=0)
 # Preserve every selected MRMS sample while averaging spatially adjacent
 # triplets into a second, lower-resolution representation.
 groups=spatial_triplet_groups(xx,yy)
 avg_x=np.asarray([float(np.mean(xx[g])) for g in groups],dtype=np.float32)
 avg_y=np.asarray([float(np.mean(yy[g])) for g in groups],dtype=np.float32)
 avg_raw_frames=np.stack([np.nanmean(raw_frames[:,g],axis=1) for g in groups],axis=1)
 avg_snow_frames=np.stack([np.nanmean(snow_frames[:,g],axis=1) for g in groups],axis=1)
 snow_peak=float(np.nanmax(snow_frames))
 peak=float(np.nanmax(corrected_frames))
 raw_peak=float(np.nanmax(raw_frames))
 tree=cKDTree(np.column_stack([x,y])); avg_tree=cKDTree(np.column_stack([avg_x,avg_y])); cityrows=[]
 for name,clat,clon in CITIES[key]:
  ux,uy=tr.transform(clon,clat); _,nearest=tree.query([ux,uy]); _,avg_nearest=avg_tree.query([(ux-cx)/1000,(uy-cy)/1000])
  cityrows.append({"name":name,"lat":clat,"lon":clon,"x_km":round((ux-cx)/1000,3),"y_km":round((uy-cy)/1000,3),"cell_index":int(nearest),"avg_cell_index":int(avg_nearest)})
 map_bounds=(float(np.min(lon[idx])),float(np.max(lon[idx])),float(np.min(lat[idx])),float(np.max(lat[idx])))
 tiles=basemap_tiles(map_bounds,key,tr,cx,cy)
 boundary_lines=projected_boundary_lines(boundaries,tr,cx,cy)
 out={"perspective":key,"perspective_title":"Vermont" if key=="vt" else ("Northern New York" if key=="ny" else "Vermont + Northern New York"),
  "counties":14 if key=="vt" else (4 if key=="ny" else 18),"product":"MRMS MultiSensor QPE 01H Pass2","projection":"EPSG:26918",
  "times":d["valid_times"].astype(str).tolist(),"x_km":np.round(xx,3).tolist(),"y_km":np.round(yy,3).tolist(),
  "avg_x_km":np.round(avg_x,3).tolist(),"avg_y_km":np.round(avg_y,3).tolist(),
  "avg_group_sizes":[int(len(g)) for g in groups],"avg_source_cells_preserved":int(sum(len(g) for g in groups)),
  "avg_raw_frames_in":[[None if not np.isfinite(v) else round(float(v),3) for v in row] for row in avg_raw_frames],
  "avg_snow_frames_in":[[None if not np.isfinite(v) else round(float(v),3) for v in row] for row in avg_snow_frames],
  "frames_in":[[None if not np.isfinite(v) else round(float(v),3) for v in row] for row in corrected_frames],
  "raw_frames_in":[[None if not np.isfinite(v) else round(float(v),3) for v in row] for row in raw_frames],
  "snow_frames_in":[[round(float(v),3) for v in row] for row in snow_frames],
  "calibrated_snow_frames_in":[[round(float(v),3) for v in row] for row in snow_frames],
  "raw_snow_frames_in":[[round(float(v),3) for v in row] for row in raw_snow_frames],
  "storm_bias_correction_method":bias_meta["method"],
  "storm_bias_correction_station_pairs":int(bias_meta["metadata"]["matched_station_pairs"]),
  "storm_bias_correction_factor_range":[float(bias_meta["metadata"]["factor_min"]),float(bias_meta["metadata"]["factor_max"])],
  "ratio_frames":[[round(float(v),1) for v in row] for row in ratio_frames],
  "snow_max_in":round(snow_peak,3),"snow_ratio_method":"Three separate daily NWS Burlington station-observed SLR grids; linear interpolation between all valid stations with nearest-neighbor fill outside the convex hull; bilinearly sampled to MRMS cells without ratio clipping.",
  "snow_ratio_station_count_by_day":{day:int(slr_grid_meta["metadata"][day]["station_count"]) for day in ("day1","day2","day3")},
  "snow_ratio_station_slr_stats_by_day":{day:{k:float(slr_grid_meta["metadata"][day][k]) for k in ("min_slr","max_slr","median_slr")} for day in ("day1","day2","day3")},
  "snow_ratio_station_count":len(slr_stations),"snow_ratio_station_slr_median":None,"snow_ratio_station_slr_mean":None,"snow_ratio_nearest_fallback_cells":0,
  "snow_ratio_daily_periods":{"day1":"2026-12-28 12Z to 2026-12-29 12Z (7 AM–7 AM EST)","day2":"2026-12-29 12Z to 2026-12-30 12Z (7 AM–7 AM EST)","day3":"2026-12-30 12Z to 2026-12-31 12Z (7 AM–7 AM EST)"},
  "snow_ratio_grid_source":slr_grid_meta["method"],"snow_ratio_grid_bounds":slr_grid_meta["bounds"],"snow_ratio_station_locations":slr_stations,
  "snowfall_method":"Hourly MRMS liquid QPE × 0.80 bias factor × matching daily NWS observed station-SLR grid × spatial two-event storm-total bias correction; correction is held spatially constant across all three daily SLR fields to preserve temporal progression.",
  "bias_correction_factor":BIAS_FACTOR,"bias_correction_percent":20,
  "raw_max_in":round(raw_peak,3),"max_in":round(peak,3),"peak_in":round(peak,3),"grid_spacing_km":round(spacing,3),"hex_radius_km":round(spacing*.57,3),
  "source_grid_cells":int(len(sel)),"display_grid_cells":int(len(idx)),"altona_windfarm_cells_interpolated":int(altona_replacements),"altona_windfarm_mask_radius_km":ALTONA_MASK_RADIUS_KM if key in ("ny","combined") else 0,"basemap_tiles":tiles,"basemap_lines":boundary_lines,"map_bounds":{"west":map_bounds[0],"east":map_bounds[1],"south":map_bounds[2],"north":map_bounds[3]},"cities":cityrows,
  "display_units":"inches","frame_semantics":"cumulative running sum after each hourly MRMS QPE field"}
 target=outdir/f"{key}_qpe_visualization.json.gz"
 with target.open("wb") as f:
  with gzip.GzipFile(fileobj=f,mode="wb",compresslevel=6,mtime=0) as gz:gz.write(json.dumps(out,separators=(",",":"),allow_nan=False).encode())
 print(f"{key}: {len(sel)} source cells, {len(idx)} original cells, {len(groups)} averaged groups (all source cells retained), {len(cityrows)} cities, corrected peak {peak:.3f} in (raw {raw_peak:.3f} in)")
def main():
 p=argparse.ArgumentParser();p.add_argument("--input",default="mrms_3d_case/processed/mrms_qpe_1h_pass2_vt_northern_ny_72h.npz");p.add_argument("--output-dir",default="mrms-3d/data");p.add_argument("--boundary-cache",default="mrms_3d_case/boundary_cache");p.add_argument("--max-cells",type=int,default=18000);a=p.parse_args()
 d=np.load(a.input);masks,boundaries=county_masks(d["latitude"],d["longitude"],Path(a.boundary_cache));out=Path(a.output_dir);out.mkdir(parents=True,exist_ok=True)
 for key in ("vt","ny","combined"):build(d,masks[key],key,out,a.max_cells,boundaries[key])
if __name__=="__main__":main()
