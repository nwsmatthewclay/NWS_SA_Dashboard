#!/usr/bin/env python3
"""Download historical BTV CWA ASOS/AWOS observations from IEM into a static archive."""
import argparse, csv, io, json, time, urllib.parse, urllib.request
from datetime import datetime, timezone
from pathlib import Path

STATIONS=["BTV","6B0","MPV","RUT","SLK","PBG","MSS","EFK","MVL","VSF"]
DATA="tmpf,dwpf,drct,sknt,gust,vsby,skyc1,skyc2,skyc3,skyc4,wxcodes,metar"
BASE="https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py"

def fetch_batch(stations,start,end):
    params=[("station",",".join(stations)),("data",DATA),("sts",start),("ets",end),
            ("tz","UTC"),("format","onlycomma"),("latlon","yes"),("elev","yes"),
            ("missing","empty"),("trace","T"),("direct","no")]
    params += [("report_type",str(x)) for x in (1,3,4)]
    url=BASE+"?"+urllib.parse.urlencode(params)
    last=None
    for attempt in range(5):
        try:
            req=urllib.request.Request(url,headers={"User-Agent":"NWS-BTV-Champlain-Case-Archive/1.0 contact: github-actions"})
            with urllib.request.urlopen(req,timeout=60) as response:
                return list(csv.DictReader(io.StringIO(response.read().decode("utf-8-sig"))))
        except Exception as exc:
            last=exc
            if attempt==4: break
            time.sleep(min(60,3*(2**attempt)))
    raise RuntimeError(f"IEM request failed for {stations}: {last}")

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--start",default="2026-12-29T18:00:00Z")
    ap.add_argument("--end",default="2026-12-30T07:00:00Z")
    ap.add_argument("--output",default="archive/champlain/2026-12-29_30/observations/asos_awos_observations.json")
    args=ap.parse_args()
    rows=[]
    for i in range(0,len(STATIONS),2):
        batch=STATIONS[i:i+2]
        result=fetch_batch(batch,args.start,args.end)
        for row in result:
            row={str(k).strip().lower():str(v or "").strip() for k,v in row.items()}
            row["valid"]=row.get("valid") or row.get("time") or row.get("utc_valid") or ""
            if row.get("station") and row["valid"]:
                rows.append(row)
        print(f"{','.join(batch)}: {len(result)} reports")
        if i+2<len(STATIONS): time.sleep(2)
    rows.sort(key=lambda r:(r.get("valid",""),r.get("station","")))
    stations=sorted({r["station"] for r in rows})
    out={"source":"Iowa Environmental Mesonet ASOS/AWOS archive","generated_utc":datetime.now(timezone.utc).isoformat(),
         "start":args.start,"end":args.end,"stations_requested":STATIONS,"stations_returned":stations,
         "report_count":len(rows),"observations":rows}
    path=Path(args.output);path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(out,separators=(",",":"))+"\n")
    print(f"Wrote {len(rows)} observations from {len(stations)} stations to {path}")
    if not any(r.get("station","").upper() in ("BTV","KBTV") and r.get("tmpf") not in ("","M","T") for r in rows):
        raise SystemExit("Archive validation failed: no numeric KBTV/BTV temperature observations returned")

if __name__=="__main__": main()
