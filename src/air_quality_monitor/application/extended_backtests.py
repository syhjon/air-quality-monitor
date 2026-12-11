"""Retrospective grid and environmental comparisons."""

import math
import sqlite3
from collections import Counter

from ..application.backtests import BacktestInputs, backtest_snapshot
from ..application.forecast import FORECAST_LOCK
from ..aq_forecast import GRID_MODEL, forecast_model, grid_time
from ..domain.environment import (
    ENV_FEATURES,
    ENV_MODEL,
    ENV_RIDGE,
    EnvironmentalRidge,
    EnvironmentInputs,
)
from ..domain.evaluation import ErrorMetrics, validate_backtest
from ..domain.geo import distance_m


def run_grid_backtest(config,cancel,progress, *, inputs: BacktestInputs, init_grid, grid_snapshot):
    """Compare fixed K and same device/time pairs; no automatic selection."""
    init_grid()
    catalog = inputs.catalog()
    lat,lon,r,h,k=(config[x] for x in ('lat','lon','radius','minutes','diffusivity'))
    models=('idw','grid'); stats={m:ErrorMetrics() for m in models}; baseline=ErrorMetrics(); all_base=ErrorMetrics()
    counts=Counter(); own=Counter(); series=[]; grid_meta=[]; previous=None; grid=None; grid_error=''; fetched=None
    for slot in range(config['start'],config['end']+1,config['stride']*60):
        if cancel.is_set(): break
        report=dict(slot=slot,target_slot=slot+h*60,eligible=0,paired=0,grid_slot=grid_time(slot),grid_age_minutes=(slot-grid_time(slot))/60,reason='',model_reasons={},models=[])
        origin=backtest_snapshot(slot,lat,lon,r,catalog,True, read_hour=inputs.read_hour); predictions={m:{} for m in models}
        if origin and origin['rows']:
            if report['grid_slot']!=previous:
                previous=report['grid_slot'];grid=None;grid_error='';fetched=None
                try:
                    grid,fetched,downloaded=grid_snapshot(slot,config['grid_download'])
                    grid_meta.append({**grid.metadata(),'fetched':fetched,'downloaded':downloaded})
                    counts['grid_blocks']+=1
                except (ValueError,TypeError,OverflowError,OSError,sqlite3.Error) as exc:
                    grid_error=str(exc); counts['grid_blocks_failed']+=1
                    grid_meta.append({'slot':previous,'error':grid_error})
                # One request per block; do not retry on every five-minute origin.
                if config['grid_download'] and (grid is None or downloaded) and cancel.wait(2): break
            if grid is None: counts['missing_grid']+=1;report['model_reasons']['grid']=grid_error
            wind=inputs.wind_snapshot(slot)
            if not wind.get('available'): counts['missing_wind']+=1;report['model_reasons']['idw']='風標缺漏'
            sources={'idw':wind,'grid':{'available':grid is not None,'slot':slot,'wind_slot':previous,'grid':grid}}
            for m in models:
                if not sources[m].get('available'): continue
                while not cancel.is_set():
                    if FORECAST_LOCK.acquire(timeout=.1): break
                else: break
                try:
                    if cancel.is_set(): break
                    result=forecast_model(origin,sources[m],h,k)
                    predictions[m]={p['hardware_id']:p['pm25'] for p in result['points'] if math.isfinite(p['pm25'])}
                    if not predictions[m]: report['model_reasons'][m]='空間支持不足'
                except ValueError as exc: report['model_reasons'][m]=str(exc)
                finally: FORECAST_LOCK.release()
            if cancel.is_set(): break
            # No target observation is supplied to either model.
            target=backtest_snapshot(slot+h*60,lat,lon,r,catalog, read_hour=inputs.read_hour)
            per={m:ErrorMetrics() for m in models}; per_base=ErrorMetrics(); per_own=Counter()
            if target and target['rows']:
                actual={p['hardware_id']:p for p in target['rows']}
                for p in origin['rows']:
                    ident=p['hardware_id']; future=actual.get(ident)
                    if future is None: continue
                    if distance_m(p['lat'],p['lon'],future['lat'],future['lon'])>100: counts['moved_pairs']+=1;continue
                    y,b=future['pm25'],p['pm25'];report['eligible']+=1;all_base.add(b,y)
                    for m in models:
                        if ident in predictions[m]: own[m]+=1;per_own[m]+=1
                    if not all(ident in predictions[m] for m in models): continue
                    report['paired']+=1;baseline.add(b,y);per_base.add(b,y)
                    for m in models: stats[m].add(predictions[m][ident],y);per[m].add(predictions[m][ident],y)
                if not report['paired']: report['reason']='沒有共同可評分配對'
            else: counts['missing_target']+=1;report['reason']='目標資料缺漏'
            report['models']=[dict(source=m,metrics=per[m].result(),own_paired=per_own[m]) for m in models]
            report['baseline']=per_base.result()
        else: counts['missing_origin']+=1;report['reason']='起算資料缺漏'
        counts['eligible']+=report['eligible'];counts['paired']+=report['paired'];counts['scored_origins']+=int(report['paired']>0)
        series.append(report);progress(len(series),report)
        if cancel.wait(.025): break
    b=baseline.result(); eligible=counts['eligible'];out=[]
    for m in models:
        metrics=stats[m].result()
        out.append(dict(source=m,metrics=metrics,own_paired=own[m],own_coverage=own[m]/eligible if eligible else None,mae_skill=1-metrics['mae']/b['mae'] if b['mae'] else None,rmse_skill=1-metrics['rmse']/b['rmse'] if b['rmse'] else None))
    return dict(grid_comparison=True,config=config,model=GRID_MODEL,processed=len(series),cancelled=cancel.is_set(),counts=dict(counts),models=out,baseline=b,all_eligible_baseline=all_base.result(),coverage=counts['paired']/eligible if eligible else None,grid_blocks=grid_meta,series=series,retrospective=True)


def validate_environment_backtest(q, *, environment_archive):
    if q.get('environment_assumption') is not True: raise ValueError('須確認環境資料來源、時間與回溯研究限制。')
    config=validate_backtest(q)
    slots=list(range(config['start'],config['end']+1,config['stride']*60));split=int(len(slots)*.7)
    if not 0<split<len(slots): raise ValueError('環境比較需要校準及驗證期間。')
    boundary=slots[split];cal=[t for t in slots if t+config['minutes']*60<boundary];val=slots[split:]
    if len(cal)<10 or not val: raise ValueError('隔離後須至少 10 個校準起算時點及 1 個驗證時點。')
    if ('environment_data' in q)==('environment_dataset_id' in q): raise ValueError('請提供一份環境 JSON 或既有資料集 SHA-256，二擇一。')
    data,digest=environment_archive(q.get('environment_data'),q.get('environment_dataset_id'))
    config.update(environment_comparison=True,environment_dataset_id=digest,validation_start=boundary,embargoed=len(slots)-len(cal)-len(val),total=len(cal)+len(val))
    return config


def run_environment_backtest(config,cancel,progress, *, inputs: BacktestInputs, environment_archive):
    data,digest=environment_archive(ident=config['environment_dataset_id'])
    lat,lon,r,h,k=(config[x] for x in ('lat','lon','radius','minutes','diffusivity'))
    inputs=EnvironmentInputs(data,lat,lon);fit=EnvironmentalRidge();beta=None;fit_origins=0
    catalog = inputs.catalog()
    times=list(range(config['start'],config['end']+1,config['stride']*60));boundary=config['validation_start'];series=[];phases={}
    def skill(m,b,key): return 1-m[key]/b[key] if m[key] is not None and b[key] is not None and b[key]>0 else None
    for phase,slots in [('calibration',[t for t in times if t+h*60<boundary]),('validation',[t for t in times if t>=boundary])]:
        if cancel.is_set(): break
        counts=Counter();missing=Counter();overall={m:ErrorMetrics() for m in ('idw','environment','persistence')};all_base=ErrorMetrics();processed=0
        for slot in slots:
            if cancel.is_set(): break
            report=dict(phase=phase,slot=slot,target_slot=slot+h*60,eligible=0,idw_paired=0,feature_paired=0,paired=0,reason='',missing={},metrics={})
            origin=backtest_snapshot(slot,lat,lon,r,catalog,True, read_hour=inputs.read_hour);pred={};features={};corrected={}
            if origin and origin['rows']:
                wind=inputs.wind_snapshot(slot)
                if wind.get('available'):
                    while not cancel.is_set():
                        if FORECAST_LOCK.acquire(timeout=.1): break
                    else: break
                    try:
                        if cancel.is_set(): break
                        try:
                            result=forecast_model(origin,wind,h,k);pred={p['hardware_id']:p['pm25'] for p in result['points'] if math.isfinite(p['pm25'])}
                        except ValueError as exc: report['reason']=str(exc)
                    finally: FORECAST_LOCK.release()
                else: counts['missing_wind']+=1;report['reason']='風標缺漏'
                if cancel.is_set(): break
                inputs.at(slot)
                for row in origin['rows']:
                    ident=row['hardware_id']
                    if ident in pred:
                        x,reason=inputs.features(row['lat'],row['lon']);features[ident]=(x,reason)
                        if x is not None and phase=='validation' and beta is not None:
                            corrected[ident]=max(0.,pred[ident]+sum(a*b for a,b in zip(x,beta)))
                # All validation predictions are constructed before reading their target.
                target=backtest_snapshot(slot+h*60,lat,lon,r,catalog, read_hour=inputs.read_hour)
                per={m:ErrorMetrics() for m in overall};miss=Counter()
                if target and target['rows']:
                    actual={p['hardware_id']:p for p in target['rows']}
                    for row in origin['rows']:
                        ident=row['hardware_id'];future=actual.get(ident)
                        if future is None: continue
                        if distance_m(row['lat'],row['lon'],future['lat'],future['lon'])>100: counts['moved_pairs']+=1;continue
                        y,b=future['pm25'],row['pm25'];report['eligible']+=1;all_base.add(b,y)
                        if ident not in pred: continue
                        report['idw_paired']+=1;x,reason=features[ident]
                        if x is None: miss[reason]+=1;continue
                        report['feature_paired']+=1
                        if phase=='calibration': fit.add(x,y-pred[ident]);continue
                        if ident not in corrected: continue
                        report['paired']+=1
                        for m,p in (('idw',pred[ident]),('environment',corrected[ident]),('persistence',b)):
                            per[m].add(p,y);overall[m].add(p,y)
                    if phase=='calibration' and report['feature_paired']: fit_origins+=1
                else: counts['missing_target']+=1;report['reason']='目標資料缺漏'
                report['metrics']={m:v.result() for m,v in per.items()};report['missing']=dict(miss);missing.update(miss)
            else: counts['missing_origin']+=1;report['reason']='起算資料缺漏'
            if phase=='validation' and beta is None and not report['reason']: report['reason']='校準資料不足，未產生修正模型'
            elif not report['feature_paired'] and not report['reason']: report['reason']='缺少完整環境特徵或 IDW 預測'
            for key in ('eligible','idw_paired','feature_paired','paired'): counts[key]+=report[key]
            counts['scored_origins']+=int(report['paired']>0)
            series.append(report);processed+=1;progress(len(series),report)
            if cancel.wait(.025): break
        if phase=='calibration' and not cancel.is_set() and processed==len(slots) and fit_origins>=10: beta=fit.fit()
        metrics={m:v.result() for m,v in overall.items()};base=metrics['persistence'];eligible=counts['eligible']
        phases[phase]=dict(total=len(slots),processed=processed,counts=dict(counts),missing=dict(missing),metrics=metrics,all_eligible_baseline=all_base.result(),idw_coverage=counts['idw_paired']/eligible if eligible else None,feature_coverage=counts['feature_paired']/eligible if eligible else None,coverage=counts['paired']/eligible if eligible else None,mae_skill=skill(metrics['environment'],base,'mae'),rmse_skill=skill(metrics['environment'],base,'rmse'),mae_vs_idw=skill(metrics['environment'],metrics['idw'],'mae'))
    meta={k:{**{a:b for a,b in data[k].items() if a!='rows'},'count':len(data[k]['rows'])} for k in ('sources','terrain','weather')}
    return dict(environment_comparison=True,config=config,model=ENV_MODEL,dataset_id=digest,dataset=meta,features=list(ENV_FEATURES),coefficients=beta,ridge=ENV_RIDGE,fit_pairs=fit.n,fit_origins=fit_origins,phases=phases,processed=len(series),cancelled=cancel.is_set(),series=series,retrospective=True)
