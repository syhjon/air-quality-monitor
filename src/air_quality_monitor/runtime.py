"""Initialize the local archive and run the server and its workers."""

import threading
from collections.abc import Callable
from dataclasses import dataclass
from http.server import ThreadingHTTPServer

from .application.automation import configure_automation
from .application.history_ingest import HISTORY_WAKE
from .application.observations import configure_collection
from .application.weather import enable_collection
from .application.wind import WIND_WAKE
from .settings import HOST


@dataclass(frozen=True)
class Workers:
    init_history: Callable[[], None]
    init_wind: Callable[[], None]
    init_model_registry: Callable[[], None]
    init_weather_archive: Callable[[], None]
    init_regional_archive: Callable[[], None]
    history: Callable[[threading.Event], None]
    collector: Callable[[threading.Event, int, int], None]
    wind: Callable[[threading.Event], None]
    weather: Callable[[threading.Event], None]
    init_rc11_jobs: Callable[[], None]
    regional: Callable[[threading.Event, dict], None]
    prospect: Callable[[threading.Event, int], None]


def serve(args, auto_config, handler, workers: Workers):
    configure_collection(args.interval, args.retry)
    workers.init_history()
    workers.init_wind()
    workers.init_model_registry()
    if args.weather_archive:
        workers.init_weather_archive()
        enable_collection()
    if auto_config:
        workers.init_regional_archive()
        workers.init_rc11_jobs()
    configure_automation(auto_config, args.forecast_auto, args.forecast_auto_stride)
    stop = threading.Event()
    with ThreadingHTTPServer((HOST, args.port), handler) as server:
        print(f'Air Quality Monitor: http://{HOST}:{server.server_port}', flush=True)
        print('按 Ctrl+C 停止伺服器。', flush=True)
        print(f'臺中市備用即時來源：每 {args.interval} 秒，失敗後 {args.retry} 秒重試。', flush=True)
        print('WoT 全臺歷史：自動封存最近 30 天，不受頁籤影響；優先最近 72 小時，再補 7 天及 30 天。每區塊至少間隔 2 秒。',flush=True)
        worker = threading.Thread(target=workers.collector, args=(stop, args.interval, args.retry), daemon=True)
        worker.start()
        history_thread = threading.Thread(target=workers.history,args=(stop,),daemon=True)
        history_thread.start()
        threading.Thread(target=workers.wind,args=(stop,),daemon=True).start()
        if args.weather_archive:
            threading.Thread(target=workers.weather,args=(stop,),daemon=True).start()
            print('CWA 逐時氣象封存：每 10 分鐘；不在 Chrome 預載。',flush=True)
        if auto_config:
            threading.Thread(target=workers.regional,args=(stop,auto_config),daemon=True).start()
            print('RC11 區域自動封存已啟用：單一工作執行緒，不在 Chrome 預載。',flush=True)
        if args.forecast_auto:
            threading.Thread(target=workers.prospect,args=(stop,args.forecast_auto_stride),daemon=True).start()
            print('RC11 前瞻排程已啟用：僅已部署候選，無自動部署。',flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print('\n已停止。')
        finally:
            stop.set()
            HISTORY_WAKE.set()
            WIND_WAKE.set()
