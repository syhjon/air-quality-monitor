"""Command line parsing, validation and dispatch."""

import argparse
import csv
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

from ..domain.regional import REGIONAL_DEFAULT_BBOX, REGIONAL_SOURCES, rc11_config
from .web_assets import DEV_CHILD


@dataclass(frozen=True)
class CliOperations:
    rc11_status: Callable[[], dict]
    rc10_register: Callable[[str, str, str], dict]
    rc9_cli: Callable[[argparse.Namespace], int]
    regional_cli: Callable[[argparse.Namespace], int]
    release_audit_cli: Callable[[argparse.Namespace], int]
    env_converter_cli: Callable[[argparse.Namespace], None]
    weather_live_export: Callable[[str, str, str, str, bool], dict]
    dev_supervisor: Callable[[argparse.Namespace], None]
    serve: Callable[[argparse.Namespace, dict | None], None]


def run_cli(operations: CliOperations):
    parser = argparse.ArgumentParser(description='Air Quality Monitor local web server')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--regional-auto-bbox',help='啟用區域自動封存，明確指定 west,south,east,north')
    parser.add_argument('--regional-auto-spacing',type=float,default=.5)
    parser.add_argument('--regional-auto-sources',default='cams,geos,gfs,ifs')
    parser.add_argument('--regional-auto-noncommercial',action='store_true')
    parser.add_argument('--forecast-auto',action='store_true',help='啟用已部署模型前瞻預測及批次評分，確認風速／來向假設')
    parser.add_argument('--forecast-auto-stride',type=int,default=60,choices=(15,30,60,180))
    parser.add_argument('--automation-status',action='store_true',help='唯讀查詢封存排程及最近資料；本程序不代表伺服器記憶體狀態')
    parser.add_argument('--dev', action='store_true', help='監看 app.py、自動重啟與瀏覽器 Live Reload')
    parser.add_argument('--interval', type=int, default=600, help='成功後擷取間隔（秒）')
    parser.add_argument('--retry', type=int, default=60, help='失敗後重試間隔（秒）')
    parser.add_argument('--environment-template', help='建立官方環境轉換 manifest 範例（不覆蓋）')
    parser.add_argument('--environment-manifest', help='離線轉換 manifest JSON')
    parser.add_argument('--environment-output', help='輸出標準環境 JSON；另產生 .report.json')
    parser.add_argument('--environment-import', action='store_true', help='轉換完成後另存至本機 SQLite')
    parser.add_argument('--weather-archive', action='store_true', help='啟用 CWA 逐時氣象封存（每 10 分鐘）')
    parser.add_argument('--weather-export', help='使用既有環境資料集 SHA-256 的靜態層，匯出即時氣象資料')
    parser.add_argument('--weather-start', help='匯出起始時間（帶時區 ISO 8601）')
    parser.add_argument('--weather-end', help='匯出結束時間（帶時區 ISO 8601）')
    regional_group=parser.add_mutually_exclusive_group()
    regional_group.add_argument('--regional-fetch',choices=tuple(REGIONAL_SOURCES))
    regional_group.add_argument('--regional-status',action='store_true')
    regional_group.add_argument('--regional-redecode',help='對已保存的 GFS/IFS raw_only attempt ID 離線重試解碼')
    regional_group.add_argument('--regional-compare',choices=('pm25','wind'))
    regional_group.add_argument('--fusion-transport',choices=('backtest','forecast'),help='RC9 獨立多來源傳輸研究')
    regional_group.add_argument('--register-fusion-model',help='RC10：重算並登錄 RC9 通過報告（不自動部署）')
    regional_group.add_argument('--release-audit',action='store_true',help='唯讀端對端驗收，不下載或部署')
    regional_group.add_argument('--regional-fusion',choices=('pm25','wind'),help='離線來源偏差與權重校準，不部署')
    parser.add_argument('--regional-fusion-start',help='目標起始時間（帶時區）')
    parser.add_argument('--regional-fusion-end',help='目標結束時間（帶時區）')
    parser.add_argument('--regional-fusion-stride',type=int,default=60,help='目標抽樣間隔（分鐘）')
    parser.add_argument('--regional-fusion-lead',type=int,default=60,help='模式資料須在目標時間前多少分鐘取得')
    parser.add_argument('--regional-fusion-reference-km',type=float,default=5,help='WoT 配對最大距離 km')
    parser.add_argument('--regional-fusion-allow-unknown-run',action='store_true',help='允許 CAMS 未知 run，但仍限制實際取得時間')
    parser.add_argument('--regional-fusion-retrospective',action='store_true',help='事後診斷，不限制模式實際取得時間，不得視為前瞻預測')
    parser.add_argument('--regional-bbox',default=REGIONAL_DEFAULT_BBOX,help='west,south,east,north')
    parser.add_argument('--regional-spacing',type=float,default=5)
    parser.add_argument('--regional-hours',type=int,default=1)
    parser.add_argument('--regional-run',help='明確 UTC 模式起算時間 ISO 8601')
    parser.add_argument('--regional-step',type=int,default=3)
    parser.add_argument('--regional-valid',help='比較的有效時間 ISO 8601')
    parser.add_argument('--regional-asof',help='可用時間截止（嚴格模式不使用事後 WoT 或未知 run）')
    parser.add_argument('--regional-tolerance',type=int,default=0,help='有效時間容許差秒數 0～1800')
    parser.add_argument('--regional-km',type=float,default=60,help='空間配對最大距離 km')
    parser.add_argument('--regional-noncommercial',action='store_true',help='確認 CAMS/Open-Meteo 免費 API 非商業用途')
    parser.add_argument('--regional-wind-assumption',action='store_true',help='同意 WoT 風速單位、氣象風向暫定假設')
    parser.add_argument('--regional-output',help='另存 JSON 報告（不覆蓋）')
    parser.add_argument('--release-audit-start',help='驗收起始時間（帶時區 ISO 8601）')
    parser.add_argument('--release-audit-end',help='驗收結束時間（帶時區 ISO 8601）')
    parser.add_argument('--release-audit-db',help='唯讀稽核既有 SQLite（預設專案資料庫）')
    parser.add_argument('--release-audit-output',help='另存 JSON 驗收報告（不覆蓋）')
    parser.add_argument('--release-audit-pm25-report',help='RC7 PM2.5 融合報告 JSON')
    parser.add_argument('--release-audit-wind-report',help='RC7 風場融合報告 JSON')
    parser.add_argument('--release-audit-model',help='本版統一模型驗收紀錄 ID')
    parser.add_argument('--fusion-transport-pm25-report')
    parser.add_argument('--fusion-transport-wind-report')
    parser.add_argument('--fusion-transport-model',help='已通過 RC9 回測報告，用於前瞻試算')
    parser.add_argument('--fusion-transport-start')
    parser.add_argument('--fusion-transport-end')
    parser.add_argument('--fusion-transport-db')
    parser.add_argument('--fusion-transport-output')
    parser.add_argument('--fusion-transport-lat',type=float)
    parser.add_argument('--fusion-transport-lon',type=float)
    parser.add_argument('--fusion-transport-radius',type=float,default=10)
    parser.add_argument('--fusion-transport-minutes',type=int,default=60)
    parser.add_argument('--fusion-transport-stride',type=int,default=60)
    parser.add_argument('--register-pm25-report',help='RC7 PM2.5 報告')
    parser.add_argument('--register-wind-report',help='RC7 wind 報告')
    parser.add_argument('--register-confirm',action='store_true',help='確認真實資料、來源假設及保留期未曾暴露')
    args = parser.parse_args()
    auto_enabled=bool(args.regional_auto_bbox or args.forecast_auto)
    cli=any((args.register_fusion_model,args.fusion_transport,args.release_audit,args.regional_fetch,args.regional_status,args.regional_compare,args.regional_redecode,args.regional_fusion,args.weather_export,args.weather_start,args.weather_end,args.environment_template,args.environment_manifest,args.environment_output,args.environment_import))
    if (auto_enabled or args.automation_status) and cli:parser.error('自動排程／狀態與獨立 CLI 不可併用。')
    if args.automation_status:
        if auto_enabled or args.dev or args.weather_archive:parser.error('狀態查詢須獨立執行。')
        print(json.dumps(operations.rc11_status(),ensure_ascii=False,indent=2));return
    if (args.regional_auto_noncommercial or args.regional_auto_spacing!=.5 or args.regional_auto_sources!='cams,geos,gfs,ifs') and not args.regional_auto_bbox:parser.error('須指定 --regional-auto-bbox。')
    if args.forecast_auto_stride!=60 and not args.forecast_auto:parser.error('須指定 --forecast-auto。')
    try:auto_config=rc11_config(args.regional_auto_bbox,args.regional_auto_spacing,args.regional_auto_sources,args.regional_auto_noncommercial) if args.regional_auto_bbox else None
    except ValueError as exc:parser.error(str(exc))
    if args.register_fusion_model:
        if not all((args.register_pm25_report,args.register_wind_report,args.register_confirm)) or any((args.dev,args.weather_archive,args.weather_export,args.weather_start,args.weather_end,args.environment_template,args.environment_manifest,args.environment_output,args.environment_import,args.fusion_transport_start,args.fusion_transport_model,args.release_audit_start,args.regional_output,args.regional_fusion_start)):
            parser.error('RC10 登錄須指定兩份來源報告及明確確認，且獨立執行。')
        try:print(json.dumps(operations.rc10_register(args.register_fusion_model,args.register_pm25_report,args.register_wind_report),ensure_ascii=False,indent=2))
        except (ValueError,KeyError,TypeError,OSError,sqlite3.Error) as exc:parser.error(str(exc))
        return
    if args.register_pm25_report or args.register_wind_report or args.register_confirm:parser.error('登錄參數須搭配 --register-fusion-model。')
    if args.fusion_transport:
        if any((args.dev,args.weather_archive,args.weather_export,args.weather_start,args.weather_end,args.environment_template,args.environment_manifest,args.environment_output,args.environment_import,args.regional_output,args.release_audit_start,args.release_audit_end,args.release_audit_db,args.release_audit_output,args.release_audit_pm25_report,args.release_audit_wind_report,args.release_audit_model,args.regional_fusion_start,args.regional_fusion_end,args.regional_fusion_retrospective)):
            parser.error('RC9 為獨立唯讀 CLI，不與其他作業併用。')
        try:raise SystemExit(operations.rc9_cli(args))
        except (ValueError,KeyError,TypeError,OSError,sqlite3.Error) as exc:parser.error(str(exc))
    if any(getattr(args,k) is not None for k in ('fusion_transport_pm25_report','fusion_transport_wind_report','fusion_transport_model','fusion_transport_start','fusion_transport_end','fusion_transport_db','fusion_transport_output','fusion_transport_lat','fusion_transport_lon')):
        parser.error('RC9 專用參數須搭配 --fusion-transport。')
    if args.release_audit:
        if args.dev or args.weather_archive or args.environment_template or args.environment_manifest or args.environment_output or args.environment_import or args.weather_export or args.weather_start or args.weather_end or args.regional_output or args.regional_fusion_start or args.regional_fusion_end:
            parser.error('RC8 驗收為獨立唯讀 CLI，不與其他作業併用。')
        try:raise SystemExit(operations.release_audit_cli(args))
        except (ValueError,KeyError,TypeError,OSError,sqlite3.Error) as exc:parser.error(str(exc))
    if any((args.release_audit_start,args.release_audit_end,args.release_audit_db,args.release_audit_output,args.release_audit_pm25_report,args.release_audit_wind_report,args.release_audit_model)):
        parser.error('RC8 驗收專用參數須搭配 --release-audit。')
    if args.regional_fetch or args.regional_status or args.regional_compare or args.regional_redecode or args.regional_fusion:
        if args.dev or args.weather_archive or args.environment_template or args.environment_manifest or args.environment_output or args.environment_import or args.weather_export or args.weather_start or args.weather_end:
            parser.error('區域資料工具為獨立 CLI，不與伺服器、氣象封存或環境轉換同時啟動。')
        try:raise SystemExit(operations.regional_cli(args))
        except (ValueError,KeyError,TypeError,OSError,sqlite3.Error) as exc:parser.error(str(exc))
    if args.regional_fusion_start or args.regional_fusion_end or args.regional_fusion_allow_unknown_run or args.regional_fusion_retrospective:
        parser.error('融合專用參數須搭配 --regional-fusion。')
    if args.weather_export or args.weather_start or args.weather_end:
        if not all((args.weather_export,args.weather_start,args.weather_end,args.environment_output)) or args.environment_template or args.environment_manifest or args.weather_archive:
            parser.error('氣象匯出須指定 --weather-export、--weather-start、--weather-end、--environment-output；不可與其他轉換或封存併用。')
        try:print(json.dumps(operations.weather_live_export(args.weather_export,args.weather_start,args.weather_end,args.environment_output,args.environment_import),ensure_ascii=False,indent=2))
        except (ValueError,KeyError,TypeError,OSError,sqlite3.Error) as exc:parser.error(str(exc))
        return
    if args.environment_template or args.environment_manifest or args.environment_output or args.environment_import:
        try: operations.env_converter_cli(args)
        except (ValueError,KeyError,TypeError,OSError,UnicodeError,csv.Error,sqlite3.Error) as exc: parser.error(str(exc))
        return
    if args.interval < 60 or args.retry < 10:
        parser.error('interval 至少 60 秒；retry 至少 10 秒。')
    if not 1 <= args.port <= 65535:
        parser.error('port 必須介於 1 至 65535。')
    if args.dev and not DEV_CHILD:
        operations.dev_supervisor(args)
        return
    operations.serve(args, auto_config)
