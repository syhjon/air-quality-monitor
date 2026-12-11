"""Historical map batches, local cache and trends."""

import gzip
import json
import math
import threading
import time
from collections import Counter, OrderedDict

from ..application.history_queries import (
    history_metadata,
    history_observation_rows,
)
from ..domain.geo import DEFAULT_CENTER, DEFAULT_CENTER_COORDS, distance_m
from ..domain.observations import decode_item, split_slots
from ..domain.time_slots import HOUR, STEP, expected_slot, hour_of, iso_slot
from .history_ingest import catalog_snapshot, catalog_state

# V1.9.6: read-only, one-hour batch; no new SQLite tables. A single background
# producer limits competition with interactive queries and automatic forecasts.
PRELOAD_LOCK=threading.Lock()


PRELOAD_MAX_POINTS=300000


def history_cache_hour(hour,center,radius, *, read_hour, history_search):
    if hour<0 or hour%HOUR or hour>hour_of(expected_slot()):
        raise ValueError('預載時間必須為已到達的整點。')
    if not math.isfinite(radius) or not 0<=radius<=100 or len(center)>200:
        raise ValueError('預載查詢參數不合法。')
    if not PRELOAD_LOCK.acquire(blocking=False):
        raise ValueError('歷史預載忙碌，稍後重試。')
    try:
        record = read_hour(hour)
        catalog,city,names,generation,city_revision=history_metadata()
        result={'hour':hour,'version':None,'catalog_generation':generation,'city_revision':city_revision,'frames':{},'points':[],'rows':[],'flags':['']}
        if not record:return result
        payload,fetched,mask=record;result['version']=[fetched,mask]
        data=json.loads(gzip.decompress(payload))['data']
        if len(data)*12>PRELOAD_MAX_POINTS:raise ValueError('預載區塊超過安全上限，使用單點查詢。')
        prepared=(data,mask,catalog,city,names,{ident:(str(int(ident,16)),split_slots(encoded)) for ident,encoded in data.items()},{})
        point_keys={};row_keys={};flag_keys={'':0}
        def intern(keys,items,key,value):
            i=keys.get(key)
            if i is None:
                i=len(items);keys[key]=i;items.append(value)
            return i
        def flag_index(flag):
            flag=flag or ''
            return intern(flag_keys,result['flags'],flag,flag)
        def safe_pm(pm):
            # JS Float64 represents every integer up to 2**53-1 exactly. Never
            # silently downcast larger upstream values; leave them to original API.
            if pm is not None and abs(pm)>9007199254740991:raise OverflowError('濃度超出 Float64 安全整數範圍')
            return pm
        for i in range(12):
            slot=hour+i*STEP
            if slot>expected_slot():break
            if not mask&(1<<i):continue
            try:
                d=history_search(slot,center,radius,True,_prepared=prepared)
                if not d['available']:continue
                p=[];r=[]
                for ident,lat,lon,pm,flag,landmark,_,position,hardware in d.pop('map_points'):
                    key=(ident,lat,lon,landmark,position,hardware)
                    j=intern(point_keys,result['points'],key,key)
                    p.extend((j,safe_pm(pm),flag_index(flag)))
                for row in d.pop('rows'):
                    base={k:v for k,v in row.items() if k not in ('pm25','flag','time','distance_m')}
                    key=tuple(sorted(base.items()))
                    j=intern(row_keys,result['rows'],key,base)
                    r.extend((j,safe_pm(row['pm25']),flag_index(row.get('flag')),row['distance_m']))
                result['frames'][str(slot)]={'meta':d,'p':p,'r':r}
            except (ValueError,OverflowError):
                # The existing point endpoint is authoritative for unsupported slots.
                continue
            time.sleep(.002)
        return result
    finally:
        PRELOAD_LOCK.release()


def history_raw_cache_hour(hour, *, read_hour):
    """Only observations and location dictionary; no center-specific rows or distances."""
    if hour<0 or hour%HOUR or hour>hour_of(expected_slot()):
        raise ValueError('預載時間必須為已到達的整點。')
    if not PRELOAD_LOCK.acquire(blocking=False):
        raise ValueError('歷史預載忙碌，稍後重試。')
    try:
        record = read_hour(hour)
        catalog, generation = catalog_state()
        names=Counter(r['id'].strip().casefold() for r in catalog.values())
        refs=[r for r in catalog.values() if r['id'].strip().casefold()==DEFAULT_CENTER.casefold()]
        anchor=[refs[0]['lat'],refs[0]['lon']] if len(refs)==1 else list(DEFAULT_CENTER_COORDS)
        result={'hour':hour,'version':None,'catalog_generation':generation,'frames':{},'points':[],'flags':[''],'default_anchor':anchor,'default_ref':([refs[0]['id'],refs[0]['lat'],refs[0]['lon'],refs[0].get('landmark',''),refs[0]['device']] if len(refs)==1 else None)}
        if not record:return result
        payload,fetched,mask=record;result['version']=[fetched,mask]
        data=json.loads(gzip.decompress(payload))['data']
        if len(data)*12>PRELOAD_MAX_POINTS:raise ValueError('預載區塊超過安全上限，使用單點查詢。')
        decoded={ident:(str(int(ident,16)),split_slots(encoded)) for ident,encoded in data.items()}
        keys={};flags={'':0}
        for i in range(12):
            slot=hour+i*STEP
            if slot>expected_slot() or not mask&(1<<i):continue
            rows,unmapped,valid=history_observation_rows(slot,data,catalog,{},names,decoded)
            if not rows or any(r['pm25'] is not None and abs(r['pm25'])>9007199254740991 for r in rows):continue
            values=[]
            for r in rows:
                info=catalog.get(r['hardware_id'])
                alias=info['id'] if info else r['id']
                eligible=bool(info and names[alias.strip().casefold()]==1)
                key=(r['id'],r['lat'],r['lon'],r.get('landmark',''),r['position_source'],r['hardware_id'],alias,eligible)
                if key not in keys:keys[key]=len(result['points']);result['points'].append(key)
                flag=r.get('flag') or ''
                if flag not in flags:flags[flag]=len(result['flags']);result['flags'].append(flag)
                values.extend((keys[key],r['pm25'],flags[flag]))
            result['frames'][str(slot)]={'meta':{'slot':slot,'available':True,'source':'環境部 WoT 本地歷史資料','loaded_at':iso_slot(slot),'revision':0,'raw_count':len(data),'skipped':unmapped,'duplicates':0,'unmapped':unmapped,'source_valid':valid,'source_devices':len(data)},'p':values}
            time.sleep(.001)
        return result
    finally:
        PRELOAD_LOCK.release()


# V1.6.0: local-only, bounded hourly aggregate cache. Never write to the archive.
TREND_CACHE = OrderedDict()


TREND_CACHE_LOCK = threading.Lock()


TREND_MAX_HOURS = 12


TREND_CACHE_LIMIT = 800


def trend_hour(hour, fetched, payload, catalog, catalog_key, lat, lon, radius, hardware):
    key = (hour, fetched, catalog_key, lat, lon, radius, hardware)
    with TREND_CACHE_LOCK:
        cached = TREND_CACHE.get(key)
        if cached is not None:
            TREND_CACHE.move_to_end(key)
            return cached
    # Each slot: [timestamp, valid count, sum, min, max, center value,
    #             located nonempty reports, count >=30.5, stored hour].
    slots = [[hour+i*STEP, 0, 0, None, None, None, 0, 0, True] for i in range(12)]
    data = json.loads(gzip.decompress(payload))['data']
    r_m = radius*1000
    for ident, encoded in data.items():
        device = str(int(ident, 16))
        info = catalog.get(device)
        fixed_inside = info is not None and distance_m(lat, lon, info['lat'], info['lon']) <= r_m
        is_center = device == hardware
        # No per-slot positions or flags: outside the radius cannot contribute.
        if not fixed_inside and not is_center and ',' not in encoded:
            continue
        for i, item in enumerate(split_slots(encoded)[:12]):
            if not item:
                continue
            pm, flag, pos = decode_item(item)
            inside = distance_m(lat, lon, *pos) <= r_m if pos is not None else fixed_inside
            s = slots[i]
            # Center's own observation follows the hardware identity, but only within the fixed region.
            if not inside:
                continue
            s[6] += 1
            if pm is None:
                continue
            s[1] += 1; s[2] += pm
            s[3] = pm if s[3] is None else min(s[3], pm)
            s[4] = pm if s[4] is None else max(s[4], pm)
            if is_center: s[5] = pm
            if pm >= 30.5: s[7] += 1
    with TREND_CACHE_LOCK:
        TREND_CACHE[key] = slots
        TREND_CACHE.move_to_end(key)
        while len(TREND_CACHE) > TREND_CACHE_LIMIT:
            TREND_CACHE.popitem(last=False)
    return slots


def history_trend(start, end, lat, lon, radius, hardware, *, load_blocks):
    if start < 0 or start % STEP or end % STEP or end < start or end > expected_slot():
        raise ValueError('趨勢時間必須是非未來的五分鐘刻度，且起訖順序正確。')
    if hour_of(end)-hour_of(start) >= TREND_MAX_HOURS*HOUR:
        raise ValueError('單次趨勢查詢最多 12 個小時區塊。')
    if not all(map(math.isfinite, (lat,lon,radius))) or not (-90<=lat<=90 and -180<=lon<=180 and 0<=radius<=100):
        raise ValueError('趨勢中心座標或半徑無效。')
    if not hardware.isdecimal() or len(hardware)>30:
        raise ValueError('趨勢中心裝置硬體 ID 無效。')
    catalog = catalog_snapshot()
    catalog_key = (len(catalog), max((r.get('catalog_seen',0) for r in catalog.values()),default=0))
    # Read a bounded range from SQLite, close connection before CPU-intensive decoding.
    records = load_blocks(hour_of(start), hour_of(end))
    result=[]
    for h in range(hour_of(start),hour_of(end)+HOUR,HOUR):
        rec=records.get(h)
        if rec is None:
            slots=[[h+i*STEP,0,0,None,None,None,0,0,False] for i in range(12)]
        else:
            slots=trend_hour(h,rec[0],rec[1],catalog,catalog_key,lat,lon,radius,hardware)
        result.extend(s for s in slots if start<=s[0]<=end)
    return {'start':start,'end':end,'slots':result}
