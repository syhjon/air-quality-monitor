"""Read-only evidence audit and replay of candidate and ledger results."""

import hashlib
import json
import math
import threading
import time
from datetime import datetime
from pathlib import Path

from ..application.registry import registry_eligible
from ..domain.environment import env_num, env_time
from ..domain.evaluation import ErrorMetrics, validate_release_backtest
from ..domain.geo import distance_m
from ..domain.model_protocols import RC10_PROTOCOL
from ..domain.regional import REGIONAL_SOURCES
from ..domain.time_slots import STEP, TAIPEI, expected_slot, hour_of
from ..model_version import RC4_CODE_SHA
from ..serialization import rc8_unzip, registry_json

# V2.0 RC8: read-only end-to-end evidence audit. No collection, deployment,
# data repair, or automatic stable-release certification is performed here.
RC8_AUDIT_PROTOCOL='aq-release-evidence-audit-v1'


def rc8_model_replay(reads,tables,ident,start,end, *, run_unified_backtest, rc10_replay_registered):
    if not ident:return dict(passed=False,reason='未指定 RC8 統一模型驗收 ID。')
    if 'model_validation_runs' not in tables:return dict(passed=False,reason='缺少模型登錄簿。')
    try:
        r,m=reads.read_run(ident);ok,why=registry_eligible(r,m)
        out=dict(passed=False,eligible=ok,reason=why,metadata=m,decision=r.get('decision'),selected_model=r.get('selected_model'))
        if not ok:return out
        cfg=r['config']
        if cfg['start']<start or cfg['end']+cfg['minutes']*60>end:raise ValueError('模型驗收起算及目標時間須落在稽核範圍內。')
        if r.get('protocol')==RC10_PROTOCOL:
            replay=rc10_replay_registered(reads,r)
            return {**out,'passed':True,'reproduced':True,'replay_sha256':replay['result_sha256'],'scope':{k:cfg[k] for k in ('lat','lon','radius','minutes','start','end')},'reason':''}
        # Revalidate all model parameters without creating or importing tables.
        validated=validate_release_backtest({**cfg,'assumption':'from_mps'});validated.pop('release_validation',None)
        validated.update(unified_validation=True,include_grid=cfg['include_grid'],include_environment=cfg['include_environment'])
        if cfg['include_environment']:validated['environment_dataset_id']=cfg['environment_dataset_id']
        if validated!=cfg:raise ValueError('模型驗收參數不符。')
        replay=run_unified_backtest(reads,cfg,threading.Event(),lambda *_:None)
        # Only the execution start wall-clock is expected to differ.
        canonical=lambda x:hashlib.sha256(registry_json({k:v for k,v in x.items() if k!='started'})).hexdigest()
        same=canonical(r)==canonical(replay)
        out.update(passed=bool(same and replay['decision']=='retrospective_pass'),reproduced=same,original_sha256=canonical(r),replay_sha256=canonical(replay),scope={k:cfg[k] for k in ('lat','lon','radius','minutes','start','end')},reason='' if same else '模型結果或資料版本已變更。')
        return out
    except Exception as exc:return dict(passed=False,reason=f'{type(exc).__name__}: {str(exc)[:300]}')


def rc8_ledger_audit(reads,tables,ident,now, *, registry_reliability, rc10_verify_ledger):
    if not ident or not {'model_validation_runs','model_prediction_ledger','model_deployment_state'}<=tables:return dict(passed=False,reason='缺少指定模型或前瞻紀錄。')
    try:
        r,m=reads.read_run(ident);cfg=r['config'];active=reads.active_id()
        total=scored=0;archive=None
        # Match the existing 28-complete-Taipei-day statistical window.
        midnight=int(datetime.fromtimestamp(now,TAIPEI).replace(hour=0,minute=0,second=0,microsecond=0).timestamp())
        for slot,target,issued,blob,digest,done,score in reads.ledger(ident, midnight-28*86400, midnight):
            total+=1
            raw=rc8_unzip(blob,64*1024*1024)
            if hashlib.sha256(raw).hexdigest()!=digest or not slot<=issued<target or target!=slot+cfg['minutes']*60 or slot<=cfg['end']+cfg['minutes']*60:raise ValueError('前瞻預測雜湊或時間不符。')
            p=json.loads(raw)
            if p['result_sha']!=m['result_sha'] or p['model']!=r['selected_model'] or not p['points'] or not p['origin']:raise ValueError('前瞻預測模型或輸入不符。')
            origin={v['hardware_id']:v for v in p['origin']};points={v['hardware_id']:v for v in p['points']}
            if len(origin)!=len(p['origin']) or len(points)!=len(p['points']) or not points.keys()<=origin.keys():raise ValueError('前瞻裝置配對異常。')
            for v in [*origin.values(),*points.values()]:
                env_num(v['pm25'],0,1e9);env_num(v['lat'],-90,90);env_num(v['lon'],-180,180)
            if r.get('protocol')==RC10_PROTOCOL:
                rc10_verify_ledger(reads,r,slot,issued,p)
            if (done is None)!=(score is None):raise ValueError('評分時間與內容不一致。')
            if done is not None:
                if not target<=done<=now:raise ValueError('評分時間異常。')
                v=json.loads(rc8_unzip(score,64*1024*1024));n=v['model']['n'];eligible=v['eligible']
                if not 0<=n<=eligible<=len(origin) or n!=v['baseline']['n'] or n>len(points) or eligible==0 or not math.isclose(v['coverage'],n/eligible):raise ValueError('前瞻評分配對或覆蓋率不符。')
                for k in ('model','baseline'):
                    if n:
                        for metric in ('mae','rmse'):env_num(v[k][metric],0,1e9)
                        if v[k]['mae']>v[k]['rmse']+1e-9:raise ValueError('MAE 大於 RMSE。')
                # Existing ledger stores aggregate scores, not target observations;
                # verify exact score only when its saved target manifest still matches.
                if archive is None:archive=reads.archive()
                actual=archive.snapshot(target,cfg['lat'],cfg['lon'],cfg['radius'])
                # RC4 uses a cumulative manifest across a batch. Only the
                # catalogues and this target's hour are needed to reproduce it.
                keys=('wot_catalog','wind_catalog',f'pm:{hour_of(target)}')
                if any(k not in v['target_manifest'] or v['target_manifest'][k]!=archive.manifest.get(k) for k in keys):raise ValueError('目標觀測版本已改變，既有評分不可完整重現。')
                if not actual:raise ValueError('缺少前瞻評分目標觀測。')
                by={x['hardware_id']:x for x in actual['rows']};model=ErrorMetrics();base=ErrorMetrics();count=0
                for key,o in origin.items():
                    y=by.get(key)
                    if y is None or distance_m(o['lat'],o['lon'],y['lat'],y['lon'])>100:continue
                    count+=1
                    if key in points:model.add(points[key]['pm25'],y['pm25']);base.add(o['pm25'],y['pm25'])
                if count!=eligible or registry_json(model.result())!=registry_json(v['model']) or registry_json(base.result())!=registry_json(v['baseline']):raise ValueError('前瞻評分重算不一致。')
                scored+=1
        stats=registry_reliability(reads,ident,now)
        robust=bool(stats['sufficient'] and stats['intervals'] and all(i['delta_ci'] is not None and i['delta_ci'][1]<0 and i['skill_ci'] is not None and i['skill_ci'][0]>0 for i in stats['intervals']))
        passed=active==ident and robust and stats['recent_sufficient'] and not stats['warning'] and not stats['robust_worse']
        return dict(passed=passed,active=active,total=total,verified_scores=scored,statistics=stats,robust_improvement=robust,reason='' if passed else '未部署、前瞻樣本不足、改善不穩健或近期劣化。')
    except Exception as exc:return dict(passed=False,reason=f'{type(exc).__name__}: {str(exc)[:300]}')


def release_evidence_audit(path,start,end,pm_report=None,wind_report=None,model_id=None, *,
                           open_archive, rc8_history_audit, rc8_source_audit,
                           rc8_model_replay, rc8_ledger_audit, rc8_fusion_replay):
    start,end=env_time(start),env_time(end);now=int(time.time())
    if start%STEP or end%STEP or not start<=end<=expected_slot(now) or end-start>30*86400:raise ValueError('驗收起訖須為已到達的五分鐘時點，最多 30 天。')
    result=dict(protocol='aq-release-evidence-audit-rc10-v1',code_sha256=RC4_CODE_SHA,started=now,period=dict(start=start,end=end),database=str(Path(path).resolve()),checks={},stable_ready=False,decision='blocked',warning='唯讀本機證據稽核；無法證明資料來自真實官方服務或尚未被事後修改。即使全部工程檢查通過，也不代表完成科學驗證；融合模型必須以 RC10 登錄及前瞻證據另行驗證。')
    checks=result['checks']
    if not Path(path).is_file():checks['database']=dict(passed=False,reason='資料庫不存在；未建立空資料庫。')
    else:
        try:
            with open_archive(path) as reads:
                tables = reads.tables()
                integrity = reads.integrity()
                checks['database']=dict(passed=integrity==['ok'],integrity=integrity,tables=sorted(tables))
                if checks['database']['passed']:
                    for k in ('pm25','wind'):checks['wot_'+k]=rc8_history_audit(reads,tables,start,end,k)
                    for source in REGIONAL_SOURCES:checks['source_'+source]=rc8_source_audit(reads,tables,start,end,source)
                    hybrid=None
                    if model_id and 'model_validation_runs' in tables:
                        try:
                            candidate,_=reads.read_run(model_id)
                            if candidate.get('protocol')==RC10_PROTOCOL:hybrid=candidate
                        except (ValueError,KeyError,TypeError,OSError):pass
                    for kind,report in [('pm25',pm_report),('wind',wind_report)]:
                        if hybrid:
                            fc=hybrid['source_fits'][kind]['config']
                            check=rc8_fusion_replay(reads,report,kind,fc['start'],fc['end'])
                            if not start<=fc['start']<=fc['end']<=end or check.get('report_sha256')!=hybrid['source_fits'][kind]['sha256']:
                                check.update(passed=False,reason='來源校準期不在稽核範圍或報告與部署紀錄不符。')
                            checks['fusion_'+kind]=check
                        else:checks['fusion_'+kind]=rc8_fusion_replay(reads,report,kind,start,end)
                    checks['model']=rc8_model_replay(reads,tables,model_id,start,end)
                    checks['prospective']=rc8_ledger_audit(reads,tables,model_id,now)
                    # Scope and lead must be aligned before evidence can be compared.
                    f1,f2=checks['fusion_pm25'],checks['fusion_wind'];scope=checks['model'].get('scope')
                    compatible=False
                    if f1.get('passed') and f2.get('passed') and scope:
                        a,b=f1['config'],f2['config'];w,s,e,n=a['bbox'];lat,lon=scope['lat'],scope['lon']
                        margin=scope['radius']*1000/6371008.8;dy=math.degrees(margin);dx=math.degrees(math.asin(min(1.,math.sin(margin)/max(1e-12,math.cos(math.radians(lat))))))
                        compatible=bool(a['bbox']==b['bbox'] and a['lead_minutes']==b['lead_minutes']==scope['minutes'] and s<=lat-dy<=lat+dy<=n and w<=lon-dx<=lon+dx<=e)
                    if hybrid and compatible:
                        compatible=scope['start']>max(x['config']['end']+max(3600,x['config']['purge_seconds']) for x in hybrid['source_fits'].values())
                    checks['scope_alignment']=dict(passed=compatible,reason='' if compatible else '兩份融合報告的區域及提前時間須一致，且涵蓋模型完整搜尋半徑、提前時間等於預測長度；融合模型須隔離來源研究期。')
                    if model_id and not hybrid:
                        checks['hybrid_integration']=dict(passed=False,reason='RC10 發布審查須指定已登錄的融合模型；舊候選仍可進行原有診斷。')
        except Exception as exc:checks['audit_execution']=dict(passed=False,reason=f'{type(exc).__name__}: {str(exc)[:300]}')
    expected=['database','wot_pm25','wot_wind',*('source_'+s for s in REGIONAL_SOURCES),'fusion_pm25','fusion_wind','model','prospective','scope_alignment']
    for k in expected:checks.setdefault(k,dict(passed=False,reason='上游資料庫檢查未通過，未執行。'))
    result['blockers']=[k for k,v in checks.items() if not v.get('passed')]
    if not result['blockers']:result['decision']='ready_for_manual_review'
    result['finished']=int(time.time());result['result_sha256']=hashlib.sha256(registry_json(result)).hexdigest()
    return result
