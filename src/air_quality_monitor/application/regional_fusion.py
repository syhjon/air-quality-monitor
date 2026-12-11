"""As-of regional calibration, common samples and report replay."""

import hashlib
import math
import sqlite3
from collections import Counter

from ..aq_forecast import wind_vector
from ..domain.environment import env_time
from ..domain.fusion import (
    REGIONAL_FUSION_PROTOCOL,
    REGIONAL_FUSION_THRESHOLDS,
    fusion_fit,
    fusion_gate,
    fusion_nearest,
    fusion_predictions,
    fusion_scores,
    fusion_vectors,
)
from ..domain.regional import REGIONAL_SOURCES, regional_bbox, regional_targets
from ..domain.time_slots import STEP, WIND_STEP, expected_slot
from ..serialization import registry_json


def regional_fusion(kind,start,end,bbox,spacing,stride=60,lead=60,tolerance=0,km=60,reference_km=5,wind_assumption=False,allow_unknown=False,retrospective=False,audit_conn=None, *, initialize, open_archive):
    start,end=env_time(start),env_time(end)
    if kind not in ('pm25','wind') or kind=='wind' and not wind_assumption:raise ValueError('風場校準須明確確認 WoT 風速與方向假設。')
    if type(stride) is not int or not 5<=stride<=1440 or stride%5 or type(lead) is not int or not 5<=lead<=1440 or lead%5:raise ValueError('間隔及提前時間須為 5～1440 分鐘、5 的倍數。')
    if start%STEP or end%STEP or not start<=end<=expected_slot() or end-start>30*86400:raise ValueError('目標期間須為已到達的五分鐘時點，最長 30 天。')
    if type(tolerance) is not int or not 0<=tolerance<=1800 or not 0<km<=200 or not 0<reference_km<=20:raise ValueError('配對容許差或距離超限。')
    if kind=='wind' and (start%WIND_STEP or stride*60%WIND_STEP):raise ValueError('風場校準起點及間隔須對齊 10 分鐘。')
    if allow_unknown and (kind!='pm25' or retrospective):raise ValueError('未知起算時間例外僅適用 PM2.5 的取得時間限制模式。')
    if kind=='pm25' and not retrospective and not allow_unknown:raise ValueError('CAMS 未提供可驗證起算時間；請明確指定 --regional-fusion-allow-unknown-run，或選擇事後診斷模式。')
    targets=regional_targets(bbox,spacing);slots=list(range(start,end+1,stride*60))
    if not 50<=len(slots)<=288:raise ValueError('須有 50～288 個目標時點。')
    b1,b2=slots[len(slots)*3//5],slots[len(slots)*4//5]
    # Purge potential averaging windows and overlapping time tolerance across splits.
    gap=max(2*tolerance+3600,0 if retrospective else lead*60)
    parts={'calibration':[t for t in slots if t+gap<b1], 'screening':[t for t in slots if b1<=t and t+gap<b2], 'test':[t for t in slots if t>=b2]}
    if min(map(len,parts.values()))<REGIONAL_FUSION_THRESHOLDS['min_times']:raise ValueError('切分及隔離後每階段須至少 10 個時點。')
    sources=[k for k,v in REGIONAL_SOURCES.items() if v['kind']==kind];w,s,e,n=bbox;pad=km/110
    max_lat=min(90,max(abs(s),abs(n))+pad);lon_pad=180 if max_lat>=89 else min(180,pad/max(.001,math.cos(math.radians(max_lat))))
    west,east=w-lon_pad,e+lon_pad
    if west< -180 or east>180:west,east=-180,180
    bounds=(s-pad,n+pad,west,east)
    config=dict(kind=kind,start=start,end=end,bbox=bbox,spacing=spacing,stride_minutes=stride,lead_minutes=None if retrospective else lead,tolerance_seconds=tolerance,max_distance_km=km,reference_distance_km=reference_km,wind_assumption=wind_assumption,allow_unknown_run=allow_unknown,retrospective=retrospective,purge_seconds=gap)
    if audit_conn is None:initialize()
    phases={};fit=None;decision='insufficient';manifest={};series=[]
    with open_archive(audit_conn, query_only=True) as view:
        # Missing local archive is a data blocker, not a reason to fabricate labels.
        try:arc=view.observations()
        except sqlite3.OperationalError as exc:raise ValueError('缺少既有 WoT 空品／風標封存；請先累積本機資料。') from exc
        for phase,times in parts.items():
            pairs=[];coverage=Counter();scored=0
            for t in times:
                cut=None if retrospective else t-lead*60;data=[];meta={}
                for src in sources:
                    rows,m=view.regional_rows(src,t,cut,bounds,tolerance,allow_unknown);data.append(fusion_nearest(rows,targets,km));meta[src]=m
                if kind=='pm25':
                    p=arc.snapshot(t,0,0,1,True);refs=[(t,y,x,v,None,None) for _,y,x,v,_ in p['map_points']] if p else []
                else:
                    p=arc.wind(t);refs=[]
                    if p['wind_slot']==t:
                        for r in p['points']:
                            v=wind_vector(r['speed'],r['direction'])
                            if v is not None:refs.append((t,r['lat'],r['lon'],None,*v))
                ref=fusion_nearest(refs,targets,reference_km);candidates=[]
                for i,(r,a,b) in enumerate(zip(ref,*data)):
                    for key,v in zip(['wot',*sources],(r,a,b)):coverage[key]+=int(v is not None)
                    if r and a and b:candidates.append((r[1],i,r,a,b))
                # One local reference location per time; repeated coarse-model
                # cells remain correlated and are explicitly counted below.
                seen=set();used=[]
                for _,i,r,a,b in sorted(candidates,key=lambda z:(z[0],z[1])):
                    key=(r[0][1],r[0][2])
                    if key in seen:continue
                    seen.add(key);p=dict(t=t,anchor=targets[i],reference=fusion_vectors(kind,r[0]),values=[fusion_vectors(kind,a[0]),fusion_vectors(kind,b[0])],matches=[dict(valid=v[0][0],lat=v[0][1],lon=v[0][2],distance_m=v[1]) for v in (r,a,b)])
                    used.append(p);pairs.append(p)
                scored+=bool(used);series.append(dict(phase=phase,t=t,cutoff=cut,source_metadata=meta,pairs=used,common_before_dedup=len(candidates),reference_matches=sum(r is not None for r in ref)))
            total=len(times)*len(targets);common=len(pairs)
            report=dict(times=len(times),scored_times=scored,common=common,total=total,coverage=common/total,time_coverage=scored/len(times),individual_coverage={k:coverage[k]/total for k in ['wot',*sources]},unique_source_matches={src:len({(p['matches'][i+1]['valid'],p['matches'][i+1]['lat'],p['matches'][i+1]['lon']) for p in pairs}) for i,src in enumerate(sources)},metrics=fusion_scores(kind,pairs,fit))
            phases[phase]=report
            if phase=='calibration':
                report['gate']=fusion_gate(report)
                if not report['gate']['passed']:break
                fit=fusion_fit(kind,pairs)
                if fit is None:decision='unidentifiable';break
                report['metrics']=fusion_scores(kind,pairs,fit) # in-sample, explicitly not independent
                for pair in pairs:pair['predictions']=fusion_predictions(kind,pair['values'],fit)
            else:
                for pair in pairs:pair['predictions']=fusion_predictions(kind,pair['values'],fit)
                report['gate']=fusion_gate(report,True)
                if not report['gate']['passed']:decision='screening_failed' if phase=='screening' else 'test_failed';break
                if phase=='test':decision='diagnostic_pass'
        manifest=dict(arc.manifest)
    result=dict(protocol=REGIONAL_FUSION_PROTOCOL,config=config,sources=sources,reference='wot (retrospective, not an input)',thresholds=REGIONAL_FUSION_THRESHOLDS,decision=decision,fit=fit,phases=phases,series=series,local_manifest=manifest,embargoed=len(slots)-sum(map(len,parts.values())),planned_times={k:len(v) for k,v in parts.items()},deployable=False,warning='僅來源校準研究，非正式空污預測。WoT 事後封存、觀測實際公開時間與現行座標、模式平均期間/RH/高度與空間支持差異未消除；CAMS 未知起算時間例外不是嚴格模式起算驗證。權重僅適用指定資料、區域及設定；未自動寫入正式模型。')
    result['result_sha256']=hashlib.sha256(registry_json(result)).hexdigest()
    return result


def rc8_fusion_replay(conn,path,kind,start,end, *, read_report, regional_fusion):
    if not path:return dict(passed=False,reason='未提供 RC7 融合報告。')
    try:
        r=read_report(path);digest=r['result_sha256'];actual=hashlib.sha256(registry_json({k:v for k,v in r.items() if k!='result_sha256'})).hexdigest()
        if digest!=actual or r['protocol']!=REGIONAL_FUSION_PROTOCOL or r['config']['kind']!=kind:raise ValueError('融合報告雜湊、協定或類型不符。')
        c=r['config']
        if c['start']!=start or c['end']!=end:raise ValueError('融合報告期間須與驗收期間完全一致。')
        regional_bbox(','.join(map(str,c['bbox']))) # validate without changing original numeric representation
        if any(type(v) not in (int,float) for v in c['bbox']):raise ValueError('融合報告座標格式不符。')
        replay=regional_fusion(kind,c['start'],c['end'],tuple(c['bbox']),c['spacing'],c['stride_minutes'],c['lead_minutes'] or 60,c['tolerance_seconds'],c['max_distance_km'],c['reference_distance_km'],c['wind_assumption'],c['allow_unknown_run'],c['retrospective'],audit_conn=conn)
        same=replay['result_sha256']==digest
        passed=same and replay['decision']=='diagnostic_pass' and not c['retrospective']
        return dict(passed=passed,reproduced=same,decision=replay['decision'],report_sha256=digest,replay_sha256=replay['result_sha256'],config=c,fit=replay['fit'],reason='' if passed else '報告不可重現、未通過或僅為事後診斷。',strict_run_known=not c['allow_unknown_run'])
    except Exception as exc:return dict(passed=False,reason=f'{type(exc).__name__}: {str(exc)[:300]}')
