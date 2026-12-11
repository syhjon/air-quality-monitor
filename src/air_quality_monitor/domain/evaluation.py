"""Backtest validation, thresholds and prediction error metrics."""

import math
from collections import Counter
from datetime import datetime

from ..aq_forecast import (
    FORECAST_DIFFUSIVITIES,
    FORECAST_HORIZONS,
    SpatialBins,
    wind_vector,
)
from ..domain.geo import distance_m
from ..domain.time_slots import STEP, TAIPEI, expected_slot


def validate_grid_backtest(q):
    if q.get('grid_assumption') is not True: raise ValueError('須確認網格 U/V、時間及事後資料限制。')
    config=validate_backtest(q)
    config.update(grid_comparison=True,grid_download=q.get('grid_download') is True)
    return config


BACKTEST_LIMIT = 288


BACKTEST_INTERVALS = (5, 10, 15, 30, 60, 120, 180, 360, 720, 1440)


class ErrorMetrics:
    def __init__(self):
        self.n = 0
        self.abs = self.sq = self.bias = self.mean_y = self.m2 = 0.0

    def add(self, predicted, actual):
        e = predicted - actual
        self.n += 1
        self.abs += abs(e); self.sq += e*e; self.bias += e
        delta = actual-self.mean_y
        self.mean_y += delta/self.n
        self.m2 += delta*(actual-self.mean_y)

    def result(self):
        n = self.n
        return {'n':n, 'mae':self.abs/n if n else None,
                'rmse':math.sqrt(self.sq/n) if n else None,
                'bias':self.bias/n if n else None,
                'r2':1-self.sq/self.m2 if n>1 and self.m2>0 else None}


def validate_backtest(q):
    if q.get('assumption')!='from_mps': raise ValueError('須同意暫定風向來向及風速 m/s 假設。')
    a,b=int(q['start']),int(q['end']); h=int(q['minutes']); k=float(q['diffusivity']); stride=int(q['stride'])
    lat,lon,radius=float(q['lat']),float(q['lon']),float(q['radius'])
    if h not in FORECAST_HORIZONS or k not in FORECAST_DIFFUSIVITIES or stride not in BACKTEST_INTERVALS:
        raise ValueError('預測時間、擴散係數或抽樣間隔不支援。')
    if not all(map(math.isfinite,(lat,lon,radius))) or not -90<=lat<=90 or not -180<=lon<=180 or not 0<=radius<=100:
        raise ValueError('中心座標或半徑不合法。')
    if a<0 or b<a or a%STEP or b%STEP or b+h*60>expected_slot():
        raise ValueError('須選擇五分鐘刻度；最後起算時間加上預測長度不得超過預期最新時點。')
    if b-a>30*86400: raise ValueError('單次回測最多 30 天。')
    n=(b-a)//(stride*60)+1
    if n>BACKTEST_LIMIT: raise ValueError(f'共有 {n} 個起算時點，最多 {BACKTEST_LIMIT} 個；請增加抽樣間隔。')
    return dict(start=a,end=b,minutes=h,diffusivity=k,stride=stride,lat=lat,lon=lon,radius=radius,total=n)


# V1.11: marginal stratification, not parameter selection or new model inputs.
# Bounded number of groups, independent of station count and archive length.
BACKTEST_STRATA = {
    'region': [('center','中心（同座標）'),('ne','東北象限'),('se','東南象限'),('sw','西南象限'),('nw','西北象限')],
    'distance': [('0_1','0–<1 km'),('1_3','1–<3 km'),('3_5','3–<5 km'),('5_10','5–<10 km'),('10_plus','≥10 km')],
    'wind': [('calm','0–<0.3 m/s'),('low','0.3–<2 m/s'),('medium','2–<5 m/s'),('high','≥5 m/s'),('unknown','風場支持不足／缺漏')],
    'time': [('00','00:00–05:59'),('06','06:00–11:59'),('12','12:00–17:59'),('18','18:00–23:59')],
}


def backtest_wind_speed(wind, lat0, lon0):
    """Local starting-position vector magnitude; same IDW geometry/support as V1.8.
    This is not the speed along the complete backtrace, nor a station speed mean.
    """
    if not wind or not wind.get('available'):
        return lambda lat, lon: None
    sy=math.pi*6371008.8/180; sx=sy*math.cos(math.radians(lat0))
    if sx<1000: return lambda lat, lon: None
    groups={}
    for p in wind['points']:
        vector=wind_vector(p['speed'],p['direction'])
        if vector is None: continue
        key=((p['lon']-lon0)*sx,(p['lat']-lat0)*sy)
        g=groups.setdefault(key,[0.0,0.0,0]);g[0]+=vector[0];g[1]+=vector[1];g[2]+=1
    if len(groups)<2: return lambda lat, lon: None
    bins=SpatialBins([(x,y,u/n,v/n) for (x,y),(u,v,n) in groups.items()],15000)
    def speed_at(lat,lon):
        x,y=(lon-lon0)*sx,(lat-lat0)*sy
        nearby=sorted(bins.nearby(x,y,30000),key=lambda item:item[0])[:4]
        if len(nearby)<2 or nearby[0][0]>20000**2: return None
        weights=[1/max(ds,500**2) for ds,_ in nearby]; total=sum(weights)
        u=sum(w*p[2] for w,(_,p) in zip(weights,nearby))/total
        v=sum(w*p[3] for w,(_,p) in zip(weights,nearby))/total
        return math.hypot(u,v)
    return speed_at


class BacktestStrata:
    def __init__(self, ks, lat, lon):
        self.ks=tuple(ks);self.lat=lat;self.lon=lon;self.groups={}

    def add(self, slot, row, actual, predictions, speed_at):
        lat,lon=row['lat'],row['lon']; baseline=row['pm25']
        # Normalize longitude difference for the antimeridian. Axis ties go north/east.
        dx=(lon-self.lon+180)%360-180;dy=lat-self.lat
        region='center' if dx==0 and dy==0 else ('n' if dy>=0 else 's')+('e' if dx>=0 else 'w')
        distance=distance_m(self.lat,self.lon,lat,lon)/1000
        radial='0_1' if distance<1 else '1_3' if distance<3 else '3_5' if distance<5 else '5_10' if distance<10 else '10_plus'
        speed=speed_at(lat,lon)
        wind='unknown' if speed is None else 'calm' if speed<.3 else 'low' if speed<2 else 'medium' if speed<5 else 'high'
        local_hour=datetime.fromtimestamp(slot,TAIPEI).hour
        period=f'{local_hour//6*6:02d}'
        valid={k:p for k,p in predictions.items() if p is not None and math.isfinite(p)}
        common=all(k in valid for k in self.ks)
        for axis,key in [('region',region),('distance',radial),('wind',wind),('time',period)]:
            g=self.groups.get((axis,key))
            if g is None:
                g={'eligible':0,'origins':set(),'scored':set(),'own':Counter(),'baseline':ErrorMetrics(),
                   'all_baseline':ErrorMetrics(),'models':{k:ErrorMetrics() for k in self.ks}}
                self.groups[(axis,key)]=g
            g['eligible']+=1;g['origins'].add(slot);g['all_baseline'].add(baseline,actual)
            for k in valid: g['own'][k]+=1
            if common:
                g['scored'].add(slot);g['baseline'].add(baseline,actual)
                for k in self.ks: g['models'][k].add(valid[k],actual)

    def result(self):
        def skill(m,b,key):
            return 1-m[key]/b[key] if m[key] is not None and b[key] is not None and b[key]>0 else None
        out={}
        for axis,defs in BACKTEST_STRATA.items():
            rows=[]
            for key,label in defs:
                g=self.groups.get((axis,key));eligible=g['eligible'] if g else 0
                baseline=g['baseline'].result() if g else ErrorMetrics().result()
                scored=len(g['scored']) if g else 0;models=[]
                for k in self.ks:
                    m=g['models'][k].result() if g else ErrorMetrics().result();own=g['own'][k] if g else 0
                    models.append({'k':k,'metrics':m,'own_paired':own,'own_coverage':own/eligible if eligible else None,
                                   'mae_skill':skill(m,baseline,'mae'),'rmse_skill':skill(m,baseline,'rmse')})
                rows.append({'key':key,'label':label,'eligible':eligible,'paired':baseline['n'],
                             'eligible_origins':len(g['origins']) if g else 0,'scored_origins':scored,
                             'coverage':baseline['n']/eligible if eligible else None,
                             'low_sample':baseline['n']<30 or scored<10,'baseline':baseline,
                             'all_eligible_baseline':g['all_baseline'].result() if g else ErrorMetrics().result(),'models':models})
            out[axis]=rows
        return out


# V1.10: compare K on an identical intersection of scored device/time pairs.
# Freeze the calibration winner before reading any validation origin. The gap
# excludes calibration targets at or after the first validation origin.
def validate_backtest_comparison(q):
    values=q.get('diffusivities')
    if not isinstance(values,list) or not 2<=len(values)<=len(FORECAST_DIFFUSIVITIES):
        raise ValueError('請選擇 2 至 5 組不同擴散係數。')
    if any(type(k) not in (int,float) or k not in FORECAST_DIFFUSIVITIES for k in values) or len(set(values))!=len(values):
        raise ValueError('擴散係數不支援或重複。')
    config=validate_backtest({**q,'diffusivity':values[0]})
    slots=list(range(config['start'],config['end']+1,config['stride']*60))
    split=int(len(slots)*.7)
    if split<1 or split>=len(slots): raise ValueError('比較至少需要兩個起算時點。')
    boundary=slots[split]
    calibration=[t for t in slots[:split] if t+config['minutes']*60<boundary]
    validation=slots[split:]
    if not calibration: raise ValueError('校準與驗證間隔不足；請增加日期範圍或抽樣間隔。')
    config.update(comparison=True,diffusivities=sorted(values),requested_total=len(slots),
                  total=len(calibration)+len(validation),validation_start=boundary,
                  calibration_total=len(calibration),validation_total=len(validation),
                  embargoed=len(slots)-len(calibration)-len(validation))
    return config


# V2.0 RC1: prospective-style temporal protocol on a frozen retrospective archive.
# This mode evaluates IDW K only; grid/environment remain separate research modes.
RC_PROTOCOL = 'idw-temporal-60-20-20-v1'


RC_THRESHOLDS = {'min_pairs':100,'min_origins':10,'min_coverage':.8,'min_origin_coverage':.8,'min_mae_skill':.05}


def validate_release_backtest(q):
    values=q.get('diffusivities')
    # Reuse existing candidate/parameter validation, including supported K and max work.
    config=validate_backtest_comparison(q)
    if 50 not in values: raise ValueError('正式候選驗證必須包含現行基準 K=50。')
    slots=list(range(config['start'],config['end']+1,config['stride']*60))
    b1,b2=slots[len(slots)*3//5],slots[len(slots)*4//5]
    h=config['minutes']*60
    parts={'calibration':[t for t in slots if t+h<b1],
           'screening':[t for t in slots if t>=b1 and t+h<b2],
           'test':[t for t in slots if t>=b2]}
    if min(map(len,parts.values()))<RC_THRESHOLDS['min_origins']:
        raise ValueError('校準、篩選及最終測試各須至少 10 個起算時點（跨界排除後）；請增加期間或縮短抽樣間隔。')
    config.pop('comparison',None);config.pop('validation_total',None)
    config.update(release_validation=True,validation_start=b1,test_start=b2,
                  calibration_total=len(parts['calibration']),screening_total=len(parts['screening']),test_total=len(parts['test']),
                  total=sum(map(len,parts.values())),embargoed=len(slots)-sum(map(len,parts.values())))
    return config


def release_gate(phase,selected_k,improvement=True):
    t=RC_THRESHOLDS;c=phase['counts'];base=phase['baseline']
    selected=next((m for m in phase['models'] if m['k']==selected_k),None)
    default=next((m for m in phase['models'] if m['k']==50),None)
    checks={'completed':phase['processed']==phase['total'], 'pairs':c.get('paired',0)>=t['min_pairs'],
            'origins':c.get('scored_origins',0)>=t['min_origins'],
            'coverage':phase['coverage'] is not None and phase['coverage']>=t['min_coverage'],
            'origin_coverage':c.get('scored_origins',0)/max(1,phase['total'])>=t['min_origin_coverage'],
            'selected_present':selected is not None and selected['metrics']['n']>0}
    if improvement:
        m=selected['metrics'] if selected else {};d=default['metrics'] if default else {}
        checks.update(persistence_mae=bool(base['mae'] and m.get('mae') is not None and m['mae']<=base['mae']*(1-t['min_mae_skill'])),
                      persistence_rmse=bool(base['rmse'] is not None and m.get('rmse') is not None and m['rmse']<=base['rmse']),
                      default_mae=bool(d.get('mae') is not None and m.get('mae') is not None and m['mae']<=d['mae']),
                      default_rmse=bool(d.get('rmse') is not None and m.get('rmse') is not None and m['rmse']<=d['rmse']))
    return {'passed':all(checks.values()),'checks':checks}


# V2.0 RC3: fit on calibration, select on screening, lock before holdout.
UNIFIED_PROTOCOL = 'multi-model-temporal-60-20-20-v1'


def unified_gate(phase,selected,improvement):
    # Reuse the existing engineering thresholds without changing RC1.
    aliases={m['id']:(50 if m['id']=='idw:50' else m['id']) for m in phase['models']}
    adapted={**phase,'models':[{**m,'k':aliases[m['id']]} for m in phase['models']]}
    return release_gate(adapted,aliases.get(selected),improvement)
