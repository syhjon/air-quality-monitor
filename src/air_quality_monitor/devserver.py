"""Development child process supervision and source change detection."""

import hashlib
import os
import subprocess
import sys
import time

from .adapters.sqlite import database
from .adapters.web_assets import HTML_PATH
from .model_version import SOURCE, source_modules


def stop_child(child):
    if child is None or child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


def dev_supervisor(args):
    source = SOURCE
    sources = (source, *(source.parent / name for name in source_modules(source)), HTML_PATH)
    env = dict(os.environ, AIR_QUALITY_DEV_CHILD='1', PYTHONUNBUFFERED='1')
    command = [sys.executable, '-m', 'air_quality_monitor.app', '--port', str(args.port),
               '--interval', str(args.interval), '--retry', str(args.retry)]
    env['PYTHONPATH'] = os.pathsep.join(filter(None, (
        str(source.parents[1]), env.get('PYTHONPATH'),
    )))
    env['AIR_QUALITY_DB_PATH'] = str(database.DB_PATH)
    if args.weather_archive:command.append('--weather-archive')
    if args.regional_auto_bbox:command.extend(['--regional-auto-bbox',args.regional_auto_bbox,'--regional-auto-spacing',str(args.regional_auto_spacing),'--regional-auto-sources',args.regional_auto_sources])
    if args.regional_auto_noncommercial:command.append('--regional-auto-noncommercial')
    if args.forecast_auto:command.extend(['--forecast-auto','--forecast-auto-stride',str(args.forecast_auto_stride)])
    child = None
    observed = None
    pending = None
    changed_at = 0.0
    missing = False
    exit_reported = False
    print(f'[DEV] 監看 {source}', flush=True)
    print('[DEV] 儲存 app.py 後自動重啟；Chrome 自動重新整理。Ctrl+C 停止。', flush=True)
    try:
        while True:
            try:
                raw = tuple(path.read_bytes() for path in sources)
            except OSError as exc:
                if not missing:
                    print(f'[DEV] 暫時無法讀取原始碼：{exc}', flush=True)
                missing = True
                time.sleep(0.25)
                continue
            missing = False
            digest = tuple(hashlib.sha256(data).digest() for data in raw)
            if digest != observed:
                observed = digest
                pending = raw
                changed_at = time.monotonic()
            # Debounce editor saves and reject syntax errors before stopping the old server.
            if pending is not None and time.monotonic() - changed_at >= 0.5:
                candidate = pending
                pending = None
                try:
                    for path, data in zip(sources, candidate):
                        if path.suffix == '.py':
                            compile(data, str(path), 'exec')
                        else:
                            data.decode('utf-8')
                except (SyntaxError, ValueError) as exc:
                    print(f'[DEV] 語法錯誤，保留現有伺服器：{exc}', flush=True)
                else:
                    if child is not None:
                        print('[DEV] 偵測到程式碼變更，重新啟動。', flush=True)
                    stop_child(child)
                    child = subprocess.Popen(command, env=env, start_new_session=True)
                    exit_reported = False
            if child is not None and child.poll() is not None and not exit_reported:
                print(f'[DEV] 伺服器已結束（exit {child.returncode}），修正並儲存 app.py 後重試。', flush=True)
                exit_reported = True
            time.sleep(0.25)
    except KeyboardInterrupt:
        print('\n[DEV] 停止開發伺服器。', flush=True)
    finally:
        stop_child(child)
