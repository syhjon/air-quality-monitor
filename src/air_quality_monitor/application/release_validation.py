"""Frozen calibration, screening and holdout evaluation."""

import hashlib
import json
import math
import time
from collections import Counter

from ..application.forecast import FORECAST_LOCK
from ..aq_forecast import FORECAST_MODEL, forecast_model, grid_time
from ..domain.environment import (
    ENV_FEATURES,
    ENV_RIDGE,
    EnvironmentalRidge,
    EnvironmentInputs,
)
from ..domain.evaluation import (
    RC_PROTOCOL,
    RC_THRESHOLDS,
    UNIFIED_PROTOCOL,
    ErrorMetrics,
    release_gate,
    unified_gate,
    validate_release_backtest,
)
from ..domain.geo import distance_m


def run_release_backtest(config,cancel,progress, *, open_archive):
    lat,lon,r,h=(config[x] for x in ('lat','lon','radius','minutes'));b1,b2=config['validation_start'],config['test_start']
    slots=list(range(config['start'],config['end']+1,config['stride']*60));parts={'calibration':[t for t in slots if t+h*60<b1], 'screening':[t for t in slots if t>=b1 and t+h*60<b2], 'test':[t for t in slots if t>=b2]}
    series=[];phases={};gates={};selected=None;decision='insufficient';started=int(time.time())
    with open_archive() as archive:
        for phase,times in parts.items():
            if cancel.is_set():break
            ks=config['diffusivities'] if phase=='calibration' else sorted({selected,50})
            metrics={k:ErrorMetrics() for k in ks};baseline=ErrorMetrics();all_base=ErrorMetrics();counts=Counter();own=Counter();processed=0
            # Holdout only sees locked selected K, fixed K=50 and persistence.
            for slot in times:
                if cancel.is_set():break
                report={'phase':phase,'slot':slot,'target_slot':slot+h*60,'eligible':0,'paired':0,'reason':'','models':[],'baseline_mae':None}
                origin=archive.snapshot(slot,lat,lon,r,True);predictions={k:{} for k in ks};reasons={};per={k:ErrorMetrics() for k in ks};per_base=ErrorMetrics();per_own=Counter()
                if not origin or not origin['rows']:
                    counts['missing_origin']+=1;report['reason']='起算資料缺漏'
                else:
                    wind=archive.wind(slot)
                    if not wind['available']:counts['missing_wind']+=1;report['reason']='風標缺漏'
                    else:
                        for k in ks:
                            while not cancel.is_set():
                                if FORECAST_LOCK.acquire(timeout=.1):break
                            else:break
                            try:
                                if cancel.is_set():break
                                try:
                                    result=forecast_model(origin,wind,h,k)
                                    predictions[k]={p['hardware_id']:p['pm25'] for p in result['points'] if math.isfinite(p['pm25'])}
                                    if not predictions[k]:reasons[k]='模型空間支持不足'
                                except ValueError as exc:reasons[k]=str(exc)
                            finally:FORECAST_LOCK.release()
                            if cancel.wait(.01):break
                    if cancel.is_set():break
                    target=archive.snapshot(slot+h*60,lat,lon,r)
                    if not target or not target['rows']:
                        counts['missing_target']+=1;report['reason']+=('；' if report['reason'] else '')+'目標資料缺漏'
                    else:
                        actual={p['hardware_id']:p for p in target['rows']}
                        for row in origin['rows']:
                            ident=row['hardware_id'];future=actual.get(ident)
                            if future is None:continue
                            if distance_m(row['lat'],row['lon'],future['lat'],future['lon'])>100:counts['moved_pairs']+=1;continue
                            y,b=future['pm25'],row['pm25'];report['eligible']+=1;all_base.add(b,y)
                            for k in ks:
                                if ident in predictions[k]:own[k]+=1;per_own[k]+=1
                            if not all(ident in predictions[k] for k in ks):continue
                            report['paired']+=1;baseline.add(b,y);per_base.add(b,y)
                            for k in ks:metrics[k].add(predictions[k][ident],y);per[k].add(predictions[k][ident],y)
                            if row['position_source']!='歷史座標' or future['position_source']!='歷史座標':counts['catalog_pairs']+=1
                        if not report['paired'] and not report['reason']:report['reason']='無共同配對'
                report['baseline_mae']=per_base.result()['mae'];report['models']=[{'k':k,'metrics':per[k].result(),'own_paired':per_own[k],'reason':reasons.get(k,'')} for k in ks]
                counts['eligible']+=report['eligible'];counts['paired']+=report['paired'];counts['scored_origins']+=int(report['paired']>0)
                processed+=1;series.append(report);progress(len(series),report)
                if cancel.wait(.025):break
            b=baseline.result();eligible=counts['eligible'];models=[]
            for k in ks:
                m=metrics[k].result();models.append({'k':k,'metrics':m,'own_paired':own[k],'own_coverage':own[k]/eligible if eligible else None,
                     'mae_skill':1-m['mae']/b['mae'] if m['mae'] is not None and b['mae'] else None,'rmse_skill':1-m['rmse']/b['rmse'] if m['rmse'] is not None and b['rmse'] else None})
            p={'processed':processed,'total':len(times),'counts':dict(counts),'coverage':counts['paired']/eligible if eligible else None,'baseline':b,'all_eligible_baseline':all_base.result(),'models':models};phases[phase]=p
            if cancel.is_set():break
            if phase=='calibration' and b['n']:
                selected=min(models,key=lambda m:(m['metrics']['mae'],m['k']!=50,m['k']))['k']
            gates[phase]=release_gate(p,selected,phase!='calibration')
            if not gates[phase]['passed']:
                decision='rejected' if phase!='calibration' and all(gates[phase]['checks'][k] for k in ('completed','pairs','origins','coverage','origin_coverage','selected_present')) else 'insufficient'
                break
            if phase=='test':decision='retrospective_pass'
        manifest=archive.manifest
    if cancel.is_set():decision='cancelled'
    manifest_sha=hashlib.sha256(json.dumps(manifest,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    return {'release_validation':True,'protocol':RC_PROTOCOL,'model':FORECAST_MODEL,'config':config,'processed':len(series),'cancelled':cancel.is_set(),
            'selected_k':selected,'decision':decision,'thresholds':dict(RC_THRESHOLDS),'gates':gates,'phases':phases,'series':series,
            'manifest':manifest,'manifest_sha256':manifest_sha,'started':started,'retrospective':True}


def validate_unified_backtest(q, *, environment_archive):
    config=validate_release_backtest(q)
    config.pop('release_validation',None)
    grid=q.get('include_grid') is True; env=q.get('include_environment') is True
    if grid and q.get('grid_assumption') is not True: raise ValueError('須確認網格風場假設。')
    if q.get('grid_download'): raise ValueError('統一驗收只讀已封存網格；請先使用獨立網格回測下載。')
    if env:
        if q.get('environment_assumption') is not True: raise ValueError('須確認環境資料假設。')
        if ('environment_data' in q)==('environment_dataset_id' in q): raise ValueError('須擇一提供環境資料或 SHA-256。')
        _,digest=environment_archive(q.get('environment_data'),q.get('environment_dataset_id'))
        config['environment_dataset_id']=digest
    config.update(unified_validation=True,include_grid=grid,include_environment=env)
    return config


def run_unified_backtest(config,cancel,progress,audit_conn=None, *, open_archive):
    lat,lon,r,h=(config[x] for x in ('lat','lon','radius','minutes'));b1,b2=config['validation_start'],config['test_start']
    slots=list(range(config['start'],config['end']+1,config['stride']*60))
    parts={'calibration':[t for t in slots if t+h*60<b1],'screening':[t for t in slots if t>=b1 and t+h*60<b2],'test':[t for t in slots if t>=b2]}
    candidates=[f'idw:{int(k)}' for k in config['diffusivities']]
    if config['include_grid']:candidates.append('grid:50')
    if config['include_environment']:candidates.append('environment:50')
    selected=None;decision='insufficient';series=[];phases={};gates={};fit=EnvironmentalRidge();fit_origins=0;beta=None;started=int(time.time())
    with open_archive(audit_conn, unified=True) as archive:
        inputs=EnvironmentInputs(archive.environment(config['environment_dataset_id']),lat,lon) if config['include_environment'] else None
        for phase,times in parts.items():
            if cancel.is_set():break
            # Calibration metrics describe IDW50 on training support, never fitted in-sample scores.
            ids=['idw:50'] if phase=='calibration' else candidates if phase=='screening' else list(dict.fromkeys([selected,'idw:50']))
            metrics={m:ErrorMetrics() for m in ids};baseline=ErrorMetrics();all_base=ErrorMetrics();counts=Counter();own=Counter();missing=Counter();processed=0
            for slot in times:
                if cancel.is_set():break
                report=dict(phase=phase,slot=slot,target_slot=slot+h*60,eligible=0,paired=0,reason='',models=[],baseline_mae=None,missing={})
                origin=archive.snapshot(slot,lat,lon,r,True);pred={m:{} for m in ids};reasons={};per={m:ErrorMetrics() for m in ids};per_base=ErrorMetrics();per_own=Counter();miss=Counter();features={}
                if not origin or not origin['rows']:
                    counts['missing_origin']+=1;report['reason']='起算資料缺漏'
                else:
                    wind=archive.wind(slot)
                    if not wind['available']:counts['missing_wind']+=1
                    physical=[m for m in ids if not m.startswith('environment:')]
                    for m in physical:
                        source=wind
                        if m.startswith('grid:'):
                            grid=archive.grid(slot);source={'available':grid is not None,'slot':slot,'wind_slot':grid_time(slot),'grid':grid}
                        if not source['available']:reasons[m]='風場缺漏';continue
                        while not cancel.is_set():
                            if FORECAST_LOCK.acquire(timeout=.1):break
                        else:break
                        try:
                            if cancel.is_set():break
                            try:
                                result=forecast_model(origin,source,h,int(m.split(':')[1]));pred[m]={p['hardware_id']:p['pm25'] for p in result['points'] if math.isfinite(p['pm25'])}
                                if not pred[m]:reasons[m]='空間支持不足'
                            except ValueError as exc:reasons[m]=str(exc)
                        finally:FORECAST_LOCK.release()
                    if cancel.is_set():break
                    if inputs is not None and (phase=='calibration' or 'environment:50' in ids):
                        inputs.at(slot)
                        for p in origin['rows']:
                            ident=p['hardware_id']
                            if ident in pred['idw:50']:
                                x,why=inputs.features(p['lat'],p['lon']);features[ident]=(x,why)
                                if phase!='calibration' and x is not None and beta is not None:
                                    value=max(0.,pred['idw:50'][ident]+sum(a*b for a,b in zip(x,beta)))
                                    if math.isfinite(value):pred['environment:50'][ident]=value
                        if phase!='calibration' and not pred['environment:50']:reasons['environment:50']='環境特徵或校準不足'
                    # All held-out predictions are complete before target is read.
                    target=archive.snapshot(slot+h*60,lat,lon,r)
                    if not target or not target['rows']:
                        counts['missing_target']+=1;report['reason']='目標資料缺漏'
                    else:
                        actual={p['hardware_id']:p for p in target['rows']};trained=0
                        for p in origin['rows']:
                            ident=p['hardware_id'];future=actual.get(ident)
                            if future is None:continue
                            if distance_m(p['lat'],p['lon'],future['lat'],future['lon'])>100:counts['moved_pairs']+=1;continue
                            y,b=future['pm25'],p['pm25'];report['eligible']+=1;all_base.add(b,y)
                            for m in ids:
                                if ident in pred[m]:own[m]+=1;per_own[m]+=1
                            if ident in features and features[ident][0] is None:miss[features[ident][1]]+=1
                            if not all(ident in pred[m] for m in ids):continue
                            if phase=='calibration' and inputs is not None:
                                x,_=features[ident]
                                if x is None:continue
                                fit.add(x,y-pred['idw:50'][ident]);trained+=1
                            report['paired']+=1;baseline.add(b,y);per_base.add(b,y)
                            for m in ids:metrics[m].add(pred[m][ident],y);per[m].add(pred[m][ident],y)
                            if p['position_source']!='歷史座標' or future['position_source']!='歷史座標':counts['catalog_pairs']+=1
                        fit_origins+=int(trained>0)
                        if not report['paired']:report['reason']='無共同配對'
                report['baseline_mae']=per_base.result()['mae'];report['missing']=dict(miss);missing.update(miss)
                report['models']=[dict(id=m,metrics=per[m].result(),own_paired=per_own[m],reason=reasons.get(m,'')) for m in ids]
                counts['eligible']+=report['eligible'];counts['paired']+=report['paired'];counts['scored_origins']+=int(report['paired']>0)
                processed+=1;series.append(report);progress(len(series),report)
                if cancel.wait(.025):break
            b=baseline.result();eligible=counts['eligible'];models=[]
            for m in ids:
                v=metrics[m].result();models.append(dict(id=m,metrics=v,own_paired=own[m],own_coverage=own[m]/eligible if eligible else None,mae_skill=1-v['mae']/b['mae'] if v['mae'] is not None and b['mae'] else None,rmse_skill=1-v['rmse']/b['rmse'] if v['rmse'] is not None and b['rmse'] else None))
            p=dict(processed=processed,total=len(times),counts=dict(counts),coverage=counts['paired']/eligible if eligible else None,baseline=b,all_eligible_baseline=all_base.result(),models=models,missing=dict(missing));phases[phase]=p
            if cancel.is_set():break
            if phase=='calibration':
                g=unified_gate(p,'idw:50',False)
                if inputs is not None:
                    beta=fit.fit() if fit_origins>=RC_THRESHOLDS['min_origins'] and g['passed'] else None
                    g['checks']['environment_fit']=beta is not None;g['passed']=all(g['checks'].values())
            elif phase=='screening':
                if b['n']:selected=min(models,key=lambda m:(m['metrics']['mae'],m['id']!='idw:50',m['id']))['id']
                g=unified_gate(p,selected,True)
            else:g=unified_gate(p,selected,True)
            gates[phase]=g
            if not g['passed']:
                decision='rejected' if phase!='calibration' and all(g['checks'][k] for k in ('completed','pairs','origins','coverage','origin_coverage','selected_present')) else 'insufficient'
                break
            if phase=='test':decision='retrospective_pass'
        manifest=archive.manifest
    if cancel.is_set():decision='cancelled'
    manifest_sha=hashlib.sha256(json.dumps(manifest,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    return dict(unified_validation=True,protocol=UNIFIED_PROTOCOL,config=config,model='multi-model',processed=len(series),cancelled=cancel.is_set(),selected_model=selected,decision=decision,thresholds=dict(RC_THRESHOLDS),gates=gates,phases=phases,series=series,manifest=manifest,manifest_sha256=manifest_sha,started=started,retrospective=True,candidates=candidates,features=list(ENV_FEATURES) if config['include_environment'] else [],coefficients=beta,fit_pairs=fit.n,fit_origins=fit_origins,ridge=ENV_RIDGE)
