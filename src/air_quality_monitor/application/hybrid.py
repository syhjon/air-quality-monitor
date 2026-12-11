"""Hybrid model eligibility, prediction and ledger replay."""

import math
import time

from ..application.fusion_transport import RC9_PROTOCOL, rc9_digest, rc9_origin
from ..aq_forecast import FORECAST_HORIZONS
from ..domain.evaluation import BACKTEST_INTERVALS
from ..domain.time_slots import STEP, expected_slot
from ..model_version import RC4_CODE_SHA
from ..serialization import registry_json


def rc10_config(c):
    if set(c)!=set(('start','end','minutes','stride','lat','lon','radius')):raise ValueError('融合候選設定欄位不符。')
    a,b,h,step,lat,lon,r=(c[k] for k in ('start','end','minutes','stride','lat','lon','radius'))
    if any(type(v) is not int for v in (a,b,h,step)) or h not in FORECAST_HORIZONS or step not in BACKTEST_INTERVALS or a%STEP or b%STEP or not a<=b or b+h*60>expected_slot() or b-a>30*86400 or not 50<=(b-a)//(step*60)+1<=288:raise ValueError('融合候選時間設定不符。')
    if any(type(v) not in (int,float) or not math.isfinite(v) for v in (lat,lon,r)) or not -89<lat<89 or not -180<=lon<=180 or not 0<r<=100:raise ValueError('融合候選地理設定不符。')
    return c


def rc10_eligible(r):
    try:
        p=r['replay'];cfg=rc10_config(r['config'])
        if r['selected_model']!='hybrid:50' or r['decision']!='retrospective_pass' or p['protocol']!=RC9_PROTOCOL or p['code_sha256']!=RC4_CODE_SHA or p['result_sha256']!=rc9_digest(p) or p['decision']!='diagnostic_pass' or p['config']!=cfg or p['source_fits']!=r['source_fits'] or p['alpha']!=r['alpha'] or not 0<=r['alpha']<=1 or p['series']!=r['series']:raise ValueError('融合登錄紀錄不一致。')
        if not all(p['phases'][k]['gate']['passed'] for k in ('calibration','screening','test')):raise ValueError('融合驗收未通過。')
        return True,''
    except (ValueError,KeyError,TypeError) as exc:return False,str(exc)


def rc10_replay_registered(conn,r, *, rc9_backtest):
    fits=r['source_fits'];earliest=max(v['config']['end']+max(3600,v['config']['purge_seconds']) for v in fits.values())
    replay=rc9_backtest(conn,fits,earliest,r['config'])
    if replay['result_sha256']!=r['replay']['result_sha256']:raise ValueError('融合候選回測資料或結果已變更。')
    return replay


def rc10_deployed_result(conn,r,slot,c,issued=None, *, archive_factory):
    cfg=r['config'];lat,lon,radius,minutes=(cfg[k] for k in ('lat','lon','radius','minutes'));target=slot+minutes*60
    if issued is None:issued=int(time.time())
    if not slot<=issued<target:raise ValueError('融合模型僅支援尚未到達的前瞻目標。')
    arc=archive_factory(conn);origin=arc.snapshot(slot,lat,lon,radius,True)
    if not origin:raise ValueError('缺少起算觀測。')
    p=rc9_origin(arc,slot,lat,lon,radius,minutes,r['source_fits'],r['alpha'],issued,origin)
    by={o['hardware_id']:o for o in origin['rows']};points=[]
    for row in p['rows']:
        value=row['predictions']['hybrid'];o=by[row['hardware_id']]
        if value is None:continue
        points.append({**o,'observed':o['pm25'],'pm25':value,'back_lat':row['back_lat'],'back_lon':row['back_lon'],'transport_m':row['transport_m'],'support_count':row['support_count'],'components':row['predictions'],'pm25_matches':row['pm25_matches']})
    if not points:raise ValueError('融合來源或傳輸支持不足；不以其他模型代填。')
    return dict(slot=slot,target_slot=target,wind_slot=slot,target_count=len(origin['rows']),points=points,skipped={'wind_support':0,'pm_support':0,'fusion_missing':len(origin['rows'])-len(points)},source_metadata=p['source_metadata'],model='regional-hybrid'),arc,origin


def rc10_verify_ledger(conn,r,slot,issued,p, *, rc10_deployed_result):
    d,arc,origin=rc10_deployed_result(conn,r,slot,None,issued)
    if p.get('alpha')!=r['alpha'] or p.get('source_metadata')!=d['source_metadata'] or p['manifest']!=arc.manifest or registry_json(p['points'])!=registry_json(d['points']):raise ValueError('融合前瞻輸入或預測重算不一致。')
    if registry_json(origin['rows'])!=registry_json(p['origin']):raise ValueError('融合前瞻起算資料已變更。')
