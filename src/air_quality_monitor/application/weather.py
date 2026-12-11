"""Opt-in CWA archival and offline weather export."""

import math
import threading
import time
from pathlib import Path

from ..domain.environment import env_time, validate_environment_data

WEATHER_STATUS = {'enabled':False,'last_attempt':None,'last_success':None,'error':''}


WEATHER_LOCK = threading.Lock()


def enable_collection():
    with WEATHER_LOCK:
        WEATHER_STATUS['enabled'] = True


def weather_live_fetch(*, read, store):
    raw = read()
    return store(raw, int(math.ceil(time.time())))


def weather_live_worker(stop, *, fetch):
    while not stop.is_set():
        with WEATHER_LOCK:WEATHER_STATUS.update(last_attempt=int(time.time()))
        try:
            result=fetch()
            with WEATHER_LOCK:WEATHER_STATUS.update(last_success=int(time.time()),error='',**result)
        except Exception as exc:
            # Deliberately do not expose URLs/authorization strings in logs or browser.
            with WEATHER_LOCK:WEATHER_STATUS.update(error='氣象擷取失敗：'+type(exc).__name__+'；請核對官方授權及回應格式。')
        stop.wait(600)


def weather_live_status(*, initialize, statistics):
    initialize()
    with WEATHER_LOCK:out=dict(WEATHER_STATUS)
    out.update(statistics())
    return out


def weather_live_export(base_id,start,end,output,do_import=False, *, environment_archive, weather_live_rows):
    start,end=env_time(start),env_time(end)
    if not start<end or end-start>30*86400:raise ValueError('氣象匯出期間須大於零且不超過 30 天。')
    data,_=environment_archive(ident=base_id)
    # Reuse static layers only; do not silently combine incompatible weather sources.
    bbox=data['sources']['bbox'];rows=weather_live_rows(start,end,bbox)
    if not rows:raise ValueError('指定範圍內沒有符合前一小時降雨及時間限制的即時封存資料。')
    data['weather']={'provenance':'CWA O-A0001-001 local first-received archive; same-day hourly cumulative rain difference; excludes 00/01; base '+base_id,'units':{'temperature_c':'C','humidity_pct':'%','rain_1h_mm':'mm'},'rows':rows}
    data,raw,digest=validate_environment_data(data)
    with Path(output).open('xb') as f:f.write(raw)
    if do_import:environment_archive(data)
    return dict(dataset_sha256=digest,base_dataset_id=base_id,weather_rows=len(rows),output=str(output),imported=bool(do_import))
