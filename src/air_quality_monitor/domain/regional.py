"""Regional product metadata, coverage and request constraints."""

import math
import time
from datetime import datetime, timezone

from ..domain.environment import env_time

# V2.0 RC6: opt-in regional forecast archive. Never replace Taiwanese observations.
REGIONAL_SOURCES = {
    'cams': {'kind':'pm25','provider':'Open-Meteo / CAMS Global','product':'CAMS global PM2.5, hourly API output','unit':'ug/m3','url':'https://air-quality-api.open-meteo.com/v1/air-quality','resolution_deg':0.4},
    'geos': {'kind':'pm25','provider':'NASA GEOS-CF v2','product':'near-surface PM2.5 at RH35%, hourly average midpoint','unit':'ug/m3','url':'https://opendap.nccs.nasa.gov/dods/gmao/geos-cf/v2/fcst/aqc_tavg_1hr_glo_L1440x721_slv','resolution_deg':0.25},
    'gfs': {'kind':'wind','provider':'NOAA GFS','product':'10 m earth-relative wind, 0.25 degree','unit':'m/s','url':'https://nomads.ncep.noaa.gov/cgi-bin/filter_gfs_0p25.pl','resolution_deg':0.25},
    'ifs': {'kind':'wind','provider':'ECMWF IFS Open Data','product':'10 m earth-relative wind, 0.25 degree','unit':'m/s','url':'https://data.ecmwf.int/forecasts/','resolution_deg':0.25},
}


REGIONAL_MAX_BYTES=32*1024*1024


REGIONAL_MAX_ROWS=250000


REGIONAL_DEFAULT_BBOX='100,15,145,50'  # west,south,east,north


def regional_bbox(value):
    try:w,s,e,n=map(float,value.split(','))
    except (ValueError,AttributeError):raise ValueError('bbox 格式 west,south,east,north')
    if not all(map(math.isfinite,(w,s,e,n))) or not (-180<=w<e<=180 and -90<=s<n<=90):raise ValueError('無效區域座標（不跨日期變更線）')
    return w,s,e,n


def regional_run(value,source):
    t=env_time(value);d=datetime.fromtimestamp(t,timezone.utc)
    if d.minute or d.second or d.hour not in ((9,) if source=='geos' else (0,6,12,18)) or t>time.time():
        raise ValueError('須指定已到達的 UTC 模式起算整點：GEOS 09Z；GFS/IFS 00/06/12/18Z。')
    return t


def regional_targets(bbox,spacing,limit=100):
    w,s,e,n=bbox
    if not math.isfinite(spacing) or not .25<=spacing<=20:raise ValueError('取樣間距須 0.25～20 度。')
    nx=math.floor((e-w)/spacing+1e-9)+1;ny=math.floor((n-s)/spacing+1e-9)+1
    if nx*ny>limit:raise ValueError(f'取樣點超過 {limit} 個，請縮小 bbox 或增加間距。')
    return [(round(s+i*spacing,6),round(w+j*spacing,6)) for i in range(ny) for j in range(nx)]


def rc11_config(bbox_text,spacing,sources,noncommercial):
    bbox=regional_bbox(bbox_text);sources=tuple(sources.split(','))
    if not sources or len(set(sources))!=len(sources) or any(s not in REGIONAL_SOURCES for s in sources):raise ValueError('自動來源須為 cams,geos,gfs,ifs 的不重複子集。')
    w,s,e,n=bbox
    if not 100<=w<e<=145 or not 15<=s<n<=50:raise ValueError('自動封存須限定在東亞研究範圍 100,15,145,50 內。')
    if not math.isfinite(spacing) or not .25<=spacing<=20:raise ValueError('自動取樣間距須 0.25～20 度。')
    if 'cams' in sources:
        if not noncommercial:raise ValueError('CAMS 自動擷取須確認非商業用途。')
        regional_targets(bbox,spacing,limit=40)
    ny=math.floor(n*4+1e-8)-math.ceil(s*4-1e-8)+1;nx=math.floor(e*4+1e-8)-math.ceil(w*4-1e-8)+1
    if any(k in sources for k in ('geos','gfs','ifs')) and not 1<=nx*ny<=2500:raise ValueError('自動封存原生 0.25 度網格須為 1～2500 點；請縮小 bbox。')
    return dict(bbox=bbox,spacing=spacing,sources=sources,noncommercial=noncommercial)
