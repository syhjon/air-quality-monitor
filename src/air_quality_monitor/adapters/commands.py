"""Offline CLI commands and report output."""

import json
import math
import time
from pathlib import Path

from ..adapters.files.environment import (
    convert_environment_manifest,
    env_converter_template,
)
from ..adapters.files.reports import rc8_json_file
from ..adapters.sqlite import database
from ..adapters.sqlite.environment import environment_archive
from ..adapters.sqlite.regional import regional_status
from ..adapters.sqlite.replay import ReleaseArchive
from ..application.fusion_transport import (
    RC9_PROTOCOL,
    rc9_digest,
    rc9_origin,
)
from ..aq_forecast import FORECAST_HORIZONS
from ..domain.environment import env_time
from ..domain.evaluation import BACKTEST_INTERVALS
from ..domain.regional import regional_bbox
from ..domain.time_slots import STEP, expected_slot
from ..model_version import RC4_CODE_SHA


def env_converter_cli(args):
    if args.environment_template:
        if args.environment_manifest or args.environment_output or args.environment_import: raise ValueError('範例生成不可與轉換參數併用。')
        with Path(args.environment_template).open('x',encoding='utf-8') as f: json.dump(env_converter_template(),f,ensure_ascii=False,indent=2)
        print('已建立 manifest 範例；填妥來源與證據後再轉換。');return
    if not args.environment_manifest or not args.environment_output: raise ValueError('須同時提供 --environment-manifest 和 --environment-output。')
    path=Path(args.environment_manifest).resolve()
    with path.open('rb') as f: b=f.read(1024*1024+1)
    if len(b)>1024*1024: raise ValueError('manifest 超過 1 MiB。')
    manifest=json.loads(b.decode('utf-8-sig'));data,raw,report=convert_environment_manifest(manifest,path.parent)
    output=Path(args.environment_output);rp=Path(str(output)+'.report.json')
    if output.exists() or rp.exists(): raise ValueError('輸出檔已存在，不覆蓋。')
    with output.open('xb') as f: f.write(raw)
    with rp.open('x',encoding='utf-8') as f: json.dump(report,f,ensure_ascii=False,indent=2)
    if args.environment_import:
        _,digest=environment_archive(data);assert digest==report['dataset_sha256']
    print(json.dumps(report,ensure_ascii=False,indent=2));print(f'輸出：{output}；報告：{rp}')


def regional_cli(args, *, regional_fetch, regional_redecode, regional_compare, regional_fusion):
    bbox=regional_bbox(args.regional_bbox)
    if args.regional_output and Path(args.regional_output).exists():raise ValueError('區域資料報告已存在，不覆蓋。')
    if args.regional_status:result=regional_status()
    elif args.regional_redecode:result=regional_redecode(args.regional_redecode)
    elif args.regional_fetch:
        result=regional_fetch(args.regional_fetch,bbox,args.regional_spacing,args.regional_hours,args.regional_run,args.regional_step,args.regional_noncommercial)
    elif args.regional_fusion:
        if not args.regional_fusion_start or not args.regional_fusion_end:raise ValueError('融合校準須指定起訖時間。')
        if args.regional_asof or args.regional_valid:raise ValueError('融合校準請使用逐時點截止時間設定，不使用單一 --regional-asof 或 --regional-valid。')
        result=regional_fusion(args.regional_fusion,args.regional_fusion_start,args.regional_fusion_end,bbox,args.regional_spacing,args.regional_fusion_stride,args.regional_fusion_lead,args.regional_tolerance,args.regional_km,args.regional_fusion_reference_km,args.regional_wind_assumption,args.regional_fusion_allow_unknown_run,args.regional_fusion_retrospective)
    else:
        if not args.regional_valid:raise ValueError('比較須指定 --regional-valid 帶時區時間。')
        result=regional_compare(args.regional_compare,args.regional_valid,bbox,args.regional_spacing,args.regional_asof,args.regional_tolerance,args.regional_km,args.regional_wind_assumption)
    out=json.dumps(result,ensure_ascii=False,allow_nan=False,indent=2)
    if args.regional_output:
        with Path(args.regional_output).open('x',encoding='utf-8') as f:f.write(out+'\n')
    else:print(out)
    return 1 if (args.regional_fetch or args.regional_redecode) and result['status']!='normalized' else 0


def release_audit_cli(args, *, release_evidence_audit):
    if not args.release_audit_start or not args.release_audit_end:raise ValueError('須指定 --release-audit-start 與 --release-audit-end。')
    output=Path(args.release_audit_output) if args.release_audit_output else None
    if output and output.exists():raise ValueError('驗收報告已存在，不覆蓋。')
    result=release_evidence_audit(args.release_audit_db or database.DB_PATH,args.release_audit_start,args.release_audit_end,args.release_audit_pm25_report,args.release_audit_wind_report,args.release_audit_model)
    out=json.dumps(result,ensure_ascii=False,allow_nan=False,indent=2)
    if output:
        with output.open('x',encoding='utf-8') as f:f.write(out+'\n')
        print(f'RC8: {result["decision"]}；{len(result["blockers"])} 個阻擋項目；報告 {output}',flush=True)
    else:print(out)
    return 1 if result['blockers'] else 0


def rc9_cli(args, *, rc9_load_fits, rc9_backtest):
    if not all((args.fusion_transport_pm25_report,args.fusion_transport_wind_report,args.fusion_transport_start,args.fusion_transport_output)) or not args.regional_wind_assumption or not args.regional_fusion_allow_unknown_run:raise ValueError('須指定兩份 RC7 報告、起算時間、輸出，並確認 WoT 風向與 CAMS 未知起算例外。')
    h=args.fusion_transport_minutes;lat=args.fusion_transport_lat;lon=args.fusion_transport_lon;r=args.fusion_transport_radius;stride=args.fusion_transport_stride
    if h not in FORECAST_HORIZONS or stride not in BACKTEST_INTERVALS or lat is None or lon is None or not all(map(math.isfinite,(lat,lon,r))) or not -89<lat<89 or not -180<=lon<=180 or not 0<r<=100:raise ValueError('預測長度、中心、半徑或抽樣間隔不符。')
    a=env_time(args.fusion_transport_start);output=Path(args.fusion_transport_output);path=Path(args.fusion_transport_db or database.DB_PATH)
    if output.exists():raise ValueError('輸出檔已存在，不覆蓋。')
    if not path.is_file():raise ValueError('本機資料庫不存在，不自動建立。')
    if a%STEP:raise ValueError('起算時間須為五分鐘刻度。')
    with database.open_readonly(path) as conn:
        fits,earliest=rc9_load_fits(conn,args.fusion_transport_pm25_report,args.fusion_transport_wind_report,h,lat,lon,r)
        if args.fusion_transport=='backtest':
            if not args.fusion_transport_end or args.fusion_transport_model:raise ValueError('回測須指定結束時間，不使用候選模型報告。')
            b=env_time(args.fusion_transport_end)
            if b%STEP or not a<=b or b+h*60>expected_slot() or b-a>30*86400 or not 50<=(b-a)//(stride*60)+1<=288:raise ValueError('回測最多30天、50～288個已到達的起算時點。')
            cfg=dict(start=a,end=b,minutes=h,stride=stride,lat=lat,lon=lon,radius=r)
            result=rc9_backtest(conn,fits,earliest,cfg)
        else:
            if not args.fusion_transport_model or args.fusion_transport_end:raise ValueError('前瞻試算須提供 RC9 通過的候選報告，不指定結束時間。')
            old=rc8_json_file(args.fusion_transport_model);cfg=old['config']
            if old['protocol']!=RC9_PROTOCOL or old['code_sha256']!=RC4_CODE_SHA or old['result_sha256']!=rc9_digest(old) or old['decision']!='diagnostic_pass' or (lat,lon,r,h)!=(cfg['lat'],cfg['lon'],cfg['radius'],cfg['minutes']):raise ValueError('RC9 候選報告版本、完整性、驗收或適用範圍不符。')
            replay=rc9_backtest(conn,fits,earliest,cfg)
            if replay['result_sha256']!=old['result_sha256']:raise ValueError('RC9 候選報告無法重現。')
            issued=int(time.time())
            if a<=cfg['end']+h*60 or not a<=issued<a+h*60:raise ValueError('只可對尚未到達的目標時間進行前瞻試算，且起算須晚於候選完整測試期間。')
            arc=ReleaseArchive(conn);p=rc9_origin(arc,a,lat,lon,r,h,fits,replay['alpha'],issued)
            finished=int(time.time())
            if finished>=a+h*60:raise ValueError('運算完成時目標已到達，不輸出為前瞻預測。')
            result=dict(protocol=RC9_PROTOCOL,code_sha256=RC4_CODE_SHA,decision='experimental_forecast' if any(x['predictions']['hybrid'] is not None for x in p['rows']) else 'insufficient',issued=finished,started=issued,model_sha256=old['result_sha256'],alpha=replay['alpha'],config=dict(lat=lat,lon=lon,radius=r,minutes=h),forecast=p,manifest=arc.manifest,deployable=False,warning='實驗性獨立輸出，非地圖部署，未接入不可覆寫的前瞻登錄簿。');result['result_sha256']=rc9_digest(result)
    serialized=json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False)+'\n'
    if args.fusion_transport=='forecast' and time.time()>=result['forecast']['target_slot']:raise ValueError('輸出準備完成時目標已到達，不寫入前瞻報告。')
    with output.open('x',encoding='utf-8') as f:f.write(serialized)
    if args.fusion_transport=='forecast' and time.time()>=result['forecast']['target_slot']:
        output.unlink()
        raise ValueError('輸出完成時目標已到達，移除本次逾時報告。')
    print(f'RC9: {result["decision"]}；報告 {output}',flush=True)
    return 0 if result['decision'] in ('diagnostic_pass','experimental_forecast') else 1
