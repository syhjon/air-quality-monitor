"""Wind and particulate transport rules shared by forecasts and backtests."""

from collections import Counter
from datetime import datetime
import math

def number(value):
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError):
        return None


FORECAST_HORIZONS = tuple(range(5, 61, 5))


FORECAST_DIFFUSIVITIES = (0, 25, 50, 100, 200)


FORECAST_MODEL = 'frozen-wind-backtrace-gaussian-v1'


class SpatialBins:
    def __init__(self, points, cell):
        self.cell = cell
        self.bins = {}
        for p in points:
            self.bins.setdefault(self.key(p[0], p[1]), []).append(p)

    def key(self, x, y):
        return math.floor(x / self.cell), math.floor(y / self.cell)

    def nearby(self, x, y, radius):
        a, b = self.key(x-radius, y-radius)
        c, d = self.key(x+radius, y+radius)
        rr = radius * radius
        found = []
        for i in range(a, c+1):
            for j in range(b, d+1):
                for p in self.bins.get((i, j), ()):
                    ds = (p[0]-x)**2 + (p[1]-y)**2
                    if ds <= rr:
                        found.append((ds, p))
        return found


def wind_vector(speed, direction):
    # Meteorological direction is assumed to be FROM, clockwise from north.
    # The API convention must be checked separately; caller must opt in.
    if not isinstance(speed, (int, float)) or not math.isfinite(speed) or not 0 <= speed <= 60:
        return None
    if speed == 0:
        return 0.0, 0.0
    if not isinstance(direction, (int, float)) or not math.isfinite(direction) or not 0 <= direction <= 360:
        return None
    angle = math.radians(direction)
    return -speed * math.sin(angle), -speed * math.cos(angle)


GRID_PERIOD = 6*3600


GRID_MODEL = 'frozen-grid-wind-backtrace-gaussian-v1'


GRID_MAX_CELLS = 500000


def grid_time(slot):
    return slot - (slot+8*3600)%GRID_PERIOD


class WindGrid:
    """Regular eastward/north-to-south lat/lon grid, earth-relative U/V.
    Missing corners are never replaced by zero; no spatial extrapolation.
    """
    def __init__(self, payload, requested):
        if not isinstance(payload,dict) or payload.get('status')!=200:
            raise ValueError('網格 API 未回傳 status=200。')
        records=payload.get('data')
        if not isinstance(records,list) or len(records)!=1 or not isinstance(records[0],dict):
            raise ValueError('網格 API 必須恰有一筆指定時間資料。')
        fields=records[0].get('grib_json')
        if not isinstance(fields,list): raise ValueError('缺少 GRIB JSON 陣列。')
        uv={}
        for item in fields:
            if not isinstance(item,dict) or not isinstance(item.get('header'),dict): raise ValueError('GRIB header 不合法。')
            h=item['header']; cat=h.get('parameterCategory'); p=h.get('parameterNumber')
            if cat in (1,2) and p in (2,3):
                if p in uv: raise ValueError('U/V 分量重複。')
                uv[p]=item
        if set(uv)!={2,3}: raise ValueError('缺少 U 或 V 分量。')
        def geometry(h):
            nx,ny=h.get('nx'),h.get('ny')
            if type(nx)!=int or type(ny)!=int or nx<2 or ny<2 or nx*ny>GRID_MAX_CELLS: raise ValueError('網格尺寸不支援。')
            vals=[number(h.get(k)) for k in ('lo1','la1','dx','dy')]
            if any(x is None for x in vals): raise ValueError('網格座標不合法。')
            lo,la,dx,dy=vals
            if not -180<=lo<=360 or not -90<=la<=90 or dx<=0 or dy<=0 or (nx-1)*dx>=360 or la-(ny-1)*dy< -90-1e-7: raise ValueError('網格範圍不合法。')
            # Reference renderer reads row-major, eastward, southward.
            if h.get('scanMode',0)!=0 or h.get('gridDefinitionTemplate',0)!=0 or h.get('gridDefinitionTemplateNumber',0)!=0:
                raise ValueError('不支援非標準掃描方式或非經緯度網格。')
            if h.get('uvRelativeToGrid',False) or h.get('windsRelativeToGrid',False): raise ValueError('不支援相對網格座標的風向量。')
            for key,expected in [('lo2',lo+(nx-1)*dx),('la2',la-(ny-1)*dy)]:
                if key in h:
                    val=number(h[key]); delta=abs(val-expected) if val is not None else math.inf
                    if key=='lo2' and val is not None: delta=abs((val-expected+180)%360-180)
                    if delta>1e-4: raise ValueError('網格端點與掃描方向不符。')
            raw=h.get('refTime')
            if not isinstance(raw,str): raise ValueError('缺少風場基準時間。')
            try: ref=datetime.fromisoformat(raw.replace('Z','+00:00'))
            except ValueError: raise ValueError('風場基準時間格式不合法。') from None
            if ref.tzinfo is None: raise ValueError('風場基準時間未標示時區。')
            lead=number(h.get('forecastTime'))
            if lead is None or lead<0 or lead>240: raise ValueError('風場預報時效不合法。')
            if h.get('forecastTimeUnit',1) not in (1,'h','hour','hours'): raise ValueError('風場時效單位不支援。')
            if abs(ref.timestamp()+lead*3600-requested)>1e-6: raise ValueError('風場有效時間與請求時點不符。')
            unit=h.get('parameterUnit',h.get('unit'))
            if unit is not None and str(unit).strip().lower() not in ('m/s','m s-1','m s^-1','m s**-1','m s−1','m/s^1','ms-1'):
                raise ValueError('風場分量不是支援的 m/s 單位。')
            return (nx,ny,lo,la,dx,dy,ref.timestamp(),lead)
        gu=geometry(uv[2]['header']); gv=geometry(uv[3]['header'])
        if gu!=gv or uv[2]['header'].get('parameterCategory')!=uv[3]['header'].get('parameterCategory'): raise ValueError('U/V 網格或時間不一致。')
        self.nx,self.ny,self.lo,self.la,self.dx,self.dy,self.ref,self.lead=gu
        self.slot=requested; self.u=uv[2].get('data');self.v=uv[3].get('data')
        if any(not isinstance(arr,list) or len(arr)!=self.nx*self.ny for arr in (self.u,self.v)): raise ValueError('U/V 陣列長度與網格尺寸不符。')
        self.unit_assumed=any(x['header'].get('parameterUnit',x['header'].get('unit')) is None for x in uv.values())
        self.valid=sum(self.valid_pair(u,v) for u,v in zip(self.u,self.v))
        if not self.valid: raise ValueError('沒有有效風向量。')

    @staticmethod
    def valid_pair(u,v):
        return type(u) in (int,float) and type(v) in (int,float) and math.isfinite(u) and math.isfinite(v) and math.hypot(u,v)<=60

    def velocity(self,lat,lon):
        # Convert equivalent longitude to the grid's eastern interval.
        delta=(lon-self.lo)%360
        if delta>360-1e-9: delta=0.0
        x=delta/self.dx; y=(self.la-lat)/self.dy
        if x>self.nx-1+1e-8 or y< -1e-8 or y>self.ny-1+1e-8: return None
        x=min(self.nx-1,max(0,x));y=min(self.ny-1,max(0,y))
        i=min(int(x),self.nx-2);j=min(int(y),self.ny-2);a=x-i;b=y-j
        inds=(j*self.nx+i,j*self.nx+i+1,(j+1)*self.nx+i,(j+1)*self.nx+i+1)
        weights=((1-a)*(1-b),a*(1-b),(1-a)*b,a*b)
        pairs=[(self.u[z],self.v[z]) for z in inds]
        if not all(self.valid_pair(u,v) for u,v in pairs): return None
        return tuple(sum(w*p[k] for w,p in zip(weights,pairs)) for k in (0,1))

    def metadata(self):
        return dict(slot=self.slot,ref_time=self.ref,forecast_hours=self.lead,nx=self.nx,ny=self.ny,dx=self.dx,dy=self.dy,valid=self.valid,unit_assumed=self.unit_assumed)


def forecast_model(snapshot, wind, minutes, diffusivity):
    """Pure model for V1.9 backtesting. No future observations, network or writes."""
    if minutes not in FORECAST_HORIZONS or diffusivity not in FORECAST_DIFFUSIVITIES:
        raise ValueError('預測時間或擴散參數不支援。')
    if not snapshot.get('available') or not wind.get('available'):
        raise ValueError('本機缺少同時段 PM2.5 或風標資料，無法試算。')
    slot = snapshot['slot']
    grid = wind.get('grid')
    if grid is not None and (not isinstance(grid,WindGrid) or grid.slot!=grid_time(slot) or grid.slot!=wind.get('wind_slot')):
        raise ValueError('網格風場時間不符。')
    if wind.get('slot') != slot or not 0 <= slot-wind['wind_slot'] <= (GRID_PERIOD-1 if grid is not None else 300):
        raise ValueError('風標與空污時間不相符。')
    center = snapshot['center']
    lat0, lon0 = center['lat'], center['lon']
    # Local equirectangular approximation, restricted to regional queries.
    sy = math.pi * 6371008.8 / 180
    sx = sy * math.cos(math.radians(lat0))
    if sx < 1000:
        raise ValueError('中心不適用區域平面座標模型。')
    def project(lat, lon):
        return (lon-lon0)*sx, (lat-lat0)*sy
    def unproject(x, y):
        return lat0+y/sy, lon0+x/sx
    # Coincident devices/stations are averaged first, so duplication does not
    # masquerade as independent spatial support.
    pm_groups = {}
    for ident, lat, lon, pm, flag, *_ in snapshot.get('map_points', []):
        if pm is None or flag or not math.isfinite(pm) or pm < 0:
            continue
        x, y = project(lat, lon)
        pair = pm_groups.setdefault((x, y), [0.0, 0])
        pair[0] += pm; pair[1] += 1
    wind_groups = {}
    for p in (() if grid is not None else wind['points']):
        vector = wind_vector(p['speed'], p['direction'])
        if vector is None:
            continue
        x, y = project(p['lat'], p['lon'])
        g = wind_groups.setdefault((x, y), [0.0, 0.0, 0])
        g[0] += vector[0]; g[1] += vector[1]; g[2] += 1
    if not pm_groups or (grid is None and len(wind_groups) < 2):
        raise ValueError('有效 PM2.5 或獨立風標座標不足（至少兩個風標位置）。')
    pm_bins = SpatialBins([(x,y,s/n) for (x,y),(s,n) in pm_groups.items()], 2000)
    wind_bins = SpatialBins([(x,y,u/n,v/n) for (x,y),(u,v,n) in wind_groups.items()], 15000)
    seconds = minutes*60
    # 500 m is an uncalibrated base interpolation bandwidth, even when K=0.
    sigma = math.sqrt(500**2 + 2*diffusivity*seconds)
    support = min(5000.0, 3*sigma)

    def velocity(x, y):
        if wind.get('regional_bounds') is not None:
            w,s,e,n=wind['regional_bounds']; lat,lon=unproject(x,y)
            if not (s<=lat<=n and w<=lon<=e):return None
        if grid is not None:
            return grid.velocity(*unproject(x,y))
        nearest = sorted(wind_bins.nearby(x,y,30000), key=lambda v:v[0])[:4]
        if len(nearest) < 2 or nearest[0][0] > 20000**2:
            return None
        weights = [1/max(ds,500**2) for ds,_ in nearest]
        total = sum(weights)
        return (sum(w*p[2] for w,(_,p) in zip(weights,nearest))/total,
                sum(w*p[3] for w,(_,p) in zip(weights,nearest))/total)

    points = []
    skipped = Counter()
    for row in snapshot['rows']:
        x, y = project(row['lat'],row['lon'])
        x0,y0=x,y
        # Backtrace from target location in five-minute steps. Wind is frozen
        # at the initialization time; this is not a meteorological forecast.
        for _ in range(minutes//5):
            uv = velocity(x,y)
            if uv is None:
                break
            x -= uv[0]*300; y -= uv[1]*300
        else:
            nearby = pm_bins.nearby(x,y,support)
            if len(nearby) < 3 or min(ds for ds,_ in nearby) > min(2000.0,support)**2:
                skipped['pm_support'] += 1
                continue
            weights = [math.exp(-ds/(2*sigma*sigma)) for ds,_ in nearby]
            predicted = sum(w*p[2] for w,(_,p) in zip(weights,nearby))/sum(weights)
            # Nonnegative weighted mean; no emission/removal or mass-conservation claim.
            back_lat,back_lon=unproject(x,y)
            points.append({'id':row['id'],'hardware_id':row.get('hardware_id',row['device']),
                'lat':row['lat'],'lon':row['lon'],'pm25':predicted,'observed':row['pm25'],
                'support_count':len(nearby),'nearest_pm_m':math.sqrt(min(ds for ds,_ in nearby)),
                'back_lat':back_lat,'back_lon':back_lon,'transport_m':math.hypot(x-x0,y-y0)})
            continue
        skipped['wind_support'] += 1
    center_hardware=center.get('hardware_id',center['device'])
    center_prediction=next((p for p in points if p['hardware_id']==center_hardware),None)
    vals=[p['pm25'] for p in points]
    paired=[p for p in points if p['observed'] is not None]
    return {'model':GRID_MODEL if grid is not None else FORECAST_MODEL,'slot':slot,'target_slot':slot+seconds,
            'wind_slot':wind['wind_slot'],'minutes':minutes,'diffusivity':diffusivity,
            'sigma_m':sigma,'pm_support_radius_m':support,'target_count':len(snapshot['rows']),
            'predicted_count':len(points),'skipped':dict(skipped),'points':points,
            'center_prediction':center_prediction,'mean':sum(vals)/len(vals) if vals else None,
            'paired_observed_mean':sum(p['observed'] for p in paired)/len(paired) if paired else None,
            'paired_predicted_mean':sum(p['pm25'] for p in paired)/len(paired) if paired else None,
            'paired_count':len(paired),'wind_positions':len(wind_groups),'pm_positions':len(pm_groups),
            'experimental':True,'wind_assumption':('grid U east / V north; m/s; retrospective availability unverified' if grid is not None else 'm/s; meteorological FROM degrees; unverified API convention')}
