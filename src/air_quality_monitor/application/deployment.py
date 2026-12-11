"""Issue deployed forecasts and score immutable predictions."""

import gzip
import hashlib
import json
import math
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Protocol

from ..application.forecast import FORECAST_LOCK
from ..application.registry import registry_eligible
from ..aq_forecast import forecast_model, grid_time
from ..domain.environment import EnvironmentInputs
from ..domain.evaluation import ErrorMetrics
from ..domain.geo import distance_m
from ..domain.time_slots import expected_slot, hour_of
from ..serialization import registry_json


class PredictionSnapshot(Protocol):
    def active_id(self) -> str | None: ...
    def read_run(self, ident: str) -> tuple[dict, dict]: ...
    def has_prediction(self, ident: str, slot: int) -> bool: ...
    def archive(self, *, unified: bool = False): ...
    def hybrid_result(self, result: dict, slot: int, center: dict) -> tuple: ...
    def insert_prediction(self, ident: str, slot: int, target: int, issued: int, payload: bytes) -> bool: ...
    def pending_scores(self, ident: str, end: int, after: int): ...
    def save_score(self, ident: str, slot: int, scored: int, score: dict) -> None: ...
    def scores(self, ident: str): ...
    def recent_scores(self, ident: str): ...


class PredictionStore(Protocol):
    def initialize(self) -> None: ...
    def snapshot(self) -> AbstractContextManager[PredictionSnapshot]: ...
    def transaction(self) -> AbstractContextManager[PredictionSnapshot]: ...


def deployed_forecast(slot,center,radius,minutes,assumption,scheduled_id=None, *,
                      store: PredictionStore, history_search: Callable[[int, str, float], dict]):
    if assumption!='from_mps':raise ValueError('須確認暫定風場假設。')
    store.initialize()
    if not FORECAST_LOCK.acquire(blocking=False):raise ValueError('已有預測運算進行中，請稍後再試。')
    try:
        with store.snapshot() as conn:
            ident=conn.active_id()
            if not ident:raise ValueError('沒有已部署候選；請取消使用部署模型或先部署。')
            r,m=conn.read_run(ident);ok,why=registry_eligible(r,m)
            if not ok:raise ValueError(why)
            cfg=r['config'];model=r['selected_model'];lat,lon=cfg['lat'],cfg['lon']
            if radius!=cfg['radius'] or minutes!=cfg['minutes']:raise ValueError('部署候選只適用於驗收半徑及預測長度。')
            if scheduled_id is not None:
                if ident!=scheduled_id or not slot<=expected_slot() or time.time()>=slot+minutes*60:raise ValueError('排程部署版本或時間已改變。')
                if conn.has_prediction(ident, slot):return {'ledger_recorded':False,'predicted_count':0}
                c={'lat':lat,'lon':lon,'device':'__fixed_region__'}
            else:
                live=history_search(slot,center,radius)
                if not live.get('available'):raise ValueError('缺少起算資料。')
                c=live['center']
            if distance_m(lat,lon,c['lat'],c['lon'])>1:raise ValueError('目前中心與驗收中心不符（容差 1 m）。')
            if slot<=cfg['end']+cfg['minutes']*60:raise ValueError('部署模型只適用於驗收期間之後的起算時點。')
            if model=='hybrid:50':
                d,archive,origin=conn.hybrid_result(r, slot, c)
            else:
                archive=conn.archive(unified=True);origin=archive.snapshot(slot,lat,lon,radius,True)
                if not origin or not origin['rows']:raise ValueError('缺少起算觀測。')
                source=archive.wind(slot)
                if model=='grid:50':
                    grid=archive.grid(slot);source={'available':grid is not None,'slot':slot,'wind_slot':grid_time(slot),'grid':grid}
                d=forecast_model(origin,source,minutes,int(model.split(':')[1]))
                if model=='environment:50':
                    inputs=EnvironmentInputs(archive.environment(cfg['environment_dataset_id']),lat,lon);inputs.at(slot);points=[]
                    for p in d['points']:
                        x,_=inputs.features(p['lat'],p['lon'])
                        if x is not None:
                            value=max(0.,p['pm25']+sum(a*b for a,b in zip(x,r['coefficients'])))
                            if math.isfinite(value):points.append({**p,'pm25':value})
                    d['skipped']['environment_missing']=len(d['points'])-len(points);d['points']=points
            if scheduled_id is not None:
                issued_check=int(time.time());pm=archive.manifest.get(f'pm:{hour_of(slot)}')
                if not pm or not slot<=pm['fetched']<=issued_check:raise ValueError('起算觀測取得時間不符。')
                if model!='hybrid:50':
                    key=f'grid:{grid_time(slot)}' if model=='grid:50' else f'wind:{hour_of(slot)}'
                    wmeta=archive.manifest.get(key)
                    if not wmeta or not wmeta['fetched']<=issued_check:raise ValueError('風場取得時間不符。')
            points=d['points'];n=len(points);d.update(predicted_count=n,paired_count=n,mean=sum(p['pm25'] for p in points)/n if n else None,paired_predicted_mean=sum(p['pm25'] for p in points)/n if n else None,paired_observed_mean=sum(p['observed'] for p in points)/n if n else None,center_prediction=next((p for p in points if p['hardware_id']==c.get('hardware_id',c['device'])),None),deployment_id=ident,selected_model=model,cache_hit=False)
            if not n:raise ValueError('部署模型沒有有效預測；不使用其他模型代填。')
            # Preserve exact issued prediction and baseline; never replace it on a retry.
            payload=registry_json({'points':points,'origin':origin['rows'],'manifest':archive.manifest,'model':model,'result_sha':m['result_sha'],**({'source_metadata':d['source_metadata'],'alpha':r['alpha']} if model=='hybrid:50' else {})})
        with store.transaction() as conn:
            if conn.active_id()!=ident:raise ValueError('部署版本更新中，請稍後再試。')
            issued=int(time.time())
            if (model=='hybrid:50' or scheduled_id is not None) and not slot<=issued<d['target_slot']:raise ValueError('融合模型只可在目標時間到達前發出。')
            if issued<d['target_slot']:
                d['ledger_recorded'] = conn.insert_prediction(ident, slot, d['target_slot'], issued, payload)
                if (model=='hybrid:50' or scheduled_id is not None) and time.time()>=d['target_slot']:raise ValueError('融合封存完成前目標已到達；取消此次寫入。')
            else:d['ledger_recorded']=False
        return d
    finally:FORECAST_LOCK.release()


def registry_score(q, *, store: PredictionStore):
    ident=q.get('id');after=int(q.get('after',-1));store.initialize();scored=0;waiting=0
    if not isinstance(ident,str) or not ident:raise ValueError('須指定驗收紀錄。')
    with store.transaction() as conn:
        r,m=conn.read_run(ident);cfg=r['config'];archive=conn.archive()
        rows = list(conn.pending_scores(ident, expected_slot(), after))
        for slot,target,blob,digest in rows:
            raw=gzip.decompress(blob)
            if hashlib.sha256(raw).hexdigest()!=digest:raise ValueError('預測紀錄雜湊不符。')
            issued=json.loads(raw);actual=archive.snapshot(target,cfg['lat'],cfg['lon'],cfg['radius'])
            if not actual or not actual['rows']:waiting+=1;continue
            by={p['hardware_id']:p for p in actual['rows']};pred={p['hardware_id']:p for p in issued['points']};model=ErrorMetrics();base=ErrorMetrics();eligible=0
            for p in issued['origin']:
                key=p['hardware_id'];y=by.get(key)
                if y is None or distance_m(p['lat'],p['lon'],y['lat'],y['lon'])>100:continue
                eligible+=1
                if key in pred:model.add(pred[key]['pm25'],y['pm25']);base.add(p['pm25'],y['pm25'])
            if not eligible:waiting+=1;continue
            result=dict(eligible=eligible,model=model.result(),baseline=base.result(),coverage=model.n/eligible,target_manifest=dict(archive.manifest))
            conn.save_score(ident, slot, int(time.time()), result);scored+=1
        reports=[]
        totals=dict(eligible=0,n=0,model_abs=0.,model_sq=0.,base_abs=0.,base_sq=0.,origins=0)
        for (blob,) in conn.scores(ident):
            v=json.loads(gzip.decompress(blob));n=v['model']['n'];totals['eligible']+=v['eligible'];totals['n']+=n;totals['origins']+=1
            if n:
                totals['model_abs']+=n*v['model']['mae'];totals['model_sq']+=n*v['model']['rmse']**2;totals['base_abs']+=n*v['baseline']['mae'];totals['base_sq']+=n*v['baseline']['rmse']**2
        n=totals['n'];summary=dict(origins=totals['origins'],eligible=totals['eligible'],paired=n,coverage=n/totals['eligible'] if totals['eligible'] else None,model_mae=totals['model_abs']/n if n else None,baseline_mae=totals['base_abs']/n if n else None,model_rmse=math.sqrt(totals['model_sq']/n) if n else None,baseline_rmse=math.sqrt(totals['base_sq']/n) if n else None)
        for slot,target,issued,done,blob in conn.recent_scores(ident):
            reports.append(dict(slot=slot,target=target,issued=issued,scored=done,score=json.loads(gzip.decompress(blob)) if blob else None))
    return dict(scored=scored,waiting=waiting,reports=reports,summary=summary,next_after=rows[-1][0] if len(rows)==20 else None)
