"""Interactive forecast execution, concurrency and result caching."""

import hashlib
import json
import math
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass

from ..aq_forecast import (
    FORECAST_DIFFUSIVITIES,
    FORECAST_HORIZONS,
    FORECAST_MODEL,
    forecast_model,
)
from ..domain.time_slots import hour_of


@dataclass(frozen=True)
class ForecastInputs:
    version: Callable[[int], tuple]
    history_search: Callable[[int, str, float, bool], dict]
    wind_snapshot: Callable[[int], dict]


# V1.8: experimental two-dimensional, frozen-wind advection + spatial smoothing.
# Read-only local model; deliberately distinct from observations and official forecasts.
FORECAST_LOCK = threading.Lock()


# V1.9.8: bounded, versioned model-result cache. Backtest still calls forecast_model directly.
FORECAST_CACHE = OrderedDict()


FORECAST_CACHE_MAX = 48


FORECAST_CACHE_MAX_BYTES = 16*1024*1024


FORECAST_CACHE_BYTES = 0


def forecast_input_version(slot, *, load_versions, catalog_version, city_revision):
    pm, wind, wc = load_versions(hour_of(slot))
    cg = catalog_version()
    city = city_revision()

    def version(row):
        return (hashlib.sha256(row[0]).digest(), row[1], row[2]) if row else None

    return (version(pm), version(wind), wc[0] if wc else None, cg, city)


def local_forecast(slot, center, radius, minutes, diffusivity, assumption, *, inputs: ForecastInputs):
    if assumption != 'from_mps':
        raise ValueError('請先確認採用暫定風向來向及 m/s 假設，再執行實驗性試算。')
    if minutes not in FORECAST_HORIZONS or diffusivity not in FORECAST_DIFFUSIVITIES:
        raise ValueError('預測時間或擴散參數不支援。')
    if not math.isfinite(radius) or not 0 <= radius <= 100:
        raise ValueError('半徑須介於 0 至 100 公里。')
    if not FORECAST_LOCK.acquire(blocking=False):
        raise ValueError('已有預測運算進行中，請稍後再試。')
    global FORECAST_CACHE_BYTES
    try:
        version=inputs.version(slot)
        key=(FORECAST_MODEL,slot,center,radius,minutes,diffusivity,assumption,version)
        hit=FORECAST_CACHE.get(key)
        if hit is not None:
            FORECAST_CACHE.move_to_end(key)
            return {**hit[0],'cache_hit':True}
        snapshot = inputs.history_search(slot, center, radius, True)
        if not snapshot.get('available'):
            raise ValueError(snapshot.get('message','缺少空污資料。'))
        result=forecast_model(snapshot, inputs.wind_snapshot(slot), minutes, diffusivity)
        if version!=inputs.version(slot):
            raise ValueError('預測輸入資料更新中，請稍後再試。')
        # JSON byte count is a storage estimate, not a Python heap hard limit.
        size=len(json.dumps(result,ensure_ascii=False,separators=(',',':')).encode('utf-8'))
        if size<=FORECAST_CACHE_MAX_BYTES:
            FORECAST_CACHE[key]=(result,size);FORECAST_CACHE_BYTES+=size
            while len(FORECAST_CACHE)>FORECAST_CACHE_MAX or FORECAST_CACHE_BYTES>FORECAST_CACHE_MAX_BYTES:
                _,(_,old_size)=FORECAST_CACHE.popitem(last=False);FORECAST_CACHE_BYTES-=old_size
        return {**result,'cache_hit':False}
    finally:
        FORECAST_LOCK.release()
