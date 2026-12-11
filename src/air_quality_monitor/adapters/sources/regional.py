"""CAMS, GEOS-CF, GFS and IFS requests and response decoders."""

import json
import math
import re
import time
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from urllib.parse import urlencode

from ...domain.environment import env_num
from ...domain.geo import distance_m
from ...domain.regional import (
    REGIONAL_MAX_BYTES,
    REGIONAL_MAX_ROWS,
    REGIONAL_SOURCES,
    regional_bbox,
    regional_run,
    regional_targets,
)


def regional_cams_parse(payload,targets,hours):
    items=payload if isinstance(payload,list) else [payload]
    if len(items)!=len(targets):raise ValueError('CAMS 回應地點數不一致。')
    rows=[];seen=set()
    for item,(y,x) in zip(items,targets):
        if item.get('error') or item.get('utc_offset_seconds')!=0 or item.get('hourly_units',{}).get('pm2_5') not in ('μg/m³','µg/m³','ug/m3') or item.get('hourly_units',{}).get('time')!='unixtime':raise ValueError('CAMS 單位、時區或回應狀態異常。')
        lat=env_num(item['latitude'],-90,90);lon=env_num(item['longitude'],-180,180)
        if distance_m(lat,lon,y,x)>80000:raise ValueError('CAMS 回傳位置偏離請求點。')
        times=item['hourly']['time'];values=item['hourly']['pm2_5']
        if len(times)!=len(values) or len(times)!=hours or any(type(t) is not int or t%3600 for t in times) or any(b-a!=3600 for a,b in zip(times,times[1:])):raise ValueError('CAMS 時間序列不符。')
        for t,v in zip(times,values):
            key=(t,lat,lon)
            val=None if v is None else env_num(v,0,10000)
            if key in seen:raise ValueError('CAMS 回傳重複網格；請增加取樣間距。')
            seen.add(key);rows.append((*key,val,None,None))
    return rows


def regional_geos_parse(raw,shape,run,latitudes,longitudes):
    # Strict DAP2 numeric Grid subset: float32 data + float64 coordinate vectors.
    # The XDR protocol writes numeric array lengths twice.
    import struct
    head,sep,data=raw.partition(b'\nData:\n')
    if not sep:raise ValueError('GEOS DAP2 缺少 Data 邊界。')
    h=head.decode('ascii');nt,nz,ny,nx=shape
    pattern=r'Dataset\s*\{\s*Grid\s*\{\s*ARRAY:\s*Float32\s+pm25_rh35\s*\[time\s*=\s*%d\s*\]\s*\[lev\s*=\s*%d\s*\]\s*\[lat\s*=\s*%d\s*\]\s*\[lon\s*=\s*%d\s*\]\s*;\s*MAPS:\s*Float64\s+time\s*\[time\s*=\s*%d\s*\]\s*;\s*Float64\s+lev\s*\[lev\s*=\s*%d\s*\]\s*;\s*Float64\s+lat\s*\[lat\s*=\s*%d\s*\]\s*;\s*Float64\s+lon\s*\[lon\s*=\s*%d\s*\]\s*;\s*\}\s*pm25_rh35\s*;\s*\}\s*[^;{}]+;\s*' % (*shape,*shape)
    if not re.fullmatch(pattern,h,re.S):raise ValueError('GEOS DAP2 欄位、維度或型別不符。')
    offset=0
    def read(n,fmt):
        nonlocal offset
        size=struct.calcsize(fmt)*n
        if offset+8+size>len(data) or struct.unpack_from('>II',data,offset)!=(n,n):raise ValueError('GEOS XDR 長度不符。')
        offset+=8;v=struct.unpack_from('>'+str(n)+fmt,data,offset);offset+=size;return v
    values=read(nt*nz*ny*nx,'f');times=read(nt,'d');lev=read(nz,'d');lat=read(ny,'d');lon=read(nx,'d')
    if offset!=len(data) or nz!=1 or lev!=(72.0,) or any(not math.isfinite(v) for v in times) or any(abs((b-a)*86400-3600)>1 for a,b in zip(times,times[1:])):raise ValueError('GEOS 時間、高度或資料長度異常。')
    if any(abs(a-b)>1e-5 for a,b in zip(lat,latitudes)) or any(abs(a-b)>1e-5 for a,b in zip(lon,longitudes)):raise ValueError('GEOS 實際網格與請求不符。')
    # The DAS anchors the hourly-average midpoints. The year-1 numeric
    # calendar encoding may use proleptic Gregorian or mixed Julian/Gregorian
    # (two-day difference before the Gregorian reform). Reject other offsets.
    first=datetime.fromtimestamp(run+1800,timezone.utc);days=first.toordinal()-1+(first.hour*3600+first.minute*60+first.second)/86400
    if min(abs(times[0]-days),abs(times[0]-(days+2)))>1/86400:raise ValueError('GEOS numeric time 與 DAS 起算時間不一致。')
    rows=[]
    for i,t in enumerate(times):
        for j,y in enumerate(lat):
            for k,x in enumerate(lon):
                v=values[(i*ny+j)*nx+k]
                val=None if not math.isfinite(v) or v>=1e14 or v<0 or v>10000 else float(v)
                rows.append((run+1800+i*3600,y,x,val,None,None))
    return rows


def regional_geos_metadata(raw,run):
    text=raw.decode('ascii');d=datetime.fromtimestamp(run+1800,timezone.utc);expected=f'{d:%H:%M}z{d.day:02d}{("jan","feb","mar","apr","may","jun","jul","aug","sep","oct","nov","dec")[d.month-1]}{d.year:04d}'
    # Require source-specific variable definition, documented units and start time.
    starts=re.findall(r'\bgrads_min\s+"([^"\n]+)"\s*;',text,re.I)
    if not re.search(r'\bpm25_rh35\b',text,re.I) or not re.search(r'rh\s*35%.*?ug\s*m-3',text,re.I) or not starts or any(x.lower()!=expected for x in starts if 'z' in x.lower()) or expected not in [x.lower() for x in starts] or '60mn' not in text or not re.search(r'days since 1-1-1 00:00:0(?:\.0)?',text):
        raise ValueError('GEOS DAS 無法確認 PM2.5 RH35%、單位或起算時間。')


def regional_grib_framing(raw):
    offset=0;count=0
    while offset<len(raw):
        if len(raw)-offset<20 or raw[offset:offset+4]!=b'GRIB' or raw[offset+7]!=2:raise ValueError('GRIB2 message header 不符。')
        length=int.from_bytes(raw[offset+8:offset+16],'big')
        if length<20 or length>len(raw)-offset or raw[offset+length-4:offset+length]!=b'7777':raise ValueError('GRIB2 message 長度或結尾不符。')
        offset+=length;count+=1
        if count>2:raise ValueError('預期僅有 U/V 兩個 GRIB2 messages。')
    if count!=2:raise ValueError('GRIB2 U/V message 數量不符。')


def regional_grib_records(raw):
    # ecCodes is intentionally optional: ordinary server and other collectors
    # stay stdlib-only. Raw GRIB is retained even if decoder is not installed.
    import tempfile
    try:
        import eccodes as ec
    except ImportError as exc:
        raise ValueError('GRIB2 已保存，但缺少選用的 ecCodes Python 解碼器；尚未標準化。') from exc
    records=[]
    with tempfile.TemporaryFile() as f:
        f.write(raw);f.seek(0)
        while True:
            g=ec.codes_grib_new_from_file(f)
            if g is None:break
            try:
                short=ec.codes_get(g,'shortName');level=ec.codes_get(g,'level');typ=ec.codes_get(g,'typeOfLevel')
                if short not in ('10u','10v','u','v') or level!=10 or typ!='heightAboveGround' or ec.codes_get(g,'gridType')!='regular_ll' or ec.codes_get(g,'uvRelativeToGrid')!=0 or ec.codes_get(g,'units') not in ('m s**-1','m s-1','m/s') or ec.codes_get(g,'stepType')!='instant':raise ValueError('GRIB2 非 10 m 地理東北向瞬時風場。')
                def stamp(date,timevalue):return int(datetime.strptime(f'{date:08d}{timevalue:04d}','%Y%m%d%H%M').replace(tzinfo=timezone.utc).timestamp())
                origin=stamp(ec.codes_get(g,'dataDate'),ec.codes_get(g,'dataTime'));valid=stamp(ec.codes_get(g,'validityDate'),ec.codes_get(g,'validityTime'))
                missing=ec.codes_get(g,'missingValue');values=ec.codes_get_values(g);lat=ec.codes_get_array(g,'latitudes');lon=ec.codes_get_array(g,'longitudes')
                if not len(values)==len(lat)==len(lon) or len(values)>2000000:raise ValueError('GRIB 網格容量或座標不符。')
                records.append(('u' if short in ('10u','u') else 'v',origin,valid,lat,lon,values,missing))
                if len(records)>2:raise ValueError('GRIB 風場欄位超過兩個。')
            finally:ec.codes_release(g)
    return records


def regional_wind_rows(records,run,valid,bbox):
    w,s,e,n=bbox;fields={}
    for component,origin,t,lat,lon,values,missing in records:
        if component in fields or component not in ('u','v') or origin!=run or t!=valid:raise ValueError('風場 U/V 起算時間、有效時間或欄位不一致。')
        out={}
        if not len(lat)==len(lon)==len(values):raise ValueError('風場陣列長度不符。')
        for y,x,v in zip(lat,lon,values):
            y=float(y);x=float(x);v=float(v)
            if not math.isfinite(y) or not math.isfinite(x) or not -90<=y<=90 or not -180<=x<=360:raise ValueError('GRIB 座標異常。')
            x=(x+180)%360-180
            if s-1e-6<=y<=n+1e-6 and w-1e-6<=x<=e+1e-6:
                key=(round(y,6),round(x,6))
                if key in out:raise ValueError('GRIB 重複座標。')
                out[key]=v if math.isfinite(v) and v!=missing and abs(v)<=150 else None
        fields[component]=out
    if set(fields)!=set(('u','v')) or fields['u'].keys()!=fields['v'].keys() or not fields['u']:raise ValueError('GRIB U/V 網格不一致或區域無資料。')
    return [(valid,y,x,None,u,v) if u is not None and v is not None else (valid,y,x,None,None,None) for (y,x),u in fields['u'].items() for v in [fields['v'][y,x]]]


def regional_ifs_ranges(raw):
    records=[json.loads(line) for line in raw.decode('utf-8').splitlines() if line.strip()];out={}
    for item in records:
        p=item.get('param')
        if p not in ('10u','10v'):continue
        a=item['_offset'];length=item['_length']
        if p in out or type(a) is not int or type(length) is not int or a<0 or not 0<length<=REGIONAL_MAX_BYTES//2:raise ValueError('IFS index 欄位範圍異常。')
        out[p]=(a,a+length-1)
    if set(out)!=set(('10u','10v')):raise ValueError('IFS index 缺少 10u/10v。')
    a,b=out.values()
    if max(a[0],b[0])<=min(a[1],b[1]):raise ValueError('IFS index byte ranges 重疊。')
    return [out['10u'],out['10v']]


def request_regional(url, byte_range):
    headers={'User-Agent':'AirQualityMonitor/2.0-RC6','Accept-Encoding':'identity'}
    if byte_range:headers['Range']=f'bytes={byte_range[0]}-{byte_range[1]}'
    req=urllib.request.Request(url,headers=headers)
    with urllib.request.urlopen(req,timeout=40) as response:
        raw=response.read(REGIONAL_MAX_BYTES+1);status=response.status;kind=response.headers.get('Content-Type','');cr=response.headers.get('Content-Range','')
    return raw, status, kind, cr, headers.get('Range', '')


def download_samples(source, bbox, spacing, hours, run_text, step, noncommercial, read):
    run = None
    if source not in REGIONAL_SOURCES:raise ValueError('未知區域來源。')
    if not 1<=hours<=(72 if source=='geos' else 24):raise ValueError('擷取時數須 1～24（GEOS 可至 72）。')
    w,s,e,n=bbox;meta={'bbox':bbox,'product':REGIONAL_SOURCES[source]['product'],'unit':REGIONAL_SOURCES[source]['unit'],'kind':'model_forecast','spacing':spacing if source=='cams' else .25}
    if source=='cams':
        if not noncommercial:raise ValueError('Open-Meteo 免費 API 僅供非商業用途；須明確確認。')
        if run_text is not None:raise ValueError('CAMS API 未提供可核對的起算時間，不接受自行指定。')
        targets=regional_targets(bbox,spacing);rows=[]
        for i in range(0,len(targets),20):
            batch=targets[i:i+20];params={'latitude':','.join(str(y) for y,x in batch),'longitude':','.join(str(x) for y,x in batch),'hourly':'pm2_5','domains':'cams_global','timezone':'GMT','timeformat':'unixtime','forecast_hours':hours}
            raw=read(REGIONAL_SOURCES[source]['url']+'?'+urlencode(params))
            rows.extend(regional_cams_parse(json.loads(raw),batch,hours))
            if i+20<len(targets):time.sleep(2)
        # Multiple batches must have exactly the same valid-time window.
        counts=Counter(r[0] for r in rows)
        if len(counts)!=hours or any(v!=len(targets) for v in counts.values()):raise ValueError('跨批次 CAMS 有效時間不一致。')
        meta.update(run_identity='unknown',attribution='CAMS Global / Open-Meteo; non-commercial API')
    elif source=='geos':
        if run_text is None:raise ValueError('GEOS 須指定 UTC 09Z 起算。')
        run=regional_run(run_text,source);d=datetime.fromtimestamp(run,timezone.utc);root=REGIONAL_SOURCES[source]['url'];url=root+'/'+root.rsplit('/',1)[1]+'.'+d.strftime('%Y%m%d_%Hz')
        # Native 0.25 degree grid; cap projected subset before network call.
        a=math.ceil((s+90)*4-1e-8);b=math.floor((n+90)*4+1e-8);c=math.ceil((w+180)*4-1e-8);f=min(1439,math.floor((e+180)*4+1e-8))
        ny=b-a+1;nx=f-c+1
        if ny<1 or nx<1 or ny*nx*hours>REGIONAL_MAX_ROWS:raise ValueError('GEOS 子網格過大或為空；縮小 bbox 或 hours。')
        raw_meta=read(url+'.das');regional_geos_metadata(raw_meta,run)
        from urllib.parse import quote
        projection=f'pm25_rh35[0:1:{hours-1}][0:1:0][{a}:1:{b}][{c}:1:{f}]'
        raw=read(url+'.dods?'+quote(projection,safe=''))
        rows=regional_geos_parse(raw,(hours,1,ny,nx),run,[i/4-90 for i in range(a,b+1)],[i/4-180 for i in range(c,f+1)])
        meta.update(time_reference='hourly average midpoint, DAS anchored',humidity_reference='RH35%')
    else:
        if run_text is None:raise ValueError('GFS/IFS 須指定模式起算 UTC 時間。')
        run=regional_run(run_text,source);d=datetime.fromtimestamp(run,timezone.utc)
        if not 0<=step<=90 or (source=='ifs' and step%3):raise ValueError('GFS step 0～90 小時；IFS 須為 3 小時倍數。')
        if source=='gfs':
            params={'file':f'gfs.t{d:%H}z.pgrb2.0p25.f{step:03d}','lev_10_m_above_ground':'on','var_UGRD':'on','var_VGRD':'on','subregion':'','leftlon':w,'rightlon':e,'toplat':n,'bottomlat':s,'dir':f'/gfs.{d:%Y%m%d}/{d:%H}/atmos'}
            raw=read(REGIONAL_SOURCES[source]['url']+'?'+urlencode(params))
        else:
            stem=REGIONAL_SOURCES[source]['url']+f'{d:%Y%m%d}/{d:%H}z/ifs/0p25/oper/{d:%Y%m%d%H}0000-{step}h-oper-fc'
            idx=read(stem+'.index')
            raw=b''.join(read(stem+'.grib2', r) for r in regional_ifs_ranges(idx))
        regional_grib_framing(raw)
        rows=regional_wind_rows(regional_grib_records(raw),run,run+step*3600,bbox);meta.update(height_m=10,step_hours=step,vector='earth-relative east/north')
    return run, rows, meta


def decode_saved(source, config, stored):
    if source=='gfs':
        if len(stored)!=1 or stored[0][:2]!=(200,''):raise ValueError('GFS 原始回應不完整。')
        raw=stored[0][2]
    else:
        if len(stored)!=3 or stored[0][:2]!=(200,''):raise ValueError('IFS 原始 index / U / V 不完整。')
        ranges=regional_ifs_ranges(stored[0][2]);pieces=[]
        for (status,header,raw),(lo,hi) in zip(stored[1:],ranges):
            if status!=206 or header!=f'bytes={lo}-{hi}' or len(raw)!=hi-lo+1:raise ValueError('IFS 保存的 range 不完整。')
            pieces.append(raw)
        raw=b''.join(pieces)
    regional_grib_framing(raw)
    run=regional_run(config['run_text'],source);step=config['step'];bbox=tuple(config['bbox'])
    rows=regional_wind_rows(regional_grib_records(raw),run,run+step*3600,bbox)
    meta=dict(bbox=bbox,product=REGIONAL_SOURCES[source]['product'],unit='m/s',kind='model_forecast',spacing=.25,height_m=10,step_hours=step,vector='earth-relative east/north')
    return run, rows, meta


def rc8_redecode_batch(source,run,config,raws):
    bbox=regional_bbox(','.join(map(str,config['bbox'])));w,s,e,n=bbox
    hours=config['hours'];step=config['step']
    if type(hours) is not int or not 1<=hours<=(72 if source=='geos' else 24):raise ValueError('來源擷取時數異常。')
    if source=='cams':
        if run is not None or not config['noncommercial']:raise ValueError('CAMS 起算或使用授權紀錄不符。')
        targets=regional_targets(bbox,config['spacing']);chunks=[targets[i:i+20] for i in range(0,len(targets),20)]
        if len(raws)!=len(chunks):raise ValueError('CAMS 原始回應數量不符。')
        rows=[]
        for raw,points in zip(raws,chunks):rows.extend(regional_cams_parse(json.loads(raw),points,hours))
        counts=Counter(r[0] for r in rows)
        if len(counts)!=hours or any(v!=len(targets) for v in counts.values()):raise ValueError('CAMS 時窗不一致。')
        return rows
    if regional_run(config['run_text'],source)!=run:raise ValueError('起算時間與擷取設定不符。')
    if source=='geos':
        if len(raws)!=2:raise ValueError('GEOS DAS/DODS 原始回應不完整。')
        regional_geos_metadata(raws[0],run)
        a=math.ceil((s+90)*4-1e-8);b=math.floor((n+90)*4+1e-8);c=math.ceil((w+180)*4-1e-8);f=min(1439,math.floor((e+180)*4+1e-8))
        if not 0<(b-a+1)*(f-c+1)*hours<=REGIONAL_MAX_ROWS or b<a or f<c:raise ValueError('GEOS 子網格超限。')
        return regional_geos_parse(raws[1],(hours,1,b-a+1,f-c+1),run,[i/4-90 for i in range(a,b+1)],[i/4-180 for i in range(c,f+1)])
    if type(step) is not int or not 0<=step<=90 or (source=='ifs' and step%3):raise ValueError('風場 step 異常。')
    if source=='gfs':
        if len(raws)!=1:raise ValueError('GFS 回應數量不符。')
        raw=raws[0]
    else:
        if len(raws)!=3:raise ValueError('IFS index/U/V 回應不完整。')
        ranges=regional_ifs_ranges(raws[0])
        if any(len(raw)!=hi-lo+1 for raw,(lo,hi) in zip(raws[1:],ranges)):raise ValueError('IFS range 長度不符。')
        raw=b''.join(raws[1:])
    regional_grib_framing(raw)
    return regional_wind_rows(regional_grib_records(raw),run,run+step*3600,bbox)
