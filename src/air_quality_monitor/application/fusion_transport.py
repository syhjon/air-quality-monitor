"""Regional fusion transport experiment and holdout evaluation."""

import hashlib
import math
from collections import Counter

from ..aq_forecast import forecast_model
from ..domain.evaluation import ErrorMetrics
from ..domain.fusion import fusion_nearest, fusion_predictions, fusion_vectors
from ..domain.geo import distance_m
from ..domain.regional import REGIONAL_SOURCES
from ..domain.time_slots import hour_of
from ..model_version import RC4_CODE_SHA
from ..serialization import registry_json

# V2.0 RC9: opt-in regional fusion transport research. Uses the existing
# physical transport kernel, not a replacement for the deployed/default model.
RC9_PROTOCOL='aq-regional-fused-transport-v1'


RC9_MODELS=('idw50','persistence','fused_wind_transport','regional_pm25','hybrid')


def rc9_digest(result):
    return hashlib.sha256(registry_json({k:v for k,v in result.items() if k!='result_sha256'})).hexdigest()


def rc9_scope(bbox,lat,lon,radius):
    w,s,e,n=bbox
    # Same local projection as forecast_model; geographic circle also checked.
    dy=math.degrees(radius*1000/6371008.8)
    if abs(lat)+dy>=89:raise ValueError('區域傳輸不支援極區。')
    dx=max(dy/math.cos(math.radians(lat)),math.degrees(math.asin(math.sin(math.radians(dy))/math.cos(math.radians(lat)))))
    if not (s<=lat-dy and lat+dy<=n and w<=lon-dx and lon+dx<=e):raise ValueError('研究半徑必須完整位於兩份來源融合報告範圍內。')


def rc9_load_fits(conn,pm_path,wind_path,minutes,lat,lon,radius, *, read_report, replay_fusion):
    fits={}
    for kind,path in (('pm25',pm_path),('wind',wind_path)):
        raw=read_report(path);cfg=raw['config']
        evidence=replay_fusion(conn,path,kind,cfg['start'],cfg['end'])
        if not evidence.get('passed'):raise ValueError(f'{kind} RC7 報告未通過重現：{evidence.get("reason", "")}')
        if cfg['lead_minutes']!=minutes:raise ValueError('兩份 RC7 提前時間須等於本次預測長度。')
        fit=evidence['fit'];dim=1 if kind=='pm25' else 2
        if len(fit['weights'])!=2 or abs(sum(fit['weights'])-1)>1e-9 or any(not 0<=v<=1 for v in fit['weights']) or len(fit['bias'])!=2 or any(len(v)!=dim or any(not math.isfinite(x) for x in v) for v in fit['bias']):raise ValueError('來源校準係數不合法。')
        rc9_scope(cfg['bbox'],lat,lon,radius)
        fits[kind]=dict(config=cfg,fit=fit,sha256=evidence['report_sha256'])
    if fits['pm25']['config']['bbox']!=fits['wind']['config']['bbox']:raise ValueError('兩份來源融合報告 bbox 須一致。')
    # A later experiment cannot reuse the calibration/screening/test labels of RC7.
    latest=max(x['config']['end']+max(3600,x['config']['purge_seconds']) for x in fits.values())
    return fits,latest


def rc9_external(load_rows,kind,valid,cut,fit,targets):
    cfg=fit['config'];w,s,e,n=cfg['bbox'];km=cfg['max_distance_km'];pad=km/110
    mx=max(abs(s),abs(n))+pad;lp=180 if mx>=89 else min(180,pad/max(.001,math.cos(math.radians(mx))))
    bounds=(max(-90,s-pad),min(90,n+pad),max(-180,w-lp),min(180,e+lp))
    sources=[k for k,v in REGIONAL_SOURCES.items() if v['kind']==kind];data=[];meta={}
    for src in sources:
        rows,m=load_rows(src,valid,cut,bounds,cfg['tolerance_seconds'],cfg['allow_unknown_run'])
        # Even an as-of forecast must not select an invalid pre-run valid time.
        if m and (m['received']>cut or (m['run'] is not None and (m['run']>cut or m['valid']<m['run']))):raise ValueError('外部模式時間不一致。')
        lo,hi=(0,10000) if kind=='pm25' else (-150,150)
        rows=[r for r in rows if all(isinstance(v,(int,float)) and math.isfinite(v) and lo<=v<=hi for v in fusion_vectors(kind,r))]
        data.append(fusion_nearest(rows,targets,km));meta[src]=m
    out=[]
    for target,a,b in zip(targets,*data):
        if not a or not b or not (s<=target[0]<=n and w<=target[1]<=e):out.append(None);continue
        value=fusion_predictions(kind,[fusion_vectors(kind,a[0]),fusion_vectors(kind,b[0])],fit['fit'])['fusion']
        if not all(math.isfinite(v) for v in value):out.append(None);continue
        out.append((value,[dict(source=src,valid=r[0][0],lat=r[0][1],lon=r[0][2],distance_m=r[1]) for src,r in zip(sources,(a,b))]))
    return out,meta


def rc9_origin(arc,slot,lat,lon,radius,minutes,fits,alpha=None,issued=None,origin=None):
    # No target observation is read here. Issued is set for prospective inference.
    if origin is None:origin=arc.snapshot(slot,lat,lon,radius,True)
    target=slot+minutes*60
    result=dict(slot=slot,target_slot=target,rows=[],source_metadata={},reason='',wind_anchor_count=0)
    if not origin or not origin['rows']:
        result['reason']='起算 PM2.5 缺漏';return result
    if issued is not None:
        manifest=arc.manifest.get(f'pm:{hour_of(slot)}')
        if not manifest or not slot<=manifest['fetched']<=issued:raise ValueError('起算觀測封存時間不符合實際發出時間。')
    w,s,e,n=fits['wind']['config']['bbox'];anchors=sorted({(p['lat'],p['lon']) for p in arc.wind_catalog.values() if s<=p['lat']<=n and w<=p['lon']<=e})
    if len(anchors)>2000:raise ValueError('風場取樣錨點超過 2000，請縮小研究區域。')
    # Wind calibration was made at a given forecast lead: use wind valid at
    # origin, issued no later than origin minus that lead (not target wind).
    vectors,meta=rc9_external(arc.regional_rows,'wind',slot,slot-minutes*60,fits['wind'],anchors)
    result['source_metadata']['wind']=meta;points=[]
    for (y,x),item in zip(anchors,vectors):
        if item is None:continue
        u,v=item[0];speed=math.hypot(u,v)
        if speed>60:continue # existing transport kernel's accepted wind range
        direction=math.degrees(math.atan2(-u,-v))%360 if speed else 0.
        points.append(dict(lat=y,lon=x,speed=speed,direction=direction))
    result['wind_anchor_count']=len(points)
    local=arc.wind(slot)
    if issued is not None:
        m=arc.manifest.get(f'wind:{hour_of(slot)}')
        if not m or not local['wind_slot']<=m['fetched']<=issued:local={'available':False}
    def run(wind):
        if not wind.get('available'):return {}
        try:return {p['hardware_id']:p for p in forecast_model(origin,wind,minutes,50)['points']}
        except ValueError:return {}
    base=run(local)
    transported=run(dict(available=len(points)>=2,slot=slot,wind_slot=slot,points=points,regional_bounds=(w,s,e,n)))
    # Reject paths with endpoints outside calibrated scope, in addition to
    # per-step region checks inside the transport kernel.
    transported={k:p for k,p in transported.items() if s<=p['back_lat']<=n and w<=p['back_lon']<=e}
    targets=[(p['lat'],p['lon']) for p in origin['rows']]
    external,meta=rc9_external(arc.regional_rows,'pm25',target,slot,fits['pm25'],targets);result['source_metadata']['pm25']=meta
    for p,q in zip(origin['rows'],external):
        k=p['hardware_id'];a=transported.get(k);b=base.get(k)
        v=dict(persistence=p['pm25'],idw50=b['pm25'] if b else None,fused_wind_transport=a['pm25'] if a else None,regional_pm25=q[0][0] if q else None,hybrid=None)
        if alpha is not None and a is not None and q is not None:v['hybrid']=alpha*a['pm25']+(1-alpha)*q[0][0]
        result['rows'].append(dict(hardware_id=k,lat=p['lat'],lon=p['lon'],predictions=v,pm25_matches=q[1] if q else None,back_lat=a['back_lat'] if a else None,back_lon=a['back_lon'] if a else None,transport_m=a['transport_m'] if a else None,support_count=a['support_count'] if a else None))
    if not any(p['predictions']['fused_wind_transport'] is not None and p['predictions']['regional_pm25'] is not None for p in result['rows']):result['reason']='外部風場／PM2.5 或原有空間支持不足'
    return result


def rc9_gate(phase,skill=False):
    p=phase;ms=p['metrics'];checks=dict(pairs=p['common']>=100,origins=p['scored_origins']>=10,coverage=p['eligible']>0 and p['common']/p['eligible']>=.8,time_coverage=p['scored_origins']/p['planned']>=.8)
    if skill:
        f=ms['hybrid'];b=ms['persistence'];checks.update(persistence_skill=bool(b['mae'] and f['mae'] is not None and f['mae']<=.95*b['mae']),not_worse_mae=f['mae'] is not None and all(ms[k]['mae'] is not None and f['mae']<=ms[k]['mae']+1e-10 for k in RC9_MODELS if k!='hybrid'),not_worse_rmse=f['rmse'] is not None and all(ms[k]['rmse'] is not None and f['rmse']<=ms[k]['rmse']+1e-10 for k in RC9_MODELS if k!='hybrid'))
    return dict(passed=all(checks.values()),checks=checks)


def rc9_backtest(conn,fits,earliest,config, *, archive_factory):
    a,b,h,stride,lat,lon,radius=(config[k] for k in ('start','end','minutes','stride','lat','lon','radius'))
    if a<=earliest:raise ValueError('RC9 起算期間須晚於兩份 RC7 完整研究期間及隔離間距。')
    times=list(range(a,b+1,stride*60));b1,b2=times[len(times)*3//5],times[len(times)*4//5]
    gap=max(h*60,3600+2*max(x['config']['tolerance_seconds'] for x in fits.values()))
    parts={'calibration':[t for t in times if t+gap<b1],'screening':[t for t in times if b1<=t and t+gap<b2],'test':[t for t in times if t>=b2]}
    if min(map(len,parts.values()))<10:raise ValueError('隔離後每階段須至少 10 個時點。')
    arc=archive_factory(conn);alpha=None;decision='insufficient';phases={};series=[];num=den=0.
    for phase,slots in parts.items():
        metrics={k:ErrorMetrics() for k in RC9_MODELS if phase!='calibration' or k!='hybrid'};own=Counter();common=eligible=scored=0
        for slot in slots:
            p=rc9_origin(arc,slot,lat,lon,radius,h,fits,alpha)
            # All predictions are frozen before reading the target observation.
            actual=arc.snapshot(slot+h*60,lat,lon,radius);lookup={r['hardware_id']:r for r in actual['rows']} if actual else {}
            c=e=0;per={k:ErrorMetrics() for k in metrics}
            for row in p['rows']:
                y=lookup.get(row['hardware_id']);v=row['predictions']
                if y is None or distance_m(row['lat'],row['lon'],y['lat'],y['lon'])>100:continue
                y=y['pm25'];eligible+=1;e+=1
                for k in metrics:own[k]+=int(v[k] is not None)
                if any(v[k] is None for k in metrics):continue
                common+=1;c+=1
                for k,m in metrics.items():m.add(v[k],y);per[k].add(v[k],y)
                if phase=='calibration':
                    d=v['fused_wind_transport']-v['regional_pm25'];num+=d*(y-v['regional_pm25']);den+=d*d
            scored+=int(c>0);series.append(dict(phase=phase,slot=slot,target_slot=slot+h*60,eligible=e,common=c,source_metadata=p['source_metadata'],wind_anchor_count=p['wind_anchor_count'],reason=p['reason'],metrics={k:m.result() for k,m in per.items()}))
        r=dict(planned=len(slots),scored_origins=scored,eligible=eligible,common=common,coverage=common/eligible if eligible else None,own_paired=dict(own),metrics={k:m.result() for k,m in metrics.items()});r['gate']=rc9_gate(r,phase!='calibration');phases[phase]=r
        if not r['gate']['passed']:
            decision={'calibration':'insufficient','screening':'screening_failed','test':'test_failed'}[phase];break
        if phase=='calibration':
            if den<=1e-12*common:decision='unidentifiable';break
            alpha=max(0.,min(1.,num/den))
        elif phase=='test':decision='diagnostic_pass'
    result=dict(protocol=RC9_PROTOCOL,code_sha256=RC4_CODE_SHA,config=config,source_reports={k:v['sha256'] for k,v in fits.items()},source_fits=fits,alpha=alpha,decision=decision,phases=phases,series=series,manifest=arc.manifest,embargoed=len(times)-sum(map(len,parts.values())),deployable=False,warning='研究性回溯：WoT 封存及座標可能事後更新；外部風場在起算時有效、固定不變，使用風標位置作為取樣錨點；外部 PM2.5 在目標時有效、於起算前取得。CAMS 起算未知例外。未接入地圖部署或前瞻登錄簿。')
    result['result_sha256']=rc9_digest(result);return result
