"""Environmental data validation, features and ridge correction."""

import hashlib
import json
import math
from datetime import datetime

from ..aq_forecast import SpatialBins

# V1.13: optional environmental residual correction; no change to live model.
ENV_MODEL = 'idw-environment-ridge-v1'


ENV_FEATURES = ('intercept','log1p_emission_kg_year_div_1000','elevation_m_div_1000',
                'temperature_c_div_10','humidity_pct_div_100','log1p_rain_1h_mm')


ENV_MAX_BYTES = 8*1024*1024


ENV_RIDGE = .01


def env_time(v):
    if type(v) is int and 0 <= v <= 4102444800: return v
    if isinstance(v,str):
        try:
            d=datetime.fromisoformat(v.replace('Z','+00:00'))
            if d.tzinfo is not None and d.microsecond==0 and 0<=d.timestamp()<=4102444800: return int(d.timestamp())
        except (ValueError,OverflowError,OSError): pass
    raise ValueError('環境資料時間須為帶時區 ISO 8601 或整數 Unix 秒。')


def env_num(v,lo,hi):
    if type(v) not in (int,float) or not math.isfinite(v) or not lo<=v<=hi:
        raise ValueError(f'環境資料數值超出範圍 {lo}～{hi}，或非有效數字。')
    return float(v)


def env_text(v):
    if not isinstance(v,str) or not v.strip() or len(v)>500: raise ValueError('環境資料來源或識別碼須為 1～500 字元。')
    return v.strip()


def env_position(row):
    return env_num(row['lat'],-90,90),env_num(row['lon'],-180,180)


def validate_environment_data(data):
    """Normalized, explicitly versioned local input; never guess official units or CRS."""
    if not isinstance(data,dict) or data.get('schema')!='aq-environment-v1' or data.get('crs')!='EPSG:4326':
        raise ValueError('環境 JSON 須使用 aq-environment-v1 與 EPSG:4326。')
    out={'schema':data['schema'],'crs':data['crs']}
    for name in ('sources','terrain','weather'):
        layer=data[name]; rows=layer['rows']; limit={'sources':40000,'terrain':100000,'weather':100000}[name]
        if not isinstance(rows,list) or len(rows)>limit or (name!='sources' and not rows): raise ValueError(f'{name} 筆數不符限制。')
        item={'provenance':env_text(layer['provenance']),'rows':[]}
        if name!='weather':
            item.update(available_at=env_time(layer['available_at']),valid_from=env_time(layer['valid_from']),valid_to=env_time(layer['valid_to']))
            if item['valid_from']>=item['valid_to']: raise ValueError(f'{name} 有效期間無效。')
        if name=='sources':
            if layer.get('kind') not in ('point','grid') or layer.get('unit')!='kg/year' or layer.get('pollutant')!='PM2.5': raise ValueError('排放資料須標示 point/grid、PM2.5、kg/year。')
            if layer.get('coverage_complete') is not True: raise ValueError('須明確聲明排放涵蓋框內已完整納入指定來源類別，不可用漏資料當零排放。')
            bbox=layer['bbox'];
            if not isinstance(bbox,list) or len(bbox)!=4: raise ValueError('bbox 須為 [西,南,東,北]。')
            w,s,e,n=(env_num(v,-180 if i%2==0 else -90,180 if i%2==0 else 90) for i,v in enumerate(bbox))
            if not w<e or not s<n: raise ValueError('排放涵蓋框無效。')
            item.update(kind=layer['kind'],unit='kg/year',pollutant='PM2.5',coverage_complete=True,bbox=[w,s,e,n])
        elif name=='terrain':
            if layer.get('unit')!='m': raise ValueError('地形高程須標示 m。')
            item['unit']='m'
        elif layer.get('units')!={'temperature_c':'C','humidity_pct':'%','rain_1h_mm':'mm'}:
            raise ValueError('氣象欄位須明確使用 C、%、mm（前一小時累計雨量）。')
        else: item['units']=layer['units']
        seen=set()
        for row in rows:
            lat,lon=env_position(row); r={'lat':lat,'lon':lon}
            if name=='sources':
                ident=env_text(row['id']); key=ident
                if not (w<=lon<=e and s<=lat<=n): raise ValueError('排放座標超出聲明涵蓋框。')
                r.update(id=ident,pm25_kg_year=env_num(row['pm25_kg_year'],0,1e12))
            elif name=='terrain':
                key=(lat,lon);r['elevation_m']=env_num(row['elevation_m'],-500,9000)
            else:
                observed=env_time(row['observed_at']); available=env_time(row['available_at']); ident=env_text(row['id']);key=(ident,observed)
                if available<observed: raise ValueError('氣象公開時間不得早於觀測時間。')
                r.update(id=ident,observed_at=observed,available_at=available,temperature_c=env_num(row['temperature_c'],-80,70),humidity_pct=env_num(row['humidity_pct'],0,100),rain_1h_mm=env_num(row['rain_1h_mm'],0,1000))
            if key in seen: raise ValueError(f'{name} 有重複識別碼／座標／觀測時間。')
            seen.add(key);item['rows'].append(r)
        out[name]=item
    raw=json.dumps(out,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
    if len(raw)>ENV_MAX_BYTES: raise ValueError('標準化環境資料超過 8 MiB；請先裁切研究區域及日期。')
    return out,raw,hashlib.sha256(raw).hexdigest()


class EnvironmentInputs:
    def __init__(self,data,lat,lon):
        self.data=data;self.lat=lat;self.lon=lon
        self.sy=math.pi*6371008.8/180;self.sx=self.sy*math.cos(math.radians(lat))
        if self.sx<1000: raise ValueError('環境模型不支援此中心緯度。')
        self.sources=SpatialBins([(*self.project(r['lat'],r['lon']),r['pm25_kg_year']) for r in data['sources']['rows']],5000)
        self.terrain=SpatialBins([(*self.project(r['lat'],r['lon']),r['elevation_m']) for r in data['terrain']['rows']],1000)
        self.weather_rows=sorted(data['weather']['rows'],key=lambda r:r['observed_at'])
        self.weather=None;self.static_ok=False

    def project(self,lat,lon): return (lon-self.lon)*self.sx,(lat-self.lat)*self.sy

    def at(self,slot):
        self.static_ok=all(self.data[k]['available_at']<=slot and self.data[k]['valid_from']<=slot<self.data[k]['valid_to'] for k in ('sources','terrain'))
        latest={}
        for row in self.weather_rows:
            t=row['observed_at']
            if t>slot: break
            if slot-t<=3600 and row['available_at']<=slot: latest[row['id']]=row
        self.weather=SpatialBins([(*self.project(r['lat'],r['lon']),r['temperature_c'],r['humidity_pct'],r['rain_1h_mm'],r['id']) for r in latest.values()],20000)

    def features(self,lat,lon):
        if not self.static_ok: return None,'static_time'
        w,s,e,n=self.data['sources']['bbox'];x,y=self.project(lat,lon)
        # A full five-km neighborhood must lie inside the declared inventory.
        if not (w+5000/self.sx<=lon<=e-5000/self.sx and s+5000/self.sy<=lat<=n-5000/self.sy): return None,'emission_extent'
        terrain=self.terrain.nearby(x,y,1000)
        if not terrain: return None,'terrain_missing'
        met=self.weather.nearby(x,y,20000)
        if not met: return None,'weather_missing'
        elevation=min(terrain,key=lambda v:(v[0],v[1]))[1][2]
        p=min(met,key=lambda v:(v[0],v[1][5]))[1]
        emissions=sum(q[2]*math.exp(-math.sqrt(ds)/2000) for ds,q in self.sources.nearby(x,y,5000))
        return (1.,math.log1p(emissions/1000),elevation/1000,p[2]/10,p[3]/100,math.log1p(p[4])),''


class EnvironmentalRidge:
    """Streaming fixed-scale ridge on residual y - physical baseline; no held-out fitting."""
    def __init__(self):
        n=len(ENV_FEATURES);self.xx=[[0.]*n for _ in range(n)];self.xy=[0.]*n;self.n=0
    def add(self,x,y):
        self.n+=1
        for i,a in enumerate(x):
            self.xy[i]+=a*y
            for j,b in enumerate(x): self.xx[i][j]+=a*b
    def fit(self):
        if self.n<30: return None
        n=len(self.xy);a=[row[:]+[self.xy[i]] for i,row in enumerate(self.xx)]
        for i in range(1,n): a[i][i]+=ENV_RIDGE*self.n
        for i in range(n):
            pivot=max(range(i,n),key=lambda j:abs(a[j][i]));a[i],a[pivot]=a[pivot],a[i]
            v=a[i][i]
            if not math.isfinite(v) or abs(v)<1e-12: return None
            a[i]=[x/v for x in a[i]]
            for j in range(n):
                if j!=i:
                    v=a[j][i];a[j]=[x-v*y for x,y in zip(a[j],a[i])]
        beta=[r[-1] for r in a]
        return beta if all(map(math.isfinite,beta)) else None
