"""Fixed-region IDW replay and calibration comparison."""

import math
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

from ..application.forecast import FORECAST_LOCK
from ..aq_forecast import FORECAST_MODEL, forecast_model
from ..domain.evaluation import BacktestStrata, ErrorMetrics, backtest_wind_speed
from ..domain.geo import distance_m
from ..domain.observations import fixed_region_snapshot
from ..domain.time_slots import hour_of


@dataclass(frozen=True)
class BacktestInputs:
    catalog: Callable[[], dict]
    read_hour: Callable[[int], tuple | None]
    wind_snapshot: Callable[[int], dict]


def backtest_snapshot(slot, lat, lon, radius, catalog, all_points=False, *, read_hour):
    """Fixed geographic target domain; numeric hardware IDs, not mutable names."""
    block = read_hour(hour_of(slot))
    return fixed_region_snapshot(slot, lat, lon, radius, catalog, all_points, block)


def run_backtest(config, cancel, progress, *, inputs: BacktestInputs):
    # Keep the same catalog throughout the job; current metadata is NOT an as-of archive.
    catalog = inputs.catalog()
    model_stats=ErrorMetrics(); base_stats=ErrorMetrics(); all_base=ErrorMetrics()
    counts=Counter(); series=[]
    a,b,h,k,s,lat,lon,r=(config[x] for x in ('start','end','minutes','diffusivity','stride','lat','lon','radius'))
    strata=BacktestStrata([k],lat,lon)
    for slot in range(a,b+1,s*60):
        if cancel.is_set(): break
        report={'slot':slot,'target_slot':slot+h*60,'origin_count':0,'eligible':0,'paired':0,
                'model_mae':None,'baseline_mae':None,'model_rmse':None,'baseline_rmse':None,'reason':''}
        origin=backtest_snapshot(slot,lat,lon,r,catalog,True, read_hour=inputs.read_hour)
        predictions={}; wind=None
        if origin is None or not origin['rows']:
            report['reason']='起算時點缺少區域有效資料'; counts['missing_origin']+=1
        else:
            report['origin_count']=len(origin['rows'])
            # The forecast only receives origin data and the aligned past wind.
            # Verification values are read AFTER the forecast attempt.
            while not cancel.is_set():
                if FORECAST_LOCK.acquire(timeout=.1): break
            else: break
            try:
                if cancel.is_set(): break
                wind=inputs.wind_snapshot(slot)
                if not wind.get('available'):
                    report['reason']='風標缺漏'; counts['missing_wind']+=1
                else:
                    try:
                        result=forecast_model(origin,wind,h,k)
                        predictions={p['hardware_id']:p['pm25'] for p in result['points']}
                        if not predictions:
                            report['reason']='模型空間支持不足'; counts['unsupported']+=1
                    except ValueError as exc:
                        report['reason']=str(exc); counts['unsupported']+=1
            finally:
                FORECAST_LOCK.release()
            if cancel.is_set(): break
            target=backtest_snapshot(slot+h*60,lat,lon,r,catalog, read_hour=inputs.read_hour)
            if target is None or not target['rows']:
                counts['missing_target']+=1
                report['reason']=(report['reason']+'；' if report['reason'] else '')+'驗證時點缺少區域有效資料'
            else:
                actual={row['hardware_id']:row for row in target['rows']}
                m=ErrorMetrics(); p=ErrorMetrics(); speed_at=backtest_wind_speed(wind,lat,lon)
                for row in origin['rows']:
                    ident=row['hardware_id']; future=actual.get(ident)
                    if future is None: continue
                    if distance_m(row['lat'],row['lon'],future['lat'],future['lon'])>100:
                        counts['moved_pairs']+=1; continue
                    y=future['pm25']; baseline=row['pm25']
                    report['eligible']+=1; all_base.add(baseline,y)
                    pred=predictions.get(ident)
                    strata.add(slot,row,y,{k:pred},speed_at)
                    if pred is None or not math.isfinite(pred): continue
                    report['paired']+=1; m.add(pred,y); p.add(baseline,y)
                    model_stats.add(pred,y); base_stats.add(baseline,y)
                    if row['position_source']!='歷史座標' or future['position_source']!='歷史座標': counts['catalog_pairs']+=1
                mr,pr=m.result(),p.result()
                report.update(model_mae=mr['mae'],baseline_mae=pr['mae'],model_rmse=mr['rmse'],baseline_rmse=pr['rmse'])
                if not report['eligible']:
                    counts['no_eligible']+=1
                    report['reason']=(report['reason']+'；' if report['reason'] else '')+'無同裝置同位置有效配對'
                elif not report['paired'] and not report['reason']:
                    report['reason']='無共同可評分預測'
        counts['origin_rows']+=report['origin_count']; counts['eligible']+=report['eligible']
        counts['paired']+=report['paired']; counts['scored_origins']+=int(report['paired']>0)
        series.append(report)
        progress(len(series),report)
        # Release the prediction lock between origins and let map requests proceed.
        if cancel.wait(.025): break
    m,p,allp=model_stats.result(),base_stats.result(),all_base.result()
    return {'config':config,'model':FORECAST_MODEL,'processed':len(series),'counts':dict(counts),
            'model_metrics':m,'baseline_metrics':p,'all_eligible_baseline':allp,
            'coverage':counts['paired']/counts['eligible'] if counts['eligible'] else None,
            'mae_skill':1-m['mae']/p['mae'] if p['mae'] is not None and p['mae']>0 else None,
            'rmse_skill':1-m['rmse']/p['rmse'] if p['rmse'] is not None and p['rmse']>0 else None,
            'cancelled':cancel.is_set(),'series':series,'strata':strata.result()}


def run_backtest_comparison(config,cancel,progress, *, inputs: BacktestInputs):
    catalog = inputs.catalog()
    ks=config['diffusivities']; h=config['minutes']; r=config['radius']; lat=config['lat']; lon=config['lon']
    slots=list(range(config['start'],config['end']+1,config['stride']*60))
    boundary=config['validation_start']; series=[]; phases={}; selected_k=None
    def skill(m,b,key):
        return 1-m[key]/b[key] if m[key] is not None and b[key] is not None and b[key]>0 else None
    for phase,times in [('calibration',[t for t in slots if t+h*60<boundary]),('validation',[t for t in slots if t>=boundary])]:
        if cancel.is_set(): break
        metrics={k:ErrorMetrics() for k in ks}; baseline=ErrorMetrics(); all_base=ErrorMetrics()
        counts=Counter(); own=Counter(); processed=0; strata=BacktestStrata(ks,lat,lon)
        for slot in times:
            if cancel.is_set(): break
            report={'phase':phase,'slot':slot,'target_slot':slot+h*60,'eligible':0,'paired':0,'reason':'','models':[],'baseline_mae':None}
            origin=backtest_snapshot(slot,lat,lon,r,catalog,True, read_hour=inputs.read_hour)
            predictions={k:{} for k in ks}; reasons={}
            if not origin or not origin['rows']:
                counts['missing_origin']+=1;report['reason']='起算資料缺漏'
            else:
                wind=inputs.wind_snapshot(slot)
                if not wind.get('available'):
                    counts['missing_wind']+=1;report['reason']='風標缺漏'
                else:
                    for k in ks:
                        while not cancel.is_set():
                            if FORECAST_LOCK.acquire(timeout=.1): break
                        else: break
                        try:
                            if cancel.is_set(): break
                            try:
                                result=forecast_model(origin,wind,h,k)
                                predictions[k]={p['hardware_id']:p['pm25'] for p in result['points'] if math.isfinite(p['pm25'])}
                                if not predictions[k]: reasons[k]='模型空間支持不足'
                            except ValueError as exc: reasons[k]=str(exc)
                        finally: FORECAST_LOCK.release()
                        if cancel.wait(.01): break
                if cancel.is_set(): break
                # Target observations are not passed to any model.
                target=backtest_snapshot(slot+h*60,lat,lon,r,catalog, read_hour=inputs.read_hour)
                if not target or not target['rows']:
                    counts['missing_target']+=1;report['reason']+='；驗證資料缺漏' if report['reason'] else '驗證資料缺漏'
                else:
                    actual={row['hardware_id']:row for row in target['rows']}
                    per={k:ErrorMetrics() for k in ks}; per_base=ErrorMetrics(); per_own=Counter(); speed_at=backtest_wind_speed(wind,lat,lon)
                    for row in origin['rows']:
                        ident=row['hardware_id']; future=actual.get(ident)
                        if future is None: continue
                        if distance_m(row['lat'],row['lon'],future['lat'],future['lon'])>100:
                            counts['moved_pairs']+=1;continue
                        y=future['pm25']; b=row['pm25']; report['eligible']+=1;all_base.add(b,y)
                        for k in ks:
                            if ident in predictions[k]: per_own[k]+=1;own[k]+=1
                        strata.add(slot,row,y,{k:predictions[k].get(ident) for k in ks},speed_at)
                        if not all(ident in predictions[k] for k in ks): continue
                        report['paired']+=1;baseline.add(b,y);per_base.add(b,y)
                        for k in ks:
                            p=predictions[k][ident];metrics[k].add(p,y);per[k].add(p,y)
                        if row['position_source']!='歷史座標' or future['position_source']!='歷史座標': counts['catalog_pairs']+=1
                    report['baseline_mae']=per_base.result()['mae']
                    report['models']=[{'k':k,'own_paired':per_own[k],'metrics':per[k].result(),'reason':reasons.get(k,'')} for k in ks]
                    if not report['paired'] and not report['reason']: report['reason']='沒有所有 K 共同可評分的配對'
            if not report['models']:
                report['models']=[{'k':k,'own_paired':0,'metrics':ErrorMetrics().result(),'reason':reasons.get(k,'')} for k in ks]
            counts['eligible']+=report['eligible'];counts['paired']+=report['paired'];counts['scored_origins']+=int(report['paired']>0)
            processed+=1;series.append(report);progress(len(series),report)
            if cancel.wait(.025): break
        b=baseline.result(); eligible=counts['eligible']; models=[]
        for k in ks:
            m=metrics[k].result()
            models.append({'k':k,'metrics':m,'own_paired':own[k],'own_coverage':own[k]/eligible if eligible else None,
                           'mae_skill':skill(m,b,'mae'),'rmse_skill':skill(m,b,'rmse')})
        phases[phase]={'processed':processed,'total':len(times),'counts':dict(counts),'coverage':counts['paired']/eligible if eligible else None,
                       'baseline':b,'all_eligible_baseline':all_base.result(),'models':models,'strata':strata.result()}
        if phase=='calibration' and not cancel.is_set() and processed==len(times) and b['n']:
            # deterministic tie break: prefer the existing default, then lower K.
            selected_k=min(models,key=lambda item:(item['metrics']['mae'],item['k']!=50,item['k']))['k']
    validation=phases.get('validation');winner=None
    if selected_k is not None and validation and not cancel.is_set() and validation['processed']==validation['total']:
        winner=next((x for x in validation['models'] if x['k']==selected_k and x['metrics']['n']),None)
    return {'comparison':True,'config':config,'model':FORECAST_MODEL,'processed':len(series),'cancelled':cancel.is_set(),
            'phases':phases,'selected_k':selected_k,'validation_selected':winner,'series':series}
