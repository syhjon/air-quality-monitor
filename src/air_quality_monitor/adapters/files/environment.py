"""Offline conversion of environmental dataset files."""

import csv
import hashlib
import json
import math
from datetime import datetime, timedelta

from ...domain.environment import (
    env_num,
    env_position,
    env_text,
    env_time,
    validate_environment_data,
)
from ...domain.time_slots import TAIPEI

# V2.0 RC2: explicit, offline source conversion; never starts collectors.
ENV_CONVERT_FILE_LIMIT = 512*1024*1024


ENV_CONVERT_ROW_LIMIT = 15000000


def env_converter_template():
    return {'schema':'aq-environment-import-v1','bbox':[None,None,None,None],
            'sources':{'file':'teds.csv','encoding':'utf-8-sig','format':'teds-grid-csv',
                       'unit':None,'coverage_complete':False,'provenance':'',
                       'available_at':None,'valid_from':None,'valid_to':None},
            'terrain':{'files':[{'file':'dtm.xyz','encoding':'utf-8-sig','format':'xyz','crs':'EPSG:3826',
                                 'order':'NEH','header_lines':0,'nodata':[-9999]}],
                       'unit':'m','sample_cell_m':200,'provenance':'','available_at':None,'valid_from':None,'valid_to':None},
            'weather':{'files':[{'file':'codis.csv','encoding':'utf-8-sig','format':'codis-daily-csv',
                                 'station_id':'','lat':None,'lon':None,'date':'YYYY-MM-DD',
                                 'header_lines':0,'hour_column':'ObsTime','temperature_column':'Temperature',
                                 'humidity_column':'RH','rain_column':'Precp','availability':'codis-next-noon'}],
                       'provenance':'','rain_period':'preceding-hour','temperature_unit':'C','humidity_unit':'%','rain_unit':'mm'},
            'notes':{'bbox':'[west,south,east,north] WGS84；須含研究區及 20 km 氣象緩衝，並核對排放完整覆蓋。',
                     'sources':'TEDS 152689 全來源總量 CSV；unit 必須查證填 kg/year 或 t/year；左下角加 500 m 代表中心。不可只下載第一頁。',
                     'terrain':'解壓後 XYZ 或 CSV，order=NEH/ENH 或 CSV columns={e:東欄名,n:北欄名,h:高程欄名}；EPSG:3826/3825/4326，4326 的 E/N 為 lon/lat。sample_cell_m=0 不抽稀。',
                     'weather':'CODiS 日報表整點 1–24，24 為次日 00:00；預設翌日中午保守代理公開時間，通常不符合模型 60 分鐘新鮮度。另支援 hourly-csv（columns 對應 id,lat,lon,observed_at,available_at,temperature_c,humidity_pct,rain_1h_mm），須有真實公開時間證據。',
                     'metadata':'provenance 填來源網址、版本與時間/單位證據；有效期間採含起不含迄；時間須帶時區。不要將下載日或基準年當作公開時間。'}}


def env_tm2_to_latlon(e,n,crs):
    if crs=='EPSG:4326': return env_num(n,-90,90),env_num(e,-180,180)
    if crs not in ('EPSG:3826','EPSG:3825'): raise ValueError('僅支援 EPSG:3826、3825、4326。')
    env_num(e,0,500000);env_num(n,2000000,3100000)
    a=6378137.;f=1/298.257222101;es=f*(2-f);ep=es/(1-es);k=.9999
    mu=n/k/(a*(1-es/4-3*es**2/64-5*es**3/256))
    e1=(1-math.sqrt(1-es))/(1+math.sqrt(1-es))
    p=mu+(3*e1/2-27*e1**3/32)*math.sin(2*mu)+(21*e1**2/16-55*e1**4/32)*math.sin(4*mu)+151*e1**3/96*math.sin(6*mu)+1097*e1**4/512*math.sin(8*mu)
    s,c,t=math.sin(p),math.cos(p),math.tan(p);T=t*t;C=ep*c*c
    N=a/math.sqrt(1-es*s*s);R=a*(1-es)/(1-es*s*s)**1.5;D=(e-250000)/(N*k)
    lat=p-N*t/R*(D**2/2-(5+3*T+10*C-4*C*C-9*ep)*D**4/24+(61+90*T+298*C+45*T*T-252*ep-3*C*C)*D**6/720)
    lon=(D-(1+2*T+C)*D**3/6+(5-2*C+28*T-3*C*C+8*ep+24*T*T)*D**5/120)/c
    return math.degrees(lat),(121 if crs=='EPSG:3826' else 119)+math.degrees(lon)


def env_converter_number(v):
    if isinstance(v,bool): raise ValueError('布林值不是數值。')
    try: n=float(v)
    except (ValueError,TypeError,OverflowError): raise ValueError(f'非數值：{str(v)[:80]}') from None
    if not math.isfinite(n): raise ValueError('非有限數值。')
    return n


def env_converter_rows(base,spec,report,required=None):
    """Hash the exact bytes parsed, stream local plain-text inputs, enforce hard bounds."""
    path=(base/str(spec['file'])).resolve();encoding=spec.get('encoding','utf-8-sig')
    if encoding not in ('utf-8','utf-8-sig','cp950','big5'): raise ValueError('不支援此文字編碼。')
    skip=spec.get('header_lines',0)
    if type(skip) is not int or not 0<=skip<=100: raise ValueError('header_lines 須為 0～100。')
    digest=hashlib.sha256();size=0;count=0
    with path.open('rb') as file:
        def lines():
            nonlocal size
            for i,b in enumerate(file):
                size+=len(b)
                if size>ENV_CONVERT_FILE_LIMIT or len(b)>1024*1024: raise ValueError('來源檔案或單行超過限制。')
                digest.update(b)
                if i>=skip: yield b.decode(encoding if i==0 else ('utf-8' if encoding=='utf-8-sig' else encoding))
        if required is None:
            iterator=(line.split() for line in lines() if line.strip())
        else:
            reader=csv.DictReader(lines(),strict=True)
            if not reader.fieldnames: raise ValueError(f'{path.name} 無 CSV 標頭。')
            names=[s.strip().lstrip('\ufeff').casefold() for s in reader.fieldnames]
            if len(set(names))!=len(names) or not set(required)<=set(names): raise ValueError(f'{path.name} 欄位缺漏或重複，需要 {required}。')
            reader.fieldnames=names;iterator=reader
        for row in iterator:
            count+=1
            if count>ENV_CONVERT_ROW_LIMIT: raise ValueError('來源檔案筆數超過限制。')
            if isinstance(row,dict) and (None in row or any(v is None for v in row.values())): raise ValueError(f'{path.name} 第 {count} 筆 CSV 欄位數不符。')
            yield count,row
    report.append({'file':str(spec['file']),'sha256':digest.hexdigest(),'bytes':size,'rows':count})


def env_converter_provenance(text,files,method):
    # Keep every input hash in the report; bind the ordered file manifest to the dataset itself.
    text=env_text(text);digest=hashlib.sha256(json.dumps(files,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
    return env_text(f'{text} | {method} | inputs_sha256={digest}')


def convert_environment_manifest(manifest,base):
    if not isinstance(manifest,dict) or manifest.get('schema')!='aq-environment-import-v1': raise ValueError('不支援此轉換 manifest。')
    bbox=manifest['bbox'];
    if not isinstance(bbox,list) or len(bbox)!=4: raise ValueError('bbox 須為四個 WGS84 數值。')
    w,s,e,n=(env_num(v,-180 if i%2==0 else -90,180 if i%2==0 else 90) for i,v in enumerate(bbox))
    if not w<e or not s<n: raise ValueError('bbox 無效。')
    def inside(lat,lon): return s<=lat<=n and w<=lon<=e
    def static(spec):
        return {k:env_time(spec[k]) for k in ('available_at','valid_from','valid_to')}
    def columns(spec,default):
        value=spec.get('columns',default)
        if not isinstance(value,dict) or set(value)!=set(default): raise ValueError('columns 對應欄位不完整。')
        result={k:env_text(v).casefold() for k,v in value.items()}
        if len(set(result.values()))!=len(result): raise ValueError('columns 不可重複對應。')
        return result
    report={'schema':'aq-environment-import-report-v1','layers':{},'warnings':[]}
    src=manifest['sources'];files=[];rows=[];seen=set();outside=0
    if src.get('format')!='teds-grid-csv' or src.get('unit') not in ('kg/year','t/year') or src.get('coverage_complete') is not True: raise ValueError('TEDS 須確認全來源完整覆蓋及 kg/year 或 t/year 單位。')
    sc=columns(src,{'e':'tm2_e','n':'tm2_n','pm':'pm25_emi_value'})
    for i,r in env_converter_rows(base,src,files,list(sc.values())):
        try:
            x,y,p=(env_converter_number(r[sc[k]]) for k in ('e','n','pm'));env_num(p,0,1e12)
            lat,lon=env_tm2_to_latlon(x+500,y+500,'EPSG:3826')
            if not inside(lat,lon): outside+=1;continue
            ident=f'TEDS:{x:.9f}:{y:.9f}'
            if ident in seen: raise ValueError('重複排放網格；不可混合多頁重疊或分類明細。')
            seen.add(ident);rows.append(dict(id=ident,lat=lat,lon=lon,pm25_kg_year=p*(1000 if src['unit']=='t/year' else 1)))
            if len(rows)>40000: raise ValueError('排放筆數超限，請縮小區域。')
        except ValueError as ex: raise ValueError(f'TEDS 第 {i} 筆：{ex}') from ex
    if not files[0]['rows']: raise ValueError('TEDS 來源為空，不可視為零排放。')
    if not rows: report['warnings'].append('研究範圍無排放網格；零排放僅依完整涵蓋聲明，請再次核對。')
    sources=dict(provenance=env_converter_provenance(src['provenance'],files,f'TEDS TM2-121 +500m center; {src["unit"]}->kg/year'),kind='grid',pollutant='PM2.5',unit='kg/year',coverage_complete=True,bbox=bbox,rows=rows,**static(src))
    report['layers']['sources']=dict(files=files,output=len(rows),outside=outside)
    ter=manifest['terrain'];files=[];bins={};seen=set();rows=[];outside=missing=0
    cell=ter.get('sample_cell_m',0)
    if type(cell) is not int or not 0<=cell<=500 or ter.get('unit')!='m': raise ValueError('DTM 須使用公尺、抽樣格 0～500 m。')
    sy=math.pi*6371008.8/180;sx=sy*math.cos(math.radians((s+n)/2))
    for spec in ter['files']:
        form=spec['format'];crs=spec['crs'];nodata=[env_converter_number(v) for v in spec.get('nodata',[])]
        if form=='xyz':
            order=spec['order']
            if sorted(order)!=['E','H','N']: raise ValueError('DTM order 須為 ENH 或 NEH 等排列。')
            dc=None
        elif form=='csv': dc=columns(spec,{'e':'E','n':'N','h':'H'})
        else: raise ValueError('DTM 僅支援解壓後 XYZ/TXT 三欄或 CSV，不支援 GeoTIFF/ASC/索引清單。')
        for i,r in env_converter_rows(base,spec,files,list(dc.values()) if dc else None):
            try:
                if dc: x,y,h=(env_converter_number(r[dc[k]]) for k in ('e','n','h'))
                else:
                    if len(r)!=3: raise ValueError('XYZ 必須為三欄。')
                    x,y,h=(env_converter_number(r[order.index(k)]) for k in 'ENH')
                if h in nodata: missing+=1;continue
                env_num(h,-500,9000);lat,lon=env_tm2_to_latlon(x,y,crs)
                if not inside(lat,lon): outside+=1;continue
                row=dict(lat=lat,lon=lon,elevation_m=h)
                if cell:
                    px,py=(lon-w)*sx,(lat-s)*sy;key=(math.floor(px/cell),math.floor(py/cell));dist=(px-(key[0]+.5)*cell)**2+(py-(key[1]+.5)*cell)**2
                    candidate=(dist,lat,lon,h)
                    old=bins.get(key)
                    if old is not None and old[1:3]==candidate[1:3] and old[3]!=h: raise ValueError('同座標高程衝突。')
                    if old is None or candidate<old: bins[key]=candidate
                    if len(bins)>100000: raise ValueError('抽樣後地形筆數超限。')
                else:
                    key=(lat,lon)
                    if key in seen: raise ValueError('重複 DTM 座標；請去除重疊圖幅或啟用抽樣。')
                    seen.add(key);rows.append(row)
                    if len(rows)>100000: raise ValueError('地形筆數超限，請抽樣或縮小區域。')
            except ValueError as ex: raise ValueError(f'DTM {spec["file"]} 第 {i} 筆：{ex}') from ex
    if cell: rows=[dict(lat=v[1],lon=v[2],elevation_m=v[3]) for _,v in sorted(bins.items())]
    terrain=dict(provenance=env_converter_provenance(ter['provenance'],files,f'DTM CRS per manifest; nearest-to-{cell}m-cell-center' if cell else 'DTM CRS per manifest; original samples'),unit='m',rows=rows,**static(ter))
    report['layers']['terrain']=dict(files=files,output=len(rows),outside=outside,nodata=missing,sample_cell_m=cell)
    met=manifest['weather'];files=[];rows=[];outside=missing=late=0;seen=set()
    if (met.get('rain_period'),met.get('temperature_unit'),met.get('humidity_unit'),met.get('rain_unit'))!=('preceding-hour','C','%','mm'): raise ValueError('氣象須確認前一小時雨量 mm、氣溫 C、濕度 %。')
    for spec in met['files']:
        form=spec['format']
        if form=='codis-daily-csv':
            if spec.get('availability')!='codis-next-noon': raise ValueError('CODiS 日報表僅支援翌日中午保守公開時間代理。')
            day=datetime.strptime(spec['date'],'%Y-%m-%d').replace(tzinfo=TAIPEI)
            available=int((day+timedelta(days=1,hours=12)).timestamp());ident=env_text(spec['station_id']);lat,lon=env_position(spec)
            mc={k:env_text(spec[k+'_column']).casefold() for k in ('hour','temperature','humidity','rain')}
            if len(set(mc.values()))!=4: raise ValueError('CODiS 欄位不可重複。')
        elif form=='hourly-csv':
            mc=columns(spec,{k:k for k in ('id','lat','lon','observed_at','available_at','temperature_c','humidity_pct','rain_1h_mm')})
        else: raise ValueError('氣象檔案僅支援 codis-daily-csv / hourly-csv。')
        for i,r in env_converter_rows(base,spec,files,list(mc.values())):
            try:
                if form=='codis-daily-csv':
                    hour=env_converter_number(r[mc['hour']]);
                    if hour!=int(hour) or not 1<=hour<=24: raise ValueError('CODiS ObsTime 須為整數 1～24。')
                    observed=int((day+timedelta(hours=hour)).timestamp());values=[r[mc[k]] for k in ('temperature','humidity','rain')]
                else:
                    ident=env_text(r[mc['id']]);lat=env_num(env_converter_number(r[mc['lat']]),-90,90);lon=env_num(env_converter_number(r[mc['lon']]),-180,180)
                    observed=env_time(r[mc['observed_at']]);available=env_time(r[mc['available_at']]);values=[r[mc[k]] for k in ('temperature_c','humidity_pct','rain_1h_mm')]
                if available<observed: raise ValueError('公開時間早於觀測時間。')
                if not inside(lat,lon): outside+=1;continue
                if any(v.strip().casefold() in ('','t','x','&','v','/','--','na','nan','null') for v in values): missing+=1;continue
                temp,rh,rain=map(env_converter_number,values);env_num(temp,-80,70);env_num(rh,0,100);env_num(rain,0,1000)
                key=(ident,observed)
                if key in seen: raise ValueError('重複測站觀測時點。')
                seen.add(key);late+=int(available-observed>3600)
                rows.append(dict(id=ident,lat=lat,lon=lon,observed_at=observed,available_at=available,temperature_c=temp,humidity_pct=rh,rain_1h_mm=rain))
                if len(rows)>100000: raise ValueError('氣象筆數超限。')
            except ValueError as ex: raise ValueError(f'氣象 {spec["file"]} 第 {i} 筆：{ex}') from ex
    weather=dict(provenance=env_converter_provenance(met['provenance'],files,'CODiS next-noon proxy or explicit observed/available timestamps; missing excluded'),units={'temperature_c':'C','humidity_pct':'%','rain_1h_mm':'mm'},rows=rows)
    report['layers']['weather']=dict(files=files,output=len(rows),outside=outside,missing=missing,available_over_60min=late,possibly_usable=len(rows)-late)
    if late: report['warnings'].append(f'{late}/{len(rows)} 筆氣象公開延遲超過 60 分鐘，現行模型永遠不會使用這些觀測；CODiS 次日中午是保守代理而非實測發布時刻。')
    if rows and late==len(rows): report['warnings'].append('全部氣象觀測均不符合新鮮度條件，環境回測將無完整特徵；請提供有當時發布證據的逐時資料。')
    data,raw,digest=validate_environment_data(dict(schema='aq-environment-v1',crs='EPSG:4326',sources=sources,terrain=terrain,weather=weather))
    report.update(dataset_sha256=digest,normalized_bytes=len(raw),manifest_sha256=hashlib.sha256(json.dumps(manifest,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest())
    return data,raw,report
