#!/usr/bin/env python3
"""AirQualityMonitor: local, single-file Python web application."""
import argparse
import csv
import ctypes
import gzip
import sqlite3
import stat
import tempfile
from collections import OrderedDict, Counter, deque
from contextlib import closing, contextmanager, nullcontext
from importlib import metadata
from urllib.error import HTTPError
import hashlib
import os
import re
import unicodedata
import subprocess
import shutil
import sys
import time
import uuid
from pathlib import Path
import json
import math
import threading
import urllib.request
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs, urlencode

API_URL = 'https://newdatacenter.taichung.gov.tw/api/v1/no-auth/resource.download?rid=5a16b622-95ca-4e80-9d9f-e62a42962f4e'
HOST = '127.0.0.1'
DEV_CHILD = os.environ.get('AIR_QUALITY_DEV_CHILD') == '1'
DEV_VERSION = uuid.uuid4().hex if DEV_CHILD else ''
MAX_BYTES = 10 * 1024 * 1024
TAIPEI = timezone(timedelta(hours=8))
LOCK = threading.Lock()
FETCH_LOCK = threading.Lock()
AUTO = {'phase': 'starting', 'last_attempt': '', 'last_success': '', 'next_attempt': '',
        'error': '', 'interval': 600, 'retry': 60, 'attempts': 0, 'successes': 0}

STATE = {'rows': [], 'source': '', 'loaded_at': '', 'skipped': 0, 'duplicates': 0, 'raw_count': 0, 'revision': 0}


def number(value):
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError):
        return None


def timestamp(value):
    try:
        dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TAIPEI)
        return dt.timestamp()
    except (ValueError, OverflowError, OSError):
        return float('-inf')


def normalize(payload):
    if not isinstance(payload, list) or not payload:
        raise ValueError('預期非空 JSON 陣列，請確認檔案為臺中市微型感測資料。')
    unique = {}
    skipped = duplicates = 0
    for item in payload:
        if not isinstance(item, dict):
            skipped += 1
            continue
        ident = str(item.get('Id') or item.get('Device') or '').strip()
        lat, lon = number(item.get('CoordinateLatitude')), number(item.get('Coordinatelongitude'))
        if not ident or lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            skipped += 1
            continue
        pm = number(item.get('PM2.5'))
        row = {'id': ident, 'device': str(item.get('Device') or ident),
               'town': str(item.get('Town') or ''), 'landmark': str(item.get('Landmark') or ''),
               'lat': lat, 'lon': lon, 'pm25': pm if pm is not None and pm >= 0 else None,
               'temp': number(item.get('Temp')), 'hum': number(item.get('Hum')),
               'time': str(item.get('Time') or '')}
        if ident in unique:
            duplicates += 1
            if timestamp(row['time']) < timestamp(unique[ident]['time']):
                continue
        unique[ident] = row
    if not unique:
        raise ValueError('找不到具有效裝置 ID 與經緯度的資料。')
    return list(unique.values()), skipped, duplicates


def load(payload, source):
    rows, skipped, duplicates = normalize(payload)
    state = {'rows': rows, 'source': source, 'loaded_at': datetime.now(TAIPEI).isoformat(timespec='seconds'),
             'skipped': skipped, 'duplicates': duplicates, 'raw_count': len(payload)}
    with LOCK:
        state['revision'] = STATE['revision'] + 1
        STATE.update(state)
    return state


def now_text():
    return datetime.now(TAIPEI).isoformat(timespec='seconds')


def fetch_official():
    # Exactly one upstream request at a time, including optional manual refresh.
    with FETCH_LOCK:
        with LOCK:
            AUTO.update(phase='fetching', last_attempt=now_text(), next_attempt='', error='')
            AUTO['attempts'] += 1
        print(f"[自動擷取] {now_text()} 開始請求官方 API", flush=True)
        try:
            req = urllib.request.Request(API_URL, headers={'Accept': 'application/json',
                'User-Agent': 'AirQualityMonitor/1.3'})
            with urllib.request.urlopen(req, timeout=20) as response:
                raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ValueError('官方回應超過 10 MB。')
            state = load(json.loads(raw.decode('utf-8-sig')), '臺中市政府官方 API')
        except Exception as exc:
            with LOCK:
                AUTO.update(phase='error', error=str(exc), next_attempt=(datetime.now(TAIPEI)+timedelta(seconds=AUTO['retry'])).isoformat(timespec='seconds'))
            print(f"[自動擷取失敗] {exc}", flush=True)
            raise
        with LOCK:
            AUTO.update(phase='ready', last_success=state['loaded_at'], error='', next_attempt=(datetime.now(TAIPEI)+timedelta(seconds=AUTO['interval'])).isoformat(timespec='seconds'))
            AUTO['successes'] += 1
        print(f"[自動擷取成功] {len(state['rows'])} 台裝置；觀測時間 {max(r['time'] for r in state['rows'])}", flush=True)
        return state


def collector(stop, interval, retry):
    while not stop.is_set():
        try:
            fetch_official()
            delay = interval
        except Exception:
            delay = retry
        stop.wait(delay)


def get_status():
    with LOCK:
        return dict(AUTO, total=len(STATE['rows']), revision=STATE['revision'],
                    source=STATE['source'], loaded_at=STATE['loaded_at'],
                    latest_observation=max((r['time'] for r in STATE['rows']), default=''))


def distance_m(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dlat, dlon = p2-p1, math.radians(lon2-lon1)
    a = math.sin(dlat/2)**2 + math.cos(p1)*math.cos(p2)*math.sin(dlon/2)**2
    return 2*6371008.8*math.asin(math.sqrt(min(1.0, max(0.0, a))))



# Google Maps coordinate formats: DD, DMM and DMS (latitude first).
_COORD_NUM = r'(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)'
_COORD_SIGNED = rf'[+-]?{_COORD_NUM}'


def parse_coordinates(value):
    value = value.translate(str.maketrans({'−': '-', '′': "'", '’': "'", '″': '"', '”': '"', '“': '"'}))
    value = unicodedata.normalize('NFKC', value).strip().upper()
    dd = re.fullmatch(rf'({_COORD_SIGNED})\s*(?:,\s*|\s+)({_COORD_SIGNED})', value)
    if dd:
        lat, lon = map(float, dd.groups())
    else:
        dmm = re.fullmatch(rf'({_COORD_SIGNED})\s*(?:°\s*|\s+)({_COORD_NUM})\s*\'?\s*,\s*({_COORD_SIGNED})\s*(?:°\s*|\s+)({_COORD_NUM})\s*\'?', value)
        dms = re.fullmatch(rf'([0-9]+)\s*°\s*([0-9]+)\s*\'\s*({_COORD_NUM})\s*"\s*([NS])\s*,?\s*([0-9]+)\s*°\s*([0-9]+)\s*\'\s*({_COORD_NUM})\s*"\s*([EW])', value)
        if dmm:
            d1, m1, d2, m2 = dmm.groups()
            if not (float(d1).is_integer() and float(d2).is_integer() and 0 <= float(m1) < 60 and 0 <= float(m2) < 60):
                raise ValueError('度分座標的度數須為整數，分數須介於 0（含）至 60（不含）。')
            lat = (-1 if d1.startswith('-') else 1) * (abs(float(d1)) + float(m1)/60)
            lon = (-1 if d2.startswith('-') else 1) * (abs(float(d2)) + float(m2)/60)
        elif dms:
            d1, m1, s1, h1, d2, m2, s2, h2 = dms.groups()
            if not all(0 <= float(v) < 60 for v in (m1, s1, m2, s2)):
                raise ValueError('度分秒座標的分、秒須介於 0（含）至 60（不含）。')
            lat = (-1 if h1 == 'S' else 1) * (float(d1) + float(m1)/60 + float(s1)/3600)
            lon = (-1 if h2 == 'W' else 1) * (float(d2) + float(m2)/60 + float(s2)/3600)
        else:
            raise ValueError('座標格式錯誤。請輸入緯度, 經度，例如 24.184, 120.659；亦支援度分及度分秒。')
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError('座標超出範圍：緯度須介於 -90 至 90，經度須介於 -180 至 180。請確認緯度在前。')
    return lat, lon


# V1.9.1: stable fallback anchor from the user-provided Taichung official feed
# (2026-12-09; rounded to 3 decimal places). Prefer current WoT coordinates.
DEFAULT_CENTER = 'TC1033'
DEFAULT_CENTER_COORDS = (24.178, 120.665)


def center_has_observation(row):
    pm = number(row.get('pm25'))
    return pm is not None and pm >= 0 and not row.get('flag')


def nearest_observed(rows, lat, lon):
    candidates = (r for r in rows if center_has_observation(r))
    center = min(candidates, key=lambda r: (distance_m(lat, lon, r['lat'], r['lon']),
                                            r['id'], r.get('hardware_id', r['device'])), default=None)
    if center is None:
        raise ValueError('此時間點沒有具有效 PM2.5 及座標的裝置，無法設定中心。')
    return center, distance_m(lat, lon, center['lat'], center['lon'])


def resolve_center(rows, center_id, default_anchor=None):
    value = unicodedata.normalize('NFKC', center_id.replace('″', '"').replace('′', "'")).strip()
    if not value:
        raise ValueError('請輸入裝置 ID 或座標。')
    center = next((r for r in rows if r['id'].casefold() == value.casefold()), None)
    if center is None:
        center = next((r for r in rows if r['device'].casefold() == value.casefold()), None)
    if value.casefold() == DEFAULT_CENTER.casefold() and (center is None or not center_has_observation(center)):
        lat, lon = (center['lat'], center['lon']) if center is not None else (default_anchor or DEFAULT_CENTER_COORDS)
        center, distance = nearest_observed(rows, lat, lon)
        return center, {'mode': 'fallback', 'input': DEFAULT_CENTER, 'lat': lat, 'lon': lon,
                        'distance_m': distance, 'reason': 'TC1033 此時間點缺少有效觀測或已不在清單中'}
    if center is not None:
        return center, {'mode': 'device', 'input': value, 'lat': None, 'lon': None, 'distance_m': None}
    if not any(c in value for c in (',', '°', "'", '"', '′', '″')) and not any(c.isspace() for c in value):
        raise ValueError('找不到中心裝置：' + value + '。若要使用座標，請輸入緯度, 經度。')
    lat, lon = parse_coordinates(value)
    center, distance = nearest_observed(rows, lat, lon)
    return center, {'mode': 'coordinates', 'input': value, 'lat': lat, 'lon': lon, 'distance_m': distance}


def search(state, center_id, radius, map_all=False, default_anchor=None, _distance_cache=None):
    if not math.isfinite(radius) or not 0 <= radius <= 100:
        raise ValueError('半徑必須介於 0 至 100 公里。')
    rows = state['rows']
    if not rows:
        raise ValueError('請先擷取官方資料或匯入 JSON。')
    center, origin = resolve_center(rows, center_id, default_anchor)
    matches = []
    for r in rows:
        if _distance_cache is None:
            d=distance_m(center['lat'],center['lon'],r['lat'],r['lon'])
        else:
            key=(center['lat'],center['lon'],r['lat'],r['lon'])
            d=_distance_cache.get(key)
            if d is None:
                d=distance_m(*key)
                if len(_distance_cache)<300000:_distance_cache[key]=d
        if d <= radius*1000:
            matches.append(dict(r, distance_m=d))
    matches.sort(key=lambda r: (r['distance_m'], r['id'] != center['id'], r['id']))
    vals = [r['pm25'] for r in matches if r['pm25'] is not None]
    result = {'center': center, 'origin': origin, 'radius': radius, 'count': len(matches), 'total': len(rows),
            'source': state['source'], 'loaded_at': state['loaded_at'], 'revision': state['revision'], 'raw_count': state['raw_count'],
            'skipped': state['skipped'], 'duplicates': state['duplicates'],
            'mean': sum(vals)/len(vals) if vals else None, 'valid_pm_count': len(vals),
            'min': min(vals) if vals else None, 'max': max(vals) if vals else None, 'rows': matches}
    if map_all:
        # Same snapshot as the table; compact tuples, not duplicate full rows.
        result['map_points'] = [[r['id'], r['lat'], r['lon'], r['pm25'], r.get('flag') or '',
                                 r.get('landmark') or '', r.get('time') or '', r.get('position_source') or '公開座標', r.get('hardware_id',r['id'])]
                                for r in rows]
    return result


# WoT public map endpoints, as used by the site's government layer.
WOT_ROOT = 'https://wot.moenv.gov.tw/Layer/'
WOT_CATALOG_URL = WOT_ROOT + 'get_json?' + urlencode({'url': 'http://10.0.18.30/api/v1/device/iot?fields=lon,lat,desc,name&display=true'})
DB_PATH = Path(__file__).resolve().parent / 'air_quality.sqlite3'
HOUR = 3600
STEP = 300
HISTORY_LOCK = threading.RLock()
HISTORY_WAKE = threading.Event()
HISTORY = {'phase':'starting', 'error':'', 'last_success':'', 'working_hour':None, 'revision':0, 'catalog_error':'', 'catalog_count':0}
HOUR_CACHE = OrderedDict()
HOUR_CACHE_LOCK = threading.Lock()
CATALOG = {}
CATALOG_LOCK = threading.Lock()
CATALOG_GENERATION = 0
RANGES = (24, 72, 168, 720)
# V1.9.7.2: archival retention target is independent of the UI window.
ARCHIVE_HOURS = max(RANGES)
RECENT_CACHE_HOURS = 72


def db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.execute('PRAGMA busy_timeout=15000')
    return conn


def init_history():
    global CATALOG_GENERATION
    with closing(db()) as conn, conn:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.executescript('''CREATE TABLE IF NOT EXISTS history_hours (
            hour INTEGER PRIMARY KEY, payload BLOB NOT NULL, fetched INTEGER NOT NULL,
            mask INTEGER NOT NULL, devices INTEGER NOT NULL, sealed INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS history_retry (
            hour INTEGER PRIMARY KEY, attempts INTEGER NOT NULL, retry_at INTEGER NOT NULL, error TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS history_settings (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS wot_catalog (id TEXT PRIMARY KEY, data TEXT NOT NULL, seen INTEGER NOT NULL);''')
        saved = {i: json.loads(data) for i,data in conn.execute('SELECT id,data FROM wot_catalog')}
        count = conn.execute('SELECT COUNT(*) FROM history_hours').fetchone()[0]
    with CATALOG_LOCK:
        CATALOG.clear(); CATALOG.update(saved); CATALOG_GENERATION += 1
    with HISTORY_LOCK:
        HISTORY['catalog_count'] = len(saved)
    ensure_range(ARCHIVE_HOURS)
    print(f'[WoT] 本地資料庫：{DB_PATH}；已有 {count} 個小時區塊', flush=True)


def expected_slot(now=None):
    # Upstream publication delay: do not request future slots; show actual available slots separately.
    now = time.time() if now is None else now
    return (int(now)//STEP-1)*STEP


def hour_of(slot):
    return int(slot)//HOUR*HOUR


def iso_slot(slot):
    return datetime.fromtimestamp(slot, TAIPEI).isoformat(timespec='seconds')


def ensure_range(hours, now=None):
    if hours not in RANGES:
        raise ValueError('只支援 24、72、168、720 小時。')
    end = expected_slot(now)
    start = hour_of(end-hours*HOUR)
    with closing(db()) as conn, conn:
        conn.execute("INSERT INTO history_settings(key,value) VALUES('floor',?) ON CONFLICT(key) DO UPDATE SET value=min(value,excluded.value)", (start,))
        conn.execute("INSERT INTO history_settings(key,value) VALUES('latest_requested',?) ON CONFLICT(key) DO UPDATE SET value=max(value,excluded.value)", (end,))
    HISTORY_WAKE.set()
    WIND_WAKE.set()
    return {'start':end-hours*HOUR, 'end':end}


def read_json_url(url):
    req = urllib.request.Request(url, headers={'Accept':'application/json','User-Agent':'AirQualityMonitor/1.4','Referer':'https://wot.moenv.gov.tw/'})
    with urllib.request.urlopen(req, timeout=25) as resp:
        raw = resp.read(MAX_BYTES+1)
    if len(raw)>MAX_BYTES:
        raise ValueError('WoT 回應超過 10 MiB')
    return json.loads(raw.decode('utf-8-sig')), raw


def parse_catalog(payload):
    values = payload if isinstance(payload,list) else list(payload.values()) if isinstance(payload,dict) else []
    result = {}
    for item in values:
        if not isinstance(item,dict) or '_id' not in item:
            continue
        ident = str(item['_id']).strip()
        lat,lon = number(item.get('lat')),number(item.get('lon'))
        if not ident.isdecimal() or lat is None or lon is None or not (-90<=lat<=90 and -180<=lon<=180):
            continue
        desc = str(item.get('desc') or '').strip()
        town = str(item.get('town') or item.get('township') or '')
        if not town:
            m = re.search(r'(?:[臺台]灣)?(?:[臺台][北中南東]|新北|桃園|高雄|基隆|新竹|嘉義|宜蘭|苗栗|彰化|南投|雲林|屏東|花蓮|澎湖|金門|連江)[市縣]([^\[\]，,\s]{1,6}?[區鄉鎮市])',desc)
            if m: town=m.group(1)
        result[ident] = {'id':str(item.get('name') or ident),'device':ident,'town':town,'landmark':desc,'landmark_source':'WoT 裝置清單（非歷史地址）' if desc else '', 'lat':lat,'lon':lon,'catalog_seen':0}
    if not result:
        raise ValueError('WoT 裝置清單沒有可解析的 _id、lat、lon。')
    return result


def fetch_catalog():
    global CATALOG_GENERATION
    payload,_ = read_json_url(WOT_CATALOG_URL)
    parsed = parse_catalog(payload)
    seen = int(time.time())
    for r in parsed.values(): r['catalog_seen']=seen
    with closing(db()) as conn, conn:
        conn.executemany('INSERT INTO wot_catalog VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data,seen=excluded.seen',[(i,json.dumps(r,ensure_ascii=False),seen) for i,r in parsed.items()])
        conn.execute("INSERT INTO history_settings VALUES('catalog_fetched',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(seen,))
    with CATALOG_LOCK:
        # catalog_seen is bookkeeping, not a change in sensor identity/location.
        changed=any(i not in CATALOG or any(CATALOG[i].get(k)!=v for k,v in r.items() if k!='catalog_seen') for i,r in parsed.items())
        CATALOG.update(parsed)
        if changed: CATALOG_GENERATION += 1
        count=len(CATALOG)
    with HISTORY_LOCK:
        HISTORY.update(catalog_count=count,catalog_error='')
        HISTORY['revision']+=1
    print(f'[WoT] 裝置清單更新：{len(parsed):,} 台',flush=True)


def decode_item(item):
    parts = item.split(',')
    try:
        pm = int(parts[0],16) if re.fullmatch(r'-?[0-9a-fA-F]+',parts[0]) else None
    except ValueError:
        pm=None
    flag = parts[1] if len(parts)==2 else ''
    pos = None
    if len(parts)==3:
        lat,lon=number(parts[1]),number(parts[2])
        if lat is not None and lon is not None and -90<=lat<=90 and -180<=lon<=180:
            pos=(lat,lon)
        else: flag='invalid_coordinates'
    if len(parts)>3: flag='invalid_format'
    # Preserve upstream raw strings on disk. Exclude flagged data from statistics.
    if pm is None or pm<0 or flag: pm=None
    return pm,flag,pos


def split_slots(encoded):
    # Some encoders append a trailing separator; it is not a thirteenth observation.
    items=encoded.split('|')
    while len(items)>12 and items[-1]=='': items.pop()
    return items


def inspect_hour(payload):
    if not isinstance(payload,dict) or payload.get('status')!='success' or not isinstance(payload.get('data'),dict) or not payload['data']:
        raise ValueError('WoT 未回傳非空 success/data 小時區塊。')
    data=payload['data']; mask=0
    for ident,encoded in data.items():
        if not re.fullmatch(r'[0-9a-fA-F]+',ident) or not isinstance(encoded,str):
            raise ValueError('WoT 裝置 ID 或資料格式改變。')
        items=split_slots(encoded)
        if len(items)>12:
            raise ValueError('WoT 回傳超過 12 個時間位置。')
        for index,item in enumerate(items):
            # A flag may explicitly record a missing observation. Count the slot only if a candidate value exists.
            pm,_,_=decode_item(item)
            if pm is not None: mask |= 1<<index
    if not mask:
        raise ValueError('此小時尚無有效候選數值。')
    return data,mask


def fetch_hour(hour, now=None):
    url=WOT_ROOT+'get_device_data?'+urlencode({'time':datetime.fromtimestamp(hour,TAIPEI).strftime('%Y-%m-%d %H:%M'),'type':'government'})
    payload,raw=read_json_url(url)
    data,mask=inspect_hour(payload)
    fetched=int(time.time() if now is None else now)
    sealed=int(mask==4095 and hour+HOUR+STEP<=fetched)
    with closing(db()) as conn, conn:
        old=conn.execute('SELECT mask,sealed FROM history_hours WHERE hour=?',(hour,)).fetchone()
        # Never replace a cached hour with a response missing previously available time slots.
        if old and (old[0]&mask)!=old[0]:
            raise ValueError('新回應缺少已保存的時間位置，保留舊資料並重試。')
        conn.execute('INSERT INTO history_hours VALUES(?,?,?,?,?,?) ON CONFLICT(hour) DO UPDATE SET payload=excluded.payload,fetched=excluded.fetched,mask=excluded.mask,devices=excluded.devices,sealed=excluded.sealed',(hour,gzip.compress(raw,compresslevel=3),fetched,mask,len(data),sealed))
        if sealed or hour+HOUR+STEP>fetched:
            conn.execute('DELETE FROM history_retry WHERE hour=?',(hour,))
        else:
            # A partial historical hour remains visible but is not considered fully backfilled.
            record_retry(conn,hour,'歷史小時缺少部分五分鐘位置',fetched)
    with HOUR_CACHE_LOCK: HOUR_CACHE.pop(hour,None)
    with HISTORY_LOCK:
        HISTORY.update(last_success=now_text(),error='')
        HISTORY['revision']+=1
    print(f'[WoT] {iso_slot(hour)}：{len(data):,} 台，{mask.bit_count()}/12 時點，'+('封存' if sealed else '待更新'),flush=True)


def record_retry(conn,hour,error,now):
    row=conn.execute('SELECT attempts FROM history_retry WHERE hour=?',(hour,)).fetchone()
    attempts=(row[0] if row else 0)+1
    delay=min(21600,60*2**min(attempts-1,9))
    conn.execute('INSERT INTO history_retry VALUES(?,?,?,?) ON CONFLICT(hour) DO UPDATE SET attempts=excluded.attempts,retry_at=excluded.retry_at,error=excluded.error',(hour,attempts,int(now)+delay,str(error)[:1000]))


def history_job_hours(floor, endhour):
    # Finish nearest history first (72h, then 7d, then remaining archive).
    recent=max(floor,endhour-RECENT_CACHE_HOURS*HOUR)
    week=max(floor,endhour-168*HOUR)
    yield from range(endhour,recent-1,-HOUR)
    yield from range(recent-HOUR,week-1,-HOUR)
    yield from range(week-HOUR,floor-1,-HOUR)


def choose_job(now):
    end=expected_slot(now); endhour=hour_of(end)
    with closing(db()) as conn, conn:
        floor=conn.execute("SELECT value FROM history_settings WHERE key='floor'").fetchone()[0]
        rows={h:(f,s) for h,f,s in conn.execute('SELECT hour,fetched,sealed FROM history_hours WHERE hour BETWEEN ? AND ?',(floor,endhour))}
        retries=dict(conn.execute('SELECT hour,retry_at FROM history_retry WHERE hour BETWEEN ? AND ?',(floor,endhour)))
    def due(h):
        if retries.get(h,0)>now: return False
        old=rows.get(h)
        if not old: return True
        if old[1]: return False
        return now-old[0]>=STEP
    # Never tie background collection to the browser tab.
    for h in history_job_hours(floor,endhour):
        if due(h): return h
    return None


def history_worker(stop):
    catalog_due=0
    with closing(db()) as conn:
        r=conn.execute("SELECT value FROM history_settings WHERE key='catalog_fetched'").fetchone()
        if r: catalog_due=r[0]+86400
    while not stop.is_set():
        if not rc12_background_allowed('history'):
            stop.wait(30);continue
        try:
            now=time.time()
            if now>=catalog_due:
                try:
                    fetch_catalog(); catalog_due=time.time()+86400
                except Exception as exc:
                    catalog_due=time.time()+300
                    with HISTORY_LOCK: HISTORY['catalog_error']=str(exc)
                    print(f'[WoT] 裝置清單失敗：{exc}',flush=True)
                    if isinstance(exc,HTTPError) and exc.code in (401,403,429):
                        stop.wait(300); continue
            job=choose_job(time.time())
            if job is None:
                with HISTORY_LOCK: HISTORY.update(phase='idle',working_hour=None)
                HISTORY_WAKE.wait(5); HISTORY_WAKE.clear(); continue
            with HISTORY_LOCK: HISTORY.update(phase='fetching',working_hour=job)
            try:
                fetch_hour(job)
                delay=2
            except Exception as exc:
                with closing(db()) as conn, conn: record_retry(conn,job,str(exc),time.time())
                with HISTORY_LOCK: HISTORY.update(phase='retry',error=str(exc),working_hour=None)
                print(f'[WoT] {iso_slot(job)} 擷取失敗：{exc}',flush=True)
                delay=300 if isinstance(exc,HTTPError) and exc.code in (401,403,429) else 10
            stop.wait(delay)
        except Exception as exc:
            with HISTORY_LOCK: HISTORY.update(phase='retry',error=str(exc),working_hour=None)
            print(f'[WoT] 背景工作錯誤：{exc}',flush=True)
            stop.wait(30)


def archive_disk_bytes():
    size=0
    for p in (DB_PATH,Path(str(DB_PATH)+'-wal')):
        try: size+=p.stat().st_size
        except FileNotFoundError: pass  # WAL may be removed between connections.
    return size


def history_status(hours=24, selected=None, cache_end=None):
    if hours not in RANGES: raise ValueError('不支援的時間範圍')
    end=expected_slot(); start=end-hours*HOUR; endhour=hour_of(end)
    with closing(db()) as conn:
        floor=conn.execute("SELECT value FROM history_settings WHERE key='floor'").fetchone()[0]
        records=list(conn.execute('SELECT hour,mask,sealed,fetched FROM history_hours WHERE hour BETWEEN ? AND ? ORDER BY hour',(floor,endhour)))
        failures=conn.execute('SELECT COUNT(*) FROM history_retry WHERE hour BETWEEN ? AND ?',(floor,endhour)).fetchone()[0]
    newest=None; first=None; slots=0
    masks={h:m for h,m,_,_ in records}
    fetched={h:f for h,_,_,f in records}
    for h,m,_,_ in records:
        if m:
            lo=h+((m&-m).bit_length()-1)*STEP
            hi=min(end,h+(m.bit_length()-1)*STEP)
            if lo<=end:
                first=lo if first is None else min(first,lo)
                # Clamp using actual slot bits, not a rounded timestamp with no observation.
                for i in range(11,-1,-1):
                    if m&(1<<i) and h+i*STEP<=end:
                        newest=max(newest or 0,h+i*STEP); break
    for s in range(start,end+1,STEP):
        if masks.get(hour_of(s),0)&(1<<((s%HOUR)//STEP)): slots+=1
    with HISTORY_LOCK: result=dict(HISTORY)
    with LOCK: result['city_revision']=STATE['revision']
    with closing(db()) as conn:
        catalog_fetched=conn.execute("SELECT value FROM history_settings WHERE key='catalog_fetched'").fetchone()
    result['catalog_fetched']=catalog_fetched[0] if catalog_fetched else None
    with CATALOG_LOCK: result['catalog_generation']=CATALOG_GENERATION
    anchor=hour_of(selected if selected is not None else end)
    view_end=hour_of(min(end,cache_end if cache_end is not None else end))
    view_start=view_end-hours*HOUR
    result['hour_versions']={str(h):[f,m] for h,m,_,f in records if (view_start<=h<=view_end and abs(h-anchor)<=RECENT_CACHE_HOURS*HOUR) or abs(h-anchor)<=HOUR or h==view_end+HOUR or endhour-RECENT_CACHE_HOURS*HOUR<=h<=endhour}
    with closing(db()) as conn:
        wind_versions = conn.execute('SELECT hour,fetched,mask FROM wind_hours WHERE hour BETWEEN ? AND ?', (max(floor,view_start-HOUR),view_end)).fetchall()
        wind_catalog_version = conn.execute("SELECT value FROM wind_settings WHERE key='catalog_fetched'").fetchone()
    result['wind_hour_versions'] = {str(h):[f,m] for h,f,m in wind_versions if view_start-HOUR<=h<=view_end}
    result['wind_catalog_version'] = wind_catalog_version[0] if wind_catalog_version else None
    result['archive_target_hours']=ARCHIVE_HOURS
    result['recent_coverage']={str(hours):sum(1 for slot in range(end-hours*HOUR,end+1,STEP) if masks.get(hour_of(slot),0)&(1<<((slot%HOUR)//STEP))) for hours in (RECENT_CACHE_HOURS,ARCHIVE_HOURS)}
    result.update(start=start,end=end,latest=newest,earliest=first,archive_floor=floor,
                  archive_hours=(endhour-floor)//HOUR+1,stored_hours=len(records),sealed_hours=sum(s for _,_,s,_ in records),retry_hours=failures,
                  range_slots=hours*12+1,available_slots=slots,db_path=str(DB_PATH),
                  latest_fetched=fetched.get(hour_of(newest)) if newest is not None else None, selected_fetched=fetched.get(hour_of(selected)) if selected is not None else None,
                  db_bytes=archive_disk_bytes())
    return result


def local_hour(hour):
    with closing(db()) as conn:
        row=conn.execute('SELECT payload,fetched,mask FROM history_hours WHERE hour=?',(hour,)).fetchone()
    if not row: return None
    with HOUR_CACHE_LOCK:
        cached=HOUR_CACHE.get(hour)
        if cached and cached[0]==row[1]:
            HOUR_CACHE.move_to_end(hour); return cached[1],row[2]
    data=json.loads(gzip.decompress(row[0]))['data']
    with HOUR_CACHE_LOCK:
        HOUR_CACHE[hour]=(row[1],data); HOUR_CACHE.move_to_end(hour)
        while len(HOUR_CACHE)>3: HOUR_CACHE.popitem(last=False)
    return data,row[2]


def fill_landmark(row, city_by_name):
    """Enrich display metadata only; never replace observations or coordinates."""
    if row.get('landmark', '').strip():
        row.setdefault('landmark_source', 'WoT 裝置清單（非歷史地址）')
        return
    # City dataset has rounded coordinates and names rather than hardware IDs.
    # Only use a unique exact name match with compatible coordinates (100 m).
    candidates = city_by_name.get(row['id'].strip().casefold(), [])
    if len(candidates) != 1:
        return
    city = candidates[0]
    landmark = city.get('landmark', '').strip()
    if not landmark or distance_m(row['lat'], row['lon'], city['lat'], city['lon']) > 100:
        return
    row['landmark'] = landmark
    row['landmark_source'] = '臺中市官方即時清單（同名且座標相距 ≤100 m；非歷史地址）'


def history_metadata():
    with CATALOG_LOCK:
        catalog=dict(CATALOG); generation=CATALOG_GENERATION
    with LOCK:
        city_rows=list(STATE['rows']) if STATE['source']=='臺中市政府官方 API' else []
        city_revision=STATE['revision']
    city_by_name={}
    for city in city_rows:
        city_by_name.setdefault(city['id'].strip().casefold(),[]).append(city)
    catalog_names=Counter(r['id'].strip().casefold() for r in catalog.values())
    return catalog,city_by_name,catalog_names,generation,city_revision


def history_observation_rows(slot, data, catalog, city_by_name, catalog_names, decoded=None):
    index=(slot%HOUR)//STEP
    rows=[]; unmapped=0; valid=0
    for ident,encoded in data.items():
        key,items=(str(int(ident,16)),split_slots(encoded)) if decoded is None else decoded[ident]
        if index>=len(items) or not items[index]: continue
        pm,flag,pos=decode_item(items[index])
        if pm is not None: valid+=1
        info=catalog.get(key)
        if info is None and pos is None:
            unmapped+=1; continue
        r=dict(info) if info else {'id':key,'device':key,'town':'','landmark':'','catalog_seen':0}
        if pos: r.update(lat=pos[0],lon=pos[1])
        # Use numeric hardware ID for identity; names are aliases and may be reused.
        r.update(pm25=pm,temp=None,hum=None,time=iso_slot(slot),flag=flag,hardware_id=key,position_source='歷史座標' if pos else '裝置清單座標')
        if info and catalog_names[r['id'].strip().casefold()] == 1:
            fill_landmark(r, city_by_name)
        rows.append(r)
    # Resolve aliases deterministically; numeric ID accepted. Existing resolve_center expects unique display IDs.
    rows.sort(key=lambda r:r['hardware_id'])
    counts=Counter(r['id'].casefold() for r in rows)
    for r in rows:
        if counts[r['id'].casefold()]>1: r['id']+=f" ({r['hardware_id']})"
    return rows,unmapped,valid


def history_search(slot, center, radius, map_all=False, _prepared=None):
    if slot%STEP or slot>expected_slot() or slot<0:
        raise ValueError('時間須為已到達的五分鐘刻度。')
    hour=hour_of(slot); index=(slot-hour)//STEP
    block=local_hour(hour) if _prepared is None else (_prepared[0],_prepared[1])
    if block is None:
        return {'available':False,'slot':slot,'message':'本機尚未取得此小時區塊；背景補抓中，或來源尚未回傳。'}
    if not block[1]&(1<<index):
        return {'available':False,'slot':slot,'message':'本機已有此小時區塊，但此五分鐘時點缺少有效資料；等待來源補齊。'}
    data,_=block
    if _prepared is None:
        catalog,city_by_name,catalog_names,_,_=history_metadata()
        decoded=None;distance_cache=None
    else:
        catalog,city_by_name,catalog_names,decoded,distance_cache=_prepared[2:]
    rows,unmapped,valid=history_observation_rows(slot,data,catalog,city_by_name,catalog_names,decoded)
    if not rows:
        return {'available':False,'slot':slot,'message':'已有歷史數值，但缺少可用裝置座標；等待裝置清單。','unmapped':unmapped}
    # An explicitly named center may be offline at this time; use catalog coordinates
    # as a reference only, never borrow its PM2.5 from a different time.
    alias=center.strip().casefold()
    if not any(alias in (r['id'].casefold(),r['device'].casefold()) for r in rows):
        matches=[r for r in catalog.values() if alias in (r['id'].casefold(),r['device'].casefold())]
        if len(matches)==1:
            ref=dict(matches[0]);ref.update(pm25=None,temp=None,hum=None,time=iso_slot(slot),flag='此時點無觀測',hardware_id=ref['device'],position_source='裝置清單座標')
            if catalog_names[ref['id'].strip().casefold()] == 1:
                fill_landmark(ref, city_by_name)
            rows.append(ref)
    state={'rows':rows,'source':'環境部 WoT 本地歷史資料','loaded_at':iso_slot(slot),'revision':0,'raw_count':len(data),'skipped':unmapped,'duplicates':0}
    # If the default device is missing from this snapshot, retain its catalog
    # position when unambiguous, then fall back to the verified historical anchor.
    default_refs = [r for r in catalog.values() if r['id'].strip().casefold() == DEFAULT_CENTER.casefold()]
    default_anchor = (default_refs[0]['lat'], default_refs[0]['lon']) if len(default_refs)==1 else DEFAULT_CENTER_COORDS
    result=search(state,center,radius,map_all=map_all,default_anchor=default_anchor,_distance_cache=distance_cache)
    result.update(available=True,slot=slot,unmapped=unmapped,source_valid=valid,source_devices=len(data))
    return result

# V1.9.6: read-only, one-hour batch; no new SQLite tables. A single background
# producer limits competition with interactive queries and automatic forecasts.
PRELOAD_LOCK=threading.Lock()
PRELOAD_MAX_POINTS=300000


def history_cache_hour(hour,center,radius):
    if hour<0 or hour%HOUR or hour>hour_of(expected_slot()):
        raise ValueError('預載時間必須為已到達的整點。')
    if not math.isfinite(radius) or not 0<=radius<=100 or len(center)>200:
        raise ValueError('預載查詢參數不合法。')
    if not PRELOAD_LOCK.acquire(blocking=False):
        raise ValueError('歷史預載忙碌，稍後重試。')
    try:
        with closing(db()) as conn:
            record=conn.execute('SELECT payload,fetched,mask FROM history_hours WHERE hour=?',(hour,)).fetchone()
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


def history_raw_cache_hour(hour):
    """Only observations and location dictionary; no center-specific rows or distances."""
    if hour<0 or hour%HOUR or hour>hour_of(expected_slot()):
        raise ValueError('預載時間必須為已到達的整點。')
    if not PRELOAD_LOCK.acquire(blocking=False):
        raise ValueError('歷史預載忙碌，稍後重試。')
    try:
        with closing(db()) as conn:
            record=conn.execute('SELECT payload,fetched,mask FROM history_hours WHERE hour=?',(hour,)).fetchone()
        with CATALOG_LOCK:
            catalog=dict(CATALOG); generation=CATALOG_GENERATION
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


def history_city_landmarks():
    with LOCK:
        rows=list(STATE['rows']) if STATE['source']=='臺中市政府官方 API' else []
        revision=STATE['revision']
    counts=Counter(r['id'].strip().casefold() for r in rows)
    return {'revision':revision,'rows':[[r['id'],r['lat'],r['lon'],r.get('landmark','')] for r in rows if counts[r['id'].strip().casefold()]==1 and r.get('landmark','').strip()]}


HISTORY_CACHE_WORKER = r'''
// Exact Float64 concentrations; NaN means missing, never a quantized value.
self.onmessage=async({data:m})=>{
  const ctrl=new AbortController(),timeout=setTimeout(()=>ctrl.abort(),30000);
  try{
    const response=await fetch(m.url,{cache:'no-store',signal:ctrl.signal});
    const d=await response.json();if(!response.ok)throw Error(d.error||'HTTP '+response.status);
    const transfer=[];let bytes=0;
    const indexType=n=>n<=256?Uint8Array:n<=65536?Uint16Array:Uint32Array;
    const PI=indexType(d.points.length),FI=indexType(d.flags.length);
    const band=v=>!Number.isFinite(v)||v<0?7:v<12.5?0:v<30.5?1:v<50.5?2:v<125.5?3:v<225.5?4:v<325.5?5:6;
    for(const f of Object.values(d.frames)){
      const n=f.p.length/3,ix=new PI(n),pm=new Float64Array(n),flags=new FI(n),colors=new Uint8Array(n);
      for(let i=0;i<n;i++){ix[i]=f.p[i*3];pm[i]=f.p[i*3+1]===null?NaN:f.p[i*3+1];flags[i]=f.p[i*3+2];colors[i]=flags[i]?7:band(pm[i]);}
      delete f.p;Object.assign(f,{ix,pm,flags,colors});
      for(const a of [ix,pm,flags,colors]){bytes+=a.byteLength;transfer.push(a.buffer);}
    }
    d.bytes=bytes+2*JSON.stringify([d.points,d.flags]).length;
    self.postMessage({id:m.id,data:d},transfer);
  }catch(e){self.postMessage({id:m.id,error:String(e.message||e)});}
  finally{clearTimeout(timeout);}
};
'''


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


def history_trend(start, end, lat, lon, radius, hardware):
    if start < 0 or start % STEP or end % STEP or end < start or end > expected_slot():
        raise ValueError('趨勢時間必須是非未來的五分鐘刻度，且起訖順序正確。')
    if hour_of(end)-hour_of(start) >= TREND_MAX_HOURS*HOUR:
        raise ValueError('單次趨勢查詢最多 12 個小時區塊。')
    if not all(map(math.isfinite, (lat,lon,radius))) or not (-90<=lat<=90 and -180<=lon<=180 and 0<=radius<=100):
        raise ValueError('趨勢中心座標或半徑無效。')
    if not hardware.isdecimal() or len(hardware)>30:
        raise ValueError('趨勢中心裝置硬體 ID 無效。')
    with CATALOG_LOCK:
        catalog = dict(CATALOG)
    catalog_key = (len(catalog), max((r.get('catalog_seen',0) for r in catalog.values()),default=0))
    # Read a bounded range from SQLite, close connection before CPU-intensive decoding.
    with closing(db()) as conn:
        records = {h:(f,p) for h,f,p in conn.execute('SELECT hour,fetched,payload FROM history_hours WHERE hour BETWEEN ? AND ?', (hour_of(start),hour_of(end)))}
    result=[]
    for h in range(hour_of(start),hour_of(end)+HOUR,HOUR):
        rec=records.get(h)
        if rec is None:
            slots=[[h+i*STEP,0,0,None,None,None,0,0,False] for i in range(12)]
        else:
            slots=trend_hour(h,rec[0],rec[1],catalog,catalog_key,lat,lon,radius,hardware)
        result.extend(s for s in slots if start<=s[0]<=end)
    return {'start':start,'end':end,'slots':result}


# V1.7: independent wind archive; source follows the public WoT wind marker layer.
WIND_CATALOG_URL = WOT_ROOT + 'get_json?' + urlencode({'url':'http://10.0.18.30/api/v1/device/14'})
WIND_STEP = 600
WIND_WAKE = threading.Event()
WIND_LOCK = threading.Lock()
WIND_STATUS = {'phase':'starting','error':'','working_hour':None}


def init_wind():
    with closing(db()) as conn, conn:
        conn.executescript('''CREATE TABLE IF NOT EXISTS wind_catalog (
            id TEXT PRIMARY KEY, data TEXT NOT NULL, seen INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS wind_hours (
            hour INTEGER PRIMARY KEY, raw BLOB NOT NULL, samples BLOB NOT NULL,
            fetched INTEGER NOT NULL, mask INTEGER NOT NULL, sealed INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS wind_retry (
            hour INTEGER PRIMARY KEY, attempts INTEGER NOT NULL, retry_at INTEGER NOT NULL, error TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS wind_settings (key TEXT PRIMARY KEY, value INTEGER NOT NULL);''')


def fetch_wind_catalog():
    payload,_=read_json_url(WIND_CATALOG_URL)
    parsed=parse_catalog(payload)
    now=int(time.time())
    with closing(db()) as conn, conn:
        conn.executemany('INSERT INTO wind_catalog VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data,seen=excluded.seen',
            [(i,json.dumps(r,ensure_ascii=False),now) for i,r in parsed.items()])
        conn.execute("INSERT INTO wind_settings VALUES('catalog_fetched',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(now,))
    return len(parsed)


def parse_wind_hour(payload):
    # Source uses the first wind series per station, and at most six 10-minute positions.
    if not isinstance(payload,list) or not payload:
        raise ValueError('風標 API 非預期的非空陣列。')
    result={}
    for item in payload:
        if not isinstance(item,dict) or '_id' not in item: continue
        ident=str(item['_id']).strip()
        if not ident.isdecimal(): continue
        wind=item.get('wind')
        groups=list(wind.values()) if isinstance(wind,dict) else wind if isinstance(wind,list) else []
        if not groups or not isinstance(groups[0],list): continue
        slots=[None]*6
        for i,record in enumerate(groups[0][:6]):
            if not isinstance(record,dict): continue
            speed,direction=number(record.get('speed')),number(record.get('direc'))
            if speed is None or speed<0 or speed>=999: continue
            if direction is None or not 0<=direction<=360: direction=None
            slots[i]=[speed,direction]
        if any(x is not None for x in slots): result[ident]=slots
    if not result: raise ValueError('此風標區塊無可解析風速資料。')
    return result


def wind_mask(samples):
    return sum(1<<i for i in range(6) if any(v[i] is not None for v in samples.values()))


def wind_retry(conn,hour,error,now):
    row=conn.execute('SELECT attempts FROM wind_retry WHERE hour=?',(hour,)).fetchone()
    attempts=(row[0] if row else 0)+1
    delay=min(21600,60*2**min(attempts-1,9))
    conn.execute('INSERT INTO wind_retry VALUES(?,?,?,?) ON CONFLICT(hour) DO UPDATE SET attempts=excluded.attempts,retry_at=excluded.retry_at,error=excluded.error',
                 (hour,attempts,int(now)+delay,str(error)[:1000]))


def fetch_wind_hour(hour,now=None):
    url=WOT_ROOT+'get_wind_marker?'+urlencode({'time':datetime.fromtimestamp(hour,TAIPEI).strftime('%Y-%m-%d %H:%M'),'save':'Y'})
    payload,raw=read_json_url(url)
    samples=parse_wind_hour(payload)
    fetched=int(time.time() if now is None else now)
    with closing(db()) as conn, conn:
        old=conn.execute('SELECT samples FROM wind_hours WHERE hour=?',(hour,)).fetchone()
        if old:
            merged=json.loads(gzip.decompress(old[0]))
            for ident,values in samples.items():
                target=merged.setdefault(ident,[None]*6)
                for i,v in enumerate(values):
                    if v is not None: target[i]=v
            samples=merged
        mask=wind_mask(samples)
        sealed=int(mask==63 and hour+HOUR+WIND_STEP<=fetched)
        conn.execute('INSERT INTO wind_hours VALUES(?,?,?,?,?,?) ON CONFLICT(hour) DO UPDATE SET raw=excluded.raw,samples=excluded.samples,fetched=excluded.fetched,mask=excluded.mask,sealed=excluded.sealed',
            (hour,gzip.compress(raw,compresslevel=3),gzip.compress(json.dumps(samples,separators=(',',':')).encode(),compresslevel=3),fetched,mask,sealed))
        if sealed or hour+HOUR+WIND_STEP>fetched:
            conn.execute('DELETE FROM wind_retry WHERE hour=?',(hour,))
        else: wind_retry(conn,hour,'風標區塊缺少十分鐘時間位置',fetched)
    print(f'[Wind] {iso_slot(hour)}：{len(samples)} 站，{mask.bit_count()}/6 時點',flush=True)


def choose_wind_job(now):
    endhour=hour_of(expected_slot(now))
    with closing(db()) as conn:
        floor=conn.execute("SELECT value FROM history_settings WHERE key='floor'").fetchone()[0]
        rows={h:(f,s) for h,f,s in conn.execute('SELECT hour,fetched,sealed FROM wind_hours WHERE hour BETWEEN ? AND ?',(floor,endhour))}
        retries=dict(conn.execute('SELECT hour,retry_at FROM wind_retry WHERE hour BETWEEN ? AND ?',(floor,endhour)))
    def due(h):
        if retries.get(h,0)>now: return False
        old=rows.get(h)
        return not old or (not old[1] and now-old[0]>=WIND_STEP)
    for h in history_job_hours(floor,endhour):
        if due(h): return h
    return None


def wind_worker(stop):
    # PM collection starts first. Wind has its own retry state and never blocks page or PM requests.
    if stop.wait(15): return
    with closing(db()) as conn:
        row=conn.execute("SELECT value FROM wind_settings WHERE key='catalog_fetched'").fetchone()
    catalog_due=row[0]+86400 if row else 0
    while not stop.is_set():
        if not rc12_background_allowed('wind'):
            stop.wait(30);continue
        try:
            now=time.time()
            if now>=catalog_due:
                try:
                    count=fetch_wind_catalog();catalog_due=time.time()+86400
                    print(f'[Wind] 測站清單：{count} 站',flush=True)
                    with WIND_LOCK: WIND_STATUS['error']=''
                except Exception as exc:
                    catalog_due=time.time()+300
                    with WIND_LOCK: WIND_STATUS.update(phase='retry',error='風標清單：'+str(exc))
                    print(f'[Wind] 測站清單失敗：{exc}',flush=True)
                    stop.wait(300 if isinstance(exc,HTTPError) and exc.code in (401,403,429) else 15)
                    continue
                if stop.wait(3): return
            job=choose_wind_job(time.time())
            if job is None:
                with WIND_LOCK: WIND_STATUS.update(phase='idle',working_hour=None)
                WIND_WAKE.wait(10);WIND_WAKE.clear();continue
            with WIND_LOCK: WIND_STATUS.update(phase='fetching',working_hour=job)
            try:
                fetch_wind_hour(job)
                with WIND_LOCK: WIND_STATUS.update(error='')
                delay=3
            except Exception as exc:
                with closing(db()) as conn, conn: wind_retry(conn,job,str(exc),time.time())
                with WIND_LOCK: WIND_STATUS.update(phase='retry',error=str(exc),working_hour=None)
                print(f'[Wind] {iso_slot(job)} 失敗：{exc}',flush=True)
                delay=300 if isinstance(exc,HTTPError) and exc.code in (401,403,429) else 10
            stop.wait(delay)
        except Exception as exc:
            with WIND_LOCK: WIND_STATUS.update(phase='retry',error=str(exc),working_hour=None)
            stop.wait(30)


def wind_snapshot(slot):
    if slot%STEP or slot>expected_slot(): raise ValueError('無效風標查詢時間。')
    hour=hour_of(slot); index=(slot-hour)//WIND_STEP; observed=hour+index*WIND_STEP
    with closing(db()) as conn:
        row=conn.execute('SELECT samples,fetched,mask FROM wind_hours WHERE hour=?',(hour,)).fetchone()
        catalog={i:json.loads(r) for i,r in conn.execute('SELECT id,data FROM wind_catalog')}
        counts=conn.execute('SELECT COUNT(*),COALESCE(SUM(sealed),0) FROM wind_hours').fetchone()
        retry=conn.execute('SELECT COUNT(*) FROM wind_retry').fetchone()[0]
        catalog_fetched=conn.execute("SELECT value FROM wind_settings WHERE key='catalog_fetched'").fetchone()
    with WIND_LOCK: status=dict(WIND_STATUS)
    result={'slot':slot,'wind_slot':observed,'offset_seconds':slot-observed,'fetched':row[1] if row else None,
            'available':False,'points':[],'missing_position':0,'catalog_count':len(catalog),
            'stored_hours':counts[0],'sealed_hours':counts[1],'retry_hours':retry,'status':status,
            'catalog_fetched':catalog_fetched[0] if catalog_fetched else None}
    if not row or not row[2]&(1<<index): return result
    samples=json.loads(gzip.decompress(row[0]))
    for ident,values in samples.items():
        v=values[index]
        if v is None: continue
        station=catalog.get(ident)
        if not station: result['missing_position']+=1;continue
        speed,direction=v
        result['points'].append({'id':ident,'name':station['id'],'lat':station['lat'],'lon':station['lon'],
            'speed':speed,'direction':direction,'calm':speed<0.3})
    result['available']=bool(result['points'])
    return result


# V1.8: experimental two-dimensional, frozen-wind advection + spatial smoothing.
# Read-only local model; deliberately distinct from observations and official forecasts.
FORECAST_LOCK = threading.Lock()
FORECAST_HORIZONS = tuple(range(5, 61, 5))
FORECAST_DIFFUSIVITIES = (0, 25, 50, 100, 200)
FORECAST_MODEL = 'frozen-wind-backtrace-gaussian-v1'


class SpatialBins:
    def __init__(self, points, cell):
        self.cell = cell
        self.bins = {}
        for p in points:
            self.bins.setdefault(self.key(p[0], p[1]), []).append(p)

    def key(self, x, y):
        return math.floor(x / self.cell), math.floor(y / self.cell)

    def nearby(self, x, y, radius):
        a, b = self.key(x-radius, y-radius)
        c, d = self.key(x+radius, y+radius)
        rr = radius * radius
        found = []
        for i in range(a, c+1):
            for j in range(b, d+1):
                for p in self.bins.get((i, j), ()):
                    ds = (p[0]-x)**2 + (p[1]-y)**2
                    if ds <= rr:
                        found.append((ds, p))
        return found


def wind_vector(speed, direction):
    # Meteorological direction is assumed to be FROM, clockwise from north.
    # The API convention must be checked separately; caller must opt in.
    if not isinstance(speed, (int, float)) or not math.isfinite(speed) or not 0 <= speed <= 60:
        return None
    if speed == 0:
        return 0.0, 0.0
    if not isinstance(direction, (int, float)) or not math.isfinite(direction) or not 0 <= direction <= 360:
        return None
    angle = math.radians(direction)
    return -speed * math.sin(angle), -speed * math.cos(angle)


# V1.12: WoT regular lat/lon U/V grid, explicitly requested in research backtest.
GRID_PERIOD = 6*3600
GRID_URL = 'https://wotgac.moenv.gov.tw/wind/api/get_gribjson/'
GRID_MODEL = 'frozen-grid-wind-backtrace-gaussian-v1'
GRID_MAX_CELLS = 500000


def grid_time(slot):
    return slot - (slot+8*3600)%GRID_PERIOD


def init_grid():
    with closing(db()) as conn, conn:
        conn.execute('CREATE TABLE IF NOT EXISTS wind_grid_hours (slot INTEGER PRIMARY KEY, payload BLOB NOT NULL, fetched INTEGER NOT NULL)')


class WindGrid:
    """Regular eastward/north-to-south lat/lon grid, earth-relative U/V.
    Missing corners are never replaced by zero; no spatial extrapolation.
    """
    def __init__(self, payload, requested):
        if not isinstance(payload,dict) or payload.get('status')!=200:
            raise ValueError('網格 API 未回傳 status=200。')
        records=payload.get('data')
        if not isinstance(records,list) or len(records)!=1 or not isinstance(records[0],dict):
            raise ValueError('網格 API 必須恰有一筆指定時間資料。')
        fields=records[0].get('grib_json')
        if not isinstance(fields,list): raise ValueError('缺少 GRIB JSON 陣列。')
        uv={}
        for item in fields:
            if not isinstance(item,dict) or not isinstance(item.get('header'),dict): raise ValueError('GRIB header 不合法。')
            h=item['header']; cat=h.get('parameterCategory'); p=h.get('parameterNumber')
            if cat in (1,2) and p in (2,3):
                if p in uv: raise ValueError('U/V 分量重複。')
                uv[p]=item
        if set(uv)!={2,3}: raise ValueError('缺少 U 或 V 分量。')
        def geometry(h):
            nx,ny=h.get('nx'),h.get('ny')
            if type(nx)!=int or type(ny)!=int or nx<2 or ny<2 or nx*ny>GRID_MAX_CELLS: raise ValueError('網格尺寸不支援。')
            vals=[number(h.get(k)) for k in ('lo1','la1','dx','dy')]
            if any(x is None for x in vals): raise ValueError('網格座標不合法。')
            lo,la,dx,dy=vals
            if not -180<=lo<=360 or not -90<=la<=90 or dx<=0 or dy<=0 or (nx-1)*dx>=360 or la-(ny-1)*dy< -90-1e-7: raise ValueError('網格範圍不合法。')
            # Reference renderer reads row-major, eastward, southward.
            if h.get('scanMode',0)!=0 or h.get('gridDefinitionTemplate',0)!=0 or h.get('gridDefinitionTemplateNumber',0)!=0:
                raise ValueError('不支援非標準掃描方式或非經緯度網格。')
            if h.get('uvRelativeToGrid',False) or h.get('windsRelativeToGrid',False): raise ValueError('不支援相對網格座標的風向量。')
            for key,expected in [('lo2',lo+(nx-1)*dx),('la2',la-(ny-1)*dy)]:
                if key in h:
                    val=number(h[key]); delta=abs(val-expected) if val is not None else math.inf
                    if key=='lo2' and val is not None: delta=abs((val-expected+180)%360-180)
                    if delta>1e-4: raise ValueError('網格端點與掃描方向不符。')
            raw=h.get('refTime')
            if not isinstance(raw,str): raise ValueError('缺少風場基準時間。')
            try: ref=datetime.fromisoformat(raw.replace('Z','+00:00'))
            except ValueError: raise ValueError('風場基準時間格式不合法。') from None
            if ref.tzinfo is None: raise ValueError('風場基準時間未標示時區。')
            lead=number(h.get('forecastTime'))
            if lead is None or lead<0 or lead>240: raise ValueError('風場預報時效不合法。')
            if h.get('forecastTimeUnit',1) not in (1,'h','hour','hours'): raise ValueError('風場時效單位不支援。')
            if abs(ref.timestamp()+lead*3600-requested)>1e-6: raise ValueError('風場有效時間與請求時點不符。')
            unit=h.get('parameterUnit',h.get('unit'))
            if unit is not None and str(unit).strip().lower() not in ('m/s','m s-1','m s^-1','m s**-1','m s−1','m/s^1','ms-1'):
                raise ValueError('風場分量不是支援的 m/s 單位。')
            return (nx,ny,lo,la,dx,dy,ref.timestamp(),lead)
        gu=geometry(uv[2]['header']); gv=geometry(uv[3]['header'])
        if gu!=gv or uv[2]['header'].get('parameterCategory')!=uv[3]['header'].get('parameterCategory'): raise ValueError('U/V 網格或時間不一致。')
        self.nx,self.ny,self.lo,self.la,self.dx,self.dy,self.ref,self.lead=gu
        self.slot=requested; self.u=uv[2].get('data');self.v=uv[3].get('data')
        if any(not isinstance(arr,list) or len(arr)!=self.nx*self.ny for arr in (self.u,self.v)): raise ValueError('U/V 陣列長度與網格尺寸不符。')
        self.unit_assumed=any(x['header'].get('parameterUnit',x['header'].get('unit')) is None for x in uv.values())
        self.valid=sum(self.valid_pair(u,v) for u,v in zip(self.u,self.v))
        if not self.valid: raise ValueError('沒有有效風向量。')

    @staticmethod
    def valid_pair(u,v):
        return type(u) in (int,float) and type(v) in (int,float) and math.isfinite(u) and math.isfinite(v) and math.hypot(u,v)<=60

    def velocity(self,lat,lon):
        # Convert equivalent longitude to the grid's eastern interval.
        delta=(lon-self.lo)%360
        if delta>360-1e-9: delta=0.0
        x=delta/self.dx; y=(self.la-lat)/self.dy
        if x>self.nx-1+1e-8 or y< -1e-8 or y>self.ny-1+1e-8: return None
        x=min(self.nx-1,max(0,x));y=min(self.ny-1,max(0,y))
        i=min(int(x),self.nx-2);j=min(int(y),self.ny-2);a=x-i;b=y-j
        inds=(j*self.nx+i,j*self.nx+i+1,(j+1)*self.nx+i,(j+1)*self.nx+i+1)
        weights=((1-a)*(1-b),a*(1-b),(1-a)*b,a*b)
        pairs=[(self.u[z],self.v[z]) for z in inds]
        if not all(self.valid_pair(u,v) for u,v in pairs): return None
        return tuple(sum(w*p[k] for w,p in zip(weights,pairs)) for k in (0,1))

    def metadata(self):
        return dict(slot=self.slot,ref_time=self.ref,forecast_hours=self.lead,nx=self.nx,ny=self.ny,dx=self.dx,dy=self.dy,valid=self.valid,unit_assumed=self.unit_assumed)


def grid_snapshot(slot, download=False):
    requested=grid_time(slot)
    with closing(db()) as conn:
        row=conn.execute('SELECT payload,fetched FROM wind_grid_hours WHERE slot=?',(requested,)).fetchone()
    if row:
        grid=WindGrid(json.loads(gzip.decompress(row[0])),requested)
        return grid,row[1],False
    if not download: raise ValueError('本機未封存該六小時網格。')
    stamp=datetime.fromtimestamp(requested,TAIPEI).strftime('%Y-%m-%d %H:%M')
    url=GRID_URL+'?'+urlencode({'format':'json','start':stamp,'end':stamp})
    payload,raw=read_json_url(WOT_ROOT+'get_json?'+urlencode({'url':url}))
    grid=WindGrid(payload,requested); fetched=int(time.time())
    with closing(db()) as conn,conn:
        conn.execute('INSERT OR IGNORE INTO wind_grid_hours VALUES(?,?,?)',(requested,gzip.compress(raw),fetched))
    return grid,fetched,True


def validate_grid_backtest(q):
    if q.get('grid_assumption') is not True: raise ValueError('須確認網格 U/V、時間及事後資料限制。')
    config=validate_backtest(q)
    config.update(grid_comparison=True,grid_download=q.get('grid_download') is True)
    return config


def run_grid_backtest(config,cancel,progress):
    """Compare fixed K and same device/time pairs; no automatic selection."""
    init_grid()
    with CATALOG_LOCK: catalog=dict(CATALOG)
    lat,lon,r,h,k=(config[x] for x in ('lat','lon','radius','minutes','diffusivity'))
    models=('idw','grid'); stats={m:ErrorMetrics() for m in models}; baseline=ErrorMetrics(); all_base=ErrorMetrics()
    counts=Counter(); own=Counter(); series=[]; grid_meta=[]; previous=None; grid=None; grid_error=''; fetched=None
    for slot in range(config['start'],config['end']+1,config['stride']*60):
        if cancel.is_set(): break
        report=dict(slot=slot,target_slot=slot+h*60,eligible=0,paired=0,grid_slot=grid_time(slot),grid_age_minutes=(slot-grid_time(slot))/60,reason='',model_reasons={},models=[])
        origin=backtest_snapshot(slot,lat,lon,r,catalog,True); predictions={m:{} for m in models}
        if origin and origin['rows']:
            if report['grid_slot']!=previous:
                previous=report['grid_slot'];grid=None;grid_error='';fetched=None
                try:
                    grid,fetched,downloaded=grid_snapshot(slot,config['grid_download'])
                    grid_meta.append({**grid.metadata(),'fetched':fetched,'downloaded':downloaded})
                    counts['grid_blocks']+=1
                except (ValueError,TypeError,OverflowError,OSError,sqlite3.Error) as exc:
                    grid_error=str(exc); counts['grid_blocks_failed']+=1
                    grid_meta.append({'slot':previous,'error':grid_error})
                # One request per block; do not retry on every five-minute origin.
                if config['grid_download'] and (grid is None or downloaded) and cancel.wait(2): break
            if grid is None: counts['missing_grid']+=1;report['model_reasons']['grid']=grid_error
            wind=wind_snapshot(slot)
            if not wind.get('available'): counts['missing_wind']+=1;report['model_reasons']['idw']='風標缺漏'
            sources={'idw':wind,'grid':{'available':grid is not None,'slot':slot,'wind_slot':previous,'grid':grid}}
            for m in models:
                if not sources[m].get('available'): continue
                while not cancel.is_set():
                    if FORECAST_LOCK.acquire(timeout=.1): break
                else: break
                try:
                    if cancel.is_set(): break
                    result=forecast_model(origin,sources[m],h,k)
                    predictions[m]={p['hardware_id']:p['pm25'] for p in result['points'] if math.isfinite(p['pm25'])}
                    if not predictions[m]: report['model_reasons'][m]='空間支持不足'
                except ValueError as exc: report['model_reasons'][m]=str(exc)
                finally: FORECAST_LOCK.release()
            if cancel.is_set(): break
            # No target observation is supplied to either model.
            target=backtest_snapshot(slot+h*60,lat,lon,r,catalog)
            per={m:ErrorMetrics() for m in models}; per_base=ErrorMetrics(); per_own=Counter()
            if target and target['rows']:
                actual={p['hardware_id']:p for p in target['rows']}
                for p in origin['rows']:
                    ident=p['hardware_id']; future=actual.get(ident)
                    if future is None: continue
                    if distance_m(p['lat'],p['lon'],future['lat'],future['lon'])>100: counts['moved_pairs']+=1;continue
                    y,b=future['pm25'],p['pm25'];report['eligible']+=1;all_base.add(b,y)
                    for m in models:
                        if ident in predictions[m]: own[m]+=1;per_own[m]+=1
                    if not all(ident in predictions[m] for m in models): continue
                    report['paired']+=1;baseline.add(b,y);per_base.add(b,y)
                    for m in models: stats[m].add(predictions[m][ident],y);per[m].add(predictions[m][ident],y)
                if not report['paired']: report['reason']='沒有共同可評分配對'
            else: counts['missing_target']+=1;report['reason']='目標資料缺漏'
            report['models']=[dict(source=m,metrics=per[m].result(),own_paired=per_own[m]) for m in models]
            report['baseline']=per_base.result()
        else: counts['missing_origin']+=1;report['reason']='起算資料缺漏'
        counts['eligible']+=report['eligible'];counts['paired']+=report['paired'];counts['scored_origins']+=int(report['paired']>0)
        series.append(report);progress(len(series),report)
        if cancel.wait(.025): break
    b=baseline.result(); eligible=counts['eligible'];out=[]
    for m in models:
        metrics=stats[m].result()
        out.append(dict(source=m,metrics=metrics,own_paired=own[m],own_coverage=own[m]/eligible if eligible else None,mae_skill=1-metrics['mae']/b['mae'] if b['mae'] else None,rmse_skill=1-metrics['rmse']/b['rmse'] if b['rmse'] else None))
    return dict(grid_comparison=True,config=config,model=GRID_MODEL,processed=len(series),cancelled=cancel.is_set(),counts=dict(counts),models=out,baseline=b,all_eligible_baseline=all_base.result(),coverage=counts['paired']/eligible if eligible else None,grid_blocks=grid_meta,series=series,retrospective=True)


def forecast_model(snapshot, wind, minutes, diffusivity):
    """Pure model for V1.9 backtesting. No future observations, network or writes."""
    if minutes not in FORECAST_HORIZONS or diffusivity not in FORECAST_DIFFUSIVITIES:
        raise ValueError('預測時間或擴散參數不支援。')
    if not snapshot.get('available') or not wind.get('available'):
        raise ValueError('本機缺少同時段 PM2.5 或風標資料，無法試算。')
    slot = snapshot['slot']
    grid = wind.get('grid')
    if grid is not None and (not isinstance(grid,WindGrid) or grid.slot!=grid_time(slot) or grid.slot!=wind.get('wind_slot')):
        raise ValueError('網格風場時間不符。')
    if wind.get('slot') != slot or not 0 <= slot-wind['wind_slot'] <= (GRID_PERIOD-1 if grid is not None else 300):
        raise ValueError('風標與空污時間不相符。')
    center = snapshot['center']
    lat0, lon0 = center['lat'], center['lon']
    # Local equirectangular approximation, restricted to regional queries.
    sy = math.pi * 6371008.8 / 180
    sx = sy * math.cos(math.radians(lat0))
    if sx < 1000:
        raise ValueError('中心不適用區域平面座標模型。')
    def project(lat, lon):
        return (lon-lon0)*sx, (lat-lat0)*sy
    def unproject(x, y):
        return lat0+y/sy, lon0+x/sx
    # Coincident devices/stations are averaged first, so duplication does not
    # masquerade as independent spatial support.
    pm_groups = {}
    for ident, lat, lon, pm, flag, *_ in snapshot.get('map_points', []):
        if pm is None or flag or not math.isfinite(pm) or pm < 0:
            continue
        x, y = project(lat, lon)
        pair = pm_groups.setdefault((x, y), [0.0, 0])
        pair[0] += pm; pair[1] += 1
    wind_groups = {}
    for p in (() if grid is not None else wind['points']):
        vector = wind_vector(p['speed'], p['direction'])
        if vector is None:
            continue
        x, y = project(p['lat'], p['lon'])
        g = wind_groups.setdefault((x, y), [0.0, 0.0, 0])
        g[0] += vector[0]; g[1] += vector[1]; g[2] += 1
    if not pm_groups or (grid is None and len(wind_groups) < 2):
        raise ValueError('有效 PM2.5 或獨立風標座標不足（至少兩個風標位置）。')
    pm_bins = SpatialBins([(x,y,s/n) for (x,y),(s,n) in pm_groups.items()], 2000)
    wind_bins = SpatialBins([(x,y,u/n,v/n) for (x,y),(u,v,n) in wind_groups.items()], 15000)
    seconds = minutes*60
    # 500 m is an uncalibrated base interpolation bandwidth, even when K=0.
    sigma = math.sqrt(500**2 + 2*diffusivity*seconds)
    support = min(5000.0, 3*sigma)

    def velocity(x, y):
        if wind.get('regional_bounds') is not None:
            w,s,e,n=wind['regional_bounds']; lat,lon=unproject(x,y)
            if not (s<=lat<=n and w<=lon<=e):return None
        if grid is not None:
            return grid.velocity(*unproject(x,y))
        nearest = sorted(wind_bins.nearby(x,y,30000), key=lambda v:v[0])[:4]
        if len(nearest) < 2 or nearest[0][0] > 20000**2:
            return None
        weights = [1/max(ds,500**2) for ds,_ in nearest]
        total = sum(weights)
        return (sum(w*p[2] for w,(_,p) in zip(weights,nearest))/total,
                sum(w*p[3] for w,(_,p) in zip(weights,nearest))/total)

    points = []
    skipped = Counter()
    for row in snapshot['rows']:
        x, y = project(row['lat'],row['lon'])
        x0,y0=x,y
        # Backtrace from target location in five-minute steps. Wind is frozen
        # at the initialization time; this is not a meteorological forecast.
        for _ in range(minutes//5):
            uv = velocity(x,y)
            if uv is None:
                break
            x -= uv[0]*300; y -= uv[1]*300
        else:
            nearby = pm_bins.nearby(x,y,support)
            if len(nearby) < 3 or min(ds for ds,_ in nearby) > min(2000.0,support)**2:
                skipped['pm_support'] += 1
                continue
            weights = [math.exp(-ds/(2*sigma*sigma)) for ds,_ in nearby]
            predicted = sum(w*p[2] for w,(_,p) in zip(weights,nearby))/sum(weights)
            # Nonnegative weighted mean; no emission/removal or mass-conservation claim.
            back_lat,back_lon=unproject(x,y)
            points.append({'id':row['id'],'hardware_id':row.get('hardware_id',row['device']),
                'lat':row['lat'],'lon':row['lon'],'pm25':predicted,'observed':row['pm25'],
                'support_count':len(nearby),'nearest_pm_m':math.sqrt(min(ds for ds,_ in nearby)),
                'back_lat':back_lat,'back_lon':back_lon,'transport_m':math.hypot(x-x0,y-y0)})
            continue
        skipped['wind_support'] += 1
    center_hardware=center.get('hardware_id',center['device'])
    center_prediction=next((p for p in points if p['hardware_id']==center_hardware),None)
    vals=[p['pm25'] for p in points]
    paired=[p for p in points if p['observed'] is not None]
    return {'model':GRID_MODEL if grid is not None else FORECAST_MODEL,'slot':slot,'target_slot':slot+seconds,
            'wind_slot':wind['wind_slot'],'minutes':minutes,'diffusivity':diffusivity,
            'sigma_m':sigma,'pm_support_radius_m':support,'target_count':len(snapshot['rows']),
            'predicted_count':len(points),'skipped':dict(skipped),'points':points,
            'center_prediction':center_prediction,'mean':sum(vals)/len(vals) if vals else None,
            'paired_observed_mean':sum(p['observed'] for p in paired)/len(paired) if paired else None,
            'paired_predicted_mean':sum(p['pm25'] for p in paired)/len(paired) if paired else None,
            'paired_count':len(paired),'wind_positions':len(wind_groups),'pm_positions':len(pm_groups),
            'experimental':True,'wind_assumption':('grid U east / V north; m/s; retrospective availability unverified' if grid is not None else 'm/s; meteorological FROM degrees; unverified API convention')}


# V1.9.8: bounded, versioned model-result cache. Backtest still calls forecast_model directly.
FORECAST_CACHE = OrderedDict()
FORECAST_CACHE_MAX = 48
FORECAST_CACHE_MAX_BYTES = 16*1024*1024
FORECAST_CACHE_BYTES = 0


def forecast_input_version(slot):
    hour=hour_of(slot)
    with closing(db()) as conn:
        pm=conn.execute('SELECT payload,fetched,mask FROM history_hours WHERE hour=?',(hour,)).fetchone()
        wind=conn.execute('SELECT samples,fetched,mask FROM wind_hours WHERE hour=?',(hour,)).fetchone()
        wc=conn.execute("SELECT value FROM wind_settings WHERE key='catalog_fetched'").fetchone()
    with CATALOG_LOCK: cg=CATALOG_GENERATION
    with LOCK: city=STATE['revision']
    def version(row):
        return (hashlib.sha256(row[0]).digest(),row[1],row[2]) if row else None
    return (version(pm),version(wind),wc[0] if wc else None,cg,city)


def local_forecast(slot, center, radius, minutes, diffusivity, assumption):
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
        version=forecast_input_version(slot)
        key=(FORECAST_MODEL,slot,center,radius,minutes,diffusivity,assumption,version)
        hit=FORECAST_CACHE.get(key)
        if hit is not None:
            FORECAST_CACHE.move_to_end(key)
            return {**hit[0],'cache_hit':True}
        snapshot = history_search(slot, center, radius, map_all=True)
        if not snapshot.get('available'):
            raise ValueError(snapshot.get('message','缺少空污資料。'))
        result=forecast_model(snapshot, wind_snapshot(slot), minutes, diffusivity)
        if version!=forecast_input_version(slot):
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


# V1.9: retrospective local-only verification of the unchanged V1.8 model.
# One bounded, cancellable job; no automatic training, downloads, or DB writes.
BACKTEST_LOCK = threading.Lock()
BACKTEST_JOB = None
BACKTEST_LIMIT = 288
BACKTEST_INTERVALS = (5, 10, 15, 30, 60, 120, 180, 360, 720, 1440)


class ErrorMetrics:
    def __init__(self):
        self.n = 0
        self.abs = self.sq = self.bias = self.mean_y = self.m2 = 0.0

    def add(self, predicted, actual):
        e = predicted - actual
        self.n += 1
        self.abs += abs(e); self.sq += e*e; self.bias += e
        delta = actual-self.mean_y
        self.mean_y += delta/self.n
        self.m2 += delta*(actual-self.mean_y)

    def result(self):
        n = self.n
        return {'n':n, 'mae':self.abs/n if n else None,
                'rmse':math.sqrt(self.sq/n) if n else None,
                'bias':self.bias/n if n else None,
                'r2':1-self.sq/self.m2 if n>1 and self.m2>0 else None}


def backtest_snapshot(slot, lat, lon, radius, catalog, all_points=False):
    """Fixed geographic target domain; numeric hardware IDs, not mutable names."""
    hour=hour_of(slot); index=(slot-hour)//STEP
    block=local_hour(hour)
    if block is None or not block[1]&(1<<index): return None
    rows=[]; points=[]; seen=set()
    for ident, encoded in block[0].items():
        key=str(int(ident,16)); items=split_slots(encoded)
        if key in seen or index>=len(items): continue
        seen.add(key)
        pm,flag,pos=decode_item(items[index])
        if pm is None or flag: continue
        info=catalog.get(key)
        if pos is None:
            if not info: continue
            pos=(info['lat'],info['lon'])
        y,x=pos
        name=info['id'] if info else key
        if all_points: points.append([name,y,x,pm,''])
        if distance_m(lat,lon,y,x)<=radius*1000:
            rows.append({'id':name,'device':key,'hardware_id':key,'lat':y,'lon':x,'pm25':pm,
                         'position_source':'歷史座標' if len(items[index].split(','))==3 else '裝置清單座標'})
    return {'available':True,'slot':slot,'center':{'lat':lat,'lon':lon,'device':'__fixed_region__'},
            'rows':rows,'map_points':points}


def validate_backtest(q):
    if q.get('assumption')!='from_mps': raise ValueError('須同意暫定風向來向及風速 m/s 假設。')
    a,b=int(q['start']),int(q['end']); h=int(q['minutes']); k=float(q['diffusivity']); stride=int(q['stride'])
    lat,lon,radius=float(q['lat']),float(q['lon']),float(q['radius'])
    if h not in FORECAST_HORIZONS or k not in FORECAST_DIFFUSIVITIES or stride not in BACKTEST_INTERVALS:
        raise ValueError('預測時間、擴散係數或抽樣間隔不支援。')
    if not all(map(math.isfinite,(lat,lon,radius))) or not -90<=lat<=90 or not -180<=lon<=180 or not 0<=radius<=100:
        raise ValueError('中心座標或半徑不合法。')
    if a<0 or b<a or a%STEP or b%STEP or b+h*60>expected_slot():
        raise ValueError('須選擇五分鐘刻度；最後起算時間加上預測長度不得超過預期最新時點。')
    if b-a>30*86400: raise ValueError('單次回測最多 30 天。')
    n=(b-a)//(stride*60)+1
    if n>BACKTEST_LIMIT: raise ValueError(f'共有 {n} 個起算時點，最多 {BACKTEST_LIMIT} 個；請增加抽樣間隔。')
    return dict(start=a,end=b,minutes=h,diffusivity=k,stride=stride,lat=lat,lon=lon,radius=radius,total=n)


# V1.11: marginal stratification, not parameter selection or new model inputs.
# Bounded number of groups, independent of station count and archive length.
BACKTEST_STRATA = {
    'region': [('center','中心（同座標）'),('ne','東北象限'),('se','東南象限'),('sw','西南象限'),('nw','西北象限')],
    'distance': [('0_1','0–<1 km'),('1_3','1–<3 km'),('3_5','3–<5 km'),('5_10','5–<10 km'),('10_plus','≥10 km')],
    'wind': [('calm','0–<0.3 m/s'),('low','0.3–<2 m/s'),('medium','2–<5 m/s'),('high','≥5 m/s'),('unknown','風場支持不足／缺漏')],
    'time': [('00','00:00–05:59'),('06','06:00–11:59'),('12','12:00–17:59'),('18','18:00–23:59')],
}


def backtest_wind_speed(wind, lat0, lon0):
    """Local starting-position vector magnitude; same IDW geometry/support as V1.8.
    This is not the speed along the complete backtrace, nor a station speed mean.
    """
    if not wind or not wind.get('available'):
        return lambda lat, lon: None
    sy=math.pi*6371008.8/180; sx=sy*math.cos(math.radians(lat0))
    if sx<1000: return lambda lat, lon: None
    groups={}
    for p in wind['points']:
        vector=wind_vector(p['speed'],p['direction'])
        if vector is None: continue
        key=((p['lon']-lon0)*sx,(p['lat']-lat0)*sy)
        g=groups.setdefault(key,[0.0,0.0,0]);g[0]+=vector[0];g[1]+=vector[1];g[2]+=1
    if len(groups)<2: return lambda lat, lon: None
    bins=SpatialBins([(x,y,u/n,v/n) for (x,y),(u,v,n) in groups.items()],15000)
    def speed_at(lat,lon):
        x,y=(lon-lon0)*sx,(lat-lat0)*sy
        nearby=sorted(bins.nearby(x,y,30000),key=lambda item:item[0])[:4]
        if len(nearby)<2 or nearby[0][0]>20000**2: return None
        weights=[1/max(ds,500**2) for ds,_ in nearby]; total=sum(weights)
        u=sum(w*p[2] for w,(_,p) in zip(weights,nearby))/total
        v=sum(w*p[3] for w,(_,p) in zip(weights,nearby))/total
        return math.hypot(u,v)
    return speed_at


class BacktestStrata:
    def __init__(self, ks, lat, lon):
        self.ks=tuple(ks);self.lat=lat;self.lon=lon;self.groups={}

    def add(self, slot, row, actual, predictions, speed_at):
        lat,lon=row['lat'],row['lon']; baseline=row['pm25']
        # Normalize longitude difference for the antimeridian. Axis ties go north/east.
        dx=(lon-self.lon+180)%360-180;dy=lat-self.lat
        region='center' if dx==0 and dy==0 else ('n' if dy>=0 else 's')+('e' if dx>=0 else 'w')
        distance=distance_m(self.lat,self.lon,lat,lon)/1000
        radial='0_1' if distance<1 else '1_3' if distance<3 else '3_5' if distance<5 else '5_10' if distance<10 else '10_plus'
        speed=speed_at(lat,lon)
        wind='unknown' if speed is None else 'calm' if speed<.3 else 'low' if speed<2 else 'medium' if speed<5 else 'high'
        local_hour=datetime.fromtimestamp(slot,TAIPEI).hour
        period=f'{local_hour//6*6:02d}'
        valid={k:p for k,p in predictions.items() if p is not None and math.isfinite(p)}
        common=all(k in valid for k in self.ks)
        for axis,key in [('region',region),('distance',radial),('wind',wind),('time',period)]:
            g=self.groups.get((axis,key))
            if g is None:
                g={'eligible':0,'origins':set(),'scored':set(),'own':Counter(),'baseline':ErrorMetrics(),
                   'all_baseline':ErrorMetrics(),'models':{k:ErrorMetrics() for k in self.ks}}
                self.groups[(axis,key)]=g
            g['eligible']+=1;g['origins'].add(slot);g['all_baseline'].add(baseline,actual)
            for k in valid: g['own'][k]+=1
            if common:
                g['scored'].add(slot);g['baseline'].add(baseline,actual)
                for k in self.ks: g['models'][k].add(valid[k],actual)

    def result(self):
        def skill(m,b,key):
            return 1-m[key]/b[key] if m[key] is not None and b[key] is not None and b[key]>0 else None
        out={}
        for axis,defs in BACKTEST_STRATA.items():
            rows=[]
            for key,label in defs:
                g=self.groups.get((axis,key));eligible=g['eligible'] if g else 0
                baseline=g['baseline'].result() if g else ErrorMetrics().result()
                scored=len(g['scored']) if g else 0;models=[]
                for k in self.ks:
                    m=g['models'][k].result() if g else ErrorMetrics().result();own=g['own'][k] if g else 0
                    models.append({'k':k,'metrics':m,'own_paired':own,'own_coverage':own/eligible if eligible else None,
                                   'mae_skill':skill(m,baseline,'mae'),'rmse_skill':skill(m,baseline,'rmse')})
                rows.append({'key':key,'label':label,'eligible':eligible,'paired':baseline['n'],
                             'eligible_origins':len(g['origins']) if g else 0,'scored_origins':scored,
                             'coverage':baseline['n']/eligible if eligible else None,
                             'low_sample':baseline['n']<30 or scored<10,'baseline':baseline,
                             'all_eligible_baseline':g['all_baseline'].result() if g else ErrorMetrics().result(),'models':models})
            out[axis]=rows
        return out


def run_backtest(config, cancel, progress):
    # Keep the same catalog throughout the job; current metadata is NOT an as-of archive.
    with CATALOG_LOCK: catalog=dict(CATALOG)
    model_stats=ErrorMetrics(); base_stats=ErrorMetrics(); all_base=ErrorMetrics()
    counts=Counter(); series=[]
    a,b,h,k,s,lat,lon,r=(config[x] for x in ('start','end','minutes','diffusivity','stride','lat','lon','radius'))
    strata=BacktestStrata([k],lat,lon)
    for slot in range(a,b+1,s*60):
        if cancel.is_set(): break
        report={'slot':slot,'target_slot':slot+h*60,'origin_count':0,'eligible':0,'paired':0,
                'model_mae':None,'baseline_mae':None,'model_rmse':None,'baseline_rmse':None,'reason':''}
        origin=backtest_snapshot(slot,lat,lon,r,catalog,True)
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
                wind=wind_snapshot(slot)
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
            target=backtest_snapshot(slot+h*60,lat,lon,r,catalog)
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


# V1.10: compare K on an identical intersection of scored device/time pairs.
# Freeze the calibration winner before reading any validation origin. The gap
# excludes calibration targets at or after the first validation origin.
def validate_backtest_comparison(q):
    values=q.get('diffusivities')
    if not isinstance(values,list) or not 2<=len(values)<=len(FORECAST_DIFFUSIVITIES):
        raise ValueError('請選擇 2 至 5 組不同擴散係數。')
    if any(type(k) not in (int,float) or k not in FORECAST_DIFFUSIVITIES for k in values) or len(set(values))!=len(values):
        raise ValueError('擴散係數不支援或重複。')
    config=validate_backtest({**q,'diffusivity':values[0]})
    slots=list(range(config['start'],config['end']+1,config['stride']*60))
    split=int(len(slots)*.7)
    if split<1 or split>=len(slots): raise ValueError('比較至少需要兩個起算時點。')
    boundary=slots[split]
    calibration=[t for t in slots[:split] if t+config['minutes']*60<boundary]
    validation=slots[split:]
    if not calibration: raise ValueError('校準與驗證間隔不足；請增加日期範圍或抽樣間隔。')
    config.update(comparison=True,diffusivities=sorted(values),requested_total=len(slots),
                  total=len(calibration)+len(validation),validation_start=boundary,
                  calibration_total=len(calibration),validation_total=len(validation),
                  embargoed=len(slots)-len(calibration)-len(validation))
    return config


def run_backtest_comparison(config,cancel,progress):
    with CATALOG_LOCK: catalog=dict(CATALOG)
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
            origin=backtest_snapshot(slot,lat,lon,r,catalog,True)
            predictions={k:{} for k in ks}; reasons={}
            if not origin or not origin['rows']:
                counts['missing_origin']+=1;report['reason']='起算資料缺漏'
            else:
                wind=wind_snapshot(slot)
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
                target=backtest_snapshot(slot+h*60,lat,lon,r,catalog)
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


# V1.13: optional environmental residual correction; no change to live model.
ENV_MODEL = 'idw-environment-ridge-v1'
ENV_FEATURES = ('intercept','log1p_emission_kg_year_div_1000','elevation_m_div_1000',
                'temperature_c_div_10','humidity_pct_div_100','log1p_rain_1h_mm')
ENV_MAX_BYTES = 8*1024*1024
ENV_RIDGE = .01


def env_time(v):
    if type(v) is int and 0 <= v <= 4102444800: return v
    if isinstance(v,str):
        try:
            d=datetime.fromisoformat(v.replace('Z','+00:00'))
            if d.tzinfo is not None and d.microsecond==0 and 0<=d.timestamp()<=4102444800: return int(d.timestamp())
        except (ValueError,OverflowError,OSError): pass
    raise ValueError('環境資料時間須為帶時區 ISO 8601 或整數 Unix 秒。')


def env_num(v,lo,hi):
    if type(v) not in (int,float) or not math.isfinite(v) or not lo<=v<=hi:
        raise ValueError(f'環境資料數值超出範圍 {lo}～{hi}，或非有效數字。')
    return float(v)


def env_text(v):
    if not isinstance(v,str) or not v.strip() or len(v)>500: raise ValueError('環境資料來源或識別碼須為 1～500 字元。')
    return v.strip()


def env_position(row):
    return env_num(row['lat'],-90,90),env_num(row['lon'],-180,180)


def validate_environment_data(data):
    """Normalized, explicitly versioned local input; never guess official units or CRS."""
    if not isinstance(data,dict) or data.get('schema')!='aq-environment-v1' or data.get('crs')!='EPSG:4326':
        raise ValueError('環境 JSON 須使用 aq-environment-v1 與 EPSG:4326。')
    out={'schema':data['schema'],'crs':data['crs']}
    for name in ('sources','terrain','weather'):
        layer=data[name]; rows=layer['rows']; limit={'sources':40000,'terrain':100000,'weather':100000}[name]
        if not isinstance(rows,list) or len(rows)>limit or (name!='sources' and not rows): raise ValueError(f'{name} 筆數不符限制。')
        item={'provenance':env_text(layer['provenance']),'rows':[]}
        if name!='weather':
            item.update(available_at=env_time(layer['available_at']),valid_from=env_time(layer['valid_from']),valid_to=env_time(layer['valid_to']))
            if item['valid_from']>=item['valid_to']: raise ValueError(f'{name} 有效期間無效。')
        if name=='sources':
            if layer.get('kind') not in ('point','grid') or layer.get('unit')!='kg/year' or layer.get('pollutant')!='PM2.5': raise ValueError('排放資料須標示 point/grid、PM2.5、kg/year。')
            if layer.get('coverage_complete') is not True: raise ValueError('須明確聲明排放涵蓋框內已完整納入指定來源類別，不可用漏資料當零排放。')
            bbox=layer['bbox'];
            if not isinstance(bbox,list) or len(bbox)!=4: raise ValueError('bbox 須為 [西,南,東,北]。')
            w,s,e,n=(env_num(v,-180 if i%2==0 else -90,180 if i%2==0 else 90) for i,v in enumerate(bbox))
            if not w<e or not s<n: raise ValueError('排放涵蓋框無效。')
            item.update(kind=layer['kind'],unit='kg/year',pollutant='PM2.5',coverage_complete=True,bbox=[w,s,e,n])
        elif name=='terrain':
            if layer.get('unit')!='m': raise ValueError('地形高程須標示 m。')
            item['unit']='m'
        elif layer.get('units')!={'temperature_c':'C','humidity_pct':'%','rain_1h_mm':'mm'}:
            raise ValueError('氣象欄位須明確使用 C、%、mm（前一小時累計雨量）。')
        else: item['units']=layer['units']
        seen=set()
        for row in rows:
            lat,lon=env_position(row); r={'lat':lat,'lon':lon}
            if name=='sources':
                ident=env_text(row['id']); key=ident
                if not (w<=lon<=e and s<=lat<=n): raise ValueError('排放座標超出聲明涵蓋框。')
                r.update(id=ident,pm25_kg_year=env_num(row['pm25_kg_year'],0,1e12))
            elif name=='terrain':
                key=(lat,lon);r['elevation_m']=env_num(row['elevation_m'],-500,9000)
            else:
                observed=env_time(row['observed_at']); available=env_time(row['available_at']); ident=env_text(row['id']);key=(ident,observed)
                if available<observed: raise ValueError('氣象公開時間不得早於觀測時間。')
                r.update(id=ident,observed_at=observed,available_at=available,temperature_c=env_num(row['temperature_c'],-80,70),humidity_pct=env_num(row['humidity_pct'],0,100),rain_1h_mm=env_num(row['rain_1h_mm'],0,1000))
            if key in seen: raise ValueError(f'{name} 有重複識別碼／座標／觀測時間。')
            seen.add(key);item['rows'].append(r)
        out[name]=item
    raw=json.dumps(out,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
    if len(raw)>ENV_MAX_BYTES: raise ValueError('標準化環境資料超過 8 MiB；請先裁切研究區域及日期。')
    return out,raw,hashlib.sha256(raw).hexdigest()


def environment_archive(data=None,ident=None):
    with closing(db()) as c,c:
        c.execute('CREATE TABLE IF NOT EXISTS environment_datasets (sha256 TEXT PRIMARY KEY, payload BLOB NOT NULL, imported INTEGER NOT NULL)')
        if data is None:
            if not isinstance(ident,str) or not re.fullmatch('[0-9a-f]{64}',ident): raise ValueError('須提供環境 JSON 或 64 字元資料集 SHA-256。')
            row=c.execute('SELECT payload FROM environment_datasets WHERE sha256=?',(ident,)).fetchone()
            if row is None: raise ValueError('本機找不到此環境資料集。')
            raw=gzip.decompress(row[0]); data=json.loads(raw)
            normalized,raw,digest=validate_environment_data(data)
            if digest!=ident: raise ValueError('環境封存雜湊不一致。')
        else:
            normalized,raw,digest=validate_environment_data(data)
            c.execute('INSERT OR IGNORE INTO environment_datasets VALUES (?,?,?)',(digest,gzip.compress(raw),int(time.time())))
    return normalized,digest


# V2.0 RC2: explicit, offline source conversion; never starts collectors.
ENV_CONVERT_FILE_LIMIT = 512*1024*1024
ENV_CONVERT_ROW_LIMIT = 15000000


def env_converter_template():
    return {'schema':'aq-environment-import-v1','bbox':[None,None,None,None],
            'sources':{'file':'teds.csv','encoding':'utf-8-sig','format':'teds-grid-csv',
                       'unit':None,'coverage_complete':False,'provenance':'',
                       'available_at':None,'valid_from':None,'valid_to':None},
            'terrain':{'files':[{'file':'dtm.xyz','encoding':'utf-8-sig','format':'xyz','crs':'EPSG:3826',
                                 'order':'NEH','header_lines':0,'nodata':[-9999]}],
                       'unit':'m','sample_cell_m':200,'provenance':'','available_at':None,'valid_from':None,'valid_to':None},
            'weather':{'files':[{'file':'codis.csv','encoding':'utf-8-sig','format':'codis-daily-csv',
                                 'station_id':'','lat':None,'lon':None,'date':'YYYY-MM-DD',
                                 'header_lines':0,'hour_column':'ObsTime','temperature_column':'Temperature',
                                 'humidity_column':'RH','rain_column':'Precp','availability':'codis-next-noon'}],
                       'provenance':'','rain_period':'preceding-hour','temperature_unit':'C','humidity_unit':'%','rain_unit':'mm'},
            'notes':{'bbox':'[west,south,east,north] WGS84；須含研究區及 20 km 氣象緩衝，並核對排放完整覆蓋。',
                     'sources':'TEDS 152689 全來源總量 CSV；unit 必須查證填 kg/year 或 t/year；左下角加 500 m 代表中心。不可只下載第一頁。',
                     'terrain':'解壓後 XYZ 或 CSV，order=NEH/ENH 或 CSV columns={e:東欄名,n:北欄名,h:高程欄名}；EPSG:3826/3825/4326，4326 的 E/N 為 lon/lat。sample_cell_m=0 不抽稀。',
                     'weather':'CODiS 日報表整點 1–24，24 為次日 00:00；預設翌日中午保守代理公開時間，通常不符合模型 60 分鐘新鮮度。另支援 hourly-csv（columns 對應 id,lat,lon,observed_at,available_at,temperature_c,humidity_pct,rain_1h_mm），須有真實公開時間證據。',
                     'metadata':'provenance 填來源網址、版本與時間/單位證據；有效期間採含起不含迄；時間須帶時區。不要將下載日或基準年當作公開時間。'}}


def env_tm2_to_latlon(e,n,crs):
    if crs=='EPSG:4326': return env_num(n,-90,90),env_num(e,-180,180)
    if crs not in ('EPSG:3826','EPSG:3825'): raise ValueError('僅支援 EPSG:3826、3825、4326。')
    env_num(e,0,500000);env_num(n,2000000,3100000)
    a=6378137.;f=1/298.257222101;es=f*(2-f);ep=es/(1-es);k=.9999
    mu=n/k/(a*(1-es/4-3*es**2/64-5*es**3/256))
    e1=(1-math.sqrt(1-es))/(1+math.sqrt(1-es))
    p=mu+(3*e1/2-27*e1**3/32)*math.sin(2*mu)+(21*e1**2/16-55*e1**4/32)*math.sin(4*mu)+151*e1**3/96*math.sin(6*mu)+1097*e1**4/512*math.sin(8*mu)
    s,c,t=math.sin(p),math.cos(p),math.tan(p);T=t*t;C=ep*c*c
    N=a/math.sqrt(1-es*s*s);R=a*(1-es)/(1-es*s*s)**1.5;D=(e-250000)/(N*k)
    lat=p-N*t/R*(D**2/2-(5+3*T+10*C-4*C*C-9*ep)*D**4/24+(61+90*T+298*C+45*T*T-252*ep-3*C*C)*D**6/720)
    lon=(D-(1+2*T+C)*D**3/6+(5-2*C+28*T-3*C*C+8*ep+24*T*T)*D**5/120)/c
    return math.degrees(lat),(121 if crs=='EPSG:3826' else 119)+math.degrees(lon)


def env_converter_number(v):
    if isinstance(v,bool): raise ValueError('布林值不是數值。')
    try: n=float(v)
    except (ValueError,TypeError,OverflowError): raise ValueError(f'非數值：{str(v)[:80]}') from None
    if not math.isfinite(n): raise ValueError('非有限數值。')
    return n


def env_converter_rows(base,spec,report,required=None):
    """Hash the exact bytes parsed, stream local plain-text inputs, enforce hard bounds."""
    path=(base/str(spec['file'])).resolve();encoding=spec.get('encoding','utf-8-sig')
    if encoding not in ('utf-8','utf-8-sig','cp950','big5'): raise ValueError('不支援此文字編碼。')
    skip=spec.get('header_lines',0)
    if type(skip) is not int or not 0<=skip<=100: raise ValueError('header_lines 須為 0～100。')
    digest=hashlib.sha256();size=0;count=0
    with path.open('rb') as file:
        def lines():
            nonlocal size
            for i,b in enumerate(file):
                size+=len(b)
                if size>ENV_CONVERT_FILE_LIMIT or len(b)>1024*1024: raise ValueError('來源檔案或單行超過限制。')
                digest.update(b)
                if i>=skip: yield b.decode(encoding if i==0 else ('utf-8' if encoding=='utf-8-sig' else encoding))
        if required is None:
            iterator=(line.split() for line in lines() if line.strip())
        else:
            reader=csv.DictReader(lines(),strict=True)
            if not reader.fieldnames: raise ValueError(f'{path.name} 無 CSV 標頭。')
            names=[s.strip().lstrip('\ufeff').casefold() for s in reader.fieldnames]
            if len(set(names))!=len(names) or not set(required)<=set(names): raise ValueError(f'{path.name} 欄位缺漏或重複，需要 {required}。')
            reader.fieldnames=names;iterator=reader
        for row in iterator:
            count+=1
            if count>ENV_CONVERT_ROW_LIMIT: raise ValueError('來源檔案筆數超過限制。')
            if isinstance(row,dict) and (None in row or any(v is None for v in row.values())): raise ValueError(f'{path.name} 第 {count} 筆 CSV 欄位數不符。')
            yield count,row
    report.append({'file':str(spec['file']),'sha256':digest.hexdigest(),'bytes':size,'rows':count})


def env_converter_provenance(text,files,method):
    # Keep every input hash in the report; bind the ordered file manifest to the dataset itself.
    text=env_text(text);digest=hashlib.sha256(json.dumps(files,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
    return env_text(f'{text} | {method} | inputs_sha256={digest}')


def convert_environment_manifest(manifest,base):
    if not isinstance(manifest,dict) or manifest.get('schema')!='aq-environment-import-v1': raise ValueError('不支援此轉換 manifest。')
    bbox=manifest['bbox'];
    if not isinstance(bbox,list) or len(bbox)!=4: raise ValueError('bbox 須為四個 WGS84 數值。')
    w,s,e,n=(env_num(v,-180 if i%2==0 else -90,180 if i%2==0 else 90) for i,v in enumerate(bbox))
    if not w<e or not s<n: raise ValueError('bbox 無效。')
    def inside(lat,lon): return s<=lat<=n and w<=lon<=e
    def static(spec):
        return {k:env_time(spec[k]) for k in ('available_at','valid_from','valid_to')}
    def columns(spec,default):
        value=spec.get('columns',default)
        if not isinstance(value,dict) or set(value)!=set(default): raise ValueError('columns 對應欄位不完整。')
        result={k:env_text(v).casefold() for k,v in value.items()}
        if len(set(result.values()))!=len(result): raise ValueError('columns 不可重複對應。')
        return result
    report={'schema':'aq-environment-import-report-v1','layers':{},'warnings':[]}
    src=manifest['sources'];files=[];rows=[];seen=set();outside=0
    if src.get('format')!='teds-grid-csv' or src.get('unit') not in ('kg/year','t/year') or src.get('coverage_complete') is not True: raise ValueError('TEDS 須確認全來源完整覆蓋及 kg/year 或 t/year 單位。')
    sc=columns(src,{'e':'tm2_e','n':'tm2_n','pm':'pm25_emi_value'})
    for i,r in env_converter_rows(base,src,files,list(sc.values())):
        try:
            x,y,p=(env_converter_number(r[sc[k]]) for k in ('e','n','pm'));env_num(p,0,1e12)
            lat,lon=env_tm2_to_latlon(x+500,y+500,'EPSG:3826')
            if not inside(lat,lon): outside+=1;continue
            ident=f'TEDS:{x:.9f}:{y:.9f}'
            if ident in seen: raise ValueError('重複排放網格；不可混合多頁重疊或分類明細。')
            seen.add(ident);rows.append(dict(id=ident,lat=lat,lon=lon,pm25_kg_year=p*(1000 if src['unit']=='t/year' else 1)))
            if len(rows)>40000: raise ValueError('排放筆數超限，請縮小區域。')
        except ValueError as ex: raise ValueError(f'TEDS 第 {i} 筆：{ex}') from ex
    if not files[0]['rows']: raise ValueError('TEDS 來源為空，不可視為零排放。')
    if not rows: report['warnings'].append('研究範圍無排放網格；零排放僅依完整涵蓋聲明，請再次核對。')
    sources=dict(provenance=env_converter_provenance(src['provenance'],files,f'TEDS TM2-121 +500m center; {src["unit"]}->kg/year'),kind='grid',pollutant='PM2.5',unit='kg/year',coverage_complete=True,bbox=bbox,rows=rows,**static(src))
    report['layers']['sources']=dict(files=files,output=len(rows),outside=outside)
    ter=manifest['terrain'];files=[];bins={};seen=set();rows=[];outside=missing=0
    cell=ter.get('sample_cell_m',0)
    if type(cell) is not int or not 0<=cell<=500 or ter.get('unit')!='m': raise ValueError('DTM 須使用公尺、抽樣格 0～500 m。')
    sy=math.pi*6371008.8/180;sx=sy*math.cos(math.radians((s+n)/2))
    for spec in ter['files']:
        form=spec['format'];crs=spec['crs'];nodata=[env_converter_number(v) for v in spec.get('nodata',[])]
        if form=='xyz':
            order=spec['order']
            if sorted(order)!=['E','H','N']: raise ValueError('DTM order 須為 ENH 或 NEH 等排列。')
            dc=None
        elif form=='csv': dc=columns(spec,{'e':'E','n':'N','h':'H'})
        else: raise ValueError('DTM 僅支援解壓後 XYZ/TXT 三欄或 CSV，不支援 GeoTIFF/ASC/索引清單。')
        for i,r in env_converter_rows(base,spec,files,list(dc.values()) if dc else None):
            try:
                if dc: x,y,h=(env_converter_number(r[dc[k]]) for k in ('e','n','h'))
                else:
                    if len(r)!=3: raise ValueError('XYZ 必須為三欄。')
                    x,y,h=(env_converter_number(r[order.index(k)]) for k in 'ENH')
                if h in nodata: missing+=1;continue
                env_num(h,-500,9000);lat,lon=env_tm2_to_latlon(x,y,crs)
                if not inside(lat,lon): outside+=1;continue
                row=dict(lat=lat,lon=lon,elevation_m=h)
                if cell:
                    px,py=(lon-w)*sx,(lat-s)*sy;key=(math.floor(px/cell),math.floor(py/cell));dist=(px-(key[0]+.5)*cell)**2+(py-(key[1]+.5)*cell)**2
                    candidate=(dist,lat,lon,h)
                    old=bins.get(key)
                    if old is not None and old[1:3]==candidate[1:3] and old[3]!=h: raise ValueError('同座標高程衝突。')
                    if old is None or candidate<old: bins[key]=candidate
                    if len(bins)>100000: raise ValueError('抽樣後地形筆數超限。')
                else:
                    key=(lat,lon)
                    if key in seen: raise ValueError('重複 DTM 座標；請去除重疊圖幅或啟用抽樣。')
                    seen.add(key);rows.append(row)
                    if len(rows)>100000: raise ValueError('地形筆數超限，請抽樣或縮小區域。')
            except ValueError as ex: raise ValueError(f'DTM {spec["file"]} 第 {i} 筆：{ex}') from ex
    if cell: rows=[dict(lat=v[1],lon=v[2],elevation_m=v[3]) for _,v in sorted(bins.items())]
    terrain=dict(provenance=env_converter_provenance(ter['provenance'],files,f'DTM CRS per manifest; nearest-to-{cell}m-cell-center' if cell else 'DTM CRS per manifest; original samples'),unit='m',rows=rows,**static(ter))
    report['layers']['terrain']=dict(files=files,output=len(rows),outside=outside,nodata=missing,sample_cell_m=cell)
    met=manifest['weather'];files=[];rows=[];outside=missing=late=0;seen=set()
    if (met.get('rain_period'),met.get('temperature_unit'),met.get('humidity_unit'),met.get('rain_unit'))!=('preceding-hour','C','%','mm'): raise ValueError('氣象須確認前一小時雨量 mm、氣溫 C、濕度 %。')
    for spec in met['files']:
        form=spec['format']
        if form=='codis-daily-csv':
            if spec.get('availability')!='codis-next-noon': raise ValueError('CODiS 日報表僅支援翌日中午保守公開時間代理。')
            day=datetime.strptime(spec['date'],'%Y-%m-%d').replace(tzinfo=TAIPEI)
            available=int((day+timedelta(days=1,hours=12)).timestamp());ident=env_text(spec['station_id']);lat,lon=env_position(spec)
            mc={k:env_text(spec[k+'_column']).casefold() for k in ('hour','temperature','humidity','rain')}
            if len(set(mc.values()))!=4: raise ValueError('CODiS 欄位不可重複。')
        elif form=='hourly-csv':
            mc=columns(spec,{k:k for k in ('id','lat','lon','observed_at','available_at','temperature_c','humidity_pct','rain_1h_mm')})
        else: raise ValueError('氣象檔案僅支援 codis-daily-csv / hourly-csv。')
        for i,r in env_converter_rows(base,spec,files,list(mc.values())):
            try:
                if form=='codis-daily-csv':
                    hour=env_converter_number(r[mc['hour']]);
                    if hour!=int(hour) or not 1<=hour<=24: raise ValueError('CODiS ObsTime 須為整數 1～24。')
                    observed=int((day+timedelta(hours=hour)).timestamp());values=[r[mc[k]] for k in ('temperature','humidity','rain')]
                else:
                    ident=env_text(r[mc['id']]);lat=env_num(env_converter_number(r[mc['lat']]),-90,90);lon=env_num(env_converter_number(r[mc['lon']]),-180,180)
                    observed=env_time(r[mc['observed_at']]);available=env_time(r[mc['available_at']]);values=[r[mc[k]] for k in ('temperature_c','humidity_pct','rain_1h_mm')]
                if available<observed: raise ValueError('公開時間早於觀測時間。')
                if not inside(lat,lon): outside+=1;continue
                if any(v.strip().casefold() in ('','t','x','&','v','/','--','na','nan','null') for v in values): missing+=1;continue
                temp,rh,rain=map(env_converter_number,values);env_num(temp,-80,70);env_num(rh,0,100);env_num(rain,0,1000)
                key=(ident,observed)
                if key in seen: raise ValueError('重複測站觀測時點。')
                seen.add(key);late+=int(available-observed>3600)
                rows.append(dict(id=ident,lat=lat,lon=lon,observed_at=observed,available_at=available,temperature_c=temp,humidity_pct=rh,rain_1h_mm=rain))
                if len(rows)>100000: raise ValueError('氣象筆數超限。')
            except ValueError as ex: raise ValueError(f'氣象 {spec["file"]} 第 {i} 筆：{ex}') from ex
    weather=dict(provenance=env_converter_provenance(met['provenance'],files,'CODiS next-noon proxy or explicit observed/available timestamps; missing excluded'),units={'temperature_c':'C','humidity_pct':'%','rain_1h_mm':'mm'},rows=rows)
    report['layers']['weather']=dict(files=files,output=len(rows),outside=outside,missing=missing,available_over_60min=late,possibly_usable=len(rows)-late)
    if late: report['warnings'].append(f'{late}/{len(rows)} 筆氣象公開延遲超過 60 分鐘，現行模型永遠不會使用這些觀測；CODiS 次日中午是保守代理而非實測發布時刻。')
    if rows and late==len(rows): report['warnings'].append('全部氣象觀測均不符合新鮮度條件，環境回測將無完整特徵；請提供有當時發布證據的逐時資料。')
    data,raw,digest=validate_environment_data(dict(schema='aq-environment-v1',crs='EPSG:4326',sources=sources,terrain=terrain,weather=weather))
    report.update(dataset_sha256=digest,normalized_bytes=len(raw),manifest_sha256=hashlib.sha256(json.dumps(manifest,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest())
    return data,raw,report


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


class EnvironmentInputs:
    def __init__(self,data,lat,lon):
        self.data=data;self.lat=lat;self.lon=lon
        self.sy=math.pi*6371008.8/180;self.sx=self.sy*math.cos(math.radians(lat))
        if self.sx<1000: raise ValueError('環境模型不支援此中心緯度。')
        self.sources=SpatialBins([(*self.project(r['lat'],r['lon']),r['pm25_kg_year']) for r in data['sources']['rows']],5000)
        self.terrain=SpatialBins([(*self.project(r['lat'],r['lon']),r['elevation_m']) for r in data['terrain']['rows']],1000)
        self.weather_rows=sorted(data['weather']['rows'],key=lambda r:r['observed_at'])
        self.weather=None;self.static_ok=False

    def project(self,lat,lon): return (lon-self.lon)*self.sx,(lat-self.lat)*self.sy

    def at(self,slot):
        self.static_ok=all(self.data[k]['available_at']<=slot and self.data[k]['valid_from']<=slot<self.data[k]['valid_to'] for k in ('sources','terrain'))
        latest={}
        for row in self.weather_rows:
            t=row['observed_at']
            if t>slot: break
            if slot-t<=3600 and row['available_at']<=slot: latest[row['id']]=row
        self.weather=SpatialBins([(*self.project(r['lat'],r['lon']),r['temperature_c'],r['humidity_pct'],r['rain_1h_mm'],r['id']) for r in latest.values()],20000)

    def features(self,lat,lon):
        if not self.static_ok: return None,'static_time'
        w,s,e,n=self.data['sources']['bbox'];x,y=self.project(lat,lon)
        # A full five-km neighborhood must lie inside the declared inventory.
        if not (w+5000/self.sx<=lon<=e-5000/self.sx and s+5000/self.sy<=lat<=n-5000/self.sy): return None,'emission_extent'
        terrain=self.terrain.nearby(x,y,1000)
        if not terrain: return None,'terrain_missing'
        met=self.weather.nearby(x,y,20000)
        if not met: return None,'weather_missing'
        elevation=min(terrain,key=lambda v:(v[0],v[1]))[1][2]
        p=min(met,key=lambda v:(v[0],v[1][5]))[1]
        emissions=sum(q[2]*math.exp(-math.sqrt(ds)/2000) for ds,q in self.sources.nearby(x,y,5000))
        return (1.,math.log1p(emissions/1000),elevation/1000,p[2]/10,p[3]/100,math.log1p(p[4])),''


class EnvironmentalRidge:
    """Streaming fixed-scale ridge on residual y - physical baseline; no held-out fitting."""
    def __init__(self):
        n=len(ENV_FEATURES);self.xx=[[0.]*n for _ in range(n)];self.xy=[0.]*n;self.n=0
    def add(self,x,y):
        self.n+=1
        for i,a in enumerate(x):
            self.xy[i]+=a*y
            for j,b in enumerate(x): self.xx[i][j]+=a*b
    def fit(self):
        if self.n<30: return None
        n=len(self.xy);a=[row[:]+[self.xy[i]] for i,row in enumerate(self.xx)]
        for i in range(1,n): a[i][i]+=ENV_RIDGE*self.n
        for i in range(n):
            pivot=max(range(i,n),key=lambda j:abs(a[j][i]));a[i],a[pivot]=a[pivot],a[i]
            v=a[i][i]
            if not math.isfinite(v) or abs(v)<1e-12: return None
            a[i]=[x/v for x in a[i]]
            for j in range(n):
                if j!=i:
                    v=a[j][i];a[j]=[x-v*y for x,y in zip(a[j],a[i])]
        beta=[r[-1] for r in a]
        return beta if all(map(math.isfinite,beta)) else None


def validate_environment_backtest(q):
    if q.get('environment_assumption') is not True: raise ValueError('須確認環境資料來源、時間與回溯研究限制。')
    config=validate_backtest(q)
    slots=list(range(config['start'],config['end']+1,config['stride']*60));split=int(len(slots)*.7)
    if not 0<split<len(slots): raise ValueError('環境比較需要校準及驗證期間。')
    boundary=slots[split];cal=[t for t in slots if t+config['minutes']*60<boundary];val=slots[split:]
    if len(cal)<10 or not val: raise ValueError('隔離後須至少 10 個校準起算時點及 1 個驗證時點。')
    if ('environment_data' in q)==('environment_dataset_id' in q): raise ValueError('請提供一份環境 JSON 或既有資料集 SHA-256，二擇一。')
    data,digest=environment_archive(q.get('environment_data'),q.get('environment_dataset_id'))
    config.update(environment_comparison=True,environment_dataset_id=digest,validation_start=boundary,embargoed=len(slots)-len(cal)-len(val),total=len(cal)+len(val))
    return config


def run_environment_backtest(config,cancel,progress):
    data,digest=environment_archive(ident=config['environment_dataset_id'])
    lat,lon,r,h,k=(config[x] for x in ('lat','lon','radius','minutes','diffusivity'))
    inputs=EnvironmentInputs(data,lat,lon);fit=EnvironmentalRidge();beta=None;fit_origins=0
    with CATALOG_LOCK: catalog=dict(CATALOG)
    times=list(range(config['start'],config['end']+1,config['stride']*60));boundary=config['validation_start'];series=[];phases={}
    def skill(m,b,key): return 1-m[key]/b[key] if m[key] is not None and b[key] is not None and b[key]>0 else None
    for phase,slots in [('calibration',[t for t in times if t+h*60<boundary]),('validation',[t for t in times if t>=boundary])]:
        if cancel.is_set(): break
        counts=Counter();missing=Counter();overall={m:ErrorMetrics() for m in ('idw','environment','persistence')};all_base=ErrorMetrics();processed=0
        for slot in slots:
            if cancel.is_set(): break
            report=dict(phase=phase,slot=slot,target_slot=slot+h*60,eligible=0,idw_paired=0,feature_paired=0,paired=0,reason='',missing={},metrics={})
            origin=backtest_snapshot(slot,lat,lon,r,catalog,True);pred={};features={};corrected={}
            if origin and origin['rows']:
                wind=wind_snapshot(slot)
                if wind.get('available'):
                    while not cancel.is_set():
                        if FORECAST_LOCK.acquire(timeout=.1): break
                    else: break
                    try:
                        if cancel.is_set(): break
                        try:
                            result=forecast_model(origin,wind,h,k);pred={p['hardware_id']:p['pm25'] for p in result['points'] if math.isfinite(p['pm25'])}
                        except ValueError as exc: report['reason']=str(exc)
                    finally: FORECAST_LOCK.release()
                else: counts['missing_wind']+=1;report['reason']='風標缺漏'
                if cancel.is_set(): break
                inputs.at(slot)
                for row in origin['rows']:
                    ident=row['hardware_id']
                    if ident in pred:
                        x,reason=inputs.features(row['lat'],row['lon']);features[ident]=(x,reason)
                        if x is not None and phase=='validation' and beta is not None:
                            corrected[ident]=max(0.,pred[ident]+sum(a*b for a,b in zip(x,beta)))
                # All validation predictions are constructed before reading their target.
                target=backtest_snapshot(slot+h*60,lat,lon,r,catalog)
                per={m:ErrorMetrics() for m in overall};miss=Counter()
                if target and target['rows']:
                    actual={p['hardware_id']:p for p in target['rows']}
                    for row in origin['rows']:
                        ident=row['hardware_id'];future=actual.get(ident)
                        if future is None: continue
                        if distance_m(row['lat'],row['lon'],future['lat'],future['lon'])>100: counts['moved_pairs']+=1;continue
                        y,b=future['pm25'],row['pm25'];report['eligible']+=1;all_base.add(b,y)
                        if ident not in pred: continue
                        report['idw_paired']+=1;x,reason=features[ident]
                        if x is None: miss[reason]+=1;continue
                        report['feature_paired']+=1
                        if phase=='calibration': fit.add(x,y-pred[ident]);continue
                        if ident not in corrected: continue
                        report['paired']+=1
                        for m,p in (('idw',pred[ident]),('environment',corrected[ident]),('persistence',b)):
                            per[m].add(p,y);overall[m].add(p,y)
                    if phase=='calibration' and report['feature_paired']: fit_origins+=1
                else: counts['missing_target']+=1;report['reason']='目標資料缺漏'
                report['metrics']={m:v.result() for m,v in per.items()};report['missing']=dict(miss);missing.update(miss)
            else: counts['missing_origin']+=1;report['reason']='起算資料缺漏'
            if phase=='validation' and beta is None and not report['reason']: report['reason']='校準資料不足，未產生修正模型'
            elif not report['feature_paired'] and not report['reason']: report['reason']='缺少完整環境特徵或 IDW 預測'
            for key in ('eligible','idw_paired','feature_paired','paired'): counts[key]+=report[key]
            counts['scored_origins']+=int(report['paired']>0)
            series.append(report);processed+=1;progress(len(series),report)
            if cancel.wait(.025): break
        if phase=='calibration' and not cancel.is_set() and processed==len(slots) and fit_origins>=10: beta=fit.fit()
        metrics={m:v.result() for m,v in overall.items()};base=metrics['persistence'];eligible=counts['eligible']
        phases[phase]=dict(total=len(slots),processed=processed,counts=dict(counts),missing=dict(missing),metrics=metrics,all_eligible_baseline=all_base.result(),idw_coverage=counts['idw_paired']/eligible if eligible else None,feature_coverage=counts['feature_paired']/eligible if eligible else None,coverage=counts['paired']/eligible if eligible else None,mae_skill=skill(metrics['environment'],base,'mae'),rmse_skill=skill(metrics['environment'],base,'rmse'),mae_vs_idw=skill(metrics['environment'],metrics['idw'],'mae'))
    meta={k:{**{a:b for a,b in data[k].items() if a!='rows'},'count':len(data[k]['rows'])} for k in ('sources','terrain','weather')}
    return dict(environment_comparison=True,config=config,model=ENV_MODEL,dataset_id=digest,dataset=meta,features=list(ENV_FEATURES),coefficients=beta,ridge=ENV_RIDGE,fit_pairs=fit.n,fit_origins=fit_origins,phases=phases,processed=len(series),cancelled=cancel.is_set(),series=series,retrospective=True)


# V2.0 RC1: prospective-style temporal protocol on a frozen retrospective archive.
# This mode evaluates IDW K only; grid/environment remain separate research modes.
RC_PROTOCOL = 'idw-temporal-60-20-20-v1'
RC_THRESHOLDS = {'min_pairs':100,'min_origins':10,'min_coverage':.8,'min_origin_coverage':.8,'min_mae_skill':.05}


def validate_release_backtest(q):
    values=q.get('diffusivities')
    # Reuse existing candidate/parameter validation, including supported K and max work.
    config=validate_backtest_comparison(q)
    if 50 not in values: raise ValueError('正式候選驗證必須包含現行基準 K=50。')
    slots=list(range(config['start'],config['end']+1,config['stride']*60))
    b1,b2=slots[len(slots)*3//5],slots[len(slots)*4//5]
    h=config['minutes']*60
    parts={'calibration':[t for t in slots if t+h<b1],
           'screening':[t for t in slots if t>=b1 and t+h<b2],
           'test':[t for t in slots if t>=b2]}
    if min(map(len,parts.values()))<RC_THRESHOLDS['min_origins']:
        raise ValueError('校準、篩選及最終測試各須至少 10 個起算時點（跨界排除後）；請增加期間或縮短抽樣間隔。')
    config.pop('comparison',None);config.pop('validation_total',None)
    config.update(release_validation=True,validation_start=b1,test_start=b2,
                  calibration_total=len(parts['calibration']),screening_total=len(parts['screening']),test_total=len(parts['test']),
                  total=sum(map(len,parts.values())),embargoed=len(slots)-sum(map(len,parts.values())))
    return config


class ReleaseArchive:
    """One SQLite read snapshot, small decoded LRU, exact compressed-input hashes."""
    def __init__(self,conn):
        self.conn=conn;self.cache=OrderedDict();self.manifest={}
        self.catalog=self.read_catalog('wot_catalog');self.wind_catalog=self.read_catalog('wind_catalog')

    def read_catalog(self,table):
        rows=list(self.conn.execute('SELECT id,data FROM '+table+' ORDER BY id'))
        self.manifest[table]=hashlib.sha256(json.dumps(rows,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
        return {ident:json.loads(data) for ident,data in rows}

    def block(self,kind,hour):
        key=(kind,hour)
        if key in self.cache:
            self.cache.move_to_end(key);return self.cache[key]
        if kind=='pm': row=self.conn.execute('SELECT payload,fetched,mask FROM history_hours WHERE hour=?',(hour,)).fetchone()
        else: row=self.conn.execute('SELECT samples,fetched,mask FROM wind_hours WHERE hour=?',(hour,)).fetchone()
        value=None
        if row:
            raw,fetched,mask=row; data=json.loads(gzip.decompress(raw))
            value=(data['data'] if kind=='pm' else data,mask)
            self.manifest[f'{kind}:{hour}']={'sha256':hashlib.sha256(raw).hexdigest(),'fetched':fetched,'mask':mask}
        else: self.manifest[f'{kind}:{hour}']=None
        self.cache[key]=value
        while len(self.cache)>6: self.cache.popitem(last=False)
        return value

    def snapshot(self,slot,lat,lon,radius,all_points=False):
        hour=hour_of(slot);index=(slot-hour)//STEP;block=self.block('pm',hour)
        if block is None or not block[1]&(1<<index):return None
        rows=[];points=[];seen=set()
        for ident,encoded in block[0].items():
            key=str(int(ident,16));items=split_slots(encoded)
            if key in seen or index>=len(items):continue
            seen.add(key);pm,flag,pos=decode_item(items[index])
            if pm is None or flag:continue
            info=self.catalog.get(key)
            if pos is None:
                if not info:continue
                pos=(info['lat'],info['lon'])
            y,x=pos;name=info['id'] if info else key
            if all_points:points.append([name,y,x,pm,''])
            if distance_m(lat,lon,y,x)<=radius*1000:
                rows.append({'id':name,'device':key,'hardware_id':key,'lat':y,'lon':x,'pm25':pm,
                             'position_source':'歷史座標' if len(items[index].split(','))==3 else '裝置清單座標'})
        return {'available':True,'slot':slot,'center':{'lat':lat,'lon':lon,'device':'__fixed_region__'},'rows':rows,'map_points':points}

    def wind(self,slot):
        hour=hour_of(slot);index=(slot-hour)//WIND_STEP;block=self.block('wind',hour);points=[]
        if block and block[1]&(1<<index):
            for ident,values in block[0].items():
                v=values[index];station=self.wind_catalog.get(ident)
                if v is None or not station:continue
                speed,direction=v
                points.append({'id':ident,'name':station['id'],'lat':station['lat'],'lon':station['lon'],'speed':speed,'direction':direction,'calm':speed<.3})
        return {'slot':slot,'wind_slot':hour+index*WIND_STEP,'available':bool(points),'points':points}


def release_gate(phase,selected_k,improvement=True):
    t=RC_THRESHOLDS;c=phase['counts'];base=phase['baseline']
    selected=next((m for m in phase['models'] if m['k']==selected_k),None)
    default=next((m for m in phase['models'] if m['k']==50),None)
    checks={'completed':phase['processed']==phase['total'], 'pairs':c.get('paired',0)>=t['min_pairs'],
            'origins':c.get('scored_origins',0)>=t['min_origins'],
            'coverage':phase['coverage'] is not None and phase['coverage']>=t['min_coverage'],
            'origin_coverage':c.get('scored_origins',0)/max(1,phase['total'])>=t['min_origin_coverage'],
            'selected_present':selected is not None and selected['metrics']['n']>0}
    if improvement:
        m=selected['metrics'] if selected else {};d=default['metrics'] if default else {}
        checks.update(persistence_mae=bool(base['mae'] and m.get('mae') is not None and m['mae']<=base['mae']*(1-t['min_mae_skill'])),
                      persistence_rmse=bool(base['rmse'] is not None and m.get('rmse') is not None and m['rmse']<=base['rmse']),
                      default_mae=bool(d.get('mae') is not None and m.get('mae') is not None and m['mae']<=d['mae']),
                      default_rmse=bool(d.get('rmse') is not None and m.get('rmse') is not None and m['rmse']<=d['rmse']))
    return {'passed':all(checks.values()),'checks':checks}


def run_release_backtest(config,cancel,progress):
    lat,lon,r,h=(config[x] for x in ('lat','lon','radius','minutes'));b1,b2=config['validation_start'],config['test_start']
    slots=list(range(config['start'],config['end']+1,config['stride']*60));parts={'calibration':[t for t in slots if t+h*60<b1], 'screening':[t for t in slots if t>=b1 and t+h*60<b2], 'test':[t for t in slots if t>=b2]}
    series=[];phases={};gates={};selected=None;decision='insufficient';started=int(time.time())
    with closing(db()) as conn:
        conn.execute('PRAGMA query_only=ON');conn.execute('BEGIN');archive=ReleaseArchive(conn)
        for phase,times in parts.items():
            if cancel.is_set():break
            ks=config['diffusivities'] if phase=='calibration' else sorted({selected,50})
            metrics={k:ErrorMetrics() for k in ks};baseline=ErrorMetrics();all_base=ErrorMetrics();counts=Counter();own=Counter();processed=0
            # Holdout only sees locked selected K, fixed K=50 and persistence.
            for slot in times:
                if cancel.is_set():break
                report={'phase':phase,'slot':slot,'target_slot':slot+h*60,'eligible':0,'paired':0,'reason':'','models':[],'baseline_mae':None}
                origin=archive.snapshot(slot,lat,lon,r,True);predictions={k:{} for k in ks};reasons={};per={k:ErrorMetrics() for k in ks};per_base=ErrorMetrics();per_own=Counter()
                if not origin or not origin['rows']:
                    counts['missing_origin']+=1;report['reason']='起算資料缺漏'
                else:
                    wind=archive.wind(slot)
                    if not wind['available']:counts['missing_wind']+=1;report['reason']='風標缺漏'
                    else:
                        for k in ks:
                            while not cancel.is_set():
                                if FORECAST_LOCK.acquire(timeout=.1):break
                            else:break
                            try:
                                if cancel.is_set():break
                                try:
                                    result=forecast_model(origin,wind,h,k)
                                    predictions[k]={p['hardware_id']:p['pm25'] for p in result['points'] if math.isfinite(p['pm25'])}
                                    if not predictions[k]:reasons[k]='模型空間支持不足'
                                except ValueError as exc:reasons[k]=str(exc)
                            finally:FORECAST_LOCK.release()
                            if cancel.wait(.01):break
                    if cancel.is_set():break
                    target=archive.snapshot(slot+h*60,lat,lon,r)
                    if not target or not target['rows']:
                        counts['missing_target']+=1;report['reason']+=('；' if report['reason'] else '')+'目標資料缺漏'
                    else:
                        actual={p['hardware_id']:p for p in target['rows']}
                        for row in origin['rows']:
                            ident=row['hardware_id'];future=actual.get(ident)
                            if future is None:continue
                            if distance_m(row['lat'],row['lon'],future['lat'],future['lon'])>100:counts['moved_pairs']+=1;continue
                            y,b=future['pm25'],row['pm25'];report['eligible']+=1;all_base.add(b,y)
                            for k in ks:
                                if ident in predictions[k]:own[k]+=1;per_own[k]+=1
                            if not all(ident in predictions[k] for k in ks):continue
                            report['paired']+=1;baseline.add(b,y);per_base.add(b,y)
                            for k in ks:metrics[k].add(predictions[k][ident],y);per[k].add(predictions[k][ident],y)
                            if row['position_source']!='歷史座標' or future['position_source']!='歷史座標':counts['catalog_pairs']+=1
                        if not report['paired'] and not report['reason']:report['reason']='無共同配對'
                report['baseline_mae']=per_base.result()['mae'];report['models']=[{'k':k,'metrics':per[k].result(),'own_paired':per_own[k],'reason':reasons.get(k,'')} for k in ks]
                counts['eligible']+=report['eligible'];counts['paired']+=report['paired'];counts['scored_origins']+=int(report['paired']>0)
                processed+=1;series.append(report);progress(len(series),report)
                if cancel.wait(.025):break
            b=baseline.result();eligible=counts['eligible'];models=[]
            for k in ks:
                m=metrics[k].result();models.append({'k':k,'metrics':m,'own_paired':own[k],'own_coverage':own[k]/eligible if eligible else None,
                     'mae_skill':1-m['mae']/b['mae'] if m['mae'] is not None and b['mae'] else None,'rmse_skill':1-m['rmse']/b['rmse'] if m['rmse'] is not None and b['rmse'] else None})
            p={'processed':processed,'total':len(times),'counts':dict(counts),'coverage':counts['paired']/eligible if eligible else None,'baseline':b,'all_eligible_baseline':all_base.result(),'models':models};phases[phase]=p
            if cancel.is_set():break
            if phase=='calibration' and b['n']:
                selected=min(models,key=lambda m:(m['metrics']['mae'],m['k']!=50,m['k']))['k']
            gates[phase]=release_gate(p,selected,phase!='calibration')
            if not gates[phase]['passed']:
                decision='rejected' if phase!='calibration' and all(gates[phase]['checks'][k] for k in ('completed','pairs','origins','coverage','origin_coverage','selected_present')) else 'insufficient'
                break
            if phase=='test':decision='retrospective_pass'
        manifest=archive.manifest
        conn.rollback()
    if cancel.is_set():decision='cancelled'
    manifest_sha=hashlib.sha256(json.dumps(manifest,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    return {'release_validation':True,'protocol':RC_PROTOCOL,'model':FORECAST_MODEL,'config':config,'processed':len(series),'cancelled':cancel.is_set(),
            'selected_k':selected,'decision':decision,'thresholds':dict(RC_THRESHOLDS),'gates':gates,'phases':phases,'series':series,
            'manifest':manifest,'manifest_sha256':manifest_sha,'started':started,'retrospective':True}


# V2.0 RC3: fit on calibration, select on screening, lock before holdout.
UNIFIED_PROTOCOL = 'multi-model-temporal-60-20-20-v1'


def validate_unified_backtest(q):
    config=validate_release_backtest(q)
    config.pop('release_validation',None)
    grid=q.get('include_grid') is True; env=q.get('include_environment') is True
    if grid and q.get('grid_assumption') is not True: raise ValueError('須確認網格風場假設。')
    if q.get('grid_download'): raise ValueError('統一驗收只讀已封存網格；請先使用獨立網格回測下載。')
    if env:
        if q.get('environment_assumption') is not True: raise ValueError('須確認環境資料假設。')
        if ('environment_data' in q)==('environment_dataset_id' in q): raise ValueError('須擇一提供環境資料或 SHA-256。')
        _,digest=environment_archive(q.get('environment_data'),q.get('environment_dataset_id'))
        config['environment_dataset_id']=digest
    config.update(unified_validation=True,include_grid=grid,include_environment=env)
    return config


class UnifiedArchive(ReleaseArchive):
    def __init__(self,conn):
        super().__init__(conn)
        self.grid_exists=bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wind_grid_hours'").fetchone())
        self.grid_cache=OrderedDict()

    def grid(self,slot):
        t=grid_time(slot)
        if t in self.grid_cache:
            self.grid_cache.move_to_end(t);return self.grid_cache[t]
        row=self.conn.execute('SELECT payload,fetched FROM wind_grid_hours WHERE slot=?',(t,)).fetchone() if self.grid_exists else None
        key=f'grid:{t}';value=None
        if row:
            raw,fetched=row;self.manifest[key]={'sha256':hashlib.sha256(raw).hexdigest(),'fetched':fetched}
            try: value=WindGrid(json.loads(gzip.decompress(raw)),t)
            except (ValueError,TypeError,KeyError,OverflowError,OSError,EOFError) as exc: self.manifest[key]['error']=str(exc)
        else: self.manifest[key]=None
        self.grid_cache[t]=value
        while len(self.grid_cache)>2:self.grid_cache.popitem(last=False)
        return value

    def environment(self,digest):
        row=self.conn.execute('SELECT payload,imported FROM environment_datasets WHERE sha256=?',(digest,)).fetchone()
        if not row:raise ValueError('快照中找不到環境資料集。')
        data,raw,actual=validate_environment_data(json.loads(gzip.decompress(row[0])))
        if actual!=digest:raise ValueError('環境資料集雜湊不一致。')
        self.manifest['environment:'+digest]={'sha256':actual,'fetched':row[1]}
        return data


def unified_gate(phase,selected,improvement):
    # Reuse the existing engineering thresholds without changing RC1.
    aliases={m['id']:(50 if m['id']=='idw:50' else m['id']) for m in phase['models']}
    adapted={**phase,'models':[{**m,'k':aliases[m['id']]} for m in phase['models']]}
    return release_gate(adapted,aliases.get(selected),improvement)


def run_unified_backtest(config,cancel,progress,audit_conn=None):
    lat,lon,r,h=(config[x] for x in ('lat','lon','radius','minutes'));b1,b2=config['validation_start'],config['test_start']
    slots=list(range(config['start'],config['end']+1,config['stride']*60))
    parts={'calibration':[t for t in slots if t+h*60<b1],'screening':[t for t in slots if t>=b1 and t+h*60<b2],'test':[t for t in slots if t>=b2]}
    candidates=[f'idw:{int(k)}' for k in config['diffusivities']]
    if config['include_grid']:candidates.append('grid:50')
    if config['include_environment']:candidates.append('environment:50')
    selected=None;decision='insufficient';series=[];phases={};gates={};fit=EnvironmentalRidge();fit_origins=0;beta=None;started=int(time.time())
    with (closing(db()) if audit_conn is None else nullcontext(audit_conn)) as conn:
        if audit_conn is None:conn.execute('PRAGMA query_only=ON');conn.execute('BEGIN')
        archive=UnifiedArchive(conn)
        inputs=EnvironmentInputs(archive.environment(config['environment_dataset_id']),lat,lon) if config['include_environment'] else None
        for phase,times in parts.items():
            if cancel.is_set():break
            # Calibration metrics describe IDW50 on training support, never fitted in-sample scores.
            ids=['idw:50'] if phase=='calibration' else candidates if phase=='screening' else list(dict.fromkeys([selected,'idw:50']))
            metrics={m:ErrorMetrics() for m in ids};baseline=ErrorMetrics();all_base=ErrorMetrics();counts=Counter();own=Counter();missing=Counter();processed=0
            for slot in times:
                if cancel.is_set():break
                report=dict(phase=phase,slot=slot,target_slot=slot+h*60,eligible=0,paired=0,reason='',models=[],baseline_mae=None,missing={})
                origin=archive.snapshot(slot,lat,lon,r,True);pred={m:{} for m in ids};reasons={};per={m:ErrorMetrics() for m in ids};per_base=ErrorMetrics();per_own=Counter();miss=Counter();features={}
                if not origin or not origin['rows']:
                    counts['missing_origin']+=1;report['reason']='起算資料缺漏'
                else:
                    wind=archive.wind(slot)
                    if not wind['available']:counts['missing_wind']+=1
                    physical=[m for m in ids if not m.startswith('environment:')]
                    for m in physical:
                        source=wind
                        if m.startswith('grid:'):
                            grid=archive.grid(slot);source={'available':grid is not None,'slot':slot,'wind_slot':grid_time(slot),'grid':grid}
                        if not source['available']:reasons[m]='風場缺漏';continue
                        while not cancel.is_set():
                            if FORECAST_LOCK.acquire(timeout=.1):break
                        else:break
                        try:
                            if cancel.is_set():break
                            try:
                                result=forecast_model(origin,source,h,int(m.split(':')[1]));pred[m]={p['hardware_id']:p['pm25'] for p in result['points'] if math.isfinite(p['pm25'])}
                                if not pred[m]:reasons[m]='空間支持不足'
                            except ValueError as exc:reasons[m]=str(exc)
                        finally:FORECAST_LOCK.release()
                    if cancel.is_set():break
                    if inputs is not None and (phase=='calibration' or 'environment:50' in ids):
                        inputs.at(slot)
                        for p in origin['rows']:
                            ident=p['hardware_id']
                            if ident in pred['idw:50']:
                                x,why=inputs.features(p['lat'],p['lon']);features[ident]=(x,why)
                                if phase!='calibration' and x is not None and beta is not None:
                                    value=max(0.,pred['idw:50'][ident]+sum(a*b for a,b in zip(x,beta)))
                                    if math.isfinite(value):pred['environment:50'][ident]=value
                        if phase!='calibration' and not pred['environment:50']:reasons['environment:50']='環境特徵或校準不足'
                    # All held-out predictions are complete before target is read.
                    target=archive.snapshot(slot+h*60,lat,lon,r)
                    if not target or not target['rows']:
                        counts['missing_target']+=1;report['reason']='目標資料缺漏'
                    else:
                        actual={p['hardware_id']:p for p in target['rows']};trained=0
                        for p in origin['rows']:
                            ident=p['hardware_id'];future=actual.get(ident)
                            if future is None:continue
                            if distance_m(p['lat'],p['lon'],future['lat'],future['lon'])>100:counts['moved_pairs']+=1;continue
                            y,b=future['pm25'],p['pm25'];report['eligible']+=1;all_base.add(b,y)
                            for m in ids:
                                if ident in pred[m]:own[m]+=1;per_own[m]+=1
                            if ident in features and features[ident][0] is None:miss[features[ident][1]]+=1
                            if not all(ident in pred[m] for m in ids):continue
                            if phase=='calibration' and inputs is not None:
                                x,_=features[ident]
                                if x is None:continue
                                fit.add(x,y-pred['idw:50'][ident]);trained+=1
                            report['paired']+=1;baseline.add(b,y);per_base.add(b,y)
                            for m in ids:metrics[m].add(pred[m][ident],y);per[m].add(pred[m][ident],y)
                            if p['position_source']!='歷史座標' or future['position_source']!='歷史座標':counts['catalog_pairs']+=1
                        fit_origins+=int(trained>0)
                        if not report['paired']:report['reason']='無共同配對'
                report['baseline_mae']=per_base.result()['mae'];report['missing']=dict(miss);missing.update(miss)
                report['models']=[dict(id=m,metrics=per[m].result(),own_paired=per_own[m],reason=reasons.get(m,'')) for m in ids]
                counts['eligible']+=report['eligible'];counts['paired']+=report['paired'];counts['scored_origins']+=int(report['paired']>0)
                processed+=1;series.append(report);progress(len(series),report)
                if cancel.wait(.025):break
            b=baseline.result();eligible=counts['eligible'];models=[]
            for m in ids:
                v=metrics[m].result();models.append(dict(id=m,metrics=v,own_paired=own[m],own_coverage=own[m]/eligible if eligible else None,mae_skill=1-v['mae']/b['mae'] if v['mae'] is not None and b['mae'] else None,rmse_skill=1-v['rmse']/b['rmse'] if v['rmse'] is not None and b['rmse'] else None))
            p=dict(processed=processed,total=len(times),counts=dict(counts),coverage=counts['paired']/eligible if eligible else None,baseline=b,all_eligible_baseline=all_base.result(),models=models,missing=dict(missing));phases[phase]=p
            if cancel.is_set():break
            if phase=='calibration':
                g=unified_gate(p,'idw:50',False)
                if inputs is not None:
                    beta=fit.fit() if fit_origins>=RC_THRESHOLDS['min_origins'] and g['passed'] else None
                    g['checks']['environment_fit']=beta is not None;g['passed']=all(g['checks'].values())
            elif phase=='screening':
                if b['n']:selected=min(models,key=lambda m:(m['metrics']['mae'],m['id']!='idw:50',m['id']))['id']
                g=unified_gate(p,selected,True)
            else:g=unified_gate(p,selected,True)
            gates[phase]=g
            if not g['passed']:
                decision='rejected' if phase!='calibration' and all(g['checks'][k] for k in ('completed','pairs','origins','coverage','origin_coverage','selected_present')) else 'insufficient'
                break
            if phase=='test':decision='retrospective_pass'
        manifest=archive.manifest
        if audit_conn is None:conn.rollback()
    if cancel.is_set():decision='cancelled'
    manifest_sha=hashlib.sha256(json.dumps(manifest,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    return dict(unified_validation=True,protocol=UNIFIED_PROTOCOL,config=config,model='multi-model',processed=len(series),cancelled=cancel.is_set(),selected_model=selected,decision=decision,thresholds=dict(RC_THRESHOLDS),gates=gates,phases=phases,series=series,manifest=manifest,manifest_sha256=manifest_sha,started=started,retrospective=True,candidates=candidates,features=list(ENV_FEATURES) if config['include_environment'] else [],coefficients=beta,fit_pairs=fit.n,fit_origins=fit_origins,ridge=ENV_RIDGE)


# V2.0 RC4: local model registry and immutable prospective prediction ledger.
# A retrospective pass is an experimental deployment gate, not scientific certification.
RC4_CODE_SHA = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def init_model_registry():
    with closing(db()) as conn, conn:
        conn.executescript('''CREATE TABLE IF NOT EXISTS model_validation_runs (
            id TEXT PRIMARY KEY, saved INTEGER NOT NULL, code_sha TEXT NOT NULL,
            result_sha TEXT NOT NULL, payload BLOB NOT NULL, fresh_test INTEGER NOT NULL,
            test_start INTEGER, test_end INTEGER, exposed_start INTEGER, exposed_end INTEGER);
        CREATE TABLE IF NOT EXISTS model_deployment_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, changed INTEGER NOT NULL,
            run_id TEXT, previous_id TEXT, action TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS model_deployment_state (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), run_id TEXT);
        INSERT OR IGNORE INTO model_deployment_state VALUES(1,NULL);
        CREATE TABLE IF NOT EXISTS model_prediction_ledger (
            run_id TEXT NOT NULL, slot INTEGER NOT NULL, target INTEGER NOT NULL,
            issued INTEGER NOT NULL, prediction BLOB NOT NULL, prediction_sha TEXT NOT NULL,
            scored INTEGER, score BLOB, PRIMARY KEY(run_id,slot));''')


def registry_json(value):
    return json.dumps(value,ensure_ascii=False,allow_nan=False,sort_keys=True,separators=(',',':')).encode()


def save_model_validation(ident,result):
    if not result.get('unified_validation'): return
    init_model_registry()
    raw=registry_json(result);digest=hashlib.sha256(raw).hexdigest();cfg=result['config']
    series=result['series'];test=[x for x in series if x['phase']=='test']
    ts=min((x['slot'] for x in test),default=None);te=max((x['target_slot'] for x in test),default=None)
    es=min((x['slot'] for x in series),default=None);ee=max((x['target_slot'] for x in series),default=None)
    if result.get('protocol')==RC10_PROTOCOL:
        es=min(es,*(v['config']['start'] for v in result['source_fits'].values()))
    with closing(db()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        # Conservative across regions and candidate types: a previously exposed time interval
        # is not considered a fresh holdout even if its samples or parameters differ.
        overlap=ts is not None and conn.execute('SELECT 1 FROM model_validation_runs WHERE exposed_start<=? AND exposed_end>=? LIMIT 1',(te,ts)).fetchone() is not None
        conn.execute('INSERT INTO model_validation_runs VALUES(?,?,?,?,?,?,?,?,?,?)',
            (ident,int(time.time()),RC4_CODE_SHA,digest,gzip.compress(raw),int(bool(test) and not overlap),ts,te,es,ee))


def registry_read(conn,ident):
    row=conn.execute('SELECT saved,code_sha,result_sha,payload,fresh_test FROM model_validation_runs WHERE id=?',(ident,)).fetchone()
    if not row:raise ValueError('找不到永久驗收紀錄。')
    saved,code,digest,payload,fresh=row;raw=gzip.decompress(payload)
    if hashlib.sha256(raw).hexdigest()!=digest:raise ValueError('驗收紀錄雜湊不符。')
    return json.loads(raw),dict(id=ident,saved=saved,code_sha=code,result_sha=digest,fresh_test=bool(fresh))


def registry_eligible(result,meta):
    if meta['code_sha']!=RC4_CODE_SHA:return False,'程式版本不同，須重新驗收。'
    if not meta['fresh_test']:return False,'最終測試期間缺少或與本登錄簿既有暴露期間重疊。'
    if result.get('protocol')==RC10_PROTOCOL:return rc10_eligible(result)
    if result.get('cancelled') or result.get('decision')!='retrospective_pass' or result.get('protocol')!=UNIFIED_PROTOCOL:return False,'未通過統一回溯驗收。'
    selected=result.get('selected_model');cfg=result['config']
    if selected not in result.get('candidates',[]) or selected not in [*(f'idw:{k}' for k in FORECAST_DIFFUSIVITIES),'grid:50','environment:50']:return False,'候選模型不支援。'
    if not all(result.get('gates',{}).get(p,{}).get('passed') for p in ('calibration','screening','test')) or result.get('processed')!=cfg['total']:return False,'驗收階段未完成。'
    if hashlib.sha256(json.dumps(result['manifest'],sort_keys=True,separators=(',',':')).encode()).hexdigest()!=result['manifest_sha256']:return False,'資料清單雜湊不符。'
    if selected=='environment:50' and (not cfg.get('environment_dataset_id') or result.get('features')!=list(ENV_FEATURES) or len(result.get('coefficients') or [])!=len(ENV_FEATURES) or not all(map(math.isfinite,result['coefficients']))):return False,'環境係數不完整。'
    return True,''


def registry_summary():
    init_model_registry()
    with closing(db()) as conn:
        conn.execute('BEGIN')
        active=conn.execute('SELECT run_id FROM model_deployment_state WHERE singleton=1').fetchone()[0]
        rows=[]
        for (ident,) in conn.execute('SELECT id FROM model_validation_runs ORDER BY saved DESC,rowid DESC LIMIT 100'):
            r,m=registry_read(conn,ident);ok,why=registry_eligible(r,m);c=r['config']
            rows.append({**m,'selected_model':r.get('selected_model'),'decision':r['decision'],'eligible':ok,'reason':why,'scope':{k:c[k] for k in ('lat','lon','radius','minutes','start','end')},'test':r['phases'].get('test')})
        events=[dict(seq=s,changed=t,run_id=i,previous_id=p,action=a) for s,t,i,p,a in conn.execute('SELECT seq,changed,run_id,previous_id,action FROM model_deployment_events ORDER BY seq DESC LIMIT 30')]
        stats=[dict(run_id=i,total=n,scored=s) for i,n,s in conn.execute('SELECT run_id,COUNT(*),COUNT(scored) FROM model_prediction_ledger GROUP BY run_id')]
        return dict(active=active,runs=rows,events=events,ledger=stats)


def registry_change(q):
    action=q.get('action');ident=q.get('id');init_model_registry()
    with closing(db()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        previous=conn.execute('SELECT run_id FROM model_deployment_state WHERE singleton=1').fetchone()[0]
        if action=='reset':ident=None
        elif action=='rollback':
            row=conn.execute('SELECT previous_id FROM model_deployment_events ORDER BY seq DESC LIMIT 1').fetchone()
            if not row:raise ValueError('沒有可回復的部署紀錄。')
            ident=row[0]
        elif action!='deploy':raise ValueError('未知部署操作。')
        elif not isinstance(ident,str) or not ident:raise ValueError('須指定驗收紀錄。')
        if ident is not None:
            if q.get('confirm') is not True:raise ValueError('須確認真實資料來源及實驗性部署限制。')
            r,m=registry_read(conn,ident);ok,why=registry_eligible(r,m)
            if not ok:raise ValueError(why)
        if previous!=ident:
            conn.execute('UPDATE model_deployment_state SET run_id=? WHERE singleton=1',(ident,))
            conn.execute('INSERT INTO model_deployment_events(changed,run_id,previous_id,action) VALUES(?,?,?,?)',(int(time.time()),ident,previous,action))
    return {'active':ident}


def deployed_forecast(slot,center,radius,minutes,assumption,scheduled_id=None):
    if assumption!='from_mps':raise ValueError('須確認暫定風場假設。')
    init_model_registry()
    if not FORECAST_LOCK.acquire(blocking=False):raise ValueError('已有預測運算進行中，請稍後再試。')
    try:
        with closing(db()) as conn:
            conn.execute('BEGIN')
            ident=conn.execute('SELECT run_id FROM model_deployment_state WHERE singleton=1').fetchone()[0]
            if not ident:raise ValueError('沒有已部署候選；請取消使用部署模型或先部署。')
            r,m=registry_read(conn,ident);ok,why=registry_eligible(r,m)
            if not ok:raise ValueError(why)
            cfg=r['config'];model=r['selected_model'];lat,lon=cfg['lat'],cfg['lon']
            if radius!=cfg['radius'] or minutes!=cfg['minutes']:raise ValueError('部署候選只適用於驗收半徑及預測長度。')
            if scheduled_id is not None:
                if ident!=scheduled_id or not slot<=expected_slot() or time.time()>=slot+minutes*60:raise ValueError('排程部署版本或時間已改變。')
                if conn.execute('SELECT 1 FROM model_prediction_ledger WHERE run_id=? AND slot=?',(ident,slot)).fetchone():return {'ledger_recorded':False,'predicted_count':0}
                c={'lat':lat,'lon':lon,'device':'__fixed_region__'}
            else:
                live=history_search(slot,center,radius)
                if not live.get('available'):raise ValueError('缺少起算資料。')
                c=live['center']
            if distance_m(lat,lon,c['lat'],c['lon'])>1:raise ValueError('目前中心與驗收中心不符（容差 1 m）。')
            if slot<=cfg['end']+cfg['minutes']*60:raise ValueError('部署模型只適用於驗收期間之後的起算時點。')
            if model=='hybrid:50':
                d,archive,origin=rc10_deployed_result(conn,r,slot,c)
            else:
                archive=UnifiedArchive(conn);origin=archive.snapshot(slot,lat,lon,radius,True)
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
        with closing(db()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            if conn.execute('SELECT run_id FROM model_deployment_state WHERE singleton=1').fetchone()[0]!=ident:raise ValueError('部署版本更新中，請稍後再試。')
            issued=int(time.time())
            if (model=='hybrid:50' or scheduled_id is not None) and not slot<=issued<d['target_slot']:raise ValueError('融合模型只可在目標時間到達前發出。')
            if issued<d['target_slot']:
                cur=conn.execute('INSERT OR IGNORE INTO model_prediction_ledger(run_id,slot,target,issued,prediction,prediction_sha) VALUES(?,?,?,?,?,?)',(ident,slot,d['target_slot'],issued,gzip.compress(payload),hashlib.sha256(payload).hexdigest()))
                d['ledger_recorded']=cur.rowcount==1
                if (model=='hybrid:50' or scheduled_id is not None) and time.time()>=d['target_slot']:raise ValueError('融合封存完成前目標已到達；取消此次寫入。')
            else:d['ledger_recorded']=False
        return d
    finally:FORECAST_LOCK.release()


def registry_score(q):
    ident=q.get('id');after=int(q.get('after',-1));init_model_registry();scored=0;waiting=0
    if not isinstance(ident,str) or not ident:raise ValueError('須指定驗收紀錄。')
    with closing(db()) as conn,conn:
        conn.execute('BEGIN IMMEDIATE');r,m=registry_read(conn,ident);cfg=r['config'];archive=ReleaseArchive(conn)
        rows=list(conn.execute('SELECT slot,target,prediction,prediction_sha FROM model_prediction_ledger WHERE run_id=? AND scored IS NULL AND target<=? AND slot>? ORDER BY slot LIMIT 20',(ident,expected_slot(),after)))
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
            conn.execute('UPDATE model_prediction_ledger SET scored=?,score=? WHERE run_id=? AND slot=? AND scored IS NULL',(int(time.time()),gzip.compress(registry_json(result)),ident,slot));scored+=1
        reports=[]
        totals=dict(eligible=0,n=0,model_abs=0.,model_sq=0.,base_abs=0.,base_sq=0.,origins=0)
        for (blob,) in conn.execute('SELECT score FROM model_prediction_ledger WHERE run_id=? AND scored IS NOT NULL',(ident,)):
            v=json.loads(gzip.decompress(blob));n=v['model']['n'];totals['eligible']+=v['eligible'];totals['n']+=n;totals['origins']+=1
            if n:
                totals['model_abs']+=n*v['model']['mae'];totals['model_sq']+=n*v['model']['rmse']**2;totals['base_abs']+=n*v['baseline']['mae'];totals['base_sq']+=n*v['baseline']['rmse']**2
        n=totals['n'];summary=dict(origins=totals['origins'],eligible=totals['eligible'],paired=n,coverage=n/totals['eligible'] if totals['eligible'] else None,model_mae=totals['model_abs']/n if n else None,baseline_mae=totals['base_abs']/n if n else None,model_rmse=math.sqrt(totals['model_sq']/n) if n else None,baseline_rmse=math.sqrt(totals['base_sq']/n) if n else None)
        for slot,target,issued,done,blob in conn.execute('SELECT slot,target,issued,scored,score FROM model_prediction_ledger WHERE run_id=? ORDER BY slot DESC LIMIT 100',(ident,)):
            reports.append(dict(slot=slot,target=target,issued=issued,scored=done,score=json.loads(gzip.decompress(blob)) if blob else None))
    return dict(scored=scored,waiting=waiting,reports=reports,summary=summary,next_after=rows[-1][0] if len(rows)==20 else None)



# V2.0 RC5: optional CWA observation collection and independent ledger diagnostics.
CWA_WEATHER_URL = 'https://opendata.cwa.gov.tw/api/v1/rest/datastore/O-A0001-001'
# Public data.gov.tw resource URL, not a personal credential. Availability is not guaranteed.
CWA_PUBLIC_AUTH = 'rdec-key-123-45678-011121314'
WEATHER_STATUS = {'enabled':False,'last_attempt':None,'last_success':None,'error':''}
WEATHER_LOCK = threading.Lock()


def init_weather_archive():
    with closing(db()) as c,c:
        c.executescript('''CREATE TABLE IF NOT EXISTS weather_live_payloads (
            sha256 TEXT PRIMARY KEY, fetched INTEGER NOT NULL, payload BLOB NOT NULL);
        CREATE TABLE IF NOT EXISTS weather_live_observations (
            id TEXT NOT NULL, observed INTEGER NOT NULL, available INTEGER NOT NULL,
            lat REAL NOT NULL, lon REAL NOT NULL, temperature REAL NOT NULL,
            humidity REAL NOT NULL, daily_rain REAL NOT NULL, payload_sha TEXT NOT NULL,
            PRIMARY KEY(id,observed));
        CREATE INDEX IF NOT EXISTS weather_live_observed ON weather_live_observations(observed);''')


def weather_live_parse(payload,fetched):
    if not isinstance(payload,dict) or str(payload.get('success')).lower()!='true':
        raise ValueError('CWA 未回傳成功的觀測資料。')
    stations=payload.get('records',{}).get('Station')
    if not isinstance(stations,list) or not stations or len(stations)>10000:
        raise ValueError('CWA Station 陣列不存在或筆數異常。')
    rows=[];seen=set();skipped=0
    for r in stations:
        try:
            ident=env_text(r.get('StationId',r.get('StationID')))
            observed=env_time(r['ObsTime']['DateTime'])
            if observed>fetched or observed%3600 or fetched-observed>86400:raise ValueError('觀測時間異常')
            coords=[x for x in r['GeoInfo']['Coordinates'] if str(x.get('CoordinateName','')).upper().replace(' ','') in ('WGS84','WGS-84') and str(x.get('CoordinateFormat','')).lower().replace(' ','') in ('decimal','decimaldegree','decimaldegrees')]
            if len(coords)!=1:raise ValueError('缺少明確 WGS84 十進位座標')
            lat=env_num(float(coords[0]['StationLatitude']),-90,90);lon=env_num(float(coords[0]['StationLongitude']),-180,180)
            w=r['WeatherElement'];t=env_num(float(w['AirTemperature']),-80,70);h=env_num(float(w['RelativeHumidity']),0,100)
            # Now.Precipitation is DAILY cumulative precipitation, not 1-hour rainfall.
            rain=env_num(float(w['Now']['Precipitation']),0,3000)
        except (ValueError,TypeError,KeyError,AttributeError,OverflowError):skipped+=1;continue
        key=(ident,observed)
        if key in seen:raise ValueError('CWA 回應內有重複測站／時點。')
        seen.add(key);rows.append((ident,observed,fetched,lat,lon,t,h,rain))
    if not rows:raise ValueError('CWA 無符合嚴格格式及有效值條件的觀測。')
    return rows,skipped


def weather_live_store(raw,fetched):
    if not isinstance(raw,bytes) or not 0<len(raw)<=MAX_BYTES:raise ValueError('氣象原始回應容量異常。')
    rows,skipped=weather_live_parse(json.loads(raw.decode('utf-8-sig')),fetched)
    digest=hashlib.sha256(raw).hexdigest();init_weather_archive()
    with closing(db()) as c,c:
        c.execute('INSERT OR IGNORE INTO weather_live_payloads VALUES (?,?,?)',(digest,fetched,gzip.compress(raw)))
        cur=c.executemany('INSERT OR IGNORE INTO weather_live_observations VALUES (?,?,?,?,?,?,?,?,?)',[(*r,digest) for r in rows])
        return dict(valid=len(rows),skipped=skipped,inserted=cur.rowcount,sha256=digest)


def weather_live_fetch():
    # Credentials stay in environment variables; never emit the URL or an exception containing it.
    token=os.environ.get('CWA_API_KEY') or CWA_PUBLIC_AUTH
    url=CWA_WEATHER_URL+'?'+urlencode({'Authorization':token,'format':'JSON'})
    req=urllib.request.Request(url,headers={'Accept':'application/json','User-Agent':'AirQualityMonitor/2.0-RC5'})
    with urllib.request.urlopen(req,timeout=25) as response:raw=response.read(MAX_BYTES+1)
    return weather_live_store(raw,int(math.ceil(time.time())))


def weather_live_worker(stop):
    while not stop.is_set():
        if not rc12_background_allowed('weather'):
            stop.wait(30);continue
        with WEATHER_LOCK:WEATHER_STATUS.update(last_attempt=int(time.time()))
        try:
            result=weather_live_fetch()
            with WEATHER_LOCK:WEATHER_STATUS.update(last_success=int(time.time()),error='',**result)
        except Exception as exc:
            # Deliberately do not expose URLs/authorization strings in logs or browser.
            with WEATHER_LOCK:WEATHER_STATUS.update(error='氣象擷取失敗：'+type(exc).__name__+'；請核對官方授權及回應格式。')
        stop.wait(600)


def weather_live_status():
    init_weather_archive()
    with WEATHER_LOCK:out=dict(WEATHER_STATUS)
    with closing(db()) as c:
        n,first,last=c.execute('SELECT COUNT(*),MIN(observed),MAX(observed) FROM weather_live_observations').fetchone()
        out.update(observations=n,first=first,last=last,payloads=c.execute('SELECT COUNT(*) FROM weather_live_payloads').fetchone()[0])
    return out


def weather_live_rows(start,end,bbox):
    # A one-hour difference is allowed only within the same civil day, after 01:00.
    # Midnight/reset ambiguity, missing previous values, counter decreases and moved stations are excluded.
    init_weather_archive();out=[];w,s,e,n=bbox;previous={}
    with closing(db()) as c:
        for ident,observed,available,lat,lon,t,h,rain,sha in c.execute('SELECT id,observed,available,lat,lon,temperature,humidity,daily_rain,payload_sha FROM weather_live_observations WHERE observed BETWEEN ? AND ? AND lon BETWEEN ? AND ? AND lat BETWEEN ? AND ? ORDER BY observed,id',(start-3600,end,w,e,s,n)):
            p=previous.get(ident);previous[ident]=(observed,available,lat,lon,rain,sha)
            if observed<start or datetime.fromtimestamp(observed,TAIPEI).hour<2 or p is None or observed-p[0]!=3600 or distance_m(lat,lon,p[2],p[3])>1 or rain<p[4]:continue
            delta=rain-p[4];available=max(available,p[1])
            if delta>1000 or available-observed>3600:continue
            out.append(dict(id='CWA:'+ident,lat=lat,lon=lon,observed_at=observed,available_at=available,temperature_c=t,humidity_pct=h,rain_1h_mm=delta))
            if len(out)>100000:raise ValueError('氣象輸出超過 100,000 筆，請縮小期間。')
    return out


def weather_live_export(base_id,start,end,output,do_import=False):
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


def reliability_metrics(days):
    n=sum(d[2] for d in days);eligible=sum(d[1] for d in days);a=sum(d[3] for d in days);b=sum(d[4] for d in days)
    return dict(origins=sum(d[0] for d in days),eligible=eligible,paired=n,coverage=n/eligible if eligible else None,model_mae=a/n if n else None,baseline_mae=b/n if n else None,mae_delta=(a-b)/n if n else None,mae_skill=1-a/b if b>0 else None)


def reliability_bootstrap(days,block,repeats=2000):
    import random
    # Moving contiguous calendar-day blocks; preserve all station pairs within an origin/day.
    # No wraparound between oldest/newest days. Deterministic for reproducibility.
    rng=random.Random(20261210+block);samples=[];skills=[];length=len(days)
    for _ in range(repeats):
        sample=[]
        while len(sample)<length:
            i=rng.randrange(length-block+1);sample.extend(days[i:i+block])
        m=reliability_metrics(sample[:length])
        if m['mae_delta'] is not None:samples.append(m['mae_delta'])
        if m['mae_skill'] is not None:skills.append(m['mae_skill'])
    def interval(values):
        if len(values)<.95*repeats:return None
        values.sort();return [values[math.floor(.025*(len(values)-1))],values[math.ceil(.975*(len(values)-1))]]
    return dict(block_days=block,repeats=repeats,valid_delta=len(samples),valid_skill=len(skills),delta_ci=interval(samples),skill_ci=interval(skills))


def registry_reliability(ident,now=None,audit_conn=None):
    if audit_conn is None:init_model_registry()
    now=int(time.time()) if now is None else int(now)
    # Exclude current partial Taipei day. Use at most 28 complete calendar days.
    midnight=int(datetime.fromtimestamp(now,TAIPEI).replace(hour=0,minute=0,second=0,microsecond=0).timestamp());start=midnight-28*86400
    days=[[0,0,0,0.,0.] for _ in range(28)];matured=[0]*28;scored=[0]*28
    with (closing(db()) if audit_conn is None else nullcontext(audit_conn)) as c:
        if audit_conn is None:c.execute('BEGIN')
        registry_read(c,ident)
        for slot,done,blob in c.execute('SELECT slot,scored,score FROM model_prediction_ledger WHERE run_id=? AND slot>=? AND slot<? AND target<=? ORDER BY slot',(ident,start,midnight,now)):
            i=(slot-start)//86400;matured[i]+=1
            if done is None or done>now or blob is None:continue
            v=json.loads(gzip.decompress(blob));n=v['model']['n'];eligible=v['eligible']
            if not 0<=n<=eligible or n!=v['baseline']['n']:raise ValueError('評分配對不一致。')
            scored[i]+=1;d=days[i];d[0]+=int(n>0);d[1]+=eligible;d[2]+=n
            if n:d[3]+=n*v['model']['mae'];d[4]+=n*v['baseline']['mae']
    m=reliability_metrics(days);active=sum(d[2]>0 for d in days);total=sum(matured);complete=sum(scored)
    enough=active>=14 and m['origins']>=30 and (m['coverage'] or 0)>=.8 and total>0 and complete/total>=.8
    intervals=[reliability_bootstrap(days,b) for b in (1,2,3)] if enough else []
    recent=reliability_metrics(days[-7:]);recent_days=sum(d[2]>0 for d in days[-7:]);rm=sum(matured[-7:]);rs=sum(scored[-7:])
    recent_ok=recent_days>=5 and recent['origins']>=10 and (recent['coverage'] or 0)>=.8 and rm>0 and rs/rm>=.8
    warning=bool(recent_ok and recent['mae_delta']>=0)
    robust_worse=bool(intervals and all(i['delta_ci'] is not None and i['delta_ci'][0]>0 for i in intervals))
    return dict(start=start,end_exclusive=midnight,active_days=active,matured=total,scored=complete,metrics=m,intervals=intervals,sufficient=enough,recent=recent,recent_days=recent_days,recent_matured=rm,recent_scored=rs,recent_sufficient=recent_ok,warning=warning,robust_worse=robust_worse,automatic_retirement=False)


# V2.0 RC6: opt-in regional forecast archive. Never replace Taiwanese observations.
REGIONAL_SOURCES = {
    'cams': {'kind':'pm25','provider':'Open-Meteo / CAMS Global','product':'CAMS global PM2.5, hourly API output','unit':'ug/m3','url':'https://air-quality-api.open-meteo.com/v1/air-quality','resolution_deg':0.4},
    'geos': {'kind':'pm25','provider':'NASA GEOS-CF v2','product':'near-surface PM2.5 at RH35%, hourly average midpoint','unit':'ug/m3','url':'https://opendap.nccs.nasa.gov/dods/gmao/geos-cf/v2/fcst/aqc_tavg_1hr_glo_L1440x721_slv','resolution_deg':0.25},
    'gfs': {'kind':'wind','provider':'NOAA GFS','product':'10 m earth-relative wind, 0.25 degree','unit':'m/s','url':'https://nomads.ncep.noaa.gov/cgi-bin/filter_gfs_0p25.pl','resolution_deg':0.25},
    'ifs': {'kind':'wind','provider':'ECMWF IFS Open Data','product':'10 m earth-relative wind, 0.25 degree','unit':'m/s','url':'https://data.ecmwf.int/forecasts/','resolution_deg':0.25},
}
REGIONAL_MAX_BYTES=32*1024*1024
REGIONAL_MAX_ROWS=250000
REGIONAL_DEFAULT_BBOX='100,15,145,50'  # west,south,east,north


def init_regional_archive():
    with closing(db()) as c,c:
        c.executescript('''CREATE TABLE IF NOT EXISTS regional_raw (
            sha256 TEXT PRIMARY KEY, payload BLOB NOT NULL, size INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS regional_receipts (
            id TEXT PRIMARY KEY, source TEXT NOT NULL, url TEXT NOT NULL,
            received INTEGER NOT NULL, sha256 TEXT NOT NULL, content_type TEXT NOT NULL,
            http_status INTEGER NOT NULL, range_header TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS regional_batches (
            id TEXT PRIMARY KEY, source TEXT NOT NULL, run INTEGER, received INTEGER NOT NULL,
            metadata TEXT NOT NULL, receipt_ids TEXT NOT NULL, rows INTEGER NOT NULL, missing INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS regional_samples (
            batch_id TEXT NOT NULL, valid INTEGER NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL,
            pm25 REAL, u REAL, v REAL, PRIMARY KEY(batch_id,valid,lat,lon));
        CREATE INDEX IF NOT EXISTS regional_valid ON regional_samples(valid,batch_id);
        CREATE INDEX IF NOT EXISTS regional_source ON regional_batches(source,received);
        CREATE TABLE IF NOT EXISTS regional_attempts (
            id TEXT PRIMARY KEY, source TEXT NOT NULL, started INTEGER NOT NULL,
            finished INTEGER NOT NULL, status TEXT NOT NULL, message TEXT NOT NULL,
            receipts TEXT NOT NULL, batch_id TEXT, config TEXT NOT NULL);''')


def regional_bbox(value):
    try:w,s,e,n=map(float,value.split(','))
    except (ValueError,AttributeError):raise ValueError('bbox 格式 west,south,east,north')
    if not all(map(math.isfinite,(w,s,e,n))) or not (-180<=w<e<=180 and -90<=s<n<=90):raise ValueError('無效區域座標（不跨日期變更線）')
    return w,s,e,n


def regional_run(value,source):
    t=env_time(value);d=datetime.fromtimestamp(t,timezone.utc)
    if d.minute or d.second or d.hour not in ((9,) if source=='geos' else (0,6,12,18)) or t>time.time():
        raise ValueError('須指定已到達的 UTC 模式起算整點：GEOS 09Z；GFS/IFS 00/06/12/18Z。')
    return t


def regional_targets(bbox,spacing,limit=100):
    w,s,e,n=bbox
    if not math.isfinite(spacing) or not .25<=spacing<=20:raise ValueError('取樣間距須 0.25～20 度。')
    nx=math.floor((e-w)/spacing+1e-9)+1;ny=math.floor((n-s)/spacing+1e-9)+1
    if nx*ny>limit:raise ValueError(f'取樣點超過 {limit} 個，請縮小 bbox 或增加間距。')
    return [(round(s+i*spacing,6),round(w+j*spacing,6)) for i in range(ny) for j in range(nx)]


def regional_http(source,url,receipts,byte_range=None):
    headers={'User-Agent':'AirQualityMonitor/2.0-RC6','Accept-Encoding':'identity'}
    if byte_range:headers['Range']=f'bytes={byte_range[0]}-{byte_range[1]}'
    req=urllib.request.Request(url,headers=headers)
    with urllib.request.urlopen(req,timeout=40) as response:
        raw=response.read(REGIONAL_MAX_BYTES+1);status=response.status;kind=response.headers.get('Content-Type','');cr=response.headers.get('Content-Range','')
    if not 0<len(raw)<=REGIONAL_MAX_BYTES:raise ValueError('原始回應空白或超過 32 MiB。')
    received=int(math.ceil(time.time()));digest=hashlib.sha256(raw).hexdigest();ident=uuid.uuid4().hex
    # Preserve even an incompatible HTTP 200 response for debugging. Never mark it as data.
    with closing(db()) as c,c:
        c.execute('INSERT OR IGNORE INTO regional_raw VALUES (?,?,?)',(digest,gzip.compress(raw),len(raw)))
        c.execute('INSERT INTO regional_receipts VALUES (?,?,?,?,?,?,?,?)',(ident,source,url,received,digest,kind,status,headers.get('Range','')))
    receipts.append((ident,received,digest))
    if byte_range:
        a,b=byte_range
        if status!=206 or not re.fullmatch(rf'bytes {a}-{b}/(?:\d+|\*)',cr) or len(raw)!=b-a+1:raise ValueError('HTTP Range 回應不符合請求。')
    elif status!=200:raise ValueError(f'非預期 HTTP {status}')
    return raw


def regional_cams_parse(payload,targets,hours):
    items=payload if isinstance(payload,list) else [payload]
    if len(items)!=len(targets):raise ValueError('CAMS 回應地點數不一致。')
    rows=[];seen=set()
    for item,(y,x) in zip(items,targets):
        if item.get('error') or item.get('utc_offset_seconds')!=0 or item.get('hourly_units',{}).get('pm2_5') not in ('μg/m³','µg/m³','ug/m3') or item.get('hourly_units',{}).get('time')!='unixtime':raise ValueError('CAMS 單位、時區或回應狀態異常。')
        lat=env_num(item['latitude'],-90,90);lon=env_num(item['longitude'],-180,180)
        if distance_m(lat,lon,y,x)>80000:raise ValueError('CAMS 回傳位置偏離請求點。')
        times=item['hourly']['time'];values=item['hourly']['pm2_5']
        if len(times)!=len(values) or len(times)!=hours or any(type(t) is not int or t%3600 for t in times) or any(b-a!=3600 for a,b in zip(times,times[1:])):raise ValueError('CAMS 時間序列不符。')
        for t,v in zip(times,values):
            key=(t,lat,lon)
            val=None if v is None else env_num(v,0,10000)
            if key in seen:raise ValueError('CAMS 回傳重複網格；請增加取樣間距。')
            seen.add(key);rows.append((*key,val,None,None))
    return rows


def regional_geos_parse(raw,shape,run,latitudes,longitudes):
    # Strict DAP2 numeric Grid subset: float32 data + float64 coordinate vectors.
    # The XDR protocol writes numeric array lengths twice.
    import struct
    head,sep,data=raw.partition(b'\nData:\n')
    if not sep:raise ValueError('GEOS DAP2 缺少 Data 邊界。')
    h=head.decode('ascii');nt,nz,ny,nx=shape
    pattern=r'Dataset\s*\{\s*Grid\s*\{\s*ARRAY:\s*Float32\s+pm25_rh35\s*\[time\s*=\s*%d\s*\]\s*\[lev\s*=\s*%d\s*\]\s*\[lat\s*=\s*%d\s*\]\s*\[lon\s*=\s*%d\s*\]\s*;\s*MAPS:\s*Float64\s+time\s*\[time\s*=\s*%d\s*\]\s*;\s*Float64\s+lev\s*\[lev\s*=\s*%d\s*\]\s*;\s*Float64\s+lat\s*\[lat\s*=\s*%d\s*\]\s*;\s*Float64\s+lon\s*\[lon\s*=\s*%d\s*\]\s*;\s*\}\s*pm25_rh35\s*;\s*\}\s*[^;{}]+;\s*' % (*shape,*shape)
    if not re.fullmatch(pattern,h,re.S):raise ValueError('GEOS DAP2 欄位、維度或型別不符。')
    offset=0
    def read(n,fmt):
        nonlocal offset
        size=struct.calcsize(fmt)*n
        if offset+8+size>len(data) or struct.unpack_from('>II',data,offset)!=(n,n):raise ValueError('GEOS XDR 長度不符。')
        offset+=8;v=struct.unpack_from('>'+str(n)+fmt,data,offset);offset+=size;return v
    values=read(nt*nz*ny*nx,'f');times=read(nt,'d');lev=read(nz,'d');lat=read(ny,'d');lon=read(nx,'d')
    if offset!=len(data) or nz!=1 or lev!=(72.0,) or any(not math.isfinite(v) for v in times) or any(abs((b-a)*86400-3600)>1 for a,b in zip(times,times[1:])):raise ValueError('GEOS 時間、高度或資料長度異常。')
    if any(abs(a-b)>1e-5 for a,b in zip(lat,latitudes)) or any(abs(a-b)>1e-5 for a,b in zip(lon,longitudes)):raise ValueError('GEOS 實際網格與請求不符。')
    # The DAS anchors the hourly-average midpoints. The year-1 numeric
    # calendar encoding may use proleptic Gregorian or mixed Julian/Gregorian
    # (two-day difference before the Gregorian reform). Reject other offsets.
    first=datetime.fromtimestamp(run+1800,timezone.utc);days=first.toordinal()-1+(first.hour*3600+first.minute*60+first.second)/86400
    if min(abs(times[0]-days),abs(times[0]-(days+2)))>1/86400:raise ValueError('GEOS numeric time 與 DAS 起算時間不一致。')
    rows=[]
    for i,t in enumerate(times):
        for j,y in enumerate(lat):
            for k,x in enumerate(lon):
                v=values[(i*ny+j)*nx+k]
                val=None if not math.isfinite(v) or v>=1e14 or v<0 or v>10000 else float(v)
                rows.append((run+1800+i*3600,y,x,val,None,None))
    return rows


def regional_geos_metadata(raw,run):
    text=raw.decode('ascii');d=datetime.fromtimestamp(run+1800,timezone.utc);expected=f'{d:%H:%M}z{d.day:02d}{("jan","feb","mar","apr","may","jun","jul","aug","sep","oct","nov","dec")[d.month-1]}{d.year:04d}'
    # Require source-specific variable definition, documented units and start time.
    starts=re.findall(r'\bgrads_min\s+"([^"\n]+)"\s*;',text,re.I)
    if not re.search(r'\bpm25_rh35\b',text,re.I) or not re.search(r'rh\s*35%.*?ug\s*m-3',text,re.I) or not starts or any(x.lower()!=expected for x in starts if 'z' in x.lower()) or expected not in [x.lower() for x in starts] or '60mn' not in text or not re.search(r'days since 1-1-1 00:00:0(?:\.0)?',text):
        raise ValueError('GEOS DAS 無法確認 PM2.5 RH35%、單位或起算時間。')


def regional_grib_framing(raw):
    offset=0;count=0
    while offset<len(raw):
        if len(raw)-offset<20 or raw[offset:offset+4]!=b'GRIB' or raw[offset+7]!=2:raise ValueError('GRIB2 message header 不符。')
        length=int.from_bytes(raw[offset+8:offset+16],'big')
        if length<20 or length>len(raw)-offset or raw[offset+length-4:offset+length]!=b'7777':raise ValueError('GRIB2 message 長度或結尾不符。')
        offset+=length;count+=1
        if count>2:raise ValueError('預期僅有 U/V 兩個 GRIB2 messages。')
    if count!=2:raise ValueError('GRIB2 U/V message 數量不符。')


def regional_grib_records(raw):
    # ecCodes is intentionally optional: ordinary server and other collectors
    # stay stdlib-only. Raw GRIB is retained even if decoder is not installed.
    import tempfile
    try:import eccodes as ec
    except ImportError as exc:raise ValueError('GRIB2 已保存，但缺少選用的 ecCodes Python 解碼器；尚未標準化。') from exc
    records=[]
    with tempfile.TemporaryFile() as f:
        f.write(raw);f.seek(0)
        while True:
            g=ec.codes_grib_new_from_file(f)
            if g is None:break
            try:
                short=ec.codes_get(g,'shortName');level=ec.codes_get(g,'level');typ=ec.codes_get(g,'typeOfLevel')
                if short not in ('10u','10v','u','v') or level!=10 or typ!='heightAboveGround' or ec.codes_get(g,'gridType')!='regular_ll' or ec.codes_get(g,'uvRelativeToGrid')!=0 or ec.codes_get(g,'units') not in ('m s**-1','m s-1','m/s') or ec.codes_get(g,'stepType')!='instant':raise ValueError('GRIB2 非 10 m 地理東北向瞬時風場。')
                def stamp(date,timevalue):return int(datetime.strptime(f'{date:08d}{timevalue:04d}','%Y%m%d%H%M').replace(tzinfo=timezone.utc).timestamp())
                origin=stamp(ec.codes_get(g,'dataDate'),ec.codes_get(g,'dataTime'));valid=stamp(ec.codes_get(g,'validityDate'),ec.codes_get(g,'validityTime'))
                missing=ec.codes_get(g,'missingValue');values=ec.codes_get_values(g);lat=ec.codes_get_array(g,'latitudes');lon=ec.codes_get_array(g,'longitudes')
                if not len(values)==len(lat)==len(lon) or len(values)>2000000:raise ValueError('GRIB 網格容量或座標不符。')
                records.append(('u' if short in ('10u','u') else 'v',origin,valid,lat,lon,values,missing))
                if len(records)>2:raise ValueError('GRIB 風場欄位超過兩個。')
            finally:ec.codes_release(g)
    return records


def regional_wind_rows(records,run,valid,bbox):
    w,s,e,n=bbox;fields={}
    for component,origin,t,lat,lon,values,missing in records:
        if component in fields or component not in ('u','v') or origin!=run or t!=valid:raise ValueError('風場 U/V 起算時間、有效時間或欄位不一致。')
        out={}
        if not len(lat)==len(lon)==len(values):raise ValueError('風場陣列長度不符。')
        for y,x,v in zip(lat,lon,values):
            y=float(y);x=float(x);v=float(v)
            if not math.isfinite(y) or not math.isfinite(x) or not -90<=y<=90 or not -180<=x<=360:raise ValueError('GRIB 座標異常。')
            x=(x+180)%360-180
            if s-1e-6<=y<=n+1e-6 and w-1e-6<=x<=e+1e-6:
                key=(round(y,6),round(x,6))
                if key in out:raise ValueError('GRIB 重複座標。')
                out[key]=v if math.isfinite(v) and v!=missing and abs(v)<=150 else None
        fields[component]=out
    if set(fields)!=set(('u','v')) or fields['u'].keys()!=fields['v'].keys() or not fields['u']:raise ValueError('GRIB U/V 網格不一致或區域無資料。')
    return [(valid,y,x,None,u,v) if u is not None and v is not None else (valid,y,x,None,None,None) for (y,x),u in fields['u'].items() for v in [fields['v'][y,x]]]


def regional_ifs_ranges(raw):
    records=[json.loads(line) for line in raw.decode('utf-8').splitlines() if line.strip()];out={}
    for item in records:
        p=item.get('param')
        if p not in ('10u','10v'):continue
        a=item['_offset'];length=item['_length']
        if p in out or type(a) is not int or type(length) is not int or a<0 or not 0<length<=REGIONAL_MAX_BYTES//2:raise ValueError('IFS index 欄位範圍異常。')
        out[p]=(a,a+length-1)
    if set(out)!=set(('10u','10v')):raise ValueError('IFS index 缺少 10u/10v。')
    a,b=out.values()
    if max(a[0],b[0])<=min(a[1],b[1]):raise ValueError('IFS index byte ranges 重疊。')
    return [out['10u'],out['10v']]


def regional_batch(source,run,rows,receipts,metadata):
    if not receipts or not rows or len(rows)>REGIONAL_MAX_ROWS:raise ValueError('區域資料筆數異常。')
    kind=REGIONAL_SOURCES[source]['kind'];seen=set();missing=0
    for t,y,x,pm,u,v in rows:
        env_time(t);env_num(y,-90,90);env_num(x,-180,180)
        if run is not None and t<run:raise ValueError('有效時間早於模式起算。')
        key=(t,y,x)
        if key in seen:raise ValueError('標準化資料重複時空鍵。')
        seen.add(key)
        if kind=='pm25':
            if u is not None or v is not None:raise ValueError('PM2.5 欄位混入風場。')
            if pm is not None:env_num(pm,0,10000)
            else:missing+=1
        else:
            if pm is not None or (u is None)!=(v is None):raise ValueError('風場欄位不成對。')
            if u is None:missing+=1
            else:env_num(u,-150,150);env_num(v,-150,150)
    if missing==len(rows):raise ValueError('全部區域樣本缺值。')
    # Identity includes exact receipts' hashes, parameters and normalized values;
    # identical repeats retain the earliest complete receipt set.
    meta=registry_json(metadata).decode();ident=hashlib.sha256(registry_json([source,run,meta,[r[2] for r in receipts],rows])).hexdigest()
    received=max(r[1] for r in receipts)
    if run is not None and run>received:raise ValueError('模式起算晚於取得時間。')
    with closing(db()) as c,c:
        cur=c.execute('INSERT OR IGNORE INTO regional_batches VALUES (?,?,?,?,?,?,?,?)',(ident,source,run,received,meta,registry_json([r[0] for r in receipts]).decode(),len(rows),missing))
        if cur.rowcount:c.executemany('INSERT INTO regional_samples VALUES (?,?,?,?,?,?,?)',[(ident,*r) for r in rows])
        first=c.execute('SELECT received FROM regional_batches WHERE id=?',(ident,)).fetchone()[0]
    return dict(batch_id=ident,source=source,run=run,first_complete_received=first,rows=len(rows),missing=missing,valid=len(rows)-missing)


def regional_fetch(source,bbox,spacing,hours,run_text,step,noncommercial=False):
    init_regional_archive();receipts=[];started=int(time.time());ident=uuid.uuid4().hex;result=None;run=None
    config=dict(bbox=bbox,spacing=spacing,hours=hours,run_text=run_text,step=step,noncommercial=noncommercial)
    try:
        if source not in REGIONAL_SOURCES:raise ValueError('未知區域來源。')
        if not 1<=hours<=(72 if source=='geos' else 24):raise ValueError('擷取時數須 1～24（GEOS 可至 72）。')
        w,s,e,n=bbox;meta={'bbox':bbox,'product':REGIONAL_SOURCES[source]['product'],'unit':REGIONAL_SOURCES[source]['unit'],'kind':'model_forecast','spacing':spacing if source=='cams' else .25}
        if source=='cams':
            if not noncommercial:raise ValueError('Open-Meteo 免費 API 僅供非商業用途；須明確確認。')
            if run_text is not None:raise ValueError('CAMS API 未提供可核對的起算時間，不接受自行指定。')
            targets=regional_targets(bbox,spacing);rows=[]
            for i in range(0,len(targets),20):
                batch=targets[i:i+20];params={'latitude':','.join(str(y) for y,x in batch),'longitude':','.join(str(x) for y,x in batch),'hourly':'pm2_5','domains':'cams_global','timezone':'GMT','timeformat':'unixtime','forecast_hours':hours}
                raw=regional_http(source,REGIONAL_SOURCES[source]['url']+'?'+urlencode(params),receipts)
                rows.extend(regional_cams_parse(json.loads(raw),batch,hours))
                if i+20<len(targets):time.sleep(2)
            # Multiple batches must have exactly the same valid-time window.
            counts=Counter(r[0] for r in rows)
            if len(counts)!=hours or any(v!=len(targets) for v in counts.values()):raise ValueError('跨批次 CAMS 有效時間不一致。')
            meta.update(run_identity='unknown',attribution='CAMS Global / Open-Meteo; non-commercial API')
        elif source=='geos':
            if run_text is None:raise ValueError('GEOS 須指定 UTC 09Z 起算。')
            run=regional_run(run_text,source);d=datetime.fromtimestamp(run,timezone.utc);root=REGIONAL_SOURCES[source]['url'];url=root+'/'+root.rsplit('/',1)[1]+'.'+d.strftime('%Y%m%d_%Hz')
            # Native 0.25 degree grid; cap projected subset before network call.
            a=math.ceil((s+90)*4-1e-8);b=math.floor((n+90)*4+1e-8);c=math.ceil((w+180)*4-1e-8);f=min(1439,math.floor((e+180)*4+1e-8))
            ny=b-a+1;nx=f-c+1
            if ny<1 or nx<1 or ny*nx*hours>REGIONAL_MAX_ROWS:raise ValueError('GEOS 子網格過大或為空；縮小 bbox 或 hours。')
            raw_meta=regional_http(source,url+'.das',receipts);regional_geos_metadata(raw_meta,run)
            from urllib.parse import quote
            projection=f'pm25_rh35[0:1:{hours-1}][0:1:0][{a}:1:{b}][{c}:1:{f}]'
            raw=regional_http(source,url+'.dods?'+quote(projection,safe=''),receipts)
            rows=regional_geos_parse(raw,(hours,1,ny,nx),run,[i/4-90 for i in range(a,b+1)],[i/4-180 for i in range(c,f+1)])
            meta.update(time_reference='hourly average midpoint, DAS anchored',humidity_reference='RH35%')
        else:
            if run_text is None:raise ValueError('GFS/IFS 須指定模式起算 UTC 時間。')
            run=regional_run(run_text,source);d=datetime.fromtimestamp(run,timezone.utc)
            if not 0<=step<=90 or (source=='ifs' and step%3):raise ValueError('GFS step 0～90 小時；IFS 須為 3 小時倍數。')
            if source=='gfs':
                params={'file':f'gfs.t{d:%H}z.pgrb2.0p25.f{step:03d}','lev_10_m_above_ground':'on','var_UGRD':'on','var_VGRD':'on','subregion':'','leftlon':w,'rightlon':e,'toplat':n,'bottomlat':s,'dir':f'/gfs.{d:%Y%m%d}/{d:%H}/atmos'}
                raw=regional_http(source,REGIONAL_SOURCES[source]['url']+'?'+urlencode(params),receipts)
            else:
                stem=REGIONAL_SOURCES[source]['url']+f'{d:%Y%m%d}/{d:%H}z/ifs/0p25/oper/{d:%Y%m%d%H}0000-{step}h-oper-fc'
                idx=regional_http(source,stem+'.index',receipts)
                raw=b''.join(regional_http(source,stem+'.grib2',receipts,r) for r in regional_ifs_ranges(idx))
            regional_grib_framing(raw)
            rows=regional_wind_rows(regional_grib_records(raw),run,run+step*3600,bbox);meta.update(height_m=10,step_hours=step,vector='earth-relative east/north')
        result=regional_batch(source,run,rows,receipts,meta);status='normalized';message='標準化成功；不代表預報準確率已驗證。'
    except Exception as exc:
        status='raw_only' if receipts else 'failed';message=f'{type(exc).__name__}: {exc}'[:1000]
    with closing(db()) as c,c:
        c.execute('INSERT INTO regional_attempts VALUES (?,?,?,?,?,?,?,?,?)',(ident,source,started,int(time.time()),status,message,registry_json([r[0] for r in receipts]).decode(),result['batch_id'] if result else None,registry_json(config).decode()))
    return dict(attempt_id=ident,source=source,status=status,message=message,receipts=len(receipts),result=result)


def regional_redecode(attempt_id):
    init_regional_archive();started=int(time.time());ident=uuid.uuid4().hex
    with closing(db()) as c:
        a=c.execute('SELECT source,receipts,config,status FROM regional_attempts WHERE id=?',(attempt_id,)).fetchone()
        if not a or a[0] not in ('gfs','ifs') or a[3]!='raw_only':raise ValueError('僅可重新解碼 GFS/IFS raw_only 擷取紀錄。')
        source=a[0];config=json.loads(a[2]);ids=json.loads(a[1]);stored=[];receipts=[]
        for rid in ids:
            r=c.execute('SELECT r.received,r.sha256,r.http_status,r.range_header,p.payload,p.size FROM regional_receipts r JOIN regional_raw p ON p.sha256=r.sha256 WHERE r.id=? AND r.source=?',(rid,source)).fetchone()
            if not r:raise ValueError('原始回應不存在。')
            received,digest,status,range_header,blob,size=r;raw=gzip.decompress(blob)
            if len(raw)!=size or hashlib.sha256(raw).hexdigest()!=digest:raise ValueError('原始回應 SHA-256 驗證失敗。')
            stored.append((status,range_header,raw));receipts.append((rid,received,digest))
    result=None
    try:
        if source=='gfs':
            if len(stored)!=1 or stored[0][:2]!=(200,''):raise ValueError('GFS 原始回應不完整。')
            raw=stored[0][2]
        else:
            if len(stored)!=3 or stored[0][:2]!=(200,''):raise ValueError('IFS 原始 index / U / V 不完整。')
            ranges=regional_ifs_ranges(stored[0][2]);pieces=[]
            for (status,header,raw),(lo,hi) in zip(stored[1:],ranges):
                if status!=206 or header!=f'bytes={lo}-{hi}' or len(raw)!=hi-lo+1:raise ValueError('IFS 保存的 range 不完整。')
                pieces.append(raw)
            raw=b''.join(pieces)
        regional_grib_framing(raw)
        run=regional_run(config['run_text'],source);step=config['step'];bbox=tuple(config['bbox'])
        rows=regional_wind_rows(regional_grib_records(raw),run,run+step*3600,bbox)
        meta=dict(bbox=bbox,product=REGIONAL_SOURCES[source]['product'],unit='m/s',kind='model_forecast',spacing=.25,height_m=10,step_hours=step,vector='earth-relative east/north')
        result=regional_batch(source,run,rows,receipts,meta);status='normalized';message='離線解碼成功；保留原始取得時間。'
    except Exception as exc:status='raw_only';message=f'{type(exc).__name__}: {exc}'[:1000]
    with closing(db()) as c,c:
        c.execute('INSERT INTO regional_attempts VALUES (?,?,?,?,?,?,?,?,?)',(ident,source,started,int(time.time()),status,message,registry_json(ids).decode(),result['batch_id'] if result else None,registry_json(config).decode()))
    return dict(attempt_id=ident,original_attempt_id=attempt_id,source=source,status=status,message=message,receipts=len(receipts),result=result)


def regional_status():
    init_regional_archive();out={}
    with closing(db()) as c:
        for source,meta in REGIONAL_SOURCES.items():
            batches,rows,missing,first,last=c.execute('SELECT COUNT(*),COALESCE(SUM(rows),0),COALESCE(SUM(missing),0),MIN(received),MAX(received) FROM regional_batches WHERE source=?',(source,)).fetchone()
            a=c.execute('SELECT finished,status,message,id FROM regional_attempts WHERE source=? ORDER BY finished DESC,rowid DESC LIMIT 1',(source,)).fetchone()
            out[source]=dict(**meta,batches=batches,rows=rows,missing=missing,first=first,last=last,receipts=c.execute('SELECT COUNT(*) FROM regional_receipts WHERE source=?',(source,)).fetchone()[0],last_attempt=dict(finished=a[0],status=a[1],message=a[2],id=a[3]) if a else None)
    return out


def regional_compare(kind,valid,bbox,spacing,asof=None,tolerance=0,km=60,wind_assumption=False):
    # Diagnostic comparison only: nearest source sample to each fixed anchor.
    # One coherent batch per source (no mosaic of different model runs).
    init_regional_archive();t=env_time(valid);cut=env_time(asof) if asof is not None else None
    if not 0<=tolerance<=1800 or not 0<km<=200:raise ValueError('時間容許差 0～1800 秒、空間容許差 0～200 km。')
    if kind not in ('pm25','wind'):raise ValueError('比較類型須 pm25 或 wind。')
    if cut is not None and cut>t:raise ValueError('as-of 不得晚於目標時間。')
    targets=regional_targets(bbox,spacing);sources=[k for k,v in REGIONAL_SOURCES.items() if v['kind']==kind];data={};meta={}
    w,s,e,n=bbox;pad=km/110;max_lat=min(90,max(abs(s),abs(n))+pad);lon_pad=180 if max_lat>=89 else min(180,pad/max(.001,math.cos(math.radians(max_lat))))
    west,east=w-lon_pad,e+lon_pad
    if west< -180 or east>180:west,east=-180,180
    bounds=(s-pad,n+pad,west,east)
    with closing(db()) as c:
        c.execute('BEGIN')
        for source in sources:
            # newest received eligible batch with valid time in tolerance; exclude
            # unknown run identity for strict historical as-of use.
            q='''SELECT b.id,b.run,b.received FROM regional_batches b WHERE b.source=? AND EXISTS(SELECT 1 FROM regional_samples s WHERE s.batch_id=b.id AND s.valid BETWEEN ? AND ? AND s.lat BETWEEN ? AND ? AND s.lon BETWEEN ? AND ? AND (s.pm25 IS NOT NULL OR s.u IS NOT NULL))'''
            params=[source,t-tolerance,t+tolerance,*bounds]
            if cut is not None:q+=' AND b.run IS NOT NULL AND b.run<=? AND b.received<=?';params.extend((cut,cut))
            row=c.execute(q+' ORDER BY b.received DESC,b.id LIMIT 1',params).fetchone()
            if not row:data[source]=[];meta[source]={'reason':'沒有符合時間與可用性條件的批次'};continue
            bid,run,received=row;times=c.execute('SELECT DISTINCT valid FROM regional_samples WHERE batch_id=? AND valid BETWEEN ? AND ? AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ? AND (pm25 IS NOT NULL OR u IS NOT NULL) ORDER BY ABS(valid-?),valid',(bid,t-tolerance,t+tolerance,*bounds,t)).fetchall();vt=times[0][0]
            data[source]=[r for r in c.execute('SELECT valid,lat,lon,pm25,u,v FROM regional_samples WHERE batch_id=? AND valid=? AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?',(bid,vt,*bounds)) if r[3] is not None or r[4] is not None]
            meta[source]=dict(batch_id=bid,run=run,received=received,valid=vt)
        # Local WoT historical observations are a separate retrospective reference.
        # Current catalog / revised archive cannot prove availability at a past as-of.
        data['wot']=[];meta['wot']={'reason':'本地 WoT 無資料、時點不合，或嚴格 as-of 不支援事後封存。'}
        if cut is None and t%STEP==0 and t<=expected_slot() and (kind=='pm25' or wind_assumption):
            try:
                arc=ReleaseArchive(c)
                if kind=='pm25':
                    p=arc.snapshot(t,0,0,1,True)
                    if p:data['wot']=[(t,y,x,v,None,None) for _,y,x,v,_ in p['map_points']]
                else:
                    p=arc.wind(t);vt=p['wind_slot']
                    if abs(vt-t)<=tolerance:
                        for r in p['points']:
                            v=wind_vector(r['speed'],r['direction'])
                            if v is not None:data['wot'].append((vt,r['lat'],r['lon'],None,*v))
                if data['wot']:meta['wot']={'valid':data['wot'][0][0],'retrospective':True,'wind_assumption':kind=='wind','manifest':arc.manifest}
            except sqlite3.OperationalError:pass  # no existing Taiwanese archive yet
    anchors=[];pairs=[];names=sources+['wot']
    for y,x in targets:
        match={}
        for name in names:
            # WOT point measurements and regional grid values are not equivalent
            # supports; report offset and never interpolate or fill absent values.
            best=None
            for r in data[name]:
                d=distance_m(y,x,r[1],r[2])
                if d<=km*1000 and (best is None or (d,r[1],r[2])<best[0]):best=((d,r[1],r[2]),r)
            if best:
                r=best[1];match[name]=dict(valid=r[0],lat=r[1],lon=r[2],distance_m=best[0][0],offset_seconds=r[0]-t,pm25=r[3],u=r[4],v=r[5])
            else:match[name]=None
        anchors.append(dict(lat=y,lon=x,sources=match))
    # Evaluate pairs on the all-three intersection and also report pairwise
    # availability. Do not interpret agreement as accuracy or calibrate weights.
    common=[a for a in anchors if all(a['sources'][n] is not None for n in names)]
    for i,a in enumerate(names):
        for b in names[i+1:]:
            def differences(rows):
                return [((r['sources'][a]['pm25']-r['sources'][b]['pm25']) if kind=='pm25' else math.hypot(r['sources'][a]['u']-r['sources'][b]['u'],r['sources'][a]['v']-r['sources'][b]['v'])) for r in rows]
            paired=[r for r in anchors if r['sources'][a] is not None and r['sources'][b] is not None];d=differences(paired);dc=differences(common)
            def stats(v):return dict(n=len(v),mean_abs_difference=sum(abs(x) for x in v)/len(v) if v else None,rms_difference=math.sqrt(sum(x*x for x in v)/len(v)) if v else None,signed_mean_difference=sum(v)/len(v) if v and kind=='pm25' else None)
            pairs.append(dict(a=a,b=b,pairwise=stats(d),all_three=stats(dc)))
    return dict(kind=kind,valid=t,asof=cut,bbox=bbox,spacing=spacing,tolerance_seconds=tolerance,max_distance_km=km,source_metadata=meta,anchors=anchors,common=len(common),total=len(anchors),coverage={n:sum(a['sources'][n] is not None for a in anchors)/len(anchors) for n in names},pairs=pairs,unique_matches={n:len({(a['sources'][n]['valid'],a['sources'][n]['lat'],a['sources'][n]['lon']) for a in anchors if a['sources'][n] is not None}) for n in names},weights=None,warning='近鄰配對差異不是準確率；空間支持、RH、平均時段、模式來源相依性及 WoT 風場假設均未消除。')


def regional_cli(args):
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


# V2.0 RC7: offline regional forecast calibration, never a live deployment.
REGIONAL_FUSION_PROTOCOL='regional-two-model-bias-convex-v1'
REGIONAL_FUSION_THRESHOLDS={'min_pairs':30,'min_times':10,'min_coverage':.8,'min_time_coverage':.8}


def fusion_nearest(rows,targets,km):
    # Latitude buckets bound work; final ordering uses exact great-circle distance.
    bins={}
    for r in rows:
        bins.setdefault(math.floor(r[1]),[]).append(r)
    out=[];pad=km/110
    for y,x in targets:
        best=None
        for b in range(math.floor(y-pad),math.floor(y+pad)+1):
            for r in bins.get(b,()):
                if abs(r[1]-y)>pad:continue
                d=distance_m(y,x,r[1],r[2]);key=(d,r[1],r[2])
                if d<=km*1000 and (best is None or key<best[0]):best=(key,r)
        out.append((best[1],best[0][0]) if best else None)
    return out


def fusion_source_rows(conn,source,t,cut,bounds,tolerance,allow_unknown):
    # Pick one batch and one valid time for all anchors, never mix model cycles.
    q='''SELECT b.id,b.run,b.received FROM regional_batches b WHERE b.source=? AND EXISTS(
      SELECT 1 FROM regional_samples s WHERE s.batch_id=b.id AND s.valid BETWEEN ? AND ?
      AND s.lat BETWEEN ? AND ? AND s.lon BETWEEN ? AND ? AND (s.pm25 IS NOT NULL OR s.u IS NOT NULL))'''
    params=[source,t-tolerance,t+tolerance,*bounds]
    if cut is not None:
        q+=' AND b.received<=? AND (b.run<=?'+(' OR b.run IS NULL' if allow_unknown and source=='cams' else '')+')';params.extend((cut,cut))
    row=conn.execute(q+' ORDER BY b.received DESC,b.id LIMIT 1',params).fetchone()
    if row is None:return [],None
    bid,run,received=row
    vt=conn.execute('''SELECT DISTINCT valid FROM regional_samples WHERE batch_id=? AND valid BETWEEN ? AND ?
      AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ? AND (pm25 IS NOT NULL OR u IS NOT NULL)
      ORDER BY ABS(valid-?),valid LIMIT 1''',(bid,t-tolerance,t+tolerance,*bounds,t)).fetchone()[0]
    rows=conn.execute('''SELECT valid,lat,lon,pm25,u,v FROM regional_samples WHERE batch_id=? AND valid=?
      AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ? ORDER BY lat,lon''',(bid,vt,*bounds)).fetchall()
    rows=[r for r in rows if (r[3] is not None if REGIONAL_SOURCES[source]['kind']=='pm25' else r[4] is not None and r[5] is not None)]
    return rows,dict(batch_id=bid,run=run,received=received,valid=vt,normalized_subset_sha256=hashlib.sha256(registry_json(rows)).hexdigest())


def fusion_vectors(kind,r):
    return (r[3],) if kind=='pm25' else (r[4],r[5])


def fusion_fit(kind,pairs):
    # Bias defined as forecast minus reference. Fit ONLY calibration rows.
    # A shared scalar weight for U/V preserves vector geometry.
    if not pairs:return None
    n=len(pairs);dim=1 if kind=='pm25' else 2
    bias=[[sum(p['values'][i][j]-p['reference'][j] for p in pairs)/n for j in range(dim)] for i in range(2)]
    num=den=0.
    for p in pairs:
        for j in range(dim):
            a=p['values'][0][j]-bias[0][j];b=p['values'][1][j]-bias[1][j];d=a-b
            den+=d*d;num+=d*(p['reference'][j]-b)
    if den<=1e-12*n*dim:return None # indistinguishable corrected inputs, no identifiable weight
    w=max(0.,min(1.,num/den))
    return dict(bias=bias,weights=[w,1-w],objective='calibration squared vector error before PM2.5 nonnegative clipping',training_pairs=n,denominator=den)


def fusion_predictions(kind,values,fit):
    def clip(v):return (max(0.,v[0]),) if kind=='pm25' else tuple(v)
    a,b=values;out={'source_1':tuple(a),'source_2':tuple(b),'equal_raw':clip([(x+y)/2 for x,y in zip(a,b)])}
    if fit is not None:
        c=[[v[j]-fit['bias'][i][j] for j in range(len(v))] for i,v in enumerate(values)]
        w=fit['weights'];out.update(corrected_1=clip(c[0]),corrected_2=clip(c[1]),equal_corrected=clip([(x+y)/2 for x,y in zip(*c)]),fusion=clip([w[0]*x+w[1]*y for x,y in zip(*c)]))
    return out


def fusion_scores(kind,pairs,fit=None):
    errors={}
    for p in pairs:
        for name,pred in fusion_predictions(kind,p['values'],fit).items():
            d=tuple(x-y for x,y in zip(pred,p['reference']));norm=math.hypot(*d)
            a=errors.setdefault(name,[0,0.,0.,[0.]*len(d)]);a[0]+=1;a[1]+=norm;a[2]+=norm*norm
            for j,v in enumerate(d):a[3][j]+=v
    return {k:dict(n=a[0],mae=a[1]/a[0],rmse=math.sqrt(a[2]/a[0]),bias=[v/a[0] for v in a[3]]) for k,a in errors.items()}


def fusion_gate(report,skill=False):
    t=REGIONAL_FUSION_THRESHOLDS;m=report['metrics'];f=m.get('fusion',{})
    checks=dict(pairs=report['common']>=t['min_pairs'],times=report['scored_times']>=t['min_times'],coverage=report['coverage']>=t['min_coverage'],time_coverage=report['time_coverage']>=t['min_time_coverage'])
    if skill:
        # Predeclared, no tuning based on screening or test. Both raw sources
        # and the equal-weight corrected ensemble are meaningful comparators.
        checks.update(fusion_present=bool(f),not_worse_mae_raw=bool(f) and all(f['mae']<=m[k]['mae']+1e-10 for k in ('source_1','source_2','equal_raw')),
                      not_worse_rmse_corrected=bool(f) and all(f['rmse']<=m[k]['rmse']+1e-10 for k in ('corrected_1','corrected_2','equal_corrected')),
                      improves_raw_equal=bool(f) and f['rmse']<m['equal_raw']['rmse']-1e-10)
    return dict(passed=all(checks.values()),checks=checks)


def regional_fusion(kind,start,end,bbox,spacing,stride=60,lead=60,tolerance=0,km=60,reference_km=5,wind_assumption=False,allow_unknown=False,retrospective=False,audit_conn=None):
    start,end=env_time(start),env_time(end)
    if kind not in ('pm25','wind') or kind=='wind' and not wind_assumption:raise ValueError('風場校準須明確確認 WoT 風速與方向假設。')
    if type(stride) is not int or not 5<=stride<=1440 or stride%5 or type(lead) is not int or not 5<=lead<=1440 or lead%5:raise ValueError('間隔及提前時間須為 5～1440 分鐘、5 的倍數。')
    if start%STEP or end%STEP or not start<=end<=expected_slot() or end-start>30*86400:raise ValueError('目標期間須為已到達的五分鐘時點，最長 30 天。')
    if type(tolerance) is not int or not 0<=tolerance<=1800 or not 0<km<=200 or not 0<reference_km<=20:raise ValueError('配對容許差或距離超限。')
    if kind=='wind' and (start%WIND_STEP or stride*60%WIND_STEP):raise ValueError('風場校準起點及間隔須對齊 10 分鐘。')
    if allow_unknown and (kind!='pm25' or retrospective):raise ValueError('未知起算時間例外僅適用 PM2.5 的取得時間限制模式。')
    if kind=='pm25' and not retrospective and not allow_unknown:raise ValueError('CAMS 未提供可驗證起算時間；請明確指定 --regional-fusion-allow-unknown-run，或選擇事後診斷模式。')
    targets=regional_targets(bbox,spacing);slots=list(range(start,end+1,stride*60))
    if not 50<=len(slots)<=288:raise ValueError('須有 50～288 個目標時點。')
    b1,b2=slots[len(slots)*3//5],slots[len(slots)*4//5]
    # Purge potential averaging windows and overlapping time tolerance across splits.
    gap=max(2*tolerance+3600,0 if retrospective else lead*60)
    parts={'calibration':[t for t in slots if t+gap<b1], 'screening':[t for t in slots if b1<=t and t+gap<b2], 'test':[t for t in slots if t>=b2]}
    if min(map(len,parts.values()))<REGIONAL_FUSION_THRESHOLDS['min_times']:raise ValueError('切分及隔離後每階段須至少 10 個時點。')
    sources=[k for k,v in REGIONAL_SOURCES.items() if v['kind']==kind];w,s,e,n=bbox;pad=km/110
    max_lat=min(90,max(abs(s),abs(n))+pad);lon_pad=180 if max_lat>=89 else min(180,pad/max(.001,math.cos(math.radians(max_lat))))
    west,east=w-lon_pad,e+lon_pad
    if west< -180 or east>180:west,east=-180,180
    bounds=(s-pad,n+pad,west,east)
    config=dict(kind=kind,start=start,end=end,bbox=bbox,spacing=spacing,stride_minutes=stride,lead_minutes=None if retrospective else lead,tolerance_seconds=tolerance,max_distance_km=km,reference_distance_km=reference_km,wind_assumption=wind_assumption,allow_unknown_run=allow_unknown,retrospective=retrospective,purge_seconds=gap)
    if audit_conn is None:init_regional_archive()
    phases={};fit=None;decision='insufficient';manifest={};series=[]
    with (closing(db()) if audit_conn is None else nullcontext(audit_conn)) as c:
        if audit_conn is None:c.execute('PRAGMA query_only=ON');c.execute('BEGIN')
        # Missing local archive is a data blocker, not a reason to fabricate labels.
        try:arc=ReleaseArchive(c)
        except sqlite3.OperationalError as exc:raise ValueError('缺少既有 WoT 空品／風標封存；請先累積本機資料。') from exc
        for phase,times in parts.items():
            pairs=[];coverage=Counter();scored=0
            for t in times:
                cut=None if retrospective else t-lead*60;data=[];meta={}
                for src in sources:
                    rows,m=fusion_source_rows(c,src,t,cut,bounds,tolerance,allow_unknown);data.append(fusion_nearest(rows,targets,km));meta[src]=m
                if kind=='pm25':
                    p=arc.snapshot(t,0,0,1,True);refs=[(t,y,x,v,None,None) for _,y,x,v,_ in p['map_points']] if p else []
                else:
                    p=arc.wind(t);refs=[]
                    if p['wind_slot']==t:
                        for r in p['points']:
                            v=wind_vector(r['speed'],r['direction'])
                            if v is not None:refs.append((t,r['lat'],r['lon'],None,*v))
                ref=fusion_nearest(refs,targets,reference_km);candidates=[]
                for i,(r,a,b) in enumerate(zip(ref,*data)):
                    for key,v in zip(['wot',*sources],(r,a,b)):coverage[key]+=int(v is not None)
                    if r and a and b:candidates.append((r[1],i,r,a,b))
                # One local reference location per time; repeated coarse-model
                # cells remain correlated and are explicitly counted below.
                seen=set();used=[]
                for _,i,r,a,b in sorted(candidates,key=lambda z:(z[0],z[1])):
                    key=(r[0][1],r[0][2])
                    if key in seen:continue
                    seen.add(key);p=dict(t=t,anchor=targets[i],reference=fusion_vectors(kind,r[0]),values=[fusion_vectors(kind,a[0]),fusion_vectors(kind,b[0])],matches=[dict(valid=v[0][0],lat=v[0][1],lon=v[0][2],distance_m=v[1]) for v in (r,a,b)])
                    used.append(p);pairs.append(p)
                scored+=bool(used);series.append(dict(phase=phase,t=t,cutoff=cut,source_metadata=meta,pairs=used,common_before_dedup=len(candidates),reference_matches=sum(r is not None for r in ref)))
            total=len(times)*len(targets);common=len(pairs)
            report=dict(times=len(times),scored_times=scored,common=common,total=total,coverage=common/total,time_coverage=scored/len(times),individual_coverage={k:coverage[k]/total for k in ['wot',*sources]},unique_source_matches={src:len({(p['matches'][i+1]['valid'],p['matches'][i+1]['lat'],p['matches'][i+1]['lon']) for p in pairs}) for i,src in enumerate(sources)},metrics=fusion_scores(kind,pairs,fit))
            phases[phase]=report
            if phase=='calibration':
                report['gate']=fusion_gate(report)
                if not report['gate']['passed']:break
                fit=fusion_fit(kind,pairs)
                if fit is None:decision='unidentifiable';break
                report['metrics']=fusion_scores(kind,pairs,fit) # in-sample, explicitly not independent
                for pair in pairs:pair['predictions']=fusion_predictions(kind,pair['values'],fit)
            else:
                for pair in pairs:pair['predictions']=fusion_predictions(kind,pair['values'],fit)
                report['gate']=fusion_gate(report,True)
                if not report['gate']['passed']:decision='screening_failed' if phase=='screening' else 'test_failed';break
                if phase=='test':decision='diagnostic_pass'
        manifest=dict(arc.manifest)
    result=dict(protocol=REGIONAL_FUSION_PROTOCOL,config=config,sources=sources,reference='wot (retrospective, not an input)',thresholds=REGIONAL_FUSION_THRESHOLDS,decision=decision,fit=fit,phases=phases,series=series,local_manifest=manifest,embargoed=len(slots)-sum(map(len,parts.values())),planned_times={k:len(v) for k,v in parts.items()},deployable=False,warning='僅來源校準研究，非正式空污預測。WoT 事後封存、觀測實際公開時間與現行座標、模式平均期間/RH/高度與空間支持差異未消除；CAMS 未知起算時間例外不是嚴格模式起算驗證。權重僅適用指定資料、區域及設定；未自動寫入正式模型。')
    result['result_sha256']=hashlib.sha256(registry_json(result)).hexdigest()
    return result


# V2.0 RC8: read-only end-to-end evidence audit. No collection, deployment,
# data repair, or automatic stable-release certification is performed here.
RC8_AUDIT_PROTOCOL='aq-release-evidence-audit-v1'
RC8_MAX_BATCHES=1000  # per source in selected interval; never silently truncate
RC8_MIN_SLOT_COVERAGE=.8


def rc8_unzip(blob,limit):
    import io
    with gzip.GzipFile(fileobj=io.BytesIO(blob)) as f:
        raw=f.read(limit+1)
    if len(raw)>limit:raise ValueError('解壓後資料超過驗收安全上限。')
    return raw


def rc8_json_file(path,limit=64*1024*1024):
    with Path(path).open('rb') as f:raw=f.read(limit+1)
    if len(raw)>limit:raise ValueError('驗收 JSON 超過 64 MiB。')
    return json.loads(raw)


def rc8_history_audit(conn,tables,start,end,kind):
    table,cat,step,slots=('history_hours','wot_catalog',STEP,12) if kind=='pm25' else ('wind_hours','wind_catalog',WIND_STEP,6)
    times=list(range((start+step-1)//step*step,end+1,step))
    result=dict(expected_slots=len(times),usable_slots=0,coverage=0.,catalog_size=0,blocks=0,missing_hours=0,invalid_blocks=0,errors=[],min_usable_devices=None,median_usable_devices=None,max_usable_devices=None,manifest_sha256=None,passed=False)
    if not {table,cat}<=tables:
        result['errors'].append('缺少 '+table+' 或 '+cat);return result
    catalog={};manifest={};catalog_rows=[];counts={t:0 for t in times}
    for ident,data in conn.execute('SELECT id,data FROM '+cat+' ORDER BY id'):
        try:
            row=json.loads(data);env_num(row['lat'],-90,90);env_num(row['lon'],-180,180)
            catalog[ident]=row;catalog_rows.append((ident,data))
        except (ValueError,TypeError,KeyError):result['errors'].append('無效裝置清單項目 '+str(ident)[:80])
    result['catalog_size']=len(catalog)
    manifest['catalog_sha256']=hashlib.sha256(registry_json(catalog_rows)).hexdigest()
    cols='payload,fetched,mask,devices,sealed' if kind=='pm25' else 'raw,samples,fetched,mask,sealed'
    for h in range(hour_of(start),hour_of(end)+1,HOUR):
        row=conn.execute('SELECT '+cols+' FROM '+table+' WHERE hour=?',(h,)).fetchone()
        if row is None:result['missing_hours']+=1;manifest[str(h)]=None;continue
        result['blocks']+=1
        try:
            n=[0]*slots
            if kind=='pm25':
                blob,fetched,mask,devices,sealed=row
                payload=json.loads(rc8_unzip(blob,MAX_BYTES));data,actual_mask=inspect_hour(payload)
                if devices!=len(data):raise ValueError('裝置數與原始回應不符。')
                seen=set()
                for ident,encoded in data.items():
                    key=str(int(ident,16))
                    if key in seen:raise ValueError('重複硬體 ID。')
                    seen.add(key)
                    for i,item in enumerate(split_slots(encoded)):
                        pm,flag,pos=decode_item(item)
                        if pm is not None and not flag and (pos is not None or key in catalog):n[i]+=1
                digest=hashlib.sha256(blob).hexdigest()
            else:
                raw,blob,fetched,mask,sealed=row
                source=parse_wind_hour(json.loads(rc8_unzip(raw,MAX_BYTES)))
                data=json.loads(rc8_unzip(blob,MAX_BYTES))
                if not isinstance(data,dict) or not data:raise ValueError('風場樣本空白。')
                for key,values in data.items():
                    if not isinstance(values,list) or len(values)!=6:raise ValueError('風場時間位置數異常。')
                    for i,v in enumerate(values):
                        if v is None:continue
                        if not isinstance(v,list) or len(v)!=2:raise ValueError('風場向量格式異常。')
                        env_num(v[0],0,998.999999999)
                        if v[1] is not None:env_num(v[1],0,360)
                        if key in catalog and wind_vector(*v) is not None:n[i]+=1
                # Wind archive merges prior samples. Latest response must be a subset,
                # not necessarily identical to the full merged series.
                for key,values in source.items():
                    if key not in data or any(v is not None and v!=data[key][i] for i,v in enumerate(values)):
                        raise ValueError('最新原始風標與合併樣本不符。')
                actual_mask=wind_mask(data);digest=hashlib.sha256(blob).hexdigest()
            if actual_mask!=mask or sealed not in (0,1) or (sealed and (mask!=(1<<slots)-1 or fetched<h+HOUR+step)):
                raise ValueError('時點遮罩或封存狀態不一致。')
            manifest[str(h)]={'sha256':digest,'fetched':fetched,'mask':mask}
            if kind=='wind':manifest[str(h)]['raw_sha256']=hashlib.sha256(raw).hexdigest()
            for i,num in enumerate(n):
                t=h+i*step
                if t in counts:counts[t]=num
        except Exception as exc:
            result['invalid_blocks']+=1;result['errors'].append(f'{iso_slot(h)}: {type(exc).__name__}: {str(exc)[:200]}')
    nums=sorted(counts.values());usable=sum(v>0 for v in nums)
    result.update(usable_slots=usable,coverage=usable/len(nums) if nums else 0.,min_usable_devices=nums[0] if nums else None,median_usable_devices=(nums[(len(nums)-1)//2]+nums[len(nums)//2])/2 if nums else None,max_usable_devices=nums[-1] if nums else None,manifest_sha256=hashlib.sha256(registry_json(manifest)).hexdigest())
    result['passed']=bool(nums and catalog and not result['errors'] and result['coverage']>=RC8_MIN_SLOT_COVERAGE)
    result['coverage_definition']='有至少一筆有效座標與觀測的時點占比；不代表測站完整度。'
    return result


def rc8_redecode_batch(source,run,config,raws):
    bbox=regional_bbox(','.join(map(str,config['bbox'])));w,s,e,n=bbox
    hours=config['hours'];step=config['step']
    if type(hours) is not int or not 1<=hours<=(72 if source=='geos' else 24):raise ValueError('來源擷取時數異常。')
    if source=='cams':
        if run is not None or not config['noncommercial']:raise ValueError('CAMS 起算或使用授權紀錄不符。')
        targets=regional_targets(bbox,config['spacing']);chunks=[targets[i:i+20] for i in range(0,len(targets),20)]
        if len(raws)!=len(chunks):raise ValueError('CAMS 原始回應數量不符。')
        rows=[]
        for raw,points in zip(raws,chunks):rows.extend(regional_cams_parse(json.loads(raw),points,hours))
        counts=Counter(r[0] for r in rows)
        if len(counts)!=hours or any(v!=len(targets) for v in counts.values()):raise ValueError('CAMS 時窗不一致。')
        return rows
    if regional_run(config['run_text'],source)!=run:raise ValueError('起算時間與擷取設定不符。')
    if source=='geos':
        if len(raws)!=2:raise ValueError('GEOS DAS/DODS 原始回應不完整。')
        regional_geos_metadata(raws[0],run)
        a=math.ceil((s+90)*4-1e-8);b=math.floor((n+90)*4+1e-8);c=math.ceil((w+180)*4-1e-8);f=min(1439,math.floor((e+180)*4+1e-8))
        if not 0<(b-a+1)*(f-c+1)*hours<=REGIONAL_MAX_ROWS or b<a or f<c:raise ValueError('GEOS 子網格超限。')
        return regional_geos_parse(raws[1],(hours,1,b-a+1,f-c+1),run,[i/4-90 for i in range(a,b+1)],[i/4-180 for i in range(c,f+1)])
    if type(step) is not int or not 0<=step<=90 or (source=='ifs' and step%3):raise ValueError('風場 step 異常。')
    if source=='gfs':
        if len(raws)!=1:raise ValueError('GFS 回應數量不符。')
        raw=raws[0]
    else:
        if len(raws)!=3:raise ValueError('IFS index/U/V 回應不完整。')
        ranges=regional_ifs_ranges(raws[0])
        if any(len(raw)!=hi-lo+1 for raw,(lo,hi) in zip(raws[1:],ranges)):raise ValueError('IFS range 長度不符。')
        raw=b''.join(raws[1:])
    regional_grib_framing(raw)
    return regional_wind_rows(regional_grib_records(raw),run,run+step*3600,bbox)


def rc8_source_audit(conn,tables,start,end,source):
    result=dict(batches=0,verified_batches=0,valid_samples=0,distinct_valid_times=0,last_attempt=None,errors=[],passed=False)
    required={'regional_raw','regional_receipts','regional_batches','regional_samples','regional_attempts'}
    if not required<=tables:result['errors'].append('缺少區域來源封存表。');return result
    a=conn.execute('SELECT id,finished,status FROM regional_attempts WHERE source=? ORDER BY finished DESC,rowid DESC LIMIT 1',(source,)).fetchone()
    if a:result['last_attempt']=dict(id=a[0],finished=a[1],status=a[2])
    # Audit all relevant batches, not only the newest successful download.
    selected=conn.execute('''SELECT b.id,b.run,b.received,b.metadata,b.receipt_ids,b.rows,b.missing FROM regional_batches b WHERE source=? AND EXISTS(SELECT 1 FROM regional_samples s WHERE s.batch_id=b.id AND valid BETWEEN ? AND ?) ORDER BY b.id LIMIT ?''',(source,start,end,RC8_MAX_BATCHES+1)).fetchall()
    if len(selected)>RC8_MAX_BATCHES:result['errors'].append('超過單來源 1000 批次驗收上限，請縮短期間。');return result
    result['batches']=len(selected);valid_times=set()
    if not selected:result['errors'].append('驗收期間沒有標準化資料批次。')
    for ident,run,received,meta,receipt_ids,expected_rows,expected_missing in selected:
        try:
            ids=json.loads(receipt_ids);metadata=json.loads(meta)
            if not isinstance(ids,list) or not ids or len(ids)>5 or len(set(ids))!=len(ids):raise ValueError('回應識別清單異常。')
            if not isinstance(metadata,dict) or metadata.get('unit')!=REGIONAL_SOURCES[source]['unit'] or metadata.get('product')!=REGIONAL_SOURCES[source]['product']:raise ValueError('產品或單位不符。')
            attempt=conn.execute("SELECT config FROM regional_attempts WHERE batch_id=? AND source=? AND status='normalized' AND receipts=? ORDER BY finished,rowid LIMIT 1",(ident,source,receipt_ids)).fetchone()
            if not attempt:raise ValueError('缺少標準化成功的擷取紀錄。')
            config=json.loads(attempt[0]);raws=[];hashes=[];stamps=[];ranges=[]
            expected_host=urlsplit(REGIONAL_SOURCES[source]['url']).hostname
            for rid in ids:
                rec=conn.execute('SELECT r.url,r.received,r.sha256,r.http_status,r.range_header,p.payload,p.size FROM regional_receipts r JOIN regional_raw p ON p.sha256=r.sha256 WHERE r.id=? AND r.source=?',(rid,source)).fetchone()
                if not rec:raise ValueError('原始回應缺漏。')
                url,stamp,digest,status,header,blob,size=rec
                parts=urlsplit(url)
                if parts.scheme!='https' or parts.hostname!=expected_host or not parts.path.startswith(urlsplit(REGIONAL_SOURCES[source]['url']).path):raise ValueError('來源網址非預期官方端點。')
                if (status!=206 if header else status!=200):raise ValueError('HTTP 狀態與 range 不符。')
                raw=rc8_unzip(blob,REGIONAL_MAX_BYTES)
                if not raw or len(raw)!=size or hashlib.sha256(raw).hexdigest()!=digest:raise ValueError('原始資料大小或雜湊不符。')
                raws.append(raw);hashes.append(digest);stamps.append(stamp);ranges.append(header)
            if source=='ifs':
                expected=['']+[f'bytes={lo}-{hi}' for lo,hi in regional_ifs_ranges(raws[0])]
                if ranges!=expected:raise ValueError('IFS range 記錄不符。')
            elif any(ranges):raise ValueError('非 IFS 來源出現非預期 range。')
            if received!=max(stamps) or received>time.time()+1 or (run is not None and run>received):raise ValueError('取得時間不一致。')
            rows=rc8_redecode_batch(source,run,config,raws)
            if not 0<len(rows)<=REGIONAL_MAX_ROWS or len(rows)!=expected_rows:raise ValueError('重解碼筆數不符。')
            # Batch ID is computed over original order, before SQLite numeric coercion.
            if hashlib.sha256(registry_json([source,run,meta,hashes,rows])).hexdigest()!=ident:raise ValueError('重解碼批次識別不符。')
            stored=conn.execute('SELECT valid,lat,lon,pm25,u,v FROM regional_samples WHERE batch_id=? ORDER BY valid,lat,lon',(ident,)).fetchall()
            if sorted(rows,key=lambda r:r[:3])!=stored:raise ValueError('標準化樣本與原始回應重解碼不符。')
            missing=sum(r[3] is None if REGIONAL_SOURCES[source]['kind']=='pm25' else r[4] is None or r[5] is None for r in rows)
            if missing!=expected_missing:raise ValueError('缺值筆數不符。')
            result['verified_batches']+=1
            for r in rows:
                if start<=r[0]<=end and (r[3] is not None if REGIONAL_SOURCES[source]['kind']=='pm25' else r[4] is not None and r[5] is not None):
                    result['valid_samples']+=1;valid_times.add(r[0])
        except Exception as exc:result['errors'].append(f'{ident}: {type(exc).__name__}: {str(exc)[:250]}')
    result['distinct_valid_times']=len(valid_times)
    result['passed']=bool(selected and result['verified_batches']==len(selected) and result['valid_samples'] and not result['errors'])
    return result


def rc8_fusion_replay(conn,path,kind,start,end):
    if not path:return dict(passed=False,reason='未提供 RC7 融合報告。')
    try:
        r=rc8_json_file(path);digest=r['result_sha256'];actual=hashlib.sha256(registry_json({k:v for k,v in r.items() if k!='result_sha256'})).hexdigest()
        if digest!=actual or r['protocol']!=REGIONAL_FUSION_PROTOCOL or r['config']['kind']!=kind:raise ValueError('融合報告雜湊、協定或類型不符。')
        c=r['config']
        if c['start']!=start or c['end']!=end:raise ValueError('融合報告期間須與驗收期間完全一致。')
        regional_bbox(','.join(map(str,c['bbox']))) # validate without changing original numeric representation
        if any(type(v) not in (int,float) for v in c['bbox']):raise ValueError('融合報告座標格式不符。')
        replay=regional_fusion(kind,c['start'],c['end'],tuple(c['bbox']),c['spacing'],c['stride_minutes'],c['lead_minutes'] or 60,c['tolerance_seconds'],c['max_distance_km'],c['reference_distance_km'],c['wind_assumption'],c['allow_unknown_run'],c['retrospective'],audit_conn=conn)
        same=replay['result_sha256']==digest
        passed=same and replay['decision']=='diagnostic_pass' and not c['retrospective']
        return dict(passed=passed,reproduced=same,decision=replay['decision'],report_sha256=digest,replay_sha256=replay['result_sha256'],config=c,fit=replay['fit'],reason='' if passed else '報告不可重現、未通過或僅為事後診斷。',strict_run_known=not c['allow_unknown_run'])
    except Exception as exc:return dict(passed=False,reason=f'{type(exc).__name__}: {str(exc)[:300]}')


def rc8_model_replay(conn,tables,ident,start,end):
    if not ident:return dict(passed=False,reason='未指定 RC8 統一模型驗收 ID。')
    if 'model_validation_runs' not in tables:return dict(passed=False,reason='缺少模型登錄簿。')
    try:
        r,m=registry_read(conn,ident);ok,why=registry_eligible(r,m)
        out=dict(passed=False,eligible=ok,reason=why,metadata=m,decision=r.get('decision'),selected_model=r.get('selected_model'))
        if not ok:return out
        cfg=r['config']
        if cfg['start']<start or cfg['end']+cfg['minutes']*60>end:raise ValueError('模型驗收起算及目標時間須落在稽核範圍內。')
        if r.get('protocol')==RC10_PROTOCOL:
            replay=rc10_replay_registered(conn,r)
            return {**out,'passed':True,'reproduced':True,'replay_sha256':replay['result_sha256'],'scope':{k:cfg[k] for k in ('lat','lon','radius','minutes','start','end')},'reason':''}
        # Revalidate all model parameters without creating or importing tables.
        validated=validate_release_backtest({**cfg,'assumption':'from_mps'});validated.pop('release_validation',None)
        validated.update(unified_validation=True,include_grid=cfg['include_grid'],include_environment=cfg['include_environment'])
        if cfg['include_environment']:validated['environment_dataset_id']=cfg['environment_dataset_id']
        if validated!=cfg:raise ValueError('模型驗收參數不符。')
        replay=run_unified_backtest(cfg,threading.Event(),lambda *_:None,audit_conn=conn)
        # Only the execution start wall-clock is expected to differ.
        canonical=lambda x:hashlib.sha256(registry_json({k:v for k,v in x.items() if k!='started'})).hexdigest()
        same=canonical(r)==canonical(replay)
        out.update(passed=bool(same and replay['decision']=='retrospective_pass'),reproduced=same,original_sha256=canonical(r),replay_sha256=canonical(replay),scope={k:cfg[k] for k in ('lat','lon','radius','minutes','start','end')},reason='' if same else '模型結果或資料版本已變更。')
        return out
    except Exception as exc:return dict(passed=False,reason=f'{type(exc).__name__}: {str(exc)[:300]}')


def rc8_ledger_audit(conn,tables,ident,now):
    if not ident or not {'model_validation_runs','model_prediction_ledger','model_deployment_state'}<=tables:return dict(passed=False,reason='缺少指定模型或前瞻紀錄。')
    try:
        r,m=registry_read(conn,ident);cfg=r['config'];active=conn.execute('SELECT run_id FROM model_deployment_state WHERE singleton=1').fetchone()[0]
        total=scored=0;archive=None
        # Match the existing 28-complete-Taipei-day statistical window.
        midnight=int(datetime.fromtimestamp(now,TAIPEI).replace(hour=0,minute=0,second=0,microsecond=0).timestamp())
        for slot,target,issued,blob,digest,done,score in conn.execute('SELECT slot,target,issued,prediction,prediction_sha,scored,score FROM model_prediction_ledger WHERE run_id=? AND slot>=? AND slot<? ORDER BY slot',(ident,midnight-28*86400,midnight)):
            total+=1
            raw=rc8_unzip(blob,64*1024*1024)
            if hashlib.sha256(raw).hexdigest()!=digest or not slot<=issued<target or target!=slot+cfg['minutes']*60 or slot<=cfg['end']+cfg['minutes']*60:raise ValueError('前瞻預測雜湊或時間不符。')
            p=json.loads(raw)
            if p['result_sha']!=m['result_sha'] or p['model']!=r['selected_model'] or not p['points'] or not p['origin']:raise ValueError('前瞻預測模型或輸入不符。')
            origin={v['hardware_id']:v for v in p['origin']};points={v['hardware_id']:v for v in p['points']}
            if len(origin)!=len(p['origin']) or len(points)!=len(p['points']) or not points.keys()<=origin.keys():raise ValueError('前瞻裝置配對異常。')
            for v in [*origin.values(),*points.values()]:
                env_num(v['pm25'],0,1e9);env_num(v['lat'],-90,90);env_num(v['lon'],-180,180)
            if r.get('protocol')==RC10_PROTOCOL:
                rc10_verify_ledger(conn,r,slot,issued,p)
            if (done is None)!=(score is None):raise ValueError('評分時間與內容不一致。')
            if done is not None:
                if not target<=done<=now:raise ValueError('評分時間異常。')
                v=json.loads(rc8_unzip(score,64*1024*1024));n=v['model']['n'];eligible=v['eligible']
                if not 0<=n<=eligible<=len(origin) or n!=v['baseline']['n'] or n>len(points) or eligible==0 or not math.isclose(v['coverage'],n/eligible):raise ValueError('前瞻評分配對或覆蓋率不符。')
                for k in ('model','baseline'):
                    if n:
                        for metric in ('mae','rmse'):env_num(v[k][metric],0,1e9)
                        if v[k]['mae']>v[k]['rmse']+1e-9:raise ValueError('MAE 大於 RMSE。')
                # Existing ledger stores aggregate scores, not target observations;
                # verify exact score only when its saved target manifest still matches.
                if archive is None:archive=ReleaseArchive(conn)
                actual=archive.snapshot(target,cfg['lat'],cfg['lon'],cfg['radius'])
                # RC4 uses a cumulative manifest across a batch. Only the
                # catalogues and this target's hour are needed to reproduce it.
                keys=('wot_catalog','wind_catalog',f'pm:{hour_of(target)}')
                if any(k not in v['target_manifest'] or v['target_manifest'][k]!=archive.manifest.get(k) for k in keys):raise ValueError('目標觀測版本已改變，既有評分不可完整重現。')
                if not actual:raise ValueError('缺少前瞻評分目標觀測。')
                by={x['hardware_id']:x for x in actual['rows']};model=ErrorMetrics();base=ErrorMetrics();count=0
                for key,o in origin.items():
                    y=by.get(key)
                    if y is None or distance_m(o['lat'],o['lon'],y['lat'],y['lon'])>100:continue
                    count+=1
                    if key in points:model.add(points[key]['pm25'],y['pm25']);base.add(o['pm25'],y['pm25'])
                if count!=eligible or registry_json(model.result())!=registry_json(v['model']) or registry_json(base.result())!=registry_json(v['baseline']):raise ValueError('前瞻評分重算不一致。')
                scored+=1
        stats=registry_reliability(ident,now,audit_conn=conn)
        robust=bool(stats['sufficient'] and stats['intervals'] and all(i['delta_ci'] is not None and i['delta_ci'][1]<0 and i['skill_ci'] is not None and i['skill_ci'][0]>0 for i in stats['intervals']))
        passed=active==ident and robust and stats['recent_sufficient'] and not stats['warning'] and not stats['robust_worse']
        return dict(passed=passed,active=active,total=total,verified_scores=scored,statistics=stats,robust_improvement=robust,reason='' if passed else '未部署、前瞻樣本不足、改善不穩健或近期劣化。')
    except Exception as exc:return dict(passed=False,reason=f'{type(exc).__name__}: {str(exc)[:300]}')


def release_evidence_audit(path,start,end,pm_report=None,wind_report=None,model_id=None):
    start,end=env_time(start),env_time(end);now=int(time.time())
    if start%STEP or end%STEP or not start<=end<=expected_slot(now) or end-start>30*86400:raise ValueError('驗收起訖須為已到達的五分鐘時點，最多 30 天。')
    result=dict(protocol='aq-release-evidence-audit-rc10-v1',code_sha256=RC4_CODE_SHA,started=now,period=dict(start=start,end=end),database=str(Path(path).resolve()),checks={},stable_ready=False,decision='blocked',warning='唯讀本機證據稽核；無法證明資料來自真實官方服務或尚未被事後修改。即使全部工程檢查通過，也不代表完成科學驗證；融合模型必須以 RC10 登錄及前瞻證據另行驗證。')
    checks=result['checks']
    if not Path(path).is_file():checks['database']=dict(passed=False,reason='資料庫不存在；未建立空資料庫。')
    else:
        try:
            with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=15)) as conn:
                conn.execute('PRAGMA query_only=ON');conn.execute('BEGIN')
                tables={r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                integrity=[r[0] for r in conn.execute('PRAGMA quick_check')]
                checks['database']=dict(passed=integrity==['ok'],integrity=integrity,tables=sorted(tables))
                if checks['database']['passed']:
                    for k in ('pm25','wind'):checks['wot_'+k]=rc8_history_audit(conn,tables,start,end,k)
                    for source in REGIONAL_SOURCES:checks['source_'+source]=rc8_source_audit(conn,tables,start,end,source)
                    hybrid=None
                    if model_id and 'model_validation_runs' in tables:
                        try:
                            candidate,_=registry_read(conn,model_id)
                            if candidate.get('protocol')==RC10_PROTOCOL:hybrid=candidate
                        except (ValueError,KeyError,TypeError,OSError):pass
                    for kind,report in [('pm25',pm_report),('wind',wind_report)]:
                        if hybrid:
                            fc=hybrid['source_fits'][kind]['config']
                            check=rc8_fusion_replay(conn,report,kind,fc['start'],fc['end'])
                            if not start<=fc['start']<=fc['end']<=end or check.get('report_sha256')!=hybrid['source_fits'][kind]['sha256']:
                                check.update(passed=False,reason='來源校準期不在稽核範圍或報告與部署紀錄不符。')
                            checks['fusion_'+kind]=check
                        else:checks['fusion_'+kind]=rc8_fusion_replay(conn,report,kind,start,end)
                    checks['model']=rc8_model_replay(conn,tables,model_id,start,end)
                    checks['prospective']=rc8_ledger_audit(conn,tables,model_id,now)
                    # Scope and lead must be aligned before evidence can be compared.
                    f1,f2=checks['fusion_pm25'],checks['fusion_wind'];scope=checks['model'].get('scope')
                    compatible=False
                    if f1.get('passed') and f2.get('passed') and scope:
                        a,b=f1['config'],f2['config'];w,s,e,n=a['bbox'];lat,lon=scope['lat'],scope['lon']
                        margin=scope['radius']*1000/6371008.8;dy=math.degrees(margin);dx=math.degrees(math.asin(min(1.,math.sin(margin)/max(1e-12,math.cos(math.radians(lat))))))
                        compatible=bool(a['bbox']==b['bbox'] and a['lead_minutes']==b['lead_minutes']==scope['minutes'] and s<=lat-dy<=lat+dy<=n and w<=lon-dx<=lon+dx<=e)
                    if hybrid and compatible:
                        compatible=scope['start']>max(x['config']['end']+max(3600,x['config']['purge_seconds']) for x in hybrid['source_fits'].values())
                    checks['scope_alignment']=dict(passed=compatible,reason='' if compatible else '兩份融合報告的區域及提前時間須一致，且涵蓋模型完整搜尋半徑、提前時間等於預測長度；融合模型須隔離來源研究期。')
                    if model_id and not hybrid:
                        checks['hybrid_integration']=dict(passed=False,reason='RC10 發布審查須指定已登錄的融合模型；舊候選仍可進行原有診斷。')
        except Exception as exc:checks['audit_execution']=dict(passed=False,reason=f'{type(exc).__name__}: {str(exc)[:300]}')
    expected=['database','wot_pm25','wot_wind',*('source_'+s for s in REGIONAL_SOURCES),'fusion_pm25','fusion_wind','model','prospective','scope_alignment']
    for k in expected:checks.setdefault(k,dict(passed=False,reason='上游資料庫檢查未通過，未執行。'))
    result['blockers']=[k for k,v in checks.items() if not v.get('passed')]
    if not result['blockers']:result['decision']='ready_for_manual_review'
    result['finished']=int(time.time());result['result_sha256']=hashlib.sha256(registry_json(result)).hexdigest()
    return result


def release_audit_cli(args):
    if not args.release_audit_start or not args.release_audit_end:raise ValueError('須指定 --release-audit-start 與 --release-audit-end。')
    output=Path(args.release_audit_output) if args.release_audit_output else None
    if output and output.exists():raise ValueError('驗收報告已存在，不覆蓋。')
    result=release_evidence_audit(args.release_audit_db or DB_PATH,args.release_audit_start,args.release_audit_end,args.release_audit_pm25_report,args.release_audit_wind_report,args.release_audit_model)
    out=json.dumps(result,ensure_ascii=False,allow_nan=False,indent=2)
    if output:
        with output.open('x',encoding='utf-8') as f:f.write(out+'\n')
        print(f'RC8: {result["decision"]}；{len(result["blockers"])} 個阻擋項目；報告 {output}',flush=True)
    else:print(out)
    return 1 if result['blockers'] else 0


# V2.0 RC9: opt-in regional fusion transport research. Uses the existing
# physical transport kernel, not a replacement for the deployed/default model.
RC9_PROTOCOL='aq-regional-fused-transport-v1'
RC9_MODELS=('idw50','persistence','fused_wind_transport','regional_pm25','hybrid')


def rc9_digest(result):
    return hashlib.sha256(registry_json({k:v for k,v in result.items() if k!='result_sha256'})).hexdigest()


def rc9_scope(bbox,lat,lon,radius):
    w,s,e,n=bbox
    # Same local projection as forecast_model; geographic circle also checked.
    dy=math.degrees(radius*1000/6371008.8)
    if abs(lat)+dy>=89:raise ValueError('區域傳輸不支援極區。')
    dx=max(dy/math.cos(math.radians(lat)),math.degrees(math.asin(math.sin(math.radians(dy))/math.cos(math.radians(lat)))))
    if not (s<=lat-dy and lat+dy<=n and w<=lon-dx and lon+dx<=e):raise ValueError('研究半徑必須完整位於兩份來源融合報告範圍內。')


def rc9_load_fits(conn,pm_path,wind_path,minutes,lat,lon,radius):
    fits={}
    for kind,path in (('pm25',pm_path),('wind',wind_path)):
        raw=rc8_json_file(path);cfg=raw['config']
        evidence=rc8_fusion_replay(conn,path,kind,cfg['start'],cfg['end'])
        if not evidence.get('passed'):raise ValueError(f'{kind} RC7 報告未通過重現：{evidence.get("reason", "")}')
        if cfg['lead_minutes']!=minutes:raise ValueError('兩份 RC7 提前時間須等於本次預測長度。')
        fit=evidence['fit'];dim=1 if kind=='pm25' else 2
        if len(fit['weights'])!=2 or abs(sum(fit['weights'])-1)>1e-9 or any(not 0<=v<=1 for v in fit['weights']) or len(fit['bias'])!=2 or any(len(v)!=dim or any(not math.isfinite(x) for x in v) for v in fit['bias']):raise ValueError('來源校準係數不合法。')
        rc9_scope(cfg['bbox'],lat,lon,radius)
        fits[kind]=dict(config=cfg,fit=fit,sha256=evidence['report_sha256'])
    if fits['pm25']['config']['bbox']!=fits['wind']['config']['bbox']:raise ValueError('兩份來源融合報告 bbox 須一致。')
    # A later experiment cannot reuse the calibration/screening/test labels of RC7.
    latest=max(x['config']['end']+max(3600,x['config']['purge_seconds']) for x in fits.values())
    return fits,latest


def rc9_external(conn,kind,valid,cut,fit,targets):
    cfg=fit['config'];w,s,e,n=cfg['bbox'];km=cfg['max_distance_km'];pad=km/110
    mx=max(abs(s),abs(n))+pad;lp=180 if mx>=89 else min(180,pad/max(.001,math.cos(math.radians(mx))))
    bounds=(max(-90,s-pad),min(90,n+pad),max(-180,w-lp),min(180,e+lp))
    sources=[k for k,v in REGIONAL_SOURCES.items() if v['kind']==kind];data=[];meta={}
    for src in sources:
        rows,m=fusion_source_rows(conn,src,valid,cut,bounds,cfg['tolerance_seconds'],cfg['allow_unknown_run'])
        # Even an as-of forecast must not select an invalid pre-run valid time.
        if m and (m['received']>cut or (m['run'] is not None and (m['run']>cut or m['valid']<m['run']))):raise ValueError('外部模式時間不一致。')
        lo,hi=(0,10000) if kind=='pm25' else (-150,150)
        rows=[r for r in rows if all(isinstance(v,(int,float)) and math.isfinite(v) and lo<=v<=hi for v in fusion_vectors(kind,r))]
        data.append(fusion_nearest(rows,targets,km));meta[src]=m
    out=[]
    for target,a,b in zip(targets,*data):
        if not a or not b or not (s<=target[0]<=n and w<=target[1]<=e):out.append(None);continue
        value=fusion_predictions(kind,[fusion_vectors(kind,a[0]),fusion_vectors(kind,b[0])],fit['fit'])['fusion']
        if not all(math.isfinite(v) for v in value):out.append(None);continue
        out.append((value,[dict(source=src,valid=r[0][0],lat=r[0][1],lon=r[0][2],distance_m=r[1]) for src,r in zip(sources,(a,b))]))
    return out,meta


def rc9_origin(arc,slot,lat,lon,radius,minutes,fits,alpha=None,issued=None,origin=None):
    # No target observation is read here. Issued is set for prospective inference.
    if origin is None:origin=arc.snapshot(slot,lat,lon,radius,True)
    target=slot+minutes*60
    result=dict(slot=slot,target_slot=target,rows=[],source_metadata={},reason='',wind_anchor_count=0)
    if not origin or not origin['rows']:
        result['reason']='起算 PM2.5 缺漏';return result
    if issued is not None:
        manifest=arc.manifest.get(f'pm:{hour_of(slot)}')
        if not manifest or not slot<=manifest['fetched']<=issued:raise ValueError('起算觀測封存時間不符合實際發出時間。')
    w,s,e,n=fits['wind']['config']['bbox'];anchors=sorted({(p['lat'],p['lon']) for p in arc.wind_catalog.values() if s<=p['lat']<=n and w<=p['lon']<=e})
    if len(anchors)>2000:raise ValueError('風場取樣錨點超過 2000，請縮小研究區域。')
    # Wind calibration was made at a given forecast lead: use wind valid at
    # origin, issued no later than origin minus that lead (not target wind).
    vectors,meta=rc9_external(arc.conn,'wind',slot,slot-minutes*60,fits['wind'],anchors)
    result['source_metadata']['wind']=meta;points=[]
    for (y,x),item in zip(anchors,vectors):
        if item is None:continue
        u,v=item[0];speed=math.hypot(u,v)
        if speed>60:continue # existing transport kernel's accepted wind range
        direction=math.degrees(math.atan2(-u,-v))%360 if speed else 0.
        points.append(dict(lat=y,lon=x,speed=speed,direction=direction))
    result['wind_anchor_count']=len(points)
    local=arc.wind(slot)
    if issued is not None:
        m=arc.manifest.get(f'wind:{hour_of(slot)}')
        if not m or not local['wind_slot']<=m['fetched']<=issued:local={'available':False}
    def run(wind):
        if not wind.get('available'):return {}
        try:return {p['hardware_id']:p for p in forecast_model(origin,wind,minutes,50)['points']}
        except ValueError:return {}
    base=run(local)
    transported=run(dict(available=len(points)>=2,slot=slot,wind_slot=slot,points=points,regional_bounds=(w,s,e,n)))
    # Reject paths with endpoints outside calibrated scope, in addition to
    # per-step region checks inside the transport kernel.
    transported={k:p for k,p in transported.items() if s<=p['back_lat']<=n and w<=p['back_lon']<=e}
    targets=[(p['lat'],p['lon']) for p in origin['rows']]
    external,meta=rc9_external(arc.conn,'pm25',target,slot,fits['pm25'],targets);result['source_metadata']['pm25']=meta
    for p,q in zip(origin['rows'],external):
        k=p['hardware_id'];a=transported.get(k);b=base.get(k)
        v=dict(persistence=p['pm25'],idw50=b['pm25'] if b else None,fused_wind_transport=a['pm25'] if a else None,regional_pm25=q[0][0] if q else None,hybrid=None)
        if alpha is not None and a is not None and q is not None:v['hybrid']=alpha*a['pm25']+(1-alpha)*q[0][0]
        result['rows'].append(dict(hardware_id=k,lat=p['lat'],lon=p['lon'],predictions=v,pm25_matches=q[1] if q else None,back_lat=a['back_lat'] if a else None,back_lon=a['back_lon'] if a else None,transport_m=a['transport_m'] if a else None,support_count=a['support_count'] if a else None))
    if not any(p['predictions']['fused_wind_transport'] is not None and p['predictions']['regional_pm25'] is not None for p in result['rows']):result['reason']='外部風場／PM2.5 或原有空間支持不足'
    return result


def rc9_gate(phase,skill=False):
    p=phase;ms=p['metrics'];checks=dict(pairs=p['common']>=100,origins=p['scored_origins']>=10,coverage=p['eligible']>0 and p['common']/p['eligible']>=.8,time_coverage=p['scored_origins']/p['planned']>=.8)
    if skill:
        f=ms['hybrid'];b=ms['persistence'];checks.update(persistence_skill=bool(b['mae'] and f['mae'] is not None and f['mae']<=.95*b['mae']),not_worse_mae=f['mae'] is not None and all(ms[k]['mae'] is not None and f['mae']<=ms[k]['mae']+1e-10 for k in RC9_MODELS if k!='hybrid'),not_worse_rmse=f['rmse'] is not None and all(ms[k]['rmse'] is not None and f['rmse']<=ms[k]['rmse']+1e-10 for k in RC9_MODELS if k!='hybrid'))
    return dict(passed=all(checks.values()),checks=checks)


def rc9_backtest(conn,fits,earliest,config):
    a,b,h,stride,lat,lon,radius=(config[k] for k in ('start','end','minutes','stride','lat','lon','radius'))
    if a<=earliest:raise ValueError('RC9 起算期間須晚於兩份 RC7 完整研究期間及隔離間距。')
    times=list(range(a,b+1,stride*60));b1,b2=times[len(times)*3//5],times[len(times)*4//5]
    gap=max(h*60,3600+2*max(x['config']['tolerance_seconds'] for x in fits.values()))
    parts={'calibration':[t for t in times if t+gap<b1],'screening':[t for t in times if b1<=t and t+gap<b2],'test':[t for t in times if t>=b2]}
    if min(map(len,parts.values()))<10:raise ValueError('隔離後每階段須至少 10 個時點。')
    arc=ReleaseArchive(conn);alpha=None;decision='insufficient';phases={};series=[];num=den=0.
    for phase,slots in parts.items():
        metrics={k:ErrorMetrics() for k in RC9_MODELS if phase!='calibration' or k!='hybrid'};own=Counter();common=eligible=scored=0
        for slot in slots:
            p=rc9_origin(arc,slot,lat,lon,radius,h,fits,alpha)
            # All predictions are frozen before reading the target observation.
            actual=arc.snapshot(slot+h*60,lat,lon,radius);lookup={r['hardware_id']:r for r in actual['rows']} if actual else {}
            c=e=0;per={k:ErrorMetrics() for k in metrics}
            for row in p['rows']:
                y=lookup.get(row['hardware_id']);v=row['predictions']
                if y is None or distance_m(row['lat'],row['lon'],y['lat'],y['lon'])>100:continue
                y=y['pm25'];eligible+=1;e+=1
                for k in metrics:own[k]+=int(v[k] is not None)
                if any(v[k] is None for k in metrics):continue
                common+=1;c+=1
                for k,m in metrics.items():m.add(v[k],y);per[k].add(v[k],y)
                if phase=='calibration':
                    d=v['fused_wind_transport']-v['regional_pm25'];num+=d*(y-v['regional_pm25']);den+=d*d
            scored+=int(c>0);series.append(dict(phase=phase,slot=slot,target_slot=slot+h*60,eligible=e,common=c,source_metadata=p['source_metadata'],wind_anchor_count=p['wind_anchor_count'],reason=p['reason'],metrics={k:m.result() for k,m in per.items()}))
        r=dict(planned=len(slots),scored_origins=scored,eligible=eligible,common=common,coverage=common/eligible if eligible else None,own_paired=dict(own),metrics={k:m.result() for k,m in metrics.items()});r['gate']=rc9_gate(r,phase!='calibration');phases[phase]=r
        if not r['gate']['passed']:
            decision={'calibration':'insufficient','screening':'screening_failed','test':'test_failed'}[phase];break
        if phase=='calibration':
            if den<=1e-12*common:decision='unidentifiable';break
            alpha=max(0.,min(1.,num/den))
        elif phase=='test':decision='diagnostic_pass'
    result=dict(protocol=RC9_PROTOCOL,code_sha256=RC4_CODE_SHA,config=config,source_reports={k:v['sha256'] for k,v in fits.items()},source_fits=fits,alpha=alpha,decision=decision,phases=phases,series=series,manifest=arc.manifest,embargoed=len(times)-sum(map(len,parts.values())),deployable=False,warning='研究性回溯：WoT 封存及座標可能事後更新；外部風場在起算時有效、固定不變，使用風標位置作為取樣錨點；外部 PM2.5 在目標時有效、於起算前取得。CAMS 起算未知例外。未接入地圖部署或前瞻登錄簿。')
    result['result_sha256']=rc9_digest(result);return result


def rc9_cli(args):
    if not all((args.fusion_transport_pm25_report,args.fusion_transport_wind_report,args.fusion_transport_start,args.fusion_transport_output)) or not args.regional_wind_assumption or not args.regional_fusion_allow_unknown_run:raise ValueError('須指定兩份 RC7 報告、起算時間、輸出，並確認 WoT 風向與 CAMS 未知起算例外。')
    h=args.fusion_transport_minutes;lat=args.fusion_transport_lat;lon=args.fusion_transport_lon;r=args.fusion_transport_radius;stride=args.fusion_transport_stride
    if h not in FORECAST_HORIZONS or stride not in BACKTEST_INTERVALS or lat is None or lon is None or not all(map(math.isfinite,(lat,lon,r))) or not -89<lat<89 or not -180<=lon<=180 or not 0<r<=100:raise ValueError('預測長度、中心、半徑或抽樣間隔不符。')
    a=env_time(args.fusion_transport_start);output=Path(args.fusion_transport_output);path=Path(args.fusion_transport_db or DB_PATH)
    if output.exists():raise ValueError('輸出檔已存在，不覆蓋。')
    if not path.is_file():raise ValueError('本機資料庫不存在，不自動建立。')
    if a%STEP:raise ValueError('起算時間須為五分鐘刻度。')
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=15)) as conn:
        conn.execute('PRAGMA query_only=ON');conn.execute('BEGIN')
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


# RC10: replayed regional hybrid candidates use the existing model registry.
RC10_PROTOCOL='aq-regional-hybrid-deployment-v1'
RC9_ORIGINAL_CODE='47c99cb6fb51076b896555381001a5d4e0c3b07d037bbe9dc8b397bcafd23c31'


def rc10_canonical(r):
    return hashlib.sha256(registry_json({k:v for k,v in r.items() if k not in ('code_sha256','result_sha256')})).hexdigest()


def rc10_config(c):
    if set(c)!=set(('start','end','minutes','stride','lat','lon','radius')):raise ValueError('融合候選設定欄位不符。')
    a,b,h,step,lat,lon,r=(c[k] for k in ('start','end','minutes','stride','lat','lon','radius'))
    if any(type(v) is not int for v in (a,b,h,step)) or h not in FORECAST_HORIZONS or step not in BACKTEST_INTERVALS or a%STEP or b%STEP or not a<=b or b+h*60>expected_slot() or b-a>30*86400 or not 50<=(b-a)//(step*60)+1<=288:raise ValueError('融合候選時間設定不符。')
    if any(type(v) not in (int,float) or not math.isfinite(v) for v in (lat,lon,r)) or not -89<lat<89 or not -180<=lon<=180 or not 0<r<=100:raise ValueError('融合候選地理設定不符。')
    return c


def rc10_register(model_path,pm_path,wind_path):
    old=rc8_json_file(model_path);cfg=rc10_config(old['config'])
    if old.get('protocol')!=RC9_PROTOCOL or old.get('code_sha256') not in (RC9_ORIGINAL_CODE,'f22ff55a46f8c652abb5c624ffad17af2b76342a83261a0e505dfe56157657d0',RC4_CODE_SHA) or old.get('result_sha256')!=rc9_digest(old) or old.get('decision')!='diagnostic_pass':raise ValueError('RC9 報告版本、雜湊或驗收結果不符。')
    if not DB_PATH.is_file():raise ValueError('本機資料庫不存在。')
    with closing(sqlite3.connect(DB_PATH.resolve().as_uri()+'?mode=ro',uri=True,timeout=15)) as conn:
        conn.execute('PRAGMA query_only=ON');conn.execute('BEGIN')
        fits,earliest=rc9_load_fits(conn,pm_path,wind_path,cfg['minutes'],cfg['lat'],cfg['lon'],cfg['radius'])
        replay=rc9_backtest(conn,fits,earliest,cfg)
        if replay['decision']!='diagnostic_pass' or rc10_canonical(replay)!=rc10_canonical(old):raise ValueError('RC9 報告無法在本版精確重現。')
    # Store complete replay, plus minimal adapter for shared registry and UI.
    result=dict(protocol=RC10_PROTOCOL,unified_validation=True,config=cfg,decision='retrospective_pass',selected_model='hybrid:50',source_fits=fits,alpha=replay['alpha'],series=replay['series'],phases={**replay['phases'],'test':{**replay['phases']['test'],'models':[dict(id='hybrid:50',metrics=replay['phases']['test']['metrics']['hybrid'])]}},replay=replay,original_report_sha256=old['result_sha256'],warning='實驗性部署，真實來源及保留期獨立性需人工確認；非科學驗證。')
    ident=uuid.uuid4().hex
    save_model_validation(ident,result)
    with closing(db()) as conn:
        r,m=registry_read(conn,ident);ok,why=registry_eligible(r,m)
    return dict(id=ident,eligible=ok,reason=why,active_unchanged=True,alpha=replay['alpha'])


def rc10_eligible(r):
    try:
        p=r['replay'];cfg=rc10_config(r['config'])
        if r['selected_model']!='hybrid:50' or r['decision']!='retrospective_pass' or p['protocol']!=RC9_PROTOCOL or p['code_sha256']!=RC4_CODE_SHA or p['result_sha256']!=rc9_digest(p) or p['decision']!='diagnostic_pass' or p['config']!=cfg or p['source_fits']!=r['source_fits'] or p['alpha']!=r['alpha'] or not 0<=r['alpha']<=1 or p['series']!=r['series']:raise ValueError('融合登錄紀錄不一致。')
        if not all(p['phases'][k]['gate']['passed'] for k in ('calibration','screening','test')):raise ValueError('融合驗收未通過。')
        return True,''
    except (ValueError,KeyError,TypeError) as exc:return False,str(exc)


def rc10_replay_registered(conn,r):
    fits=r['source_fits'];earliest=max(v['config']['end']+max(3600,v['config']['purge_seconds']) for v in fits.values())
    replay=rc9_backtest(conn,fits,earliest,r['config'])
    if replay['result_sha256']!=r['replay']['result_sha256']:raise ValueError('融合候選回測資料或結果已變更。')
    return replay


def rc10_deployed_result(conn,r,slot,c,issued=None):
    cfg=r['config'];lat,lon,radius,minutes=(cfg[k] for k in ('lat','lon','radius','minutes'));target=slot+minutes*60
    if issued is None:issued=int(time.time())
    if not slot<=issued<target:raise ValueError('融合模型僅支援尚未到達的前瞻目標。')
    arc=ReleaseArchive(conn);origin=arc.snapshot(slot,lat,lon,radius,True)
    if not origin:raise ValueError('缺少起算觀測。')
    p=rc9_origin(arc,slot,lat,lon,radius,minutes,r['source_fits'],r['alpha'],issued,origin)
    by={o['hardware_id']:o for o in origin['rows']};points=[]
    for row in p['rows']:
        value=row['predictions']['hybrid'];o=by[row['hardware_id']]
        if value is None:continue
        points.append({**o,'observed':o['pm25'],'pm25':value,'back_lat':row['back_lat'],'back_lon':row['back_lon'],'transport_m':row['transport_m'],'support_count':row['support_count'],'components':row['predictions'],'pm25_matches':row['pm25_matches']})
    if not points:raise ValueError('融合來源或傳輸支持不足；不以其他模型代填。')
    return dict(slot=slot,target_slot=target,wind_slot=slot,target_count=len(origin['rows']),points=points,skipped={'wind_support':0,'pm_support':0,'fusion_missing':len(origin['rows'])-len(points)},source_metadata=p['source_metadata'],model='regional-hybrid'),arc,origin


def rc10_verify_ledger(conn,r,slot,issued,p):
    d,arc,origin=rc10_deployed_result(conn,r,slot,None,issued)
    if p.get('alpha')!=r['alpha'] or p.get('source_metadata')!=d['source_metadata'] or p['manifest']!=arc.manifest or registry_json(p['points'])!=registry_json(d['points']):raise ValueError('融合前瞻輸入或預測重算不一致。')
    if registry_json(origin['rows'])!=registry_json(p['origin']):raise ValueError('融合前瞻起算資料已變更。')


def start_backtest(q):
    global BACKTEST_JOB
    config=validate_unified_backtest(q) if q.get('unified_validation') is True else validate_release_backtest(q) if q.get('release_validation') is True else (validate_environment_backtest(q) if q.get('environment_comparison') is True else (validate_grid_backtest(q) if q.get('grid_comparison') is True else (validate_backtest_comparison(q) if q.get('comparison') is True else validate_backtest(q))))
    with BACKTEST_LOCK:
        if BACKTEST_JOB and BACKTEST_JOB['phase']=='running': raise ValueError('已有回測執行中，請先取消。')
        job={'id':uuid.uuid4().hex,'phase':'running','done':0,'total':config['total'],'last':None,'result':None,'error':'','cancel':threading.Event()}
        BACKTEST_JOB=job
    def progress(done,last):
        with BACKTEST_LOCK: job.update(done=done,last=last)
    def worker():
        try:
            result=(run_unified_backtest if config.get('unified_validation') else run_release_backtest if config.get('release_validation') else (run_environment_backtest if config.get('environment_comparison') else (run_grid_backtest if config.get('grid_comparison') else (run_backtest_comparison if config.get('comparison') else run_backtest))))(config,job['cancel'],progress)
            if config.get('unified_validation'):save_model_validation(job['id'],result)
            with BACKTEST_LOCK: job.update(result=result,phase='cancelled' if result['cancelled'] else 'completed')
        except Exception as exc:
            with BACKTEST_LOCK: job.update(phase='failed',error=str(exc))
    threading.Thread(target=worker,daemon=True,name='backtest').start()
    return {'id':job['id'],'total':job['total']}


def backtest_status(ident):
    with BACKTEST_LOCK:
        if not BACKTEST_JOB or BACKTEST_JOB['id']!=ident: raise ValueError('回測工作不存在（可能已重啟或被新工作取代）。')
        return {k:v for k,v in BACKTEST_JOB.items() if k!='cancel'}


def cancel_backtest(ident):
    with BACKTEST_LOCK:
        if BACKTEST_JOB and BACKTEST_JOB['id']==ident and BACKTEST_JOB['phase']=='running':
            BACKTEST_JOB['cancel'].set()
    return {'ok':True}


HTML = r'''<!doctype html>
<html lang="zh-Hant-TW" data-theme="dark"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Air Quality Monitor · V2.0.0 RC12</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" integrity="sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=" crossorigin="anonymous">
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js" integrity="sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=" crossorigin="anonymous" defer></script>
<script>
try { const t=localStorage.getItem('air-quality-theme'); if(t==='light'||t==='dark') document.documentElement.dataset.theme=t; } catch(e) {}
</script>
<style>
*{box-sizing:border-box}body{margin:0;background:#f3f6fa;color:#172638;font:15px/1.5 system-ui,sans-serif}main{max-width:1280px;margin:auto;padding:28px 20px}h1{margin:0;font-size:28px}h2{font-size:18px;margin:0 0 12px}p{margin:6px 0}header{margin-bottom:22px}.sub,small{color:#5c6d7d}.panel,.metric{background:white;border:1px solid #d9e2eb;border-radius:12px;padding:18px;margin-bottom:16px}.controls{display:flex;flex-wrap:wrap;gap:12px;align-items:end}.field{display:flex;flex-direction:column;gap:5px}input,button,select{font:inherit;border:1px solid #aab9c9;border-radius:7px;padding:9px 12px;background:white;color:inherit}button{background:#175b85;color:white;border-color:#175b85;cursor:pointer}button.secondary{background:white;color:#175b85}button:disabled{opacity:.5;cursor:wait}input[type=number]{width:110px}input[type=text]{width:150px}.metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:12px}.metric{margin:0 0 16px}.metric strong{display:block;font-size:28px;font-variant-numeric:tabular-nums}.metric span{color:#5c6d7d}#status{overflow-wrap:anywhere;white-space:pre-wrap;margin-top:12px}#status.error{color:#a52727}.tablewrap{overflow:auto;max-height:62vh;border:1px solid #d9e2eb;border-radius:8px}table{width:100%;border-collapse:separate;border-spacing:0;white-space:nowrap;font-variant-numeric:tabular-nums}th,td{padding:9px 12px;border-bottom:1px solid #e6edf3;text-align:left}th{position:sticky;top:0;background:#e9f0f6;z-index:1;cursor:pointer}td:first-child,th:first-child{position:sticky;left:0;background:#f6f9fc}th:first-child{z-index:2;background:#e9f0f6}tr.center td{font-weight:700;background:#e5f2fb}td.num{text-align:right}tbody tr:hover td{background:#f0f7fb}.muted{color:#5c6d7d}a{color:#175b85}#centerInfo{overflow-wrap:anywhere;white-space:pre-wrap}#center{width:min(440px,75vw)}@media(max-width:650px){main{padding:16px 10px}.panel{padding:12px}}
.ends{display:flex;justify-content:space-between;gap:12px}button.selected{background:#175b85;color:white}section[hidden]{display:none}
/* V1.4 UI revisions: theme tokens and PM2.5 concentration color bands. */
:root{color-scheme:dark;--bg:#10151d;--fg:#e5edf5;--muted:#a7b6c7;--panel:#1a222e;--border:#354354;--input:#121a24;--head:#253447;--rule:#394657;--accent:#8acaf4;--button:#175b85;--button-text:#fff;--error:#ff9999;--neutral-row:#1b2531;--neutral-ink:#b4c1d0;--neutral-stripe:#8594a6}
:root[data-theme="light"]{color-scheme:light;--bg:#f3f6fa;--fg:#172638;--muted:#536578;--panel:#fff;--border:#d9e2eb;--input:#fff;--head:#e9f0f6;--rule:#d7e0e8;--accent:#175b85;--button:#175b85;--button-text:#fff;--error:#a52727;--neutral-row:#f1f4f7;--neutral-ink:#48596b;--neutral-stripe:#738398}
body{background:var(--bg);color:var(--fg)}.sub,small,.muted,.metric span{color:var(--muted)}.panel,.metric{background:var(--panel);border-color:var(--border)}input,button,select{background:var(--input);border-color:var(--border);color:var(--fg)}button,button.selected{background:var(--button);border-color:var(--button);color:var(--button-text)}button.secondary:not(.selected){background:var(--input);color:var(--accent);border-color:var(--border)}button:focus-visible,input:focus-visible,select:focus-visible,th:focus-visible{outline:2px solid var(--accent);outline-offset:2px}a{color:var(--accent)}#status.error,#autoStatus.error{color:var(--error)}.tablewrap{border-color:var(--border)}th,td{border-bottom-color:var(--rule)}th,th:first-child{background:var(--head)}#timeline{accent-color:var(--accent)!important}header .heading-row{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px}#themeToggle{white-space:nowrap}details summary{cursor:pointer}
.pm-legend{display:flex;flex-wrap:wrap;gap:6px 10px;margin:10px 0 4px}.pm-band{display:inline-flex;gap:6px;align-items:center;background:var(--row-bg);color:var(--row-ink);padding:4px 9px;border-radius:5px;border-left:4px solid var(--row-stripe);font-size:13px;font-weight:600;white-space:nowrap}
[data-pm-band="good"]{--row-bg:#173d33;--row-ink:#a7f3d0;--row-stripe:#18a874}
[data-pm-band="moderate"]{--row-bg:#403817;--row-ink:#ffe58a;--row-stripe:#f5d442}
[data-pm-band="orange"]{--row-bg:#4b2d19;--row-ink:#ffd0a2;--row-stripe:#f69a3b}
[data-pm-band="red"]{--row-bg:#4e2229;--row-ink:#ffb7bd;--row-stripe:#ef4350}
[data-pm-band="purple"]{--row-bg:#39234e;--row-ink:#eac8ff;--row-stripe:#b66be3}
[data-pm-band="maroon"]{--row-bg:#491d35;--row-ink:#ffc1de;--row-stripe:#bb396c}
[data-pm-band="deep"]{--row-bg:#390f20;--row-ink:#ffc4cd;--row-stripe:#8e2644}
[data-pm-band="missing"]{--row-bg:var(--neutral-row);--row-ink:var(--neutral-ink);--row-stripe:var(--neutral-stripe)}
:root[data-theme="light"] [data-pm-band="good"]{--row-bg:#d5f3e4;--row-ink:#07583d}
:root[data-theme="light"] [data-pm-band="moderate"]{--row-bg:#fff1b8;--row-ink:#694b00}
:root[data-theme="light"] [data-pm-band="orange"]{--row-bg:#ffdfbd;--row-ink:#803a00}
:root[data-theme="light"] [data-pm-band="red"]{--row-bg:#ffd5d9;--row-ink:#8e182a}
:root[data-theme="light"] [data-pm-band="purple"]{--row-bg:#ead9fa;--row-ink:#602080}
:root[data-theme="light"] [data-pm-band="maroon"]{--row-bg:#f0ccdf;--row-ink:#801748}
:root[data-theme="light"] [data-pm-band="deep"]{--row-bg:#dfb4c2;--row-ink:#5d0c29}
/* Opaque backgrounds keep the sticky first column readable while scrolling. */
tbody tr[data-pm-band] td,tbody tr[data-pm-band] td:first-child,tbody tr.center[data-pm-band] td,tbody tr[data-pm-band]:hover td{background:var(--row-bg);color:var(--fg)}tbody tr[data-pm-band] td:first-child{box-shadow:inset 4px 0 var(--row-stripe);z-index:1}thead th:first-child{z-index:3}thead th{z-index:2}tbody tr[data-pm-band] td.pm-value{color:var(--row-ink);font-weight:700}tbody tr[data-pm-band]:hover td{box-shadow:inset 0 1px var(--row-stripe),inset 0 -1px var(--row-stripe)}tbody tr[data-pm-band]:hover td:first-child{box-shadow:inset 4px 0 var(--row-stripe),inset 0 1px var(--row-stripe),inset 0 -1px var(--row-stripe)}tbody tr.center td{font-weight:700}tbody tr.center td:first-child::after{content:' 中心';font-size:11px;color:var(--row-ink);margin-left:4px}.pm-label{font-size:11px;font-weight:500;margin-left:7px;color:var(--row-ink)}
/* V1.5.0 map: a single canvas renderer and a reusable popup. */
#sensorMap{height:clamp(360px,62vh,760px);width:100%;background:#c9d2d9;border:1px solid var(--border);border-radius:9px;isolation:isolate;z-index:0}
:root[data-theme="dark"] #sensorMap{background:#24313d}
:root[data-theme="dark"] #sensorMap .leaflet-tile-pane{filter:brightness(.68) saturate(.65)}
#sensorMap .leaflet-popup-content-wrapper,#sensorMap .leaflet-popup-tip{background:var(--panel);color:var(--fg)}
#sensorMap .leaflet-control-zoom a{background:var(--panel);color:var(--fg);border-color:var(--border)}
#sensorMap .leaflet-control-attribution,#sensorMap .leaflet-control-scale-line{background:var(--panel);color:var(--fg);border-color:var(--border)}
#sensorMap .leaflet-control-attribution a{color:var(--accent)}
.map-popup p{margin:5px 0;overflow-wrap:anywhere}.map-popup strong{font-size:16px}.map-popup button{margin-top:8px;display:block}.map-message{min-height:1.5em;white-space:pre-wrap}.map-device{font:inherit;color:inherit;background:none!important;border:0!important;padding:0;text-align:left;text-decoration:underline;text-underline-offset:3px;cursor:pointer}
.trend-chart{height:320px;width:100%;position:relative;border:1px solid var(--border);border-radius:8px;background:var(--input)}#trendCanvas{width:100%;height:100%;display:block;cursor:crosshair}.trend-legend{display:flex;flex-wrap:wrap;gap:16px;margin:14px 0;color:var(--muted)}.trend-legend span{display:flex;align-items:center;gap:6px}.trend-legend i{width:20px;height:3px;display:inline-block}.trend-metrics{grid-template-columns:repeat(auto-fit,minmax(155px,1fr));margin:14px 0}.trend-metrics strong{overflow-wrap:anywhere}

/* V1.6.1: map-first layout, in-map timeline, native collapsible secondary panels. */
main{max-width:1800px;padding:10px 14px 22px}header{margin:0 0 10px}header .heading-row{gap:8px}h1{font-size:22px}header .sub{margin:2px 0;font-size:12px}header #themeToggle{padding:6px 10px}
#mapPanel{padding:10px;margin-bottom:14px;scroll-margin-top:8px}#mapPanel h2{margin:0;font-size:16px}.map-toolbar{gap:8px;align-items:center;margin:7px 0}.map-toolbar button,.map-toolbar select{padding:5px 8px;font-size:13px}.map-toolbar label{font-size:13px;white-space:nowrap}#mapStatus{min-height:0;margin:5px 0;font-size:13px}#tileStatus:empty{display:none}#tileStatus,.map-coverage{font-size:12px;margin:5px 0}
.map-stage{position:relative;isolation:isolate;--timeline-clearance:0px;overflow:hidden;border:1px solid var(--border);border-radius:9px}#sensorMap{height:clamp(450px,calc(100vh - var(--map-screen-offset, 200px) - 8px),920px);height:clamp(450px,calc(100dvh - var(--map-screen-offset, 200px) - 8px),920px);border:0;border-radius:0}
.timeline-overlay{position:absolute;z-index:1000;bottom:24px;left:12px;right:12px;max-width:1200px;margin:0 auto;padding:10px 14px;color:var(--fg);background:var(--panel);background:color-mix(in srgb,var(--panel) 91%,transparent);border:1px solid var(--border);border-radius:10px;box-shadow:0 5px 20px #0004;backdrop-filter:blur(8px);touch-action:manipulation}
.timeline-top{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px}.timeline-ranges,.timeline-actions{gap:6px;align-items:center}.timeline-current{display:flex;align-items:baseline;gap:7px;font-variant-numeric:tabular-nums}.timeline-current span{font-size:12px;color:var(--muted)}.timeline-current strong{font-size:19px;white-space:nowrap}.timeline-overlay button,.timeline-overlay input:not([type=range]){font-size:13px;padding:5px 8px}.timeline-overlay #timeline{display:block;height:26px;cursor:ew-resize;margin:5px 0 0;touch-action:pan-y}.timeline-overlay .ends small{font-size:11px;font-variant-numeric:tabular-nums}.timeline-actions{margin-top:7px}.timeline-actions .field{display:flex;flex-direction:row;align-items:center;gap:6px;font-size:12px;margin-left:auto}.timeline-actions input{max-width:100%}
#sensorMap .leaflet-bottom.leaflet-left{bottom:var(--timeline-clearance)}
.folded-panel{padding:0}.folded-panel>summary{display:list-item;padding:16px 18px;font-size:18px;font-weight:700;cursor:pointer;user-select:none}.folded-panel>summary::marker{color:var(--accent)}.folded-panel>summary:focus-visible{outline:2px solid var(--accent);outline-offset:-3px;border-radius:12px}.folded-panel[open]>summary{border-bottom:1px solid var(--border)}.fold-body{padding:16px 18px}.folded-panel[hidden]{display:none!important}
@media(max-width:650px){main{padding:8px}.map-toolbar{gap:5px}#sensorMap{height:max(600px,calc(100dvh - var(--map-screen-offset, 245px) - 8px))}.timeline-overlay{left:6px;right:6px;bottom:24px;padding:8px}.timeline-top{gap:4px}.timeline-current strong{font-size:16px}.timeline-actions .field{margin-left:0;flex-wrap:wrap}.timeline-overlay button{padding:5px 7px}.folded-panel>summary,.fold-body{padding:12px}.timeline-overlay .ends small{font-size:10px}}

/* V1.7 wind marker symbols show flow direction, not wind origin. */
.wind-point{background:transparent;border:0;text-align:center;pointer-events:auto}.wind-arrow{display:block;color:#58d9ff;font:bold 25px/25px system-ui;text-shadow:0 1px 3px #07111d,0 0 3px #07111d}.wind-speed{display:block;color:#fff;font:bold 10px/12px system-ui;background:#15374de6;border-radius:4px;width:max-content;padding:0 3px;margin:auto}.leaflet-marker-icon.wind-point{cursor:pointer}#windStatus{font-size:12px;margin:4px 0;color:var(--accent)}

/* V1.9.4: full browser viewport map; controls overlay rather than consume map height. */
main{width:100%;max-width:none;padding:0 0 16px;margin:0}
main>details{margin-left:14px;margin-right:14px}
#mapPanel{margin:0 0 14px;padding:0;border:0;border-radius:0;scroll-margin-top:0;background:var(--bg)}
.map-stage{width:100%;height:100vh;height:100dvh;border:0;border-radius:0;--timeline-clearance:0px;--top-clearance:0px}
#sensorMap{position:absolute;inset:0;width:100%;height:100%;min-height:0;max-height:none;border:0;border-radius:0}
.map-top-overlay{position:absolute;top:8px;left:56px;right:12px;z-index:1000;max-height:38%;overflow:auto;overscroll-behavior:contain;padding:8px 12px;background:var(--panel);background:color-mix(in srgb,var(--panel) 89%,transparent);border:1px solid var(--border);border-radius:9px;box-shadow:0 3px 14px #0004;backdrop-filter:blur(6px)}
.map-top-overlay header{margin:0}.map-top-overlay h1{font-size:17px}.map-top-overlay header .sub{font-size:11px}.map-top-overlay header #themeToggle{padding:4px 8px;font-size:12px}
.map-top-overlay .map-toolbar{margin:4px 0;gap:5px 8px}.map-top-overlay .map-toolbar button,.map-top-overlay .map-toolbar select{padding:3px 6px;font-size:12px}.map-top-overlay .map-toolbar label{font-size:12px}
#locationStatus,#mapStatus{font-size:12px;margin:2px 0;min-height:0}.map-top-overlay .pm-legend{gap:3px 5px;margin:4px 0 0}.map-top-overlay .pm-band{font-size:11px;padding:2px 5px;border-left-width:3px}
.timeline-overlay{max-width:none;bottom:24px;left:10px;right:10px;max-height:43%;overflow:auto;overscroll-behavior:contain;padding:8px 12px}
#mapPanel>.map-coverage,#mapPanel>#tileStatus,#mapPanel>small{margin:6px 14px;display:block}#mapPanel>#tileStatus:empty{display:none}
@media(max-width:650px){main{padding:0 0 12px}main>details{margin-left:8px;margin-right:8px}.map-top-overlay{left:48px;right:6px;top:6px;padding:6px;max-height:38%}.timeline-overlay{left:6px;right:6px;padding:6px;max-height:45%}.map-top-overlay .pm-band{font-size:10px}}
/* V1.9.4: translucent UI surfaces, not the observations or forecast rings. */
.map-top-overlay,.timeline-overlay{background:color-mix(in srgb,var(--panel) 60%,transparent);backdrop-filter:blur(2px);-webkit-backdrop-filter:blur(2px);box-shadow:0 3px 12px #0003;border-color:color-mix(in srgb,var(--border) 65%,transparent)}
.map-top-overlay button.secondary:not(.selected),.timeline-overlay button.secondary:not(.selected),.map-top-overlay select,.timeline-overlay input:not([type=range]){background:color-mix(in srgb,var(--input) 60%,transparent)}
.map-top-overlay button:not(.secondary),.map-top-overlay button.selected,.timeline-overlay button:not(.secondary),.timeline-overlay button.selected{background:color-mix(in srgb,var(--button) 74%,transparent)}
.map-top-overlay .pm-band{background:color-mix(in srgb,var(--row-bg) 60%,transparent)}
#sensorMap .leaflet-popup-content-wrapper,#sensorMap .leaflet-popup-tip,#sensorMap .leaflet-control-zoom a,#sensorMap .leaflet-control-attribution,#sensorMap .leaflet-control-scale-line{background:color-mix(in srgb,var(--panel) 68%,transparent)}
#sensorMap .leaflet-popup-content-wrapper{backdrop-filter:blur(2px);-webkit-backdrop-filter:blur(2px)}
#sensorMap .map-popup button{background:color-mix(in srgb,var(--button) 74%,transparent)}
.wind-speed{background:#15374da6}
.map-top-overlay select option{background:var(--input);color:var(--fg)}
:root[data-theme="dark"] .map-top-overlay,:root[data-theme="dark"] .timeline-overlay{--muted:#d2dfeb;--accent:#b2e0ff;text-shadow:0 1px 3px #0008}
/* V1.9.4: independent, resizable map overlays. Keep the map itself full viewport. */
.map-top-overlay,.timeline-overlay{display:flex;flex-direction:column;gap:0;overflow:hidden;padding:0;margin:0;right:auto;min-width:0;box-sizing:border-box;max-width:calc(100% - 24px)}
.map-top-overlay{left:56px;top:8px;width:min(760px,calc(100% - 68px));height:310px;max-width:calc(100% - 68px);max-height:44%}
.timeline-overlay{left:10px;bottom:24px;width:min(312px,calc(100% - 20px));height:118px;max-width:calc(100% - 20px);max-height:44%}
.overlay-heading{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:5px 8px;flex:0 0 auto;min-width:0;border-bottom:1px solid color-mix(in srgb,var(--border) 60%,transparent)}
.overlay-heading>button{display:flex;align-items:center;gap:6px;padding:3px 7px!important;font-size:12px!important;white-space:nowrap;min-width:0;text-align:left}
.overlay-heading .timeline-current{margin-left:auto;min-width:0;gap:4px}.overlay-heading .timeline-current strong{font-size:14px}.overlay-heading .timeline-current span{font-size:11px}
.overlay-body{flex:1 1 auto;min-height:0;min-width:0;overflow:auto;overscroll-behavior:contain;padding:5px 10px 9px;scrollbar-width:thin;overflow-wrap:anywhere}
.overlay-body[hidden],.overlay-resize[hidden],#historyPanel[hidden]{display:none!important}
.overlay-resize{position:absolute;right:0;bottom:0;width:22px;height:22px;z-index:1;padding:0!important;border:0!important;border-radius:0!important;background:transparent!important;color:var(--accent)!important;cursor:nwse-resize;touch-action:none;user-select:none;font-size:17px!important;line-height:20px;text-shadow:0 1px 2px #0008}
.timeline-overlay .overlay-resize{top:0;bottom:auto;cursor:nesw-resize}
.timeline-overlay .overlay-heading{padding-right:26px}
.map-top-overlay[data-collapsed=true],.timeline-overlay[data-collapsed=true]{width:max-content!important;height:auto!important;max-height:none;overflow:hidden}
[data-collapsed=true]>.overlay-heading{border-bottom:0;padding-right:8px}
.map-top-overlay .overlay-body{padding-bottom:22px}.timeline-overlay .overlay-body{padding-bottom:5px}
.timeline-overlay .timeline-top{justify-content:flex-start}.timeline-overlay .timeline-actions{margin-top:3px;gap:4px}.timeline-overlay #timeline{height:22px;margin-top:2px}.timeline-overlay .ends small{font-size:10px}.timeline-overlay .timeline-actions .field{margin-left:0}.timeline-overlay button,.timeline-overlay input:not([type=range]){font-size:12px;padding:4px 6px}
.timeline-overlay.compact-ui #fastCacheStatus,.timeline-overlay.compact-ui .timeline-actions{display:none!important}.timeline-overlay.compact-ui .timeline-top{margin-bottom:3px}.timeline-overlay.compact-ui .ends{margin-top:1px}
@media(max-width:650px){.map-top-overlay{left:48px;top:6px;width:calc(100% - 54px);max-width:calc(100% - 54px)}.timeline-overlay{left:6px;width:min(312px,calc(100% - 12px));max-width:calc(100% - 12px);height:118px}.overlay-heading .timeline-current span{display:none}.overlay-heading .timeline-current strong{font-size:12px}.overlay-body{padding-left:6px;padding-right:6px}}
#mapDataNotice{position:absolute;z-index:999;top:calc(var(--top-clearance,48px) + 8px);left:56px;max-width:calc(100% - 72px);box-sizing:border-box;padding:7px 10px;border-radius:7px;border:1px solid var(--border);background:color-mix(in srgb,var(--panel) 85%,transparent);color:var(--fg);font-size:12px;pointer-events:none;overflow-wrap:anywhere}#mapDataNotice[hidden]{display:none!important}
</style></head><body><main>
<section class="panel" id="mapPanel" aria-label="互動式空污地圖"><div class="map-stage" id="mapStage"><div id="sensorMap" aria-label="可縮放與拖曳的 PM2.5 感測器地圖"></div><div id="mapDataNotice" role="status" hidden></div><div id="mapTopOverlay" class="map-top-overlay" data-collapsed="true"><div class="overlay-heading"><button type="button" class="secondary" id="mapTopToggle" aria-expanded="false" aria-controls="mapTopBody">▸ 地圖工具與預測</button></div><div class="overlay-body" id="mapTopBody" hidden><header><div class="heading-row"><h1>Air Quality Monitor</h1><button type="button" class="secondary" id="themeToggle" aria-pressed="true">切換明亮模式</button></div><p class="sub">全臺政府微型感測器 · V2.0.0 RC12 · 歷史模型候選驗證與部署登錄</p></header>

<div class="controls map-toolbar"><label>顯示範圍 <select id="mapScope"><option value="radius">搜尋半徑內</option><option value="all" selected>全部裝置（依資料來源）</option></select></label><button class="secondary" id="mapFit" type="button">縮放至顯示範圍</button><button class="secondary" id="mapCenter" type="button">回到搜尋中心</button><button class="secondary" id="locateMe" type="button">使用目前位置</button><label><input type="checkbox" id="mapMissing" checked> 顯示缺漏／異常</label><label><input type="checkbox" id="mapTiles" checked> 顯示底圖</label><label><input type="checkbox" id="mapWind" checked> 顯示風向風速</label><label><input type="checkbox" id="mapForecast" checked> 空污預測試算</label></div><div id="forecastMount"></div><template id="forecastTemplate"><div class="controls" style="align-items:center;margin:5px 0"><label>預測時間 <select id="forecastMinutes"><option value="5">+5 分鐘</option><option value="10">+10 分鐘</option><option value="15">+15 分鐘</option><option value="20">+20 分鐘</option><option value="25">+25 分鐘</option><option value="30" selected>+30 分鐘</option><option value="35">+35 分鐘</option><option value="40">+40 分鐘</option><option value="45">+45 分鐘</option><option value="50">+50 分鐘</option><option value="55">+55 分鐘</option><option value="60">+60 分鐘</option></select></label><label>擴散參數 K (m²/s，未校準) <select id="forecastDiffusion"><option>0</option><option>25</option><option selected>50</option><option>100</option><option>200</option></select></label><label><input type="checkbox" id="forecastAssume" checked> 暫按風向來向／風速 m/s 自動試算（未驗證，可取消）</label><label><input type="checkbox" id="forecastDeployed"> 使用已部署候選（固定驗收範圍／預測長度）</label><button type="button" class="secondary" id="forecastRun">重新試算</button></div><p id="forecastStatus" class="muted" role="status">自動跟隨時間軸；若目標時間已存在於歷史資料，外圈直接顯示已知後續實測，否則才使用模型試算。實心為起點實測，虛線外圈為未來試算；有資料時的實線外圈為歷史後驗結果。</p></template><p id="windStatus" class="muted" role="status" hidden></p>
<p id="locationStatus" class="muted" role="status">正在準備定位；雙擊地圖可重新選擇中心。</p><p id="mapStatus" class="muted map-message" role="status">等待目前時間點資料。</p><div id="mapLegend" class="pm-legend" aria-label="地圖 PM2.5 濃度色階"></div></div><button type="button" class="overlay-resize" id="mapTopResize" aria-label="調整地圖工具列寬度與高度，亦可使用方向鍵" title="拖曳調整寬高；方向鍵微調" hidden>◢</button></div><section id="historyPanel" class="timeline-overlay" aria-label="歷史時間軸" data-collapsed="false"><div class="overlay-heading"><button type="button" class="secondary" id="historyToggle" aria-expanded="true" aria-controls="historyBody">▾ 歷史時間軸</button><div class="timeline-current"><span>觀測時間</span><strong id="selectedTime">—</strong></div></div><div class="overlay-body" id="historyBody"><div class="timeline-top"><div class="controls timeline-ranges"><button type="button" data-range="24" class="secondary">24 小時</button><button type="button" data-range="72" class="secondary selected">72 小時</button><button type="button" data-range="168" class="secondary">7 天</button><button type="button" data-range="720" class="secondary">30 天</button></div><small id="fastCacheStatus" role="status" style="display:block;font-size:10px;line-height:1.2">歷史資料按需讀取（不背景預載）</small></div><input id="timeline" type="range" min="0" max="864" step="1" value="864" aria-label="歷史時間軸，每格五分鐘" style="width:100%;padding:0;accent-color:#175b85"><div class="ends"><small id="timelineStart">—</small><small id="timelineEnd">—</small></div><div class="controls timeline-actions"><button id="backHour" class="secondary">−1 小時</button><button id="backStep" class="secondary">−5 分鐘</button><button id="play" class="secondary">播放</button><button id="nextStep" class="secondary">+5 分鐘</button><button id="nextHour" class="secondary">+1 小時</button><button id="follow">即時跟隨中</button><label class="field">跳轉日期（台灣時間）<input type="datetime-local" id="dateJump" step="300"></label></div></div><button type="button" class="overlay-resize" id="historyResize" aria-label="調整歷史時間軸寬度與高度，亦可使用方向鍵" title="拖曳調整寬高；方向鍵微調">◥</button></section></div><p id="coverage" class="muted map-coverage">等待本機資料庫。</p><p id="tileStatus" class="muted" role="status"></p><small>圓點色階與裝置清單相同（單點 PM2.5 濃度，非正式 AQI）。藍色圓圈為查詢半徑，藍色外框為中心裝置，藍色十字為輸入座標。地圖使用同一時間點的本機資料；全臺模式不改變下方半徑統計。雙擊地圖任意位置，找最近的有效裝置作為中心（不再雙擊縮放）；點擊圓點查看詳細資料或設為中心；點擊表格裝置 ID 可定位。底圖由 OpenStreetMap 提供，僅載入目前視野。</small></section>
<details class="panel folded-panel" id="spatialPanel"><summary><span>空間查詢</span></summary><template id="spatialTemplate"><div class="fold-body"><label class="field" style="max-width:340px;margin-bottom:12px">資料來源<select id="sourceMode"><option value="history">全臺 WoT 歷史／最新五分鐘</option><option value="city">臺中市舊版即時快照</option></select></label><form id="query" class="controls"><label class="field">裝置 ID 或 Google Maps 座標<input id="center" type="text" value="TC1033" placeholder="TC1033 或 24.184, 120.659" maxlength="200" required></label><label class="field">半徑（km）<input id="radius" type="number" min="0" max="100" step="0.1" value="10" required></label><button id="search" type="submit">查詢</button></form><p><small>座標請依緯度、經度順序輸入（可直接貼上 Google Maps 座標）。系統會找出最近的可用裝置，並以該裝置為中心計算半徑。</small></p><p id="centerInfo" class="muted">尚未查詢。</p>
<div class="metrics"><div class="metric"><span>範圍內裝置（含中心）</span><strong id="count">—</strong></div><div class="metric"><span>全部裝置</span><strong id="total">—</strong></div><div class="metric"><span>平均 PM2.5</span><strong id="mean">—</strong><small>μg/m³</small></div><div class="metric"><span>最低 PM2.5</span><strong id="min">—</strong><small>μg/m³</small></div><div class="metric"><span>最高 PM2.5</span><strong id="max">—</strong><small>μg/m³</small></div></div>
</div></template><div id="spatialMount"></div></details>
<details class="panel folded-panel" id="devicePanel"><summary><span>裝置清單</span></summary><template id="deviceTemplate"><div class="fold-body"><div id="pmLegend" class="pm-legend" aria-label="PM2.5 濃度色階"></div><p><small>色階為 PM2.5 單點濃度（μg/m³）視覺提示，參照 <a href="https://airtw.moenv.gov.tw/CHT/Information/Standard/AirQualityIndicatorNew.aspx" target="_blank" rel="noopener">2025 年起環境部 AQI 濃度門檻</a>，非正式 AQI 或健康分級；歷史時點亦統一使用新版門檻。</small></p><p class="muted" id="summary">點擊欄位標題可以排序。</p><div class="controls" style="margin:12px 0;align-items:center"><label>每頁 <select id="pageSize"><option>50</option><option>100</option><option>250</option><option>500</option><option>1000</option></select> 筆</label><button class="secondary" id="prevPage">上一頁</button><span id="pageInfo" class="muted"></span><button class="secondary" id="nextPage">下一頁</button></div><div class="tablewrap"><table><thead><tr id="head"></tr></thead><tbody id="body"></tbody></table></div><p><small>距離依公開座標計算，非道路距離。PM2.5 為各裝置快照原始值；平均為有效數值的簡單算術平均，非官方 AQI。地點優先採 WoT 裝置清單；缺漏時以臺中市官方清單同名且座標相距 100 m 內的唯一裝置補充。地點為現有清單描述，非歷史地址。未提供地點可點選座標開啟地圖。歷史座標缺少時使用已保存的裝置清單座標，可能與當時位置不同。異常狀態排除於統計。</small></p></div></template><div id="deviceMount"></div></details>
<details class="panel folded-panel" id="trendPanel"><summary><span>歷史濃度趨勢及統計分析</span></summary><template id="trendTemplate"><div class="fold-body">
<div class="controls" style="align-items:center"><button type="button" class="secondary" id="trendRefresh">重新計算本機趨勢</button><label>圖表解析度 <select id="trendResolution"><option value="auto">自動（24/72 小時：5 分鐘；7/30 天：1 小時）</option><option value="5">5 分鐘</option><option value="60">1 小時</option></select></label><label><input type="checkbox" id="trendEnvelope" checked> 最低／最高濃度</label><label><input type="checkbox" id="trendCenter" checked> 中心裝置</label></div>
<p id="trendScope" class="muted">等待全臺歷史空間查詢。</p><p id="trendStatus" class="muted" role="status" aria-live="polite">尚未計算。</p>
<div class="metrics trend-metrics"><div class="metric"><span>區域期間平均</span><strong id="trendMean">—</strong><small>μg/m³</small></div><div class="metric"><span>最低濃度</span><strong id="trendMin">—</strong><small>μg/m³</small></div><div class="metric"><span>最高濃度</span><strong id="trendMax">—</strong><small>μg/m³</small></div><div class="metric"><span>有效觀測</span><strong id="trendCount">—</strong><small>裝置 × 時點</small></div><div class="metric"><span>區域時點覆蓋率</span><strong id="trendCoverage">—</strong><small id="trendCoverageDetail">有有效值 / 應有時點</small></div><div class="metric"><span>濃度 ≥30.5 的比例</span><strong id="trendHigh">—</strong><small>有效觀測中所占比例</small></div></div>
<div class="trend-legend"><span><i style="background:#369ef3"></i> 區域平均</span><span><i style="background:#e6a23c"></i> 中心裝置</span><span><i style="background:#8798aa"></i> 最低／最高範圍</span></div>
<div class="trend-chart"><canvas id="trendCanvas" role="img" aria-label="區域 PM2.5 歷史趨勢；下方摘要提供各時間點數據"></canvas></div><p id="trendDetail" class="muted" role="status">移動滑鼠查看數值；點擊有資料的時點可同步時間軸及地圖。</p>
<small>固定以目前解析出的中心裝置座標和半徑分析整個視窗；位置採歷史座標優先，缺漏時使用現有清單座標。期間平均以所有有效裝置觀測值加權（每筆等權）；小時平均同樣以有效觀測加權，最低／最高為該時段原始有效值。缺漏不補零；時點覆蓋率只代表區域至少一筆有效值，不代表所有裝置完整。資料僅來自本機 SQLite，單點濃度與比例非正式 AQI 或健康判定。</small></div></template><div id="trendMount"></div></details>
<details class="panel folded-panel" id="backtestPanel"><summary><span>歷史回測、參數比較、網格風場、環境因子、候選驗證 · V2.0 RC12</span></summary><template id="backtestTemplate"><div class="fold-body">
<p class="muted" id="btScope">使用目前地圖搜尋中心與半徑，固定區域進行回測。</p>
<div class="controls"><label class="field">最早起算時間（台灣）<input type="datetime-local" id="btStart" step="300"></label><label class="field">最後起算時間（台灣）<input type="datetime-local" id="btEnd" step="300"></label><label class="field">預測長度<select id="btHorizon"><option>5</option><option>10</option><option>15</option><option>20</option><option>25</option><option selected>30</option><option>35</option><option>40</option><option>45</option><option>50</option><option>55</option><option>60</option></select></label><label class="field">抽樣間隔（分鐘）<select id="btStride"><option>5</option><option>10</option><option>15</option><option>30</option><option selected>60</option><option>120</option><option>180</option><option>360</option><option>720</option><option>1440</option></select></label><label class="field">擴散 K（m²/s）<select id="btK"><option>0</option><option>25</option><option selected>50</option><option>100</option><option>200</option></select></label></div>
<div class="controls" style="align-items:center;margin:8px 0"><label class="field">回測模式<select id="btMode"><option value="single">單組回測（原功能）</option><option value="compare" selected>多組參數比較</option><option value="grid">網格風場 vs. IDW（固定 K）</option><option value="environment">環境因子殘差修正 vs. IDW（固定 K）</option><option value="release">V2.0 RC1 候選驗證（IDW K）</option><option value="unified">V2.0 RC6 統一模型驗收</option></select></label><div id="btCandidates"><span>候選 K（m²/s）：</span> <label><input type="checkbox" data-bt-k="0" checked> 0</label> <label><input type="checkbox" data-bt-k="25" checked> 25</label> <label><input type="checkbox" data-bt-k="50" checked> 50</label> <label><input type="checkbox" data-bt-k="100" checked> 100</label> <label><input type="checkbox" data-bt-k="200" checked> 200</label></div></div>
<div id="btUnifiedOptions" hidden><p class="muted">60% 校準（僅訓練環境模型、檢查基準資料）、20% 篩選（所有候選共同配對、依 MAE 選出一組）、20% 最終測試（鎖定候選與 K=50、持續性）。沿用 RC1 門檻；不自動部署。網格及環境候選固定 K=50，缺漏不替換、不自動剔除。只讀封存網格，請先用獨立網格模式下載。反覆使用同一測試期間會破壞保留期意義。</p><label><input type="checkbox" id="btUnifiedGrid"> 納入網格風場 K=50</label>　<label><input type="checkbox" id="btUnifiedEnvironment"> 納入環境修正 K=50</label></div><p id="btReleaseInfo" hidden class="muted">候選驗證：60% 校準、20% 篩選、20% 最終測試；跨界排除。候選須含 K=50。各階段至少 100 共同配對、10 有效時點、80% 共同覆蓋率及時點覆蓋率；篩選／測試 MAE 須較持續性改善至少 5%，RMSE 不劣於持續性，MAE/RMSE 不劣於 K=50。篩選未通過不執行最終測試。僅本機回溯研究，不自動部署；反覆使用同一測試期會失去保留期意義。</p><p id="btSplitInfo" class="muted">比較模式：前 70% 起算時點校準，後 30% 驗證；排除校準目標時間碰到驗證期的時點。以共同配對 MAE 最低選出候選 K，驗證結果不反向調參，也不自動套用。</p>
<p><label><input type="checkbox" id="btAssume"> 我同意以暫定風向來向及 m/s 假設進行實驗性回測。</label></p>
<div class="controls" style="align-items:center"><button id="btRun" type="button">開始回測</button><button id="btCancel" type="button" class="secondary" disabled>取消</button><button id="btExport" type="button" class="secondary" disabled>匯出 CSV</button><span id="btCount" class="muted"></span></div>
<div id="btGridOptions" hidden><p class="muted">網格風場以台灣時間 00/06/12/18 時區塊向後持有，U 向東、V 向北，暫按 m/s。事後下載的資料無法證明起算時已公開；僅供回溯研究。缺漏不以 IDW 代填。固定 K 比較，不改地圖模型。</p><label><input type="checkbox" id="btGridAssume"> 確認上述網格假設及限制</label><br><label><input type="checkbox" id="btGridDownload"> 允許本次回測向官方下載缺少的六小時網格並保存至 SQLite（不勾只讀本機）</label></div><div id="btEnvironmentOptions" hidden><p class="muted">獨立環境比較模式：前 70% 校準、後 30% 保留驗證；RC3 統一驗收則採 60% 校準、20% 篩選、20% 測試。皆排除跨界目標，使用起算時已聲明可取得的環境特徵。固定 K（RC3 為 50），原 IDW 預測加上校準所得殘差修正。不修改地圖模型。缺漏不補零。RC2 提供本機 CLI 轉換器（TEDS CSV、DTM XYZ/CSV、CODiS 逐時日報 CSV 或具公開時間的逐時 CSV）。先轉為標準 JSON，再匯入。CODiS 次日中午公開代理通常不符合模型 60 分鐘新鮮度。</p><div class="controls"><label class="field">環境資料 JSON（最多 8 MiB）<input id="btEnvironmentFile" type="file" accept=".json,application/json"></label><label class="field">或本機資料集 SHA-256<input id="btEnvironmentId" type="text" maxlength="64" placeholder="曾匯入的資料集識別碼"></label><button id="btEnvironmentTemplate" type="button" class="secondary">下載格式範例</button></div><details><summary>RC2 官方資料轉換方式（在終端機執行）</summary><pre>python3 app.py --environment-template env-manifest.json
python3 app.py --environment-manifest env-manifest.json --environment-output environment.json</pre><p class="muted">填妥 manifest 的檔名、單位、座標、涵蓋範圍、版本與公開時間證據。輸出包含 .report.json；確認報告後選取 environment.json。可加 --environment-import 寫入 SQLite 並使用 SHA-256。轉換不啟動伺服器、不下載、不修改預測模型。</p></details><p><a href="https://data.gov.tw/dataset/152689" target="_blank" rel="noopener">TEDS 網格排放</a> · <a href="https://data.gov.tw/dataset/178729" target="_blank" rel="noopener">內政部 DTM</a> · <a href="https://codis.cwa.gov.tw/" target="_blank" rel="noopener">CWA CODiS</a></p><label><input type="checkbox" id="btEnvironmentAssume"> 確認來源、單位、涵蓋範圍、有效及公開時間由匯入者核對；不視事後資料為已驗證的即時預測。</label></div><p id="btStatus" role="status" aria-live="polite">尚未開始。不會自動下載或計算。</p><progress id="btProgress" value="0" max="1" style="width:100%"></progress><div id="btResults"></div><details id="modelRegistry"><summary>RC12 模型登錄、實驗性部署及前瞻評分</summary><p class="muted">Python 排程須在啟動時明確啟用。<a href="/api/automation/status" target="_blank" rel="noopener">查看自動封存及前瞻排程狀態（JSON）</a> · <a href="/api/resources/status" target="_blank" rel="noopener">資源與效能診斷（JSON）</a>；不自動輪詢。</p><p class="muted">融合候選：先在終端機以 --register-fusion-model rc9-model.json --register-pm25-report pm25-fusion.json --register-wind-report wind-fusion.json --register-confirm 重算登錄，再重新整理；不自動部署。僅供實驗。</p><p class="muted">統一驗收結果自動保存。本登錄簿的已暴露時段不得再作新候選的獨立最終測試；登錄簿建立前或其他回測模式看過的時段須自行排除。回溯通過不等於正式科學驗證。僅在地圖勾選使用部署候選時生效，不符合驗收中心、半徑或預測長度時不代填。前瞻預測只保存首次在目標時間之前發出的結果，評分使用首批可配對實測，不事後重算。</p><div class="controls"><button id="registryRefresh" class="secondary" type="button">讀取登錄簿</button><select id="registrySelect" aria-label="驗收紀錄"></select><label><input type="checkbox" id="registryConfirm"> 確認真實資料來源、未曾使用保留期調參及實驗限制</label><button id="registryDeploy" type="button">部署選取候選</button><button id="registryRollback" class="secondary" type="button">回復上一部署</button><button id="registryReset" class="secondary" type="button">停用部署</button><button id="registryScore" class="secondary" type="button">評分下一批前瞻預測</button><button id="registryReliability" class="secondary" type="button">統計可靠度／劣化警示</button><button id="registryWeather" class="secondary" type="button">即時氣象封存狀態</button><button id="registryExport" class="secondary" type="button">匯出完整驗收 JSON</button></div><p id="registryStatus" role="status" class="muted"></p><div id="registryResults"></div><div id="registryScores"></div><div id="registryDiagnostics"></div><details><summary>RC5 氣象封存及匯出操作</summary><p class="muted">需明確啟用 Python 氣象封存；每 10 分鐘查詢 CWA 逐時資料。原始回應、首次取得時間保存於 SQLite，不在 Chrome 預載。氣象資料輸出需既有環境資料集 SHA-256；僅取符合一小時雨量及公開時間限制的資料，不變更已部署模型。</p><pre>python3 app.py --dev --weather-archive
python3 app.py --weather-export BASE_SHA256 --weather-start 2026-12-01T00:00:00+08:00 --weather-end 2026-12-08T00:00:00+08:00 --environment-output weather-environment.json --environment-import</pre><p class="muted">BASE_SHA256 請替換為既有環境資料集識別碼；官方公開連結的授權參數可能失效，可選擇以環境變數 CWA_API_KEY 提供自己的授權碼。統計使用最近 28 個完整台灣日，1／2／3 日移動區塊 Bootstrap，僅作研究警示，不自動退役。</p></details></details><p class="muted">V1.11：回測完成後可按方位、距離、局部插值風速及起算時段查看分組結果；不自動調整模型參數。</p>
<p><small>最長 30 天、最多 288 個起算時點；預測長度與抽樣間隔皆以分鐘計。僅讀本機已存在資料；同一硬體 ID 的有效起算與驗證觀測、座標差 ≤100 m，才屬可評估樣本。模型與「未來濃度等於起算濃度」基準使用完全相同的配對；覆蓋率以所有可評估配對為分母。非逐點獨立樣本，重疊預測與空間相關性使結果不能直接解讀為顯著性檢定。歷史缺少座標時使用目前清單；資料可能事後修訂，風向及單位尚未驗證，故為回溯試算而非嚴格當時可取得資料的作業回測。多組比較採時間順序切分，共同比較樣本為所有 K 都能預測的有效配對；另列每組覆蓋率。時間切分不是統計獨立性保證；反覆查看驗證結果再調參會使該期間失去獨立驗證用途。</small></p>
</div></template><div id="backtestMount"></div></details>
<details class="panel folded-panel" id="capturePanel"><summary><span>自動擷取狀態</span></summary><template id="captureTemplate"><div class="fold-body"><p id="autoStatus" role="status" aria-live="polite">正在連接本機服務…</p><p id="status" role="status" aria-live="polite">等待首筆資料。</p><small>來源：<a href="https://wot.moenv.gov.tw/" target="_blank" rel="noopener">環境部空氣網 WoT</a>。歷史原始資料保存於專案 SQLite，Chrome 只讀取本機時間點。</small><details><summary>RC6 東亞多來源資料封存（手動）</summary><p class="muted">新增 CAMS、NASA GEOS-CF、NOAA GFS、ECMWF IFS 區域模式資料；不替換 WoT 實測、不自動下載、不融合、不在 Chrome 預載。<a href="/api/regional/status" target="_blank" rel="noopener">查看四來源封存狀態（JSON）</a></p><pre>python3 app.py --regional-status
python3 app.py --regional-fetch cams --regional-noncommercial --regional-bbox 118,22,123,26 --regional-spacing 1
python3 app.py --regional-fetch geos --regional-run 2026-12-09T09:00:00Z --regional-bbox 118,22,123,26
python3 app.py --regional-fetch gfs --regional-run 2026-12-09T00:00:00Z --regional-step 3 --regional-bbox 118,22,123,26
python3 app.py --regional-fetch ifs --regional-run 2026-12-09T00:00:00Z --regional-step 3 --regional-bbox 118,22,123,26</pre><p class="muted">RC7 新增 --regional-fusion pm25 或 wind 離線偏差與權重校準。使用 --regional-fusion-start / --regional-fusion-end 指定目標期間，--regional-fusion-lead 指定提前時間，--regional-output 保存報告。PM2.5 取得時間限制模式須明確同意 --regional-fusion-allow-unknown-run；事後比較可選 --regional-fusion-retrospective。權重不會套用至正式模型。時間為指令範例，須依官方實際已發布的模式週期更換。CAMS 免費 API 限非商業使用並標註 CAMS/Open-Meteo；GFS/IFS 需選用 ecCodes 解碼器，未安裝仍保存原始 GRIB2，安裝後以 --regional-redecode ATTEMPT_ID 離線重試。NASA 使用官方 OPeNDAP 的固定起算資料集。所有實際 API 回應相容性仍須驗證。比較使用 --regional-compare pm25 或 wind、--regional-valid、--regional-bbox、--regional-spacing；時間及距離容許差須明確核對。不代表模型準確率。</p><p class="muted">RC8 唯讀端對端驗收：<code>python3 app.py --release-audit --release-audit-start ISO8601 --release-audit-end ISO8601 --release-audit-output audit.json</code>。可另指定 --release-audit-pm25-report、--release-audit-wind-report、--release-audit-model 重算及核對證據。未通過會回傳退出碼 1；不下載、不改寫資料庫、不部署模型。</p></details><details id="backupPanel"><summary>舊版臺中市資料備用操作（非必要）</summary><template id="backupTemplate"><div class="controls"><button id="load">立即擷取</button><label class="field">或匯入 JSON<input id="file" type="file" accept=".json,application/json"></label></div></template><div id="backupMount"></div></details></div></template><div id="captureMount"></div></details>
</main><script>
const $=id=>document.getElementById(id);
const themeRoot=document.documentElement;
function setTheme(theme){
  const dark=theme!=='light';
  themeRoot.dataset.theme=dark?'dark':'light';
  $('themeToggle').textContent=dark?'切換明亮模式':'切換夜間模式';
  $('themeToggle').setAttribute('aria-pressed',String(dark));
  $('themeToggle').setAttribute('aria-label',dark?'夜間模式已啟用，切換明亮模式':'明亮模式已啟用，切換夜間模式');
  try{localStorage.setItem('air-quality-theme',themeRoot.dataset.theme)}catch(e){}
}
$('themeToggle').onclick=()=>{setTheme(themeRoot.dataset.theme==='dark'?'light':'dark');drawTrend()};
setTheme(themeRoot.dataset.theme);
// Concentration display bands only; this is not an AQI calculation.
const PM_BANDS=[
  {id:'good',max:124,label:'綠',range:'0–12.4'},
  {id:'moderate',max:304,label:'黃',range:'12.5–30.4'},
  {id:'orange',max:504,label:'橘',range:'30.5–50.4'},
  {id:'red',max:1254,label:'紅',range:'50.5–125.4'},
  {id:'purple',max:2254,label:'紫',range:'125.5–225.4'},
  {id:'maroon',max:3254,label:'褐紅',range:'225.5–325.4'},
  {id:'deep',max:Infinity,label:'深褐紅',range:'≥325.5'}
];
const PM_MISSING={id:'missing',label:'無有效值',range:'缺漏／異常'};
function pmBand(value,flag){
  if(flag||typeof value!=='number'||!Number.isFinite(value)||value<0)return PM_MISSING;
  // Decimal rounding to one place for band selection; keep original value for display/sort.
  const tenths=Math.round((value+Number.EPSILON*Math.max(1,value))*10);
  return PM_BANDS.find(b=>tenths<=b.max)||PM_BANDS[PM_BANDS.length-1];
}
function fillLegend(target){for(const band of [...PM_BANDS,PM_MISSING]){const item=document.createElement('span');item.className='pm-band';item.dataset.pmBand=band.id;item.textContent=band.range+' '+band.label;target.append(item)}}
fillLegend($('mapLegend'));
const cols=[['id','裝置 ID'],['landmark','地點'],['distance_m','距離 (m)'],['pm25','PM2.5 (μg/m³)'],['lat','緯度'],['lon','經度'],['time','觀測時間']];
let current=null,sortKey='distance_m',asc=true,page=1,pageSize=50,range=72,windowEnd=null,selected=null,follow=true,mode='history',queryVersion=0,queryController=null,seenRevision=-1,seenCity=-1,seenSlot=null,pollRunning=false,sliderTimer=null,playTimer=null;
let activeCenter='TC1033',activeRadius='10',locationGeneration=0,pendingCenterFocus=false,pendingCenterRadiusFit=false,mapScopeFitPending=false;
// Always resolve a fresh startup center. Preserve radius, not prior GPS coordinates.
try{const saved=JSON.parse(sessionStorage.getItem('air-quality-query')||'null');if(saved&&typeof saved.radius==='string'&&saved.radius.trim()!==''&&Number.isFinite(Number(saved.radius))&&Number(saved.radius)>=0&&Number(saved.radius)<=100)activeRadius=saved.radius}catch(e){}
let spatialMessage='尚未查詢。';
function setLocationStatus(message){$('locationStatus').textContent=message}
function selectCenter(value,reason,focus=true,radiusFit=false){
  locationGeneration++;activeCenter=value;
  if($('center'))$('center').value=value;
  if($('radius')&&$('radius').checkValidity())activeRadius=$('radius').value;
  pendingCenterFocus=focus;pendingCenterRadiusFit=radiusFit;page=1;
  try{sessionStorage.setItem('air-quality-query',JSON.stringify({radius:activeRadius}))}catch(e){}
  resetTrend('搜尋中心已變更，等待查詢。');setLocationStatus(reason);query();
}
function locateCurrent(startup=false){
  const generation=++locationGeneration;
  setLocationStatus('正在取得瀏覽器目前位置…'+(startup?'等待期間先使用 TC1033。':''));
  const fail=message=>{
    if(generation!==locationGeneration)return;
    selectCenter('TC1033',message+'；改用 TC1033，無有效觀測時依距離備援。',true,startup);
  };
  if(!navigator.geolocation||!window.isSecureContext){fail('目前瀏覽器環境不支援定位');return}
  try{navigator.geolocation.getCurrentPosition(pos=>{
    if(generation!==locationGeneration)return;
    const lat=pos.coords.latitude,lon=pos.coords.longitude;
    if(!Number.isFinite(lat)||!Number.isFinite(lon)||Math.abs(lat)>90||Math.abs(lon)>180){fail('定位座標無效');return}
    const accuracy=Number.isFinite(pos.coords.accuracy)?'（估計定位誤差 '+Math.round(pos.coords.accuracy)+' m）':'';
    selectCenter(lat.toFixed(7)+', '+lon.toFixed(7),'已取得目前位置'+accuracy+'，正在依直線距離選擇有效裝置。',true,startup);
  },error=>fail(error.code===1?'定位權限未開放':error.code===3?'定位逾時':'無法取得目前位置'),{enableHighAccuracy:false,timeout:8000,maximumAge:0})}
  catch(e){fail('瀏覽器定位失敗')}
}
$('locateMe').onclick=()=>locateCurrent(false);
// Late geolocation callbacks must never overwrite a user's explicit choice.

let lastMessage={message:'等待首筆資料。',error:false},pollError='';
function status(message,error=false){lastMessage={message,error};const el=$('status');if(el&&$('capturePanel').open){el.textContent=message;el.classList.toggle('error',error)}}
async function request(path,options){
  const method=options?.method||'GET',bounded=method==='GET'||path==='/api/history/range';
  if(!bounded){const response=await fetch(path,{cache:'no-store',...options});const data=await response.json();if(!response.ok)throw Error(data.error||'HTTP '+response.status);return data;}
  const ctrl=new AbortController(),outer=options?.signal;let expired=false;
  const abort=()=>ctrl.abort();if(outer?.aborted)abort();else outer?.addEventListener('abort',abort,{once:true});
  const timeout=setTimeout(()=>{expired=true;ctrl.abort();},(path.startsWith('/api/forecast?')||path==='/api/forecast/deployed')?90000:30000);
  try{const response=await fetch(path,{cache:'no-store',...options,signal:ctrl.signal});const data=await response.json();if(!response.ok)throw Error(data.error||'HTTP '+response.status);return data;}
  catch(e){if(expired&&!outer?.aborted)throw Error('本機請求逾時，請稍後重試。');throw e;}
  finally{clearTimeout(timeout);outer?.removeEventListener('abort',abort);}
}
function fmt(v,n=2){return v==null?'—':Number(v).toFixed(n)}
const observationFormatter=new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Taipei',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hourCycle:'h23'});
function observationTime(value){
  if(value==null||String(value).trim()==='')return '—';
  let input=String(value).trim().replace(' ','T');
  // The city feed can omit the offset; its observation times are Taiwan local time.
  if(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/.test(input))input+='+08:00';
  const date=new Date(typeof value==='number'?value:input);
  if(!Number.isFinite(date.getTime()))return '—';
  const p=Object.fromEntries(observationFormatter.formatToParts(date).map(({type,value})=>[type,value]));
  return `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}`;
}
function localTime(value){return value?new Date(typeof value==='number'?value*1000:value).toLocaleString('zh-TW',{hour12:false,timeZone:'Asia/Taipei'}):'—'}
function dateInput(value){return new Date((value+28800)*1000).toISOString().slice(0,16)}
function renderSpatial(){
  if(!$('spatialPanel').open||!$('centerInfo'))return;
  const data=current;
  for(const key of ['count','total'])$(key).textContent=data?data[key].toLocaleString():'—';
  for(const key of ['mean','min','max'])$(key).textContent=data?fmt(data[key]):'—';
  if(!data){$('centerInfo').textContent=spatialMessage;return;}
  const centerLine=`${data.center.id} · ${data.center.landmark||'未提供地點'} · ${data.center.lat}, ${data.center.lon} · 半徑 ${data.radius} km`;
  const o=data.origin;$('centerInfo').textContent=o.mode==='coordinates'?`輸入座標：${fmt(o.lat,7)}, ${fmt(o.lon,7)}\n最近裝置：${centerLine}\n輸入座標至中心裝置：${fmt(o.distance_m,1)} m（搜尋半徑由裝置起算）`:o.mode==='fallback'?`${o.reason}\n備援中心：${centerLine}\n距 TC1033 參考位置：${fmt(o.distance_m,1)} m`:centerLine;
}
function clearResult(message){clearForecast();if(forecastLayer){forecastLayer.clearLayers();forecastMarkers.clear();forecastLayer=null;}current=null;spatialMessage=message;if(mode==='history')queueWind();btScope();clearSensorMap(message);const notice=$('mapDataNotice');notice.textContent=message;notice.hidden=false;renderSpatial();drawRows()}
function render(data){current=data;$('mapDataNotice').hidden=true;btScope();safeMapUpdate(data);renderSpatial();acceptTrendAnchor(data);drawRows();if(mode==='history')queueWind()}
function drawRows(){if(!$('devicePanel').open||!$('body'))return;const data=current;if(data){$('summary').textContent=`${data.count.toLocaleString()} 台裝置，${data.valid_pm_count.toLocaleString()} 台有有效候選 PM2.5。`+(mode==='history'?` 此時間點原始區塊 ${data.source_devices.toLocaleString()} 台，${data.unmapped.toLocaleString()} 筆無可用座標，未納入空間查詢。`:'')+' 點擊表頭排序。'}else{$('summary').textContent=spatialMessage}const rows=current?[...current.rows]:[];rows.sort((a,b)=>{const x=a[sortKey],y=b[sortKey];if(x==null)return y==null?a.id.localeCompare(b.id):1;if(y==null)return -1;const cmp=typeof x==='number'?x-y:String(x).localeCompare(String(y),'zh-Hant');return (asc?cmp:-cmp)||a.id.localeCompare(b.id)});const pages=Math.max(1,Math.ceil(rows.length/pageSize));page=Math.min(Math.max(page,1),pages);const offset=(page-1)*pageSize;const frag=document.createDocumentFragment();for(const r of rows.slice(offset,offset+pageSize)){const tr=document.createElement('tr');const band=pmBand(r.pm25,r.flag);tr.dataset.pmBand=band.id;if(r.id===current.center.id)tr.className='center';for(const [key] of cols){const td=document.createElement('td');const value=r[key];td.textContent=value==null?'—':key==='distance_m'?fmt(value,0):key==='pm25'?fmt(value):key==='time'?observationTime(value):String(value);if(typeof value==='number')td.className='num';if(key==='id'){const link=document.createElement('button');link.type='button';link.className='map-device';link.textContent=String(value);link.title='在空污地圖定位此裝置';link.onclick=()=>focusMapRow(r);td.replaceChildren(link)}if(key==='landmark'){const label=String(value||'').trim();td.textContent='';if(label){td.textContent=label;td.title=r.landmark_source||(mode==='city'?'臺中市官方清單地點':'WoT 裝置清單（非歷史地址）')}else{const link=document.createElement('a');link.href='https://www.google.com/maps/search/?api=1&query='+encodeURIComponent(r.lat+','+r.lon);link.target='_blank';link.rel='noopener noreferrer';link.textContent='未提供地點 · 查看地圖';td.append(link);td.title='官方清單缺少地點；依此列座標開啟 Google Maps'}}if(key==='pm25'){td.classList.add('pm-value');const label=document.createElement('span');label.className='pm-label';label.textContent=band.label;td.append(label);td.title='PM2.5 濃度色階：'+band.range+'（非 AQI）'+(r.flag?'；原始狀態：'+r.flag:'');}if(key==='lat'||key==='lon')td.title=r.position_source||'公開座標';tr.append(td)}frag.append(tr)}$('body').replaceChildren(frag);$('pageInfo').textContent=`第 ${page} / ${pages} 頁｜${rows.length?offset+1:0}–${Math.min(offset+pageSize,rows.length)} / ${rows.length.toLocaleString()} 筆`;$('prevPage').disabled=page<=1;$('nextPage').disabled=page>=pages;drawHead()}
function drawHead(){const frag=document.createDocumentFragment();for(const [key,label] of cols){const th=document.createElement('th');th.scope='col';th.textContent=label+(key===sortKey?(asc?' ↑':' ↓'):'');th.tabIndex=0;const action=()=>{if(sortKey===key)asc=!asc;else{sortKey=key;asc=true}page=1;drawRows()};th.onclick=action;th.onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();action()}};frag.append(th)}$('head').replaceChildren(frag)}
function bindDevice(){fillLegend($('pmLegend'));$('pageSize').value=String(pageSize);$('pageSize').onchange=()=>{pageSize=Number($('pageSize').value);page=1;drawRows()};$('prevPage').onclick=()=>{page--;drawRows()};$('nextPage').onclick=()=>{page++;drawRows()};drawRows()}
function showTimeline(){queueWind();if(windowEnd==null||selected==null)return;const start=windowEnd-range*3600;const slider=$('timeline');slider.max=range*12;slider.value=Math.max(0,Math.min(range*12,(selected-start)/300));$('timelineStart').textContent=observationTime(start*1000);$('timelineEnd').textContent=observationTime(windowEnd*1000);$('selectedTime').textContent=observationTime(selected*1000);$('dateJump').value=dateInput(selected);$('follow').textContent=follow?'即時跟隨中':'回到最新';for(const b of document.querySelectorAll('[data-range]'))b.classList.toggle('selected',Number(b.dataset.range)===range);drawTrend()}

// V1.9.7.4: active tab only. Raw concentration cache is independent of center,
// radius and city metadata. Long ranges keep a bounded neighborhood.
const FAST_PREFETCH_ENABLED=true;
const FAST_MAX_HOURS=73,FAST_MAX_BYTES=256*1024*1024;
const fastHours=new Map(),fastFailures=new Map(),fastBlocked=new Set();
let fastWorker=null,fastBusy=null,fastSequence=0,fastTimer=null,fastContext='',fastBytes=0,fastDisabled=!FAST_PREFETCH_ENABLED,fastAnchor=null;
let cityLandmarks=new Map(),cityLandmarkRevision=null,cityLandmarkBusy=false;
const fastHour=s=>Math.floor(s/3600)*3600;
const fastKey=()=>JSON.stringify([lastStatus?.catalog_generation]);
const fastVersion=h=>lastStatus?.hour_versions?.[String(h)];
function fastDrop(h){const old=fastHours.get(h);if(old){fastBytes-=old.bytes;fastHours.delete(h)}}
function fastBounds(){if(windowEnd==null)return null;const start=fastHour(windowEnd-range*3600),end=fastHour(windowEnd);return [start,end];}
function fastWanted(){const b=fastBounds();if(!b||selected==null||mode!=='history')return [];const h=fastHour(selected);return Object.keys(lastStatus?.hour_versions||{}).map(Number).filter(x=>x>=b[0]&&x<=b[1]).sort((a,b)=>Math.abs(a-h)-Math.abs(b-h)||b-a).slice(0,range<=72?range+1:25);}
function fastBudget(){return range===72?FAST_MAX_BYTES:96*1024*1024;}
function fastResetWindow(){clearTimeout(fastTimer);fastTimer=null;if(fastWorker)fastWorker.terminate();fastWorker=null;fastBusy=null;fastBlocked.clear();fastFailures.clear();fastAnchor=null;const b=fastBounds();for(const h of fastHours.keys())if(mode!=='history'||!b||h<b[0]||h>b[1])fastDrop(h);while(fastBytes>fastBudget()&&fastHours.size){const far=[...fastHours.keys()].sort((a,b)=>Math.abs(b-(selected??0))-Math.abs(a-(selected??0)))[0];fastDrop(far);}fastLabel();}
function fastSync(){
  const key=fastKey();if(key!==fastContext){fastContext=key;fastHours.clear();fastFailures.clear();fastBlocked.clear();fastBytes=0;}
  const b=fastBounds();for(const [h,d] of fastHours){const v=fastVersion(h);if(!b||h<b[0]||h>b[1]||(v&&String(v)!==String(d.version))){fastDrop(h);fastBlocked.clear();}}
}
function fastLabel(){if(!$('fastCacheStatus'))return;let count=0;const start=windowEnd==null?0:windowEnd-range*3600;for(const d of fastHours.values())for(const s of Object.keys(d.frames))if(Number(s)>=start&&Number(s)<=windowEnd)count++;const text=fastDisabled?'歷史快取不可用，使用按需查詢':`本頁籤快取 ${count}/${range*12+1} 格 · ${(fastBytes/1048576).toFixed(1)} MiB（估算）${fastBusy?' · 載入中':''}`;$('fastCacheStatus').textContent=text;$('selectedTime').title=text;}
function fastSchedule(delay=100){clearTimeout(fastTimer);fastTimer=null;if(pageSuspended||fastDisabled||mode!=='history')return;fastTimer=setTimeout(fastPump,delay)}
function fastPump(){
  fastTimer=null;if(pageSuspended||rangeChanging||fastDisabled||fastBusy||mode!=='history'||selected==null||!lastStatus?.hour_versions||!Number.isInteger(lastStatus.catalog_generation))return;
  if(queryController||forecastBusy||forecastWarmBusy||btBusy){fastSchedule(250);return;}fastSync();const h=fastHour(selected);if(h!==fastAnchor){fastAnchor=h;fastBlocked.clear();}
  const wanted=fastWanted(),wantedSet=new Set(wanted);for(const old of fastHours.keys())if(!wantedSet.has(old))fastDrop(old);for(const old of fastFailures.keys())if(!wantedSet.has(old))fastFailures.delete(old);for(const old of fastBlocked)if(!wantedSet.has(old))fastBlocked.delete(old);
  const next=wanted.find(x=>!fastHours.has(x)&&!fastBlocked.has(x)&&(!fastFailures.has(x)||Date.now()-fastFailures.get(x)>30000));
  if(next===undefined){fastLabel();return;}
  try{if(!fastWorker){fastWorker=new Worker('/assets/history-cache-worker.js');fastWorker.onmessage=fastReceive;fastWorker.onerror=fastWorker.onmessageerror=()=>{if(fastWorker)fastWorker.terminate();fastWorker=null;fastBusy=null;fastDisabled=true;fastLabel()};}
    const id=++fastSequence;fastBusy={id,hour:next,context:fastContext};fastWorker.postMessage({id,url:'/api/history/raw-cache-hour?hour='+next});fastLabel();
  }catch(e){fastBusy=null;fastDisabled=true;fastLabel();}
}
function fastReceive({data:m}){
  const job=fastBusy;if(!job||m.id!==job.id)return;fastBusy=null;fastSync();const d=m.data,h=job.hour;
  if(job.context===fastContext&&fastWanted().includes(h)){
    if(m.error)fastFailures.set(h,Date.now());
    else if(d&&d.hour===h&&String(d.version)===String(fastVersion(h))&&d.catalog_generation===lastStatus.catalog_generation){
      const anchor=fastHour(selected),distance=Math.abs(h-anchor),farther=[...fastHours.keys()].filter(x=>x!==h&&Math.abs(x-anchor)>distance).sort((a,b)=>Math.abs(b-anchor)-Math.abs(a-anchor));
      let room=fastBudget()-fastBytes+(fastHours.get(h)?.bytes||0),evict=[];for(const far of farther){if(room>=d.bytes)break;room+=fastHours.get(far).bytes;evict.push(far);}
      if(d.bytes<=room){for(const far of evict){fastDrop(far);fastBlocked.add(far);}fastDrop(h);fastHours.set(h,d);fastBytes+=d.bytes;}else fastBlocked.add(h);
    }else if(d)fastFailures.set(h,Date.now());
  }fastLabel();fastSchedule(50);
}
function fastDistance(a,b,c,d){const r=Math.PI/180,p=a*r,q=c*r,x=Math.sin((q-p)/2)**2+Math.cos(p)*Math.cos(q)*Math.sin((d-b)*r/2)**2;return 2*6371008.8*Math.asin(Math.sqrt(Math.min(1,Math.max(0,x))));}
const fastCompare=(a,b)=>a<b?-1:a>b?1:0;
function syncCityLandmarks(){if(cityLandmarkBusy||lastStatus?.city_revision===cityLandmarkRevision)return;cityLandmarkBusy=true;request('/api/history/city-landmarks').then(d=>{cityLandmarks=new Map(d.rows.map(r=>[r[0].trim().toLowerCase(),r]));cityLandmarkRevision=d.revision;if(seenCityMetadata===d.revision)seenCityMetadata=null;}).catch(()=>{}).finally(()=>cityLandmarkBusy=false);}
function fastRawFrame(slot){
  if(mode!=='history'||slot==null)return null;fastSync();const d=fastHours.get(fastHour(slot)),f=d?.frames[String(slot)];if(!f)return null;
  const rows=new Array(f.ix.length),time=f.meta.loaded_at;
  for(let i=0;i<rows.length;i++){const [id,lat,lon,desc,position_source,hardware_id,alias,eligible]=d.points[f.ix[i]];let landmark=desc;
    if(!landmark&&eligible){const city=cityLandmarks.get(alias.trim().toLowerCase());if(city&&fastDistance(lat,lon,city[1],city[2])<=100)landmark=city[3];}
    rows[i]={id,lat,lon,landmark,position_source,hardware_id,device:hardware_id,pm25:Number.isNaN(f.pm[i])?null:f.pm[i],flag:d.flags[f.flags[i]],time,bandId:CACHE_BAND_IDS[f.colors[i]]};}
  return {...f.meta,raw_points:rows,default_anchor:d.default_anchor,default_ref:d.default_ref,cache_hit:true};
}
function fastFrame(slot){
  const raw=fastRawFrame(slot);if(!raw)return null;const rows=raw.raw_points,radius=Number(activeRadius),value=activeCenter.normalize('NFKC').trim().toLowerCase();if(!Number.isFinite(radius)||radius<0||radius>100)return null;
  let center=rows.find(r=>r.id.toLowerCase()===value)||rows.find(r=>r.device===value);let origin={mode:'device',input:activeCenter.trim(),lat:null,lon:null,distance_m:null};
  const valid=r=>r.pm25!==null&&Number.isFinite(r.pm25)&&r.pm25>=0&&!r.flag;
  if(value==='tc1033'&&!center&&raw.default_ref){const [id,lat,lon,desc,hardware_id]=raw.default_ref;let landmark=desc;const city=cityLandmarks.get(id.trim().toLowerCase());if(!landmark&&city&&fastDistance(lat,lon,city[1],city[2])<=100)landmark=city[3];center={id,lat,lon,landmark,hardware_id,device:hardware_id,pm25:null,flag:'此時點無觀測',time:raw.loaded_at,position_source:'裝置清單座標',bandId:'missing'};rows.push(center);}
  if(value==='tc1033'&&(!center||!valid(center))){const a=center?[center.lat,center.lon]:raw.default_anchor;origin={mode:'fallback',input:'TC1033',lat:a[0],lon:a[1],reason:'TC1033 此時間點缺少有效觀測或已不在清單中'};center=null;}
  else if(!center){const coord=activeCenter.normalize('NFKC').replace(/−/g,'-').trim().match(/^([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*(?:,\s*|\s+)([+-]?(?:\d+(?:\.\d*)?|\.\d+))$/);const prior=current?.origin;if(!coord&&!(prior?.mode==='coordinates'&&prior.input===activeCenter.trim()))return null;const lat=coord?Number(coord[1]):prior.lat,lon=coord?Number(coord[2]):prior.lon;if(Math.abs(lat)>90||Math.abs(lon)>180)return null;origin={mode:'coordinates',input:activeCenter.trim(),lat,lon};}
  if(!center){let best=Infinity;for(const r of rows){if(!valid(r))continue;const dist=fastDistance(origin.lat,origin.lon,r.lat,r.lon);if(dist<best||(dist===best&&center&&(fastCompare(r.id,center.id)||fastCompare(r.hardware_id,center.hardware_id))<0)){center=r;best=dist;}}if(!center)return null;origin.distance_m=best;}
  const matches=[];let n=0,sum=0,min=null,max=null;for(const r of rows){const d=fastDistance(center.lat,center.lon,r.lat,r.lon);if(d<=radius*1000){matches.push({...r,distance_m:d});if(r.pm25!==null){n++;sum+=r.pm25;min=min===null?r.pm25:Math.min(min,r.pm25);max=max===null?r.pm25:Math.max(max,r.pm25);}}}
  matches.sort((a,b)=>a.distance_m-b.distance_m||Number(a.id!==center.id)-Number(b.id!==center.id)||fastCompare(a.id,b.id));
  return {...raw,center,origin,radius,rows:matches,count:matches.length,total:rows.length,valid_pm_count:n,mean:n?sum/n:null,min,max};
}
// Page lifecycle is handled below, after all layer/controller bindings exist.

async function query(){clearTimeout(sliderTimer);if(pageSuspended||(mode==='history'&&selected==null))return;if(queryController)queryController.abort();const token=++queryVersion;const ctrl=new AbortController();queryController=ctrl;const m=mode;const slot=selected;queryFailed=false;const cached=fastFrame(slot),target=slot+Number($('forecastMinutes')?.value)*60;const keep=!!(cached&&forecastEnabled()&&target<=(lastStatus?.latest??-Infinity)&&fastHours.get(fastHour(target))?.frames[String(target)]);clearForecast(undefined,keep);if(cached){queryController=null;try{render(cached);seenSlot=slot;seenFetch=fastVersion(fastHour(slot))?.[0]??seenFetch;status('歷史記憶體快取｜'+localTime(slot));queueForecast();}finally{if(keep&&!forecastResult&&forecastLayer&&sensorMap&&sensorMap.hasLayer(forecastLayer))sensorMap.removeLayer(forecastLayer);fastSchedule();}return;}if(m==='history')showPendingMap();const params=new URLSearchParams({center:activeCenter.trim(),radius:activeRadius});if(m==='history')params.set('slot',String(slot));if($('mapScope').value==='all')params.set('map_all','1');try{const d=await request((m==='history'?'/api/history/search?':'/api/search?')+params,{signal:ctrl.signal});if(token!==queryVersion)return;if(m==='history'&&!d.available){clearResult(d.message);status(`${localTime(slot)}｜${d.message}`,true);return}render(d);status(m==='history'?`環境部 WoT 本機資料｜${localTime(slot)}｜有座標 ${d.total.toLocaleString()} 台｜全臺有效候選 ${d.source_valid.toLocaleString()} 筆`:`臺中市即時快照｜${d.loaded_at}｜${d.total.toLocaleString()} 台`);if(m==='city')seenCity=d.revision;else{seenSlot=slot;seenFetch=fastVersion(fastHour(slot))?.[0]??seenFetch;}}catch(e){if(e.name==='AbortError'||token!==queryVersion)return;queryFailed=true;if(m==='history'&&current){showPendingMap();$('mapDataNotice').textContent+=' 查詢失敗：'+e.message;}else clearResult(e.message);status(e.message,true)}finally{if(token===queryVersion){queryController=null;queueForecast();fastSchedule()}}}
function showPendingMap(){const notice=$('mapDataNotice');notice.textContent=`正在讀取 ${observationTime(selected*1000)}；${current&&current.slot!=null?'地圖暫顯 '+observationTime(current.slot*1000)+' 的上一筆實測。':'等待本機資料。'}`;notice.hidden=false;}
function choose(slot,keepFollow=false){if(windowEnd==null)return;if(queryController)queryController.abort();queryController=null;queryVersion++;selected=Math.max(windowEnd-range*3600,Math.min(windowEnd,Math.floor(slot/300)*300));follow=keepFollow;page=1;showTimeline();clearTimeout(sliderTimer);fastSync();if(mode==='history'&&fastHours.get(fastHour(selected))?.frames[String(selected)]){query();return;}clearForecast();showPendingMap();status('讀取 '+localTime(selected)+' 的本機資料…');sliderTimer=setTimeout(query,35);fastSchedule();}
function move(steps){if(selected!=null){choose(selected+steps*300);}}
function stopPlay(){clearInterval(playTimer);playTimer=null;$('play').textContent='播放'}
$('timeline').oninput=()=>{stopPlay();choose(windowEnd-range*3600+Number($('timeline').value)*300)};
$('backHour').onclick=()=>{stopPlay();move(-12)};$('backStep').onclick=()=>{stopPlay();move(-1)};$('nextStep').onclick=()=>{stopPlay();move(1)};$('nextHour').onclick=()=>{stopPlay();move(12)};
$('play').onclick=()=>{if(playTimer){stopPlay();return}if(selected==null)return;follow=false;$('play').textContent='暫停';playTimer=setInterval(()=>{if(selected>=windowEnd){stopPlay();return}move(1)},500)};
$('follow').onclick=()=>{stopPlay();follow=true;poll(true)};
$('dateJump').onchange=()=>{const d=Date.parse($('dateJump').value+'+08:00')/1000;if(!Number.isFinite(d)||d>lastStatus?.end||d<lastStatus?.archive_floor){status('請選擇本機封存範圍內、非未來的日期。',true);showTimeline();return}stopPlay();if(d<windowEnd-range*3600||d>windowEnd)windowEnd=Math.min(lastStatus.end,Math.floor(d/300)*300+range*1800);choose(d)};
let lastStatus=null,seenFetch=null,seenCatalog=null,seenCityMetadata=null,seenCatalogFetched=null,seenCatalogGeneration=null,queryFailed=false;
let rangeChangeGeneration=0,rangeChanging=false;
async function changeRange(h){
  stopPlay();clearForecast();const generation=++rangeChangeGeneration;rangeChanging=true;
  clearTimeout(sliderTimer);if(queryController)queryController.abort();queryController=null;queryVersion++;
  range=h;follow=true;
  if(windowEnd!=null&&selected!=null){selected=Math.max(windowEnd-range*3600,Math.min(windowEnd,selected));showTimeline();}
  fastResetWindow();trimWindFrames();
  try{
    const r=await request('/api/history/range',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({hours:h})});
    if(generation!==rangeChangeGeneration||mode!=='history'||pageSuspended)return;
    if(follow){windowEnd=r.end;selected=lastStatus?.latest==null?r.end:Math.max(r.start,Math.min(r.end,lastStatus.latest));showTimeline();}
    fastResetWindow();
  }catch(e){if(generation===rangeChangeGeneration)status(e.message,true);}
  finally{if(generation===rangeChangeGeneration){rangeChanging=false;if(!pageSuspended)poll(true);}}
}
for(const b of document.querySelectorAll('[data-range]'))b.onclick=()=>changeRange(Number(b.dataset.range));
function setSourceMode(value){stopPlay();rangeChangeGeneration++;rangeChanging=false;clearTimeout(sliderTimer);if(queryController)queryController.abort();queryController=null;queryVersion++;mode=value;fastResetWindow();if($('sourceMode'))$('sourceMode').value=mode;resetTrend('切換資料來源。');if(mode!=='history')$('trendPanel').open=false;$('trendPanel').hidden=mode!=='history';page=1;$('historyPanel').hidden=mode!=='history';updateTimelineClearance();clearResult('讀取選定來源…');if(mode==='city'){clearWind('舊版即時資料沒有共同歷史時間，風標暫停顯示。');query()}else{poll(true);queueWind()}}
function bindSpatial(){
  $('sourceMode').value=mode;$('center').value=activeCenter;$('radius').value=activeRadius;
  $('sourceMode').onchange=()=>setSourceMode($('sourceMode').value);
  $('query').onsubmit=e=>{e.preventDefault();selectCenter($('center').value,'已選擇手動查詢中心。')};
  $('center').addEventListener('input',()=>{locationGeneration++;setLocationStatus('手動輸入中心；送出後套用。')});
  renderSpatial();
}
function bindBackup(){$('load').onclick=async()=>{try{await request('/api/load',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});setSourceMode('city')}catch(e){status(e.message,true)}};
$('file').onchange=async()=>{const input=$('file'),f=input.files[0];if(!f)return;try{if(f.size>10485760)throw Error('檔案超過 10 MB');await request('/api/import',{method:'POST',headers:{'Content-Type':'application/json'},body:await f.text()});setSourceMode('city')}catch(e){status(e.message,true)}finally{if($('file')===input)input.value=''}};
}
function renderCapture(){if(!$('capturePanel').open||!$('autoStatus'))return;const d=lastStatus;if(pollError){$('autoStatus').textContent=pollError;$('autoStatus').classList.add('error');return}if(!d)return;const labels={starting:'準備擷取',fetching:'背景補抓中',idle:'已完成目前可取得的區塊／等待重試或新資料',retry:'擷取失敗，稍後重試'};$('autoStatus').textContent=`${labels[d.phase]||d.phase}｜本機已存 ${d.stored_hours.toLocaleString()} / ${d.archive_hours.toLocaleString()} 小時區塊（完整刻度 ${d.sealed_hours.toLocaleString()}）｜待重試 ${d.retry_hours.toLocaleString()} 小時\n最新本機有效時點：${localTime(d.latest)}｜預期最新：${localTime(d.end)}｜最早已存：${localTime(d.earliest)}\n裝置清單：${d.catalog_count.toLocaleString()} 台｜資料庫 ${(d.db_bytes/1048576).toFixed(1)} MiB`+(d.working_hour!=null?'｜正在下載 '+localTime(d.working_hour):'')+(d.error?'\n擷取錯誤：'+d.error:'')+(d.catalog_error?'\n裝置清單錯誤：'+d.catalog_error:'');$('autoStatus').style.whiteSpace='pre-wrap';$('autoStatus').classList.toggle('error',Boolean(d.phase==='retry'||d.catalog_error));}
let pollAgain=false;
async function poll(force=false){if(pageSuspended||rangeChanging)return;if(pollRunning){if(force)pollAgain=true;return}pollRunning=true;const askedRange=range,askedMode=mode,askedGeneration=rangeChangeGeneration,askedQuery=queryVersion,askedSlot=selected;try{const d=await request('/api/history/status?'+new URLSearchParams({hours:String(askedRange),...(selected==null?{}:{selected:String(selected)}),...(windowEnd==null?{}:{cache_end:String(windowEnd)})}));if(pageSuspended)return;if(askedRange!==range||askedMode!==mode||askedGeneration!==rangeChangeGeneration){if(!rangeChanging)pollAgain=true;return}lastStatus=d;fastSync();syncCityLandmarks();pollError='';renderCapture();$('coverage').textContent=`最近 ${askedRange} 小時：${d.available_slots.toLocaleString()} / ${d.range_slots.toLocaleString()} 個時點至少有一筆有效候選值（不代表每台裝置完整）。`;$('dateJump').min=dateInput(d.archive_floor);$('dateJump').max=dateInput(d.end);
if(mode==='history'&&askedQuery===queryVersion&&!rangeChanging){if(follow||windowEnd==null){windowEnd=d.end;selected=d.latest==null?d.end:Math.max(d.start,Math.min(d.end,d.latest));showTimeline()}const f=follow?d.latest_fetched:(selected===askedSlot?d.selected_fetched:fastVersion(fastHour(selected))?.[0]??seenFetch);if(force||(!queryController&&(queryFailed||selected!==seenSlot||f!==seenFetch||d.catalog_count!==seenCatalog||d.city_revision!==seenCityMetadata||d.catalog_generation!==seenCatalogGeneration||(!current&&d.revision!==seenRevision)))){seenSlot=selected;seenFetch=f;seenCatalog=d.catalog_count;seenCityMetadata=d.city_revision;seenCatalogFetched=d.catalog_fetched;seenCatalogGeneration=d.catalog_generation;seenRevision=d.revision;await query()}}
else if(mode==='city'){const city=await request('/api/status');if(!pageSuspended&&mode==='city'&&askedGeneration===rangeChangeGeneration&&askedQuery===queryVersion&&(force||city.revision!==seenCity))await query()}
if(!pageSuspended&&mode==='history'&&!rangeChanging){syncTrend();fastSchedule();refreshHistoricalVersion();refreshForecastWindVersion();if(windEnabled())queueWind();}
}catch(e){pollError='本機服務連線失敗：'+e.message+'；將自動重試。';renderCapture()}finally{pollRunning=false;if(pollAgain){pollAgain=false;if(!pageSuspended&&!rangeChanging)setTimeout(()=>poll(true),0)}}}

// V1.5.0: all graphics derive from the current local query result.
const MAP_COLORS={good:'#18a874',moderate:'#f5d442',orange:'#f69a3b',red:'#ef4350',purple:'#b66be3',maroon:'#bb396c',deep:'#8e2644',missing:'#8594a6'};
let sensorMap=null,mapTiles=null,mapRenderer=null,mapLayer=null,mapOutline=null,mapPopup=null,mapViewKey=null,mapPayload=null,mapRadiusCircle=null;
const sensorMarkers=new Map();
const CACHE_BAND_IDS=['good','moderate','orange','red','purple','maroon','deep','missing'];
const mapValidPosition=r=>Number.isFinite(r.lat)&&Number.isFinite(r.lon)&&Math.abs(r.lat)<=85.051129&&Math.abs(r.lon)<=180;
function mapPointRows(data){
  if($('mapScope').value==='all'&&data.raw_points)return data.raw_points;
  if($('mapScope').value==='all'&&data.fast_points){const {dict,flags,frame:f}=data.fast_points;const rows=new Array(f.ix.length);for(let i=0;i<rows.length;i++){const [id,lat,lon,landmark,position_source,hardware_id]=dict[f.ix[i]];rows[i]={id,lat,lon,landmark,position_source,hardware_id,pm25:Number.isNaN(f.pm[i])?null:f.pm[i],flag:flags[f.flags[i]],time:data.loaded_at,bandId:CACHE_BAND_IDS[f.colors[i]]};}return rows;}
  if($('mapScope').value==='all'&&Array.isArray(data.map_points))return data.map_points.map(([id,lat,lon,pm25,flag,landmark,time,position_source,hardware_id])=>({id,lat,lon,pm25,flag,landmark,time,position_source,hardware_id}));
  return data.rows;
}
function timelineClearance(){
  const panel=$('historyPanel'),stage=$('mapStage');
  if(panel.hidden||!panel.getClientRects().length)return 0;
  return Math.ceil(stage.getBoundingClientRect().bottom-panel.getBoundingClientRect().top+8);
}
function topClearance(){const overlay=$('mapTopOverlay'),stage=$('mapStage');return Math.ceil(overlay.getBoundingClientRect().bottom-stage.getBoundingClientRect().top+8)}
function updateTimelineClearance(){
  const stage=$('mapStage');const bottom=timelineClearance(),top=topClearance();
  stage.style.setProperty('--timeline-clearance',bottom+'px');stage.style.setProperty('--top-clearance',top+'px');
  if(mapPopup){mapPopup.options.autoPanPaddingTopLeft=[16,Math.max(16,top+8)];mapPopup.options.autoPanPaddingBottomRight=[16,Math.max(16,bottom+8)];}
}
function updateHistoryCompact(){const panel=$('historyPanel'),body=$('historyBody');if(!panel||!body)return;const compact=panel.dataset.collapsed!=='true'&&(panel.clientWidth<620||body.clientHeight<128);panel.classList.toggle('compact-ui',compact);}
if(window.ResizeObserver){const overlayObserver=new ResizeObserver(()=>{updateTimelineClearance();updateHistoryCompact()});for(const id of ['historyPanel','mapStage','mapTopOverlay'])overlayObserver.observe($(id));}window.addEventListener('resize',()=>{updateTimelineClearance();updateHistoryCompact()});updateTimelineClearance();updateHistoryCompact();
// Map controls remain mounted: folding is presentation-only, so auto forecast and playback continue.
function bindMapOverlay(panelId,bodyId,toggleId,handleId,title,bottomAnchored){
  const panel=$(panelId),body=$(bodyId),toggle=$(toggleId),handle=$(handleId),stage=$('mapStage');
  function fold(collapsed){
    panel.dataset.collapsed=String(collapsed);body.hidden=collapsed;handle.hidden=collapsed;
    toggle.setAttribute('aria-expanded',String(!collapsed));toggle.textContent=(collapsed?'▸ ':'▾ ')+title;
    updateTimelineClearance();updateHistoryCompact();
  }
  toggle.onclick=()=>fold(panel.dataset.collapsed!=='true');
  function resize(width,height){
    const bounds=stage.getBoundingClientRect(),r=panel.getBoundingClientRect();
    const maxW=Math.max(1,bounds.right-r.left-8),maxH=Math.max(1,bounds.height*.44);
    panel.style.width=Math.min(maxW,Math.max(Math.min(250,maxW),width))+'px';
    panel.style.height=Math.min(maxH,Math.max(Math.min(90,maxH),height))+'px';
    updateTimelineClearance();updateHistoryCompact();
  }
  let drag=null;
  handle.addEventListener('pointerdown',e=>{
    if(e.button!==0)return;e.preventDefault();const r=panel.getBoundingClientRect();
    drag={id:e.pointerId,x:e.clientX,y:e.clientY,w:r.width,h:r.height};handle.setPointerCapture(e.pointerId);
  });
  handle.addEventListener('pointermove',e=>{
    if(!drag||drag.id!==e.pointerId)return;
    resize(drag.w+e.clientX-drag.x,drag.h+(bottomAnchored?-1:1)*(e.clientY-drag.y));
  });
  function stop(e){if(drag&&drag.id===e.pointerId)drag=null;}
  for(const event of ['pointerup','pointercancel','lostpointercapture'])handle.addEventListener(event,stop);
  handle.addEventListener('keydown',e=>{
    const d={ArrowLeft:[-20,0],ArrowRight:[20,0],ArrowUp:[0,bottomAnchored?20:-20],ArrowDown:[0,bottomAnchored?-20:20]}[e.key];
    if(!d)return;e.preventDefault();const r=panel.getBoundingClientRect();resize(r.width+d[0],r.height+d[1]);
  });
  fold(panel.dataset.collapsed==='true');
}
bindMapOverlay('mapTopOverlay','mapTopBody','mapTopToggle','mapTopResize','地圖工具與預測',false);
bindMapOverlay('historyPanel','historyBody','historyToggle','historyResize','歷史時間軸',true);
function mapFitOptions(maxZoom){
  const size=sensorMap.getSize();let top=topClearance()+16,bottom=timelineClearance()+16;
  const limit=Math.max(0,size.y-80);if(top+bottom>limit){const ratio=limit/Math.max(1,top+bottom);top*=ratio;bottom*=ratio;}
  const side=Math.min(24,Math.max(0,(size.x-80)/2));
  return {paddingTopLeft:[side,top],paddingBottomRight:[side,bottom],maxZoom,animate:false};
}
// Startup view is independent of the analysis radius and loaded points.
const STARTUP_MAP_ZOOM=14;
function focusStartupMap(center){
  if(sensorMap&&mapValidPosition(center))sensorMap.setView([center.lat,center.lon],STARTUP_MAP_ZOOM,{animate:false});
}
function initSensorMap(){
  if(sensorMap)return true;
  if(!window.L){
    $('mapStatus').textContent=document.readyState==='complete'?'無法載入 Leaflet 地圖元件；請檢查網路後重新整理。其他功能不受影響。':'地圖元件載入中，其他功能不受影響。';
    return false;
  }
  sensorMap=L.map('sensorMap',{preferCanvas:true,maxZoom:19,minZoom:3,worldCopyJump:false,doubleClickZoom:false}).setView([24.178,120.665],STARTUP_MAP_ZOOM);
  sensorMap.on('dblclick',e=>{if(!e.latlng)return;sensorMap.closePopup();selectCenter(e.latlng.lat.toFixed(7)+', '+e.latlng.lng.toFixed(7),'地圖雙擊定位：搜尋最接近點位的有效裝置。')});
  mapRenderer=L.canvas({padding:0.15,tolerance:2}).addTo(sensorMap);
  sensorMap.on('moveend zoomend resize',queueViewportRender);
  mapLayer=L.layerGroup().addTo(sensorMap);mapOutline=L.layerGroup().addTo(sensorMap);
  mapPopup=L.popup({maxWidth:340,autoPan:true,autoPanPaddingTopLeft:[16,16]});updateTimelineClearance();
  L.control.scale({imperial:false}).addTo(sensorMap);
  mapTiles=L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{maxZoom:19,attribution:'&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',updateWhenIdle:true,keepBuffer:1});
  mapTiles.on('tileerror',()=>{$('tileStatus').textContent='部分底圖無法載入；感測器位置與數值仍可顯示。'});
  mapTiles.on('loading',()=>{$('tileStatus').textContent=''});
  if($('mapTiles').checked)mapTiles.addTo(sensorMap);
  return true;
}
function clearSensorMap(message){
  mapPayload=null;mapRadiusCircle=null;if(sensorMap){sensorMap.closePopup();if(mapPopup)mapPopup.setContent('');if(mapLayer)mapLayer.clearLayers();sensorMarkers.clear();if(mapOutline)mapOutline.clearLayers()}
  $('mapStatus').textContent=message;
}
function mapPopupContent(r,data){
  const root=document.createElement('div');root.className='map-popup';
  const title=document.createElement('strong');title.textContent=r.id+(r.id===data.center.id?'（中心）':'');root.append(title);
  const band=pmBand(r.pm25,r.flag);
  const fields=[['地點',r.landmark||'未提供地點'],['PM2.5',band.id==='missing'?'無有效值':fmt(r.pm25)+' μg/m³（'+band.label+'）'],['觀測時間',observationTime(r.time)],['座標',r.lat+', '+r.lon],['座標來源',r.position_source||'公開座標']];
  if(Number.isFinite(r.distance_m))fields.push(['距離',fmt(r.distance_m,0)+' m']);
  if(r.flag)fields.push(['原始狀態',r.flag]);
  for(const [label,value] of fields){const p=document.createElement('p');p.textContent=label+'：'+value;root.append(p)}
  const a=document.createElement('a');a.href='https://www.google.com/maps/search/?api=1&query='+encodeURIComponent(r.lat+','+r.lon);a.target='_blank';a.rel='noopener noreferrer';a.textContent='在 Google Maps 查看';root.append(a);
  const b=document.createElement('button');b.type='button';b.textContent='設為搜尋中心';b.onclick=()=>{if(mapPayload!==data)return;selectCenter(r.id,'已手動指定地圖裝置為中心。')};root.append(b);
  return root;
}
function openSensorPopup(r,data){if(!sensorMap||mapPayload!==data)return;mapPopup.setLatLng([r.lat,r.lon]).setContent(mapPopupContent(r,data)).openOn(sensorMap)}
function fitSensorMap(centerOnly=false){
  if(!sensorMap||!mapPayload)return;const data=mapPayload,c=data.center;if(!mapValidPosition(c))return;
  if(centerOnly||$('mapScope').value==='radius'){if(mapRadiusCircle){sensorMap.fitBounds(mapRadiusCircle.getBounds(),mapFitOptions(16))}else sensorMap.fitBounds(L.latLngBounds([[c.lat,c.lon],[c.lat,c.lon]]),mapFitOptions(16));return}
  const rows=mapPointRows(data).filter(mapValidPosition);if(rows.length)sensorMap.fitBounds(L.latLngBounds(rows.map(r=>[r.lat,r.lon])),mapFitOptions(13));
}
function focusMapRow(r){if(!mapValidPosition(r)||!mapPayload||!initSensorMap())return;const data=mapPayload;$('mapPanel').scrollIntoView({behavior:'smooth',block:'start'});sensorMap.setView([r.lat,r.lon],Math.max(sensorMap.getZoom(),15),{animate:false});openSensorPopup(r,data)}
// Only mount markers near the visible viewport. The raw frame and all-region statistics stay intact.
function viewportContains(bounds,r){
  if(!bounds||!mapValidPosition(r)||r.lat<bounds.getSouth()||r.lat>bounds.getNorth())return false;
  const w=bounds.getWest(),e=bounds.getEast();return e-w>=360||Math.ceil((w-r.lon)/360)<=Math.floor((e-r.lon)/360);
}
function drawVisibleSensors(data){
  if(!sensorMap||mapPayload!==data)return;
  const c=data.center,all=$('mapScope').value==='all'&&(Array.isArray(data.map_points)||!!data.fast_points||!!data.raw_points);
  const rows=mapPointRows(data),bounds=sensorMap.getBounds().pad(.15);let shown=0,missing=0,total=0;const used=new Set(),size=all?3.5:5;
  for(const r of rows){if(!mapValidPosition(r))continue;const band=r.bandId||pmBand(r.pm25,r.flag).id;if(band==='missing'){missing++;if(!$('mapMissing').checked&&r.id!==c.id)continue}total++;
    if(!viewportContains(bounds,r))continue;
    const key=mode+'|'+(mode==='history'?(r.hardware_id||r.device||r.id):r.id);let entry=sensorMarkers.get(key);used.add(key);
    if(!entry){const marker=L.circleMarker([r.lat,r.lon],{renderer:mapRenderer,radius:size,weight:0.7,color:'#26323d',fillColor:MAP_COLORS[band],fillOpacity:.90});entry={marker,row:r,band,size,mounted:false};marker.on('click',()=>{if(mapPayload&&entry.mounted)openSensorPopup(entry.row,mapPayload)});sensorMarkers.set(key,entry);}
    else{if(entry.row.lat!==r.lat||entry.row.lon!==r.lon)entry.marker.setLatLng([r.lat,r.lon]);if(entry.band!==band)entry.marker.setStyle({fillColor:MAP_COLORS[band]});if(entry.size!==size)entry.marker.setRadius(size);entry.row=r;entry.band=band;entry.size=size;}
    if(!entry.mounted){mapLayer.addLayer(entry.marker);entry.mounted=true;}shown++;
  }
  for(const [key,entry] of sensorMarkers){if(!used.has(key)){if(entry.mounted)mapLayer.removeLayer(entry.marker);sensorMarkers.delete(key);}}
  $('mapStatus').textContent=`${mode==='history'?observationTime(data.loaded_at):'即時快照（各裝置時間可能不同）'}｜${all?'全部裝置':'搜尋半徑內'} ${total.toLocaleString()} 台｜視野附近繪製 ${shown.toLocaleString()} 個點位${data.cache_hit?'（記憶體快取）':''}｜缺漏／異常 ${missing.toLocaleString()} 台。`;
}
let viewportFrame=0;
function queueViewportRender(){if(pageSuspended||viewportFrame)return;viewportFrame=requestAnimationFrame(()=>{viewportFrame=0;if(mapPayload)drawVisibleSensors(mapPayload);if(forecastResult)renderForecast(forecastResult);if(windData)renderWind(windData);});}
function updateSensorMap(data){
  mapPayload=data;if(!initSensorMap())return;
  sensorMap.closePopup();mapPopup.setContent('');mapOutline.clearLayers();
  const c=data.center;if(!mapValidPosition(c)){$('mapStatus').textContent='中心裝置座標無法用於地圖。';return}
  const centerPosition=[c.lat,c.lon];
  mapRadiusCircle=data.radius>0?L.circle(centerPosition,{renderer:mapRenderer,radius:data.radius*1000,color:'#369eff',weight:2,fillOpacity:.04,interactive:false}).addTo(mapOutline):null;
  const centerMarker=L.circleMarker(centerPosition,{renderer:mapRenderer,radius:9,color:'#369eff',weight:3,fillColor:MAP_COLORS[pmBand(c.pm25,c.flag).id],fillOpacity:1});centerMarker.on('click',()=>openSensorPopup({...c,distance_m:0},data));mapOutline.addLayer(centerMarker);
  const o=data.origin;if((o.mode==='coordinates'||o.mode==='fallback')&&mapValidPosition(o)){
    const input=[o.lat,o.lon];L.polyline([input,centerPosition],{renderer:mapRenderer,color:'#369eff',weight:2,dashArray:'4 5',interactive:false}).addTo(mapOutline);
    const icon=L.divIcon({className:'map-input-cross',html:'<span style="font:bold 25px/24px sans-serif;color:#369eff;text-shadow:0 0 3px white">+</span>',iconSize:[24,24],iconAnchor:[12,12]});L.marker(input,{icon,interactive:false,keyboard:false}).addTo(mapOutline);
  }
  const scope=$('mapScope').value;
  const key=scope==='all'?'all|'+mode:[c.id,c.lat,c.lon,data.radius,scope,mode].join('|');
  const firstView=mapViewKey===null;
  if(pendingCenterFocus||pendingCenterRadiusFit){
    const startupFit=firstView||pendingCenterRadiusFit;
    pendingCenterFocus=false;pendingCenterRadiusFit=false;mapScopeFitPending=false;mapViewKey=key;
    if(startupFit)focusStartupMap(c);
    else if(scope==='radius')fitSensorMap(true);
    else sensorMap.panTo(centerPosition,{animate:false});
  }else if(key!==mapViewKey){const explicitScope=mapScopeFitPending;mapScopeFitPending=false;mapViewKey=key;if(firstView&&!explicitScope)focusStartupMap(c);else fitSensorMap()}
  drawVisibleSensors(data);
}
function safeMapUpdate(data){try{updateSensorMap(data)}catch(e){console.error('Map rendering:',e);$('mapStatus').textContent='地圖顯示失敗：'+e.message+'；裝置清單與統計不受影響。'}}
$('mapScope').onchange=()=>{mapScopeFitPending=true;mapViewKey=null;clearResult('切換地圖範圍，讀取本機資料…');query()};
$('mapFit').onclick=()=>fitSensorMap();$('mapCenter').onclick=()=>fitSensorMap(true);
$('mapMissing').onchange=()=>{if(mapPayload)safeMapUpdate(mapPayload)};
$('mapTiles').onchange=()=>{if(!initSensorMap())return;if($('mapTiles').checked)mapTiles.addTo(sensorMap);else{sensorMap.removeLayer(mapTiles);$('tileStatus').textContent='底圖已關閉；僅顯示感測器與查詢範圍。'}};
window.addEventListener('load',()=>{if(mapPayload)safeMapUpdate(mapPayload);else{try{initSensorMap()}catch(e){$('mapStatus').textContent='地圖初始化失敗：'+e.message+'；其他功能不受影響。'}}},{once:true});

// V1.6.0: only aggregated series cross the browser boundary; chart shares the history window.
let trendAnchor=null,trendKey='',trendRows=new Map(),trendController=null,trendGeneration=0,trendBusy=false,trendLastRevision=null,trendLastStart=0,trendBuckets=[],trendPlot=null,trendHover=-1;
const trendMetricIds=['trendMean','trendMin','trendMax','trendCount','trendCoverage','trendHigh'];
function resetTrend(message){
  trendGeneration++;if(trendController)trendController.abort();trendController=null;trendBusy=false;trendKey='';trendRows.clear();trendBuckets=[];trendAnchor=null;trendHover=-1;
  trendPlot=null;if(!$('trendCanvas')||!$('trendPanel').open)return;
  for(const id of trendMetricIds)$(id).textContent='—';$('trendCoverageDetail').textContent='有有效值 / 應有時點';$('trendStatus').textContent=message;$('trendScope').textContent='等待全臺歷史空間查詢。';$('trendDetail').textContent='移動滑鼠查看數值；點擊有資料的時點可同步時間軸及地圖。';drawTrend();
}
function trendContext(){
  if(mode!=='history'||!trendAnchor||windowEnd==null)return null;
  const a=trendAnchor;return {start:windowEnd-range*3600,end:windowEnd,lat:a.lat,lon:a.lon,radius:a.radius,hardware:a.hardware};
}
function acceptTrendAnchor(data){
  if(mode!=='history'){return}
  const c=data.center;const hardware=String(c.hardware_id||c.device||'');if(!/^\d+$/.test(hardware))return;
  trendAnchor={id:c.id,lat:c.lat,lon:c.lon,radius:data.radius,hardware};syncTrend();
}
function syncTrend(force=false){
  if(pageSuspended)return;
  if(!$('trendPanel').open||!$('trendCanvas'))return;
  const a=trendContext();if(!a)return;
  const key=JSON.stringify(a);const rev=lastStatus?.revision;
  if(key!==trendKey){startTrend(a,key,false);return}
  if(!trendBusy&&(force||(rev!==trendLastRevision&&Date.now()-trendLastStart>=60000)))startTrend(a,key,true);
}
async function startTrend(a,key,keep){
  if(trendController)trendController.abort();const generation=++trendGeneration;const ctrl=new AbortController();trendController=ctrl;trendKey=key;trendBusy=true;trendLastStart=Date.now();trendLastRevision=lastStatus?.revision;
  if(!keep){trendRows.clear();trendHover=-1;trendBuckets=[];}
  $('trendScope').textContent=`${trendAnchor.id}｜固定中心 ${trendAnchor.lat}, ${trendAnchor.lon}｜半徑 ${a.radius} km｜${observationTime(a.start*1000)} – ${observationTime(a.end*1000)}`;
  const total=(a.end-a.start)/300+1;let loaded=0;refreshTrendStats();
  $('trendStatus').textContent='正在從本機資料庫分段計算…';
  try{
    // Newest first. Each request spans at most 12 whole hourly chunks.
    for(let hi=a.end;hi>=a.start;){
      const low=Math.max(a.start,Math.floor(hi/3600)*3600-11*3600);
      const d=await request('/api/history/trend?'+new URLSearchParams({...a,start:String(low),end:String(hi)}),{signal:ctrl.signal});
      if(generation!==trendGeneration||JSON.stringify(trendContext())!==key)return;
      for(const s of d.slots)trendRows.set(s[0],s);
      loaded+=d.slots.length;refreshTrendStats();$('trendStatus').textContent=`已分析 ${loaded.toLocaleString()} / ${total.toLocaleString()} 個時點（含缺漏），僅讀本機。`;
      hi=low-300;
    }
    if(generation===trendGeneration)$('trendStatus').textContent=`本機分析完成｜${total.toLocaleString()} 個應有時點；未下載或無有效值的時點不補零。`;
  }catch(e){if(e.name!=='AbortError'&&generation===trendGeneration)$('trendStatus').textContent='趨勢分析未完成：'+e.message+'；可重新計算。'}finally{if(generation===trendGeneration){trendBusy=false;trendController=null;}}
}
function refreshTrendStats(){
  if(!$('trendPanel').open||!$('trendCanvas'))return;const a=trendContext();if(!a||JSON.stringify(a)!==trendKey)return;const total=(a.end-a.start)/300+1;
  let n=0,sum=0,min=null,max=null,validSlots=0,high=0,stored=0;
  for(const s of trendRows.values()){if(s[8])stored++;if(!s[1])continue;validSlots++;n+=s[1];sum+=s[2];min=min==null?s[3]:Math.min(min,s[3]);max=max==null?s[4]:Math.max(max,s[4]);high+=s[7];}
  $('trendMean').textContent=n?fmt(sum/n):'—';$('trendMin').textContent=fmt(min);$('trendMax').textContent=fmt(max);$('trendCount').textContent=n.toLocaleString();$('trendCoverage').textContent=(100*validSlots/total).toFixed(1)+'%';$('trendCoverageDetail').textContent=`${validSlots.toLocaleString()} / ${total.toLocaleString()}｜已存區塊刻度 ${stored.toLocaleString()}`;$('trendHigh').textContent=n?(100*high/n).toFixed(1)+'%':'—';
  buildTrendBuckets(a);drawTrend();
}
function buildTrendBuckets(a){
  const step=$('trendResolution').value==='auto'?(range<=72?300:3600):Number($('trendResolution').value)*60;
  const buckets=[];
  for(let t=a.start;t<=a.end;){
    const stop=Math.min(a.end,Math.floor(t/step)*step+step-300);let n=0,sum=0,min=null,max=null,cn=0,cs=0,valid=0,stored=0,first=null,reports=0;
    for(let s=t;s<=stop;s+=300){const r=trendRows.get(s);if(!r)continue;if(r[8])stored++;reports+=r[6];if(r[1]){if(first==null)first=s;valid++;n+=r[1];sum+=r[2];min=min==null?r[3]:Math.min(min,r[3]);max=max==null?r[4]:Math.max(max,r[4]);}if(r[5]!=null){cn++;cs+=r[5];}}
    buckets.push({t,stop,n,avg:n?sum/n:null,min,max,center:cn?cs/cn:null,valid,stored,reports,expected:(stop-t)/300+1,first});t=stop+300;
  }
  trendBuckets=buckets;
}
function drawTrend(){
  const canvas=$('trendCanvas');if(!canvas||!$('trendPanel').open)return;const w=canvas.clientWidth,h=canvas.clientHeight;if(!w||!h)return;const dpr=Math.min(window.devicePixelRatio||1,2);canvas.width=Math.round(w*dpr);canvas.height=Math.round(h*dpr);const ctx=canvas.getContext('2d');if(!ctx)return;ctx.scale(dpr,dpr);
  const css=getComputedStyle(themeRoot),fg=css.getPropertyValue('--muted').trim()||'#94a3b8',grid=css.getPropertyValue('--border').trim()||'#55606e';const l=54,r=w-16,t=14,b=h-35;const a=trendContext();const buckets=a&&JSON.stringify(a)===trendKey?trendBuckets:[];trendPlot=null;
  ctx.font='12px system-ui';ctx.fillStyle=fg;ctx.strokeStyle=grid;
  if(!a||!buckets.length){ctx.fillText('尚無歷史趨勢資料',l,35);return}
  const showRange=$('trendEnvelope').checked,showCenter=$('trendCenter').checked;
  let ymax=0;for(const p of buckets){ymax=Math.max(ymax,(showRange?p.max:p.avg)||0,showCenter?(p.center||0):0)}const scale=Math.max(10,Math.ceil(ymax/10)*10);const span=Math.max(300,a.end-a.start);const x=v=>l+(v-a.start)/span*(r-l),y=v=>b-v/scale*(b-t);trendPlot={l,r,t,b,a,x};
  for(let i=0;i<=4;i++){const val=scale*i/4,yy=y(val);ctx.strokeStyle=grid;ctx.beginPath();ctx.moveTo(l,yy);ctx.lineTo(r,yy);ctx.stroke();ctx.fillStyle=fg;ctx.textAlign='right';ctx.fillText(Number(val.toFixed(1)),l-7,yy+4)}
  ctx.textAlign='left';ctx.fillText('μg/m³',5,11);
  const ticks=Math.max(1,Math.min(5,Math.floor((r-l)/115)));for(let i=0;i<=ticks;i++){const q=a.start+span*i/ticks,xx=x(q);ctx.textAlign=i===0?'left':i===ticks?'right':'center';ctx.fillText(observationTime(q*1000).slice(5),xx,b+23)}
  // Draw envelopes as vertical min/max ranges; no interpolation across missing buckets.
  if(showRange){ctx.strokeStyle='rgba(135,152,170,.34)';ctx.lineWidth=Math.max(1,Math.min(5,(r-l)/buckets.length*.65));ctx.beginPath();for(const p of buckets){if(p.min==null)continue;const xx=x((p.t+p.stop)/2);ctx.moveTo(xx,y(p.min));ctx.lineTo(xx,y(p.max))}ctx.stroke();}
  function line(field,color){ctx.strokeStyle=color;ctx.fillStyle=color;ctx.lineWidth=1.8;let prev=null;ctx.beginPath();for(const p of buckets){if(p[field]==null){prev=null;continue}const xx=x((p.t+p.stop)/2),yy=y(p[field]);if(prev===null)ctx.moveTo(xx,yy);else ctx.lineTo(xx,yy);prev=p;}ctx.stroke();for(let i=0;i<buckets.length;i++){const p=buckets[i];if(p[field]==null)continue;if(buckets.length<=300||buckets[i-1]?.[field]==null&&buckets[i+1]?.[field]==null){ctx.beginPath();ctx.arc(x((p.t+p.stop)/2),y(p[field]),1.6,0,Math.PI*2);ctx.fill()}}}
  line('avg','#369ef3');if(showCenter)line('center','#e6a23c');
  if(selected!=null&&selected>=a.start&&selected<=a.end){ctx.strokeStyle=fg;ctx.setLineDash([4,4]);ctx.beginPath();ctx.moveTo(x(selected),t);ctx.lineTo(x(selected),b);ctx.stroke();ctx.setLineDash([])}
  if(trendHover>=0&&trendHover<buckets.length){const p=buckets[trendHover];ctx.strokeStyle='#e6a23c';ctx.beginPath();ctx.moveTo(x((p.t+p.stop)/2),t);ctx.lineTo(x((p.t+p.stop)/2),b);ctx.stroke()}
}
function trendAt(event){if(!trendPlot||!trendBuckets.length)return -1;const {l,r,a}=trendPlot;const px=event.clientX-$('trendCanvas').getBoundingClientRect().left;const target=a.start+Math.max(0,Math.min(1,(px-l)/(r-l)))*(a.end-a.start);let low=0,high=trendBuckets.length-1;while(low<high){const mid=(low+high)>>1;if(target>trendBuckets[mid].stop+150)low=mid+1;else high=mid}return low;}
let trendObserver=null,trendPrefs={resolution:'auto',envelope:true,center:true};
function bindTrend(){
  $('trendResolution').value=trendPrefs.resolution;$('trendEnvelope').checked=trendPrefs.envelope;$('trendCenter').checked=trendPrefs.center;
$('trendCanvas').onmousemove=e=>{trendHover=trendAt(e);if(trendHover<0)return;const p=trendBuckets[trendHover];$('trendDetail').textContent=`${observationTime(p.t*1000)}${p.stop!==p.t?' – '+observationTime(p.stop*1000):''}｜區域平均 ${fmt(p.avg)}｜最低 ${fmt(p.min)}｜最高 ${fmt(p.max)}｜中心 ${fmt(p.center)} μg/m³｜有效觀測 ${p.n.toLocaleString()} 筆｜有效時點 ${p.valid}/${p.expected}`;drawTrend()};
$('trendCanvas').onmouseleave=()=>{trendHover=-1;drawTrend()};
$('trendCanvas').onclick=e=>{const i=trendAt(e);if(i<0)return;const p=trendBuckets[i];if(p.first!=null){stopPlay();choose(p.first)}};
$('trendRefresh').onclick=()=>syncTrend(true);$('trendResolution').onchange=()=>refreshTrendStats();$('trendEnvelope').onchange=drawTrend;$('trendCenter').onchange=drawTrend;

  if(window.ResizeObserver){trendObserver=new ResizeObserver(()=>drawTrend());trendObserver.observe($('trendCanvas'));}else window.addEventListener('resize',drawTrend);
  syncTrend();requestAnimationFrame(drawTrend);
}
function releaseTrend(){
  if($('trendCanvas'))trendPrefs={resolution:$('trendResolution').value,envelope:$('trendEnvelope').checked,center:$('trendCenter').checked};
  if(trendObserver){trendObserver.disconnect();trendObserver=null;}else window.removeEventListener('resize',drawTrend);
  trendGeneration++;if(trendController)trendController.abort();trendController=null;trendBusy=false;trendKey='';trendRows.clear();trendBuckets=[];trendPlot=null;trendHover=-1;
}
// Inert templates are cloned into live DOM only after an explicit expansion.
function lazyPanel(name,onMount,onUnmount=()=>{}){
  const panel=$(name+'Panel'),mount=$(name+'Mount'),template=$(name+'Template');
  function update(){
    if(panel.open){if(mount.hasChildNodes())return;mount.append(template.content.cloneNode(true));onMount();}
    else if(mount.hasChildNodes()){onUnmount();mount.replaceChildren();}
  }
  panel.addEventListener('toggle',update);update();
}
lazyPanel('spatial',bindSpatial);
lazyPanel('device',bindDevice);
lazyPanel('trend',bindTrend,releaseTrend);
lazyPanel('capture',()=>{renderCapture();status(lastMessage.message,lastMessage.error);lazyPanel('backup',bindBackup)});

// V1.7: optional independent wind overlay. Only the selected 10-minute snapshot is fetched locally.
let windLayer=null,windController=null,windGeneration=0,windTimer=null,windData=null,windKey='',windRequestSlot=null;
const windFrames=new Map(),windMarkers=new Map();
function windVersion(slot){const v=lastStatus?.wind_hour_versions?.[String(fastHour(slot))];return v?JSON.stringify([v,lastStatus.wind_catalog_version]):null;}
function trimWindFrames(){const start=windowEnd==null?Infinity:windowEnd-range*3600;for(const [t] of windFrames)if(mode!=='history'||t<start-300||t>windowEnd)windFrames.delete(t);while(windFrames.size>433)windFrames.delete(windFrames.keys().next().value);}
const windEnabled=()=> $('mapWind').checked&&mode==='history';
function clearWind(message='風標圖層已關閉。'){
  windGeneration++;clearTimeout(windTimer);if(windController)windController.abort();windController=null;windRequestSlot=null;windData=null;windKey='';
  if(windLayer){windLayer.clearLayers();if(sensorMap)sensorMap.removeLayer(windLayer);windLayer=null;}windMarkers.clear();windFrames.clear();
  $('windStatus').textContent=message;$('windStatus').hidden=!$('mapWind').checked;
}
function windPopup(p,d){
  const root=document.createElement('div');root.className='map-popup';
  const title=document.createElement('strong');title.textContent=p.name+' · 風標測站';root.append(title);
  for(const value of ['風速：'+p.speed.toFixed(2)+'（來源值，暫按 m/s 解讀）',p.calm?'靜風':p.direction==null?'風向缺漏':'來向：'+p.direction+'°；箭頭指向下風','風標時間：'+observationTime(d.wind_slot*1000),'PM2.5 時間：'+observationTime(d.slot*1000),'位置來自目前測站清單，非歷史座標。']){const line=document.createElement('p');line.textContent=value;root.append(line)}
  return root;
}
function renderWind(d){
  if(!windEnabled()||d.slot!==selected||current?.slot!==selected||!initSensorMap()||windData!==d)return;
  if(!windLayer)windLayer=L.layerGroup().addTo(sensorMap);
  const bounds=sensorMap.getBounds().pad(.15),used=new Set();
  for(const p of d.available?d.points:[]){
    if(!viewportContains(bounds,p))continue;
    const symbol=p.calm?'○':p.direction==null?'?':'↑',rotation=p.direction==null||p.calm?0:(p.direction+180)%360;
    const label=p.speed.toFixed(1),style=[symbol,rotation,label].join('|'),key=String(p.id);used.add(key);
    const makeIcon=()=>L.divIcon({className:'wind-point',html:`<span class="wind-arrow" style="transform:rotate(${rotation}deg)">${symbol}</span><span class="wind-speed">${label}</span>`,iconSize:[36,36],iconAnchor:[18,18]});
    let entry=windMarkers.get(key);
    if(!entry){const marker=L.marker([p.lat,p.lon],{icon:makeIcon(),keyboard:false,zIndexOffset:100});entry={marker,p,d,style};windMarkers.set(key,entry);marker.on('click',()=>{if(windData===entry.d&&windEnabled())mapPopup.setLatLng([entry.p.lat,entry.p.lon]).setContent(windPopup(entry.p,entry.d)).openOn(sensorMap)});windLayer.addLayer(marker);}
    else{if(entry.p.lat!==p.lat||entry.p.lon!==p.lon)entry.marker.setLatLng([p.lat,p.lon]);if(entry.style!==style)entry.marker.setIcon(makeIcon());Object.assign(entry,{p,d,style});if(!windLayer.hasLayer(entry.marker))windLayer.addLayer(entry.marker);}
  }
  for(const [key,entry] of windMarkers)if(!used.has(key)){windLayer.removeLayer(entry.marker);windMarkers.delete(key);}
  if(!sensorMap.hasLayer(windLayer))windLayer.addTo(sensorMap);
}
function describeWind(d,cached=false){
    let nearest='';
    if(d.available&&mapPayload?.center&&mapValidPosition(mapPayload.center)&&sensorMap){const c=mapPayload.center;let best=null,dist=Infinity;for(const p of d.points){const m=sensorMap.distance([c.lat,c.lon],[p.lat,p.lon]);if(m<dist){best=p;dist=m}}if(best)nearest=`｜最近風標 ${best.name}（${(dist/1000).toFixed(1)} km） ${best.speed.toFixed(1)}，${best.calm?'靜風':best.direction==null?'方向缺漏':best.direction+'° 來向'}`;}
    $('windStatus').textContent=`風標 ${observationTime(d.wind_slot*1000)}｜${d.available?d.points.length+' 站':'此刻尚無可定位風標'}${d.offset_seconds?'｜較 PM2.5 早 5 分鐘':''}${nearest}｜箭頭暫按來向反轉，速度暫按 m/s｜本機 ${d.stored_hours} 小時（完整刻度 ${d.sealed_hours}），待重試 ${d.retry_hours}${d.missing_position?'｜缺座標 '+d.missing_position+' 站':''}${d.status.error?'｜'+d.status.error:''}${cached?'｜版本快取':''}`;
}
async function refreshWind(){
  if(pageSuspended||!windEnabled()||selected==null||current?.slot!==selected)return;
  const slot=selected;
  if(windController&&windRequestSlot===slot)return;
  if(windController)windController.abort();
  const generation=++windGeneration,ctrl=new AbortController(),inputVersion=windVersion(slot);windController=ctrl;windRequestSlot=slot;
  $('windStatus').hidden=false;
  try{
    const d=await request('/api/wind/snapshot?slot='+encodeURIComponent(slot),{signal:ctrl.signal});
    if(generation===windGeneration&&slot===selected){const k=d.wind_slot;windFrames.delete(k);const v=lastStatus?.wind_hour_versions?.[String(fastHour(slot))];const version=v&&v[0]===d.fetched&&lastStatus.wind_catalog_version===d.catalog_fetched?windVersion(slot):null;windFrames.set(k,{data:d,at:Date.now(),version});trimWindFrames();}
    if(generation!==windGeneration||!windEnabled()||slot!==selected)return;
    if(inputVersion!==windVersion(slot)){windTimer=setTimeout(refreshWind,120);return;}
    const key=[d.slot,d.fetched,d.catalog_count,d.catalog_fetched,d.available].join('|');
    if(key!==windKey||!windLayer||!sensorMap?.hasLayer(windLayer)){const revised=windData?.slot===slot&&windKey!==key;windKey=key;windData=d;renderWind(d);if(revised&&forecastEnabled()&&selected+Number($('forecastMinutes')?.value)*60>(lastStatus?.latest??-Infinity)){clearForecast('風標資料更新，將自動重新試算…');queueForecast();}}
    describeWind(d);
  }catch(e){if(e.name!=='AbortError'&&generation===windGeneration){if(windLayer)windLayer.clearLayers();windKey='';windData=null;$('windStatus').textContent='風標讀取失敗：'+e.message;}}
  finally{if(generation===windGeneration){windController=null;windRequestSlot=null;}}
}
function queueWind(){
  if(pageSuspended)return;if(!windEnabled()){if(windLayer||windController||windData)clearWind(mode==='history'?'風標圖層已關閉。':'舊版即時資料沒有共同歷史時間，風標暫停顯示。');return;}
  if(selected==null)return;trimWindFrames();clearTimeout(windTimer);
  if(current?.slot!==selected){if(windController){windGeneration++;windController.abort();windController=null;windRequestSlot=null;}if(windLayer&&sensorMap?.hasLayer(windLayer))sensorMap.removeLayer(windLayer);windData=null;windKey='';$('windStatus').hidden=false;$('windStatus').textContent='等待同時點的 PM2.5 資料…';return;}
  const slot=selected,k=Math.floor(slot/600)*600,w=windFrames.get(k),version=windVersion(slot);
  if(w&&version&&w.version===version){
    if(windController&&windRequestSlot!==slot){windGeneration++;windController.abort();windController=null;windRequestSlot=null;}
    if(windData?.slot!==slot||windData.fetched!==w.data.fetched||windData.catalog_fetched!==w.data.catalog_fetched){const d={...w.data,slot,offset_seconds:slot-w.data.wind_slot};windData=d;windKey=[d.slot,d.fetched,d.catalog_count,d.catalog_fetched,d.available].join('|');renderWind(d);$('windStatus').hidden=false;describeWind(d,true);}
    return;
  }
  if(windData?.slot!==slot||w&&version&&w.version!==version){if(windLayer&&sensorMap?.hasLayer(windLayer))sensorMap.removeLayer(windLayer);windData=null;windKey='';$('windStatus').hidden=false;$('windStatus').textContent='讀取選取時間的本機風標…';}
  windTimer=setTimeout(refreshWind,120);
}
$('mapWind').onchange=()=>{if(!$('mapWind').checked)clearWind();else if(mode!=='history')clearWind('請切換至全臺 WoT 歷史來源。');else queueWind()};

function rowIdentity(r){return String(r?.hardware_id||r?.device||r?.id||'')}
function fastHistoricalTarget(slot,base){
  fastSync();const block=fastHours.get(fastHour(slot)),f=block?.frames[String(slot)];if(!f)return null;
  const wanted=new Set((base.rows||[]).map(rowIdentity)),rows=[];
  for(let i=0;i<f.ix.length;i++){const p=block.points[f.ix[i]],hw=String(p[5]);if(!wanted.has(hw))continue;rows.push({hardware_id:hw,pm25:Number.isNaN(f.pm[i])?null:f.pm[i],flag:block.flags[f.flags[i]]});}
  return {...f.meta,raw_points:rows};
}
async function snapshotAt(slot){const cached=fastHistoricalTarget(slot,current);if(cached)return cached;const params=new URLSearchParams({slot:String(slot),center:activeCenter.trim(),radius:activeRadius,map_all:'1'});return request('/api/history/search?'+params);}
function historicalOutcome(base,target,minutes){
  const targetRows=target.raw_points||(target.map_points||[]).map(([id,lat,lon,pm25,flag,landmark,time,position_source,hardware_id])=>({id,lat,lon,pm25,flag,hardware_id}));
  const byId=new Map(targetRows.map(r=>[rowIdentity(r),r]));const points=[];
  for(const origin of base.rows||[]){const key=rowIdentity(origin),r=byId.get(key);if(!key||!r||!mapValidPosition(origin)||pmBand(origin.pm25,origin.flag).id==='missing'||pmBand(r.pm25,r.flag).id==='missing')continue;
    points.push({id:origin.id,hardware_id:key,lat:origin.lat,lon:origin.lon,pm25:r.pm25,observed:origin.pm25,actual:true});}
  const center_prediction=points.find(p=>p.hardware_id===rowIdentity(base.center))||null;const n=points.length;
  return {mode:'historical_actual',slot:base.slot,target_slot:target.slot,minutes,wind_slot:null,diffusivity:null,target_count:(base.rows||[]).length,predicted_count:n,paired_count:n,points,center_prediction,paired_observed_mean:n?points.reduce((s,p)=>s+p.observed,0)/n:null,paired_predicted_mean:n?points.reduce((s,p)=>s+p.pm25,0)/n:null,skipped:{history_missing:Math.max(0,(base.rows||[]).length-n)},experimental:false};}

// V1.9.4: latest-only automatic forecast. Keep at most one HTTP forecast
// in flight, because aborting a browser fetch does not cancel Python computation.
let forecastLayer=null,forecastGeneration=0,forecastResult=null,forecastTimer=null,forecastBusy=false;
const forecastMarkers=new Map();
let forecastWarmTimer=null,forecastWarmBusy=false;const forecastWarmed=new Set();
let forecastSettings={minutes:'30',diffusion:'50',assume:true,deployed:false};
const forecastEnabled=()=> $('mapForecast').checked&&(!!$('forecastAssume')?.checked||(selected!=null&&lastStatus?.latest!=null&&selected+Number($('forecastMinutes')?.value)*60<=lastStatus.latest));
const forecastReady=()=>!pageSuspended&&forecastEnabled()&&mode==='history'&&!!current&&selected!=null&&current.slot===selected&&!queryController;
function forecastMessage(message){if($('forecastStatus'))$('forecastStatus').textContent=message;}
function clearForecast(message='等待所選時間的資料，自動試算…',keepLayer=false){
  forecastGeneration++;clearTimeout(forecastTimer);forecastTimer=null;
  clearTimeout(forecastWarmTimer);forecastWarmTimer=null;
  if(!keepLayer&&forecastLayer&&sensorMap&&sensorMap.hasLayer(forecastLayer))sensorMap.removeLayer(forecastLayer);
  if(forecastResult&&sensorMap)sensorMap.closePopup();
  forecastResult=null;forecastMessage(message);
}
function warmNeighborForecast(base,minutes){
  clearTimeout(forecastWarmTimer);const generation=forecastGeneration;
  forecastWarmTimer=setTimeout(()=>{
    if($('forecastDeployed')?.checked||generation!==forecastGeneration||!forecastReady()||current!==base||forecastBusy||forecastWarmBusy||queryController||btBusy||fastBusy||!$('forecastAssume')?.checked)return;
    const slot=base.slot-300,latest=lastStatus?.latest;
    if(latest==null||slot<windowEnd-range*3600||slot+minutes*60<=latest||!fastHours.get(fastHour(slot))?.frames[String(slot)])return;
    const p=new URLSearchParams({slot:String(slot),center:activeCenter.trim(),radius:activeRadius,minutes:String(minutes),diffusivity:$('forecastDiffusion').value,assumption:'from_mps'});
    const key=JSON.stringify([p.toString(),fastVersion(fastHour(slot)),windVersion(slot),lastStatus?.catalog_generation,lastStatus?.city_revision]);if(forecastWarmed.has(key))return;
    forecastWarmed.add(key);while(forecastWarmed.size>48)forecastWarmed.delete(forecastWarmed.values().next().value);
    forecastWarmBusy=true;request('/api/forecast?'+p).catch(()=>forecastWarmed.delete(key)).finally(()=>forecastWarmBusy=false);
  },2000);
}
function queueForecast(delay=120){
  clearTimeout(forecastTimer);forecastTimer=null;
  if(!$('mapForecast').checked)return;
  if(!forecastEnabled()){forecastMessage('外圈已暫停：未採用暫定風場假設。');return;}
  if(mode!=='history'){forecastMessage('舊版即時資料不支援共同歷史風場，外圈已暫停。');return;}
  if(!forecastReady()){forecastMessage('等待所選時間的本機 PM2.5 資料；有資料後自動更新外圈。');return;}
  const minutes=Number($('forecastMinutes').value),target=selected+minutes*60;
  if(lastStatus?.latest!=null&&target<=lastStatus.latest){const raw=fastHistoricalTarget(target,current);if(raw){applyHistoricalOutcome(current,raw,minutes);return;}}
  if(forecastBusy){forecastMessage('等待上一筆外圈更新結束，接著只處理最新選擇。');return;}
  forecastTimer=setTimeout(()=>{forecastTimer=null;runForecast()},delay);
}
function renderForecast(d){
  if(!$('mapForecast').checked||!sensorMap||d.slot!==selected||mode!=='history'||forecastResult!==d)return;
  if(!forecastLayer)forecastLayer=L.layerGroup();
  const historical=d.mode==='historical_actual',bounds=sensorMap.getBounds().pad(.15),used=new Set();
  for(const p of d.points){
    if(!viewportContains(bounds,p))continue;
    const key=rowIdentity(p),band=pmBand(p.pm25,'').id,dash=historical?'':'3 3';let entry=forecastMarkers.get(key);used.add(key);
    if(!entry){
      const marker=L.circleMarker([p.lat,p.lon],{renderer:mapRenderer,radius:10,weight:2.5,color:MAP_COLORS[band],fill:false,dashArray:dash,opacity:1});
      entry={marker,p,d,band,dash};forecastMarkers.set(key,entry);
      marker.on('click',()=>{const {p,d}=entry;if(forecastResult!==d)return;
        const root=document.createElement('div');root.className='map-popup';
        const lines=d.mode==='historical_actual'
          ? [p.id+' · 歷史已知後續結果','起點：'+observationTime(d.slot*1000),'對照：'+observationTime(d.target_slot*1000),'起點實測：'+fmt(p.observed)+' μg/m³','目標實測：'+fmt(p.pm25)+' μg/m³','這個外圈直接使用歷史已知資料，沒有再做試算。']
          : [p.id+' · 實驗性預測'+(d.deployment_id?' · '+d.selected_model+' / '+d.deployment_id.slice(0,8):''),'起算：'+observationTime(d.slot*1000),'目標：'+observationTime(d.target_slot*1000),'實測：'+fmt(p.observed)+' μg/m³','預測：'+fmt(p.pm25)+' μg/m³','上游取樣距離：'+fmt(p.transport_m,0)+' m','上游支持座標：'+p.support_count+' 個','風向及風速單位尚未驗證；非官方預報。'];
        for(const line of lines){const el=document.createElement('p');el.textContent=line;root.append(el)}
        mapPopup.setLatLng([p.lat,p.lon]).setContent(root).openOn(sensorMap);
      });forecastLayer.addLayer(marker);
    }else{
      if(entry.p.lat!==p.lat||entry.p.lon!==p.lon)entry.marker.setLatLng([p.lat,p.lon]);
      if(entry.band!==band||entry.dash!==dash)entry.marker.setStyle({color:MAP_COLORS[band],dashArray:dash});
      Object.assign(entry,{p,d,band,dash});
    }
  }
  for(const [key,entry] of forecastMarkers)if(!used.has(key)){forecastLayer.removeLayer(entry.marker);forecastMarkers.delete(key);}
  if(!sensorMap.hasLayer(forecastLayer))forecastLayer.addTo(sensorMap);
}
let historicalVersionKey='',forecastWindVersionKey='';
function refreshForecastWindVersion(){if(!forecastReady())return;const t=selected+Number($('forecastMinutes').value)*60;if(t<=(lastStatus?.latest??-Infinity))return;const key=JSON.stringify([selected,windVersion(selected)]);if(key===forecastWindVersionKey)return;const prior=forecastWindVersionKey;forecastWindVersionKey=key;if(prior&&forecastResult&&forecastResult.mode!=='historical_actual'){clearForecast('風標版本更新，將自動重新試算…');queueForecast();}}

function refreshHistoricalVersion(){if(!forecastReady())return;const target=selected+Number($('forecastMinutes').value)*60;const known=lastStatus?.latest!=null&&target<=lastStatus.latest;const key=JSON.stringify([selected,target,known,known?fastVersion(fastHour(target)):null,lastStatus?.catalog_generation]);if(key===historicalVersionKey)return;historicalVersionKey=key;if(known){clearForecast();queueForecast();}}
function applyHistoricalOutcome(base,target,minutes){
  historicalVersionKey=JSON.stringify([base.slot,target.slot,true,fastVersion(fastHour(target.slot)),lastStatus?.catalog_generation]);
      const d=historicalOutcome(base,target,minutes);
      forecastResult=d;renderForecast(d);
      const c=d.center_prediction;
      const pair=d.paired_count?`｜相同裝置平均 ${fmt(d.paired_observed_mean)} → ${fmt(d.paired_predicted_mean)}`:'';
      $('forecastStatus').textContent=`歷史後驗外圈 ${observationTime(d.target_slot*1000)}｜有結果 ${d.predicted_count}/${d.target_count} 台｜中心 ${c?fmt(c.observed)+' → '+fmt(c.pm25):'後續資料不足'}${pair}｜缺少對照 ${d.skipped.history_missing||0} 台。濃度單位 μg/m³；實心為起點實測、外圈為已知後續實測，這一段不再試算。`;
}
async function runForecast(){
  if(!forecastReady()||forecastBusy)return;
  const generation=forecastGeneration,slot=selected,base=current,minutes=Number($('forecastMinutes').value),targetSlot=slot+minutes*60;
  forecastBusy=true;const inputWindVersion=windVersion(slot);
  let retryDelay=null;
  try{
    if(lastStatus?.latest!=null&&targetSlot<=lastStatus.latest){
      forecastMessage('正在讀取歷史已知後續資料…');
      const target=await snapshotAt(targetSlot);
      if(generation!==forecastGeneration||!forecastReady()||current!==base||slot!==selected)return;
      if(!target?.available)throw Error(target?.message||'目標時間沒有可用資料');
      applyHistoricalOutcome(base,target,minutes);
      return;
    }
    forecastMessage('正在本機自動試算…（暫定風場假設，未驗證）');
    const params=new URLSearchParams({slot:String(slot),center:activeCenter.trim(),radius:activeRadius,minutes:String(minutes),diffusivity:$('forecastDiffusion').value,assumption:'from_mps'});
    const d=$('forecastDeployed')?.checked?await btPost('/api/forecast/deployed',Object.fromEntries(params)):await request('/api/forecast?'+params);
    if(generation!==forecastGeneration||!forecastReady()||current!==base||slot!==selected)return;
    if(targetSlot<=(lastStatus?.latest??-Infinity)||inputWindVersion!==windVersion(slot)){clearForecast();return;}
    forecastResult=d;renderForecast(d);
    const c=d.center_prediction;
    const pair=d.paired_count?`｜相同裝置平均 ${fmt(d.paired_observed_mean)} → ${fmt(d.paired_predicted_mean)}`:'';
    forecastWindVersionKey=JSON.stringify([slot,inputWindVersion]);
    warmNeighborForecast(base,minutes);
    $('forecastStatus').textContent=`實驗性預測${d.deployment_id?'｜部署 '+d.selected_model+' / '+d.deployment_id.slice(0,8)+(d.ledger_recorded?'（已留存首次前瞻預測）':'（未新增前瞻紀錄）'):''}${d.cache_hit?'（模型快取）':''} ${observationTime(d.target_slot*1000)}｜${d.selected_model==='hybrid:50'?'外部融合風場':'風標'} ${observationTime(d.wind_slot*1000)}｜有結果 ${d.predicted_count}/${d.target_count} 台｜中心 ${c?fmt(c.observed)+' → '+fmt(c.pm25):'資料支持不足'}${pair}｜風標不足 ${d.skipped.wind_support||0} 台、PM2.5 支持不足 ${d.skipped.pm_support||0} 台${d.selected_model==='hybrid:50'?'、融合支持不足 '+(d.skipped.fusion_missing||0)+' 台':''}。濃度單位 μg/m³；實心為起算實測、虛線外圈為目標時間預測（無外圈＝無預測）；無準確率保證。`;
  }catch(e){
    if(generation===forecastGeneration&&forecastEnabled()){
      const msg=String(e.message||e);
      retryDelay=(targetSlot>(lastStatus?.latest??-Infinity))&&((msg.includes('運算進行中')||msg.includes('更新中')||msg.includes('請求逾時'))?2000:msg.includes('缺少同時段')?15000:null);
      forecastMessage('無法更新外圈：'+msg+(retryDelay?' 將自動重試。':''));
    }
  }finally{
    forecastBusy=false;
    if(generation!==forecastGeneration){if(forecastReady())queueForecast();}
    else if(retryDelay!=null&&forecastReady()){
      clearTimeout(forecastTimer);forecastTimer=setTimeout(()=>{forecastTimer=null;runForecast()},retryDelay);
    }
  }
}
$('mapForecast').onchange=()=>{
  clearForecast();const mount=$('forecastMount');mount.replaceChildren();if(!$('mapForecast').checked&&forecastLayer){forecastLayer.clearLayers();forecastMarkers.clear();forecastLayer=null;}
  if($('mapForecast').checked){
    mount.append($('forecastTemplate').content.cloneNode(true));
    $('forecastMinutes').value=forecastSettings.minutes;$('forecastDiffusion').value=forecastSettings.diffusion;$('forecastAssume').checked=forecastSettings.assume;$('forecastDeployed').checked=forecastSettings.deployed;$('forecastDiffusion').disabled=forecastSettings.deployed;
    $('forecastRun').onclick=()=>{clearForecast();queueForecast(0)};
    for(const id of ['forecastMinutes','forecastDiffusion','forecastAssume','forecastDeployed'])$(id).onchange=()=>{
      forecastSettings={minutes:$('forecastMinutes').value,diffusion:$('forecastDiffusion').value,assume:$('forecastAssume').checked,deployed:$('forecastDeployed').checked};$('forecastDiffusion').disabled=forecastSettings.deployed;
      clearForecast();queueForecast();
    };
    queueForecast();
  }
};

// V1.9: inert until opened; execution requires explicit Start.
let btJob=null,btTimer=null,btGeneration=0,btResult=null,btBusy=false;
function btDate(id){return Date.parse($(id).value+'+08:00')/1000}
function btPost(path,data){return request(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)})}
function btSelectedKs(){return [...$('btCandidates').querySelectorAll('input:checked')].map(el=>Number(el.dataset.btK))}
function btUpdateCount(){const a=btDate('btStart'),b=btDate('btEnd'),stride=Number($('btStride').value)*60;const n=Math.floor((b-a)/stride)+1;const compare=$('btMode').value==='compare',release=$('btMode').value==='release',unified=$('btMode').value==='unified';$('btK').disabled=compare||release||unified;$('btCandidates').hidden=!(compare||release||unified);$('btUnifiedOptions').hidden=!unified;$('btSplitInfo').hidden=!compare;$('btReleaseInfo').hidden=!release;$('btGridOptions').hidden=$('btMode').value!=='grid'&&!(unified&&$('btUnifiedGrid').checked);$('btGridDownload').disabled=unified;$('btEnvironmentOptions').hidden=$('btMode').value!=='environment'&&!(unified&&$('btUnifiedEnvironment').checked);let text=Number.isFinite(n)&&n>0?`${n} 個起算時點（上限 288）`:'請選擇有效時間';if(compare&&Number.isFinite(n)&&n>0&&n<=288){const split=Math.floor(n*.7),boundary=a+split*stride,h=Number($('btHorizon').value)*60;const cal=Math.max(0,Math.min(split,Math.ceil((boundary-h-a)/stride)));text+=`｜校準 ${cal}、驗證 ${n-split}、隔離 ${split-cal}｜最多 ${(cal+n-split)*btSelectedKs().length} 次模型試算`;} if($('btMode').value==='environment'&&Number.isFinite(n)&&n>0){const split=Math.floor(n*.7),boundary=a+split*stride,h=Number($('btHorizon').value)*60,cal=Math.max(0,Math.min(split,Math.ceil((boundary-h-a)/stride)));text+=`｜校準 ${cal}（至少 10）、驗證 ${n-split}、隔離 ${split-cal}`;}if($('btMode').value==='grid'&&Number.isFinite(n)&&n>0)text+=`｜最多 ${n*2} 次模型試算`; if((release||unified)&&Number.isFinite(n)&&n>0&&n<=288){const i=Math.floor(n*.6),j=Math.floor(n*.8),h=Number($('btHorizon').value)*60,skip=Math.floor(h/stride),cal=Math.max(0,i-skip),screen=Math.max(0,j-i-skip),test=n-j;text+=`｜校準 ${cal}、篩選 ${screen}、最終測試 ${test}（須各 ≥10；篩選通過才測試）`;}$('btCount').textContent=text;}
function btScope(){const el=$('btScope');if(!el)return;el.textContent=mode==='history'&&current?`下次回測固定區域：${current.center.id} · ${current.center.lat}, ${current.center.lon} · ${current.radius} km（開始時鎖定）`:'請先完成歷史地圖空間查詢，再開始回測。';}
function btCell(row,value){const c=document.createElement('td');c.textContent=value;row.append(c)}
function btTable(headers,rows){const wrap=document.createElement('div');wrap.className='tablewrap';const table=document.createElement('table'),head=document.createElement('thead'),body=document.createElement('tbody'),hr=document.createElement('tr');for(const h of headers){const th=document.createElement('th');th.textContent=h;hr.append(th)}head.append(hr);for(const data of rows){const row=document.createElement('tr');for(const v of data)btCell(row,v);body.append(row)}table.append(head,body);wrap.append(table);return wrap}
// V1.11: render only the selected group axis and phase, not every result table.
const BT_STRATA_AXES=[['region','區域方位'],['distance','距離帶'],['wind','局部風速'],['time','起算時段（台灣）']];
function btStrataPhases(d){return d.comparison?Object.entries(d.phases).filter(([,p])=>p.strata).map(([key,p])=>[key,p.strata]):d.strata?[['single',d.strata]]:[]}
function btRenderStrata(d){
  const phases=btStrataPhases(d);if(!phases.length)return;
  const root=document.createElement('section');const title=document.createElement('h3');title.textContent='分組預測誤差分析';root.append(title);
  const notes=document.createElement('p');notes.className='muted';notes.textContent='以起算位置、起算時間分組；風速為起算位置 IDW 風向量大小（暫按 m/s），不是沿途平均風速。各維度各自涵蓋全部可評估配對，不可跨維度加總。少於 30 共同配對或 10 個有評分起算時點標為樣本少（經驗門檻，非顯著性檢定）。不依分組排名自動選 K。';root.append(notes);
  const controls=document.createElement('div');controls.className='controls';
  function selector(label,options){const l=document.createElement('label');l.className='field';l.textContent=label;const s=document.createElement('select');for(const [value,text] of options){const o=document.createElement('option');o.value=value;o.textContent=text;s.append(o)}l.append(s);controls.append(l);return s}
  const phase=selector('期間',phases.map(([key])=>[key,key==='calibration'?'校準':key==='validation'?'保留驗證':'單組回測']));
  if(phases.some(([key])=>key==='validation'))phase.value='validation';
  const axis=selector('分組維度',BT_STRATA_AXES);root.append(controls);
  const output=document.createElement('div');root.append(output);$('btResults').append(root);
  const pct=v=>v==null?'—':(100*v).toFixed(2)+'%';
  function draw(){const groups=phases.find(([key])=>key===phase.value)?.[1]?.[axis.value]||[];const rows=[];
    for(const g of groups){for(const m of g.models){rows.push([g.label,g.eligible,g.paired,`${g.scored_origins}/${g.eligible_origins}`,pct(g.coverage),'K='+m.k,pct(m.own_coverage),fmt(m.metrics.mae),fmt(g.baseline.mae),fmt(m.metrics.rmse),fmt(g.baseline.rmse),fmt(m.metrics.bias),fmt(m.metrics.r2,3),pct(m.mae_skill),pct(m.rmse_skill),g.eligible===0?'無樣本':g.low_sample?'樣本少':'—'])}}
    output.replaceChildren(btTable(['分組','可評估','共同配對','有評分／可評估時點','共同覆蓋率','參數','個別覆蓋率','MAE','基準 MAE','RMSE','基準 RMSE','Bias','R²','MAE 改善','RMSE 改善','樣本提示'],rows));}
  phase.onchange=axis.onchange=draw;draw();
}
function btStrataCSV(d){const lines=[[],['phase','axis','group','label','eligible','common_pairs','eligible_origins','scored_origins','common_coverage','low_sample','K','own_paired','own_coverage','MAE','RMSE','Bias','R2','common_baseline_MAE','common_baseline_RMSE','common_baseline_Bias','common_baseline_R2','all_eligible_baseline_MAE','all_eligible_baseline_RMSE','MAE_skill','RMSE_skill']];
  for(const [phase,strata] of btStrataPhases(d))for(const [axis,groups] of Object.entries(strata))for(const g of groups)for(const m of g.models)lines.push([phase,axis,g.key,g.label,g.eligible,g.paired,g.eligible_origins,g.scored_origins,g.coverage,g.low_sample,m.k,m.own_paired,m.own_coverage,m.metrics.mae,m.metrics.rmse,m.metrics.bias,m.metrics.r2,g.baseline.mae,g.baseline.rmse,g.baseline.bias,g.baseline.r2,g.all_eligible_baseline.mae,g.all_eligible_baseline.rmse,m.mae_skill,m.rmse_skill]);return lines;}
function btRenderComparison(d){const el=$('btResults');const pct=v=>v==null?'—':(100*v).toFixed(2)+'%';const add=(tag,text)=>{const node=document.createElement(tag);node.textContent=text;el.append(node);return node};
  add('h3',`${d.cancelled?'已取消 · 部分結果':'多組參數比較完成'}｜${d.processed}/${d.config.total} 起算時點`);
  add('p',`固定中心 ${d.config.lat}, ${d.config.lon}｜半徑 ${d.config.radius} km｜+${d.config.minutes} 分鐘｜隔離 ${d.config.embargoed} 個起算時點｜驗證期起點 ${observationTime(d.config.validation_start*1000)}`);
  add('p',d.selected_k==null?'尚無可選擇的校準候選參數。':`校準選出 K=${d.selected_k} m²/s（共同 MAE 最低；完全同分優先 50，再取較小 K）。${d.validation_selected?`保留期間 MAE ${fmt(d.validation_selected.metrics.mae)}，相對持續性改善 ${pct(d.validation_selected.mae_skill)}。`:'尚無完整可評分的保留期間結果。'} 不自動修改地圖設定。`);
  for(const [key,label] of [['calibration','校準期間（用於選擇 K）'],['validation','保留驗證期間（不參與選擇）']]){const p=d.phases[key];if(!p)continue;add('h3',label);add('p',`完成 ${p.processed}/${p.total} 起算時點｜共同配對 ${p.counts.paired||0}/${p.counts.eligible||0}｜共同覆蓋率 ${pct(p.coverage)}｜有評分時點 ${p.counts.scored_origins||0}｜起算缺漏 ${p.counts.missing_origin||0}｜風標缺漏 ${p.counts.missing_wind||0}｜驗證缺漏 ${p.counts.missing_target||0}｜排除位置變動 ${p.counts.moved_pairs||0}`);
    const metric=(m)=>[m.n,fmt(m.mae),fmt(m.rmse),fmt(m.bias),fmt(m.r2,3)];
    const rows=p.models.map(x=>[String(x.k)+(x.k===d.selected_k?'（校準選定）':''),...metric(x.metrics),pct(x.own_coverage),pct(x.mae_skill),pct(x.rmse_skill)]);
    rows.push(['持續性（共同）',...metric(p.baseline),pct(p.coverage),'—','—'],['持續性（全部可評估）',...metric(p.all_eligible_baseline),p.counts.eligible?'100%':'—','—','—']);el.append(btTable(['K／基準','共同配對數','MAE','RMSE','Bias','R²','各自覆蓋率','MAE 改善','RMSE 改善'],rows));
  }
  add('p','比較指標採所有候選 K 的共同配對；各自覆蓋率只代表可預測比例。誤差單位 μg/m³。資料不足、低覆蓋率或驗證改善為負時，不宜採用校準候選。驗證期其他 K 的數值僅供診斷，不能再用來選參數後宣稱獨立驗證。');
  add('h3','各起算時點明細');el.append(btTable(['期間','起算','目標','可評估','共同配對','基準 MAE',...d.config.diffusivities.map(k=>'K='+k+' MAE'),'狀態'],d.series.map(r=>[r.phase==='calibration'?'校準':'驗證',observationTime(r.slot*1000),observationTime(r.target_slot*1000),r.eligible,r.paired,fmt(r.baseline_mae),...r.models.map(m=>fmt(m.metrics.mae)),r.reason||'完成'])));$('btExport').disabled=false;
}
function btRenderGrid(d){const el=$('btResults'),pct=v=>v==null?'—':(100*v).toFixed(2)+'%',add=(tag,text)=>{const node=document.createElement(tag);node.textContent=text;el.append(node);return node};
  add('h3',`${d.cancelled?'已取消 · 部分結果':'網格與 IDW 比較完成'}｜${d.processed}/${d.config.total} 時點`);
  add('p',`固定 K=${d.config.diffusivity} m²/s｜+${d.config.minutes} 分鐘｜共同配對 ${d.counts.paired||0}/${d.counts.eligible||0}｜共同覆蓋率 ${pct(d.coverage)}｜網格缺漏時點 ${d.counts.missing_grid||0}｜風標缺漏 ${d.counts.missing_wind||0}｜成功網格 ${d.counts.grid_blocks||0} 區塊／失敗 ${d.counts.grid_blocks_failed||0} 區塊`);
  const vals=m=>[m.n,fmt(m.mae),fmt(m.rmse),fmt(m.bias),fmt(m.r2,3)];
  el.append(btTable(['模型','共同配對','MAE','RMSE','Bias','R²','個別覆蓋率','MAE 改善','RMSE 改善'],[...d.models.map(m=>[m.source==='grid'?'網格 U/V':'測站 IDW',...vals(m.metrics),pct(m.own_coverage),pct(m.mae_skill),pct(m.rmse_skill)]),['持續性（共同）',...vals(d.baseline),pct(d.coverage),'—','—'],['持續性（全部）',...vals(d.all_eligible_baseline),d.counts.eligible?'100%':'—','—','—']]));
  add('p','事後回溯比較，未證明網格資料在起算當時已發布。共同配對為零時不可比較誤差。模型不自動切換。');
  add('h3','網格來源與時間');el.append(btTable(['網格時間','基準時間','預報時效(h)','網格大小','經緯間距(度)','有效向量','取得時間','狀態'],d.grid_blocks.map(g=>[observationTime(g.slot*1000),g.ref_time==null?'—':observationTime(g.ref_time*1000),g.forecast_hours??'—',g.nx?`${g.nx} × ${g.ny}`:'—',g.dx?`${g.dx} / ${g.dy}`:'—',g.valid??'—',g.fetched?observationTime(g.fetched*1000):'—',g.error||`${g.downloaded?'本次下載':'SQLite'}${g.unit_assumed?'；單位未標示，假設 m/s':''}`])));
  add('h3','各起算時點');el.append(btTable(['起算','目標','網格年齡(分鐘)','可評估','共同','IDW MAE','網格 MAE','基準 MAE','狀態'],d.series.map(r=>[observationTime(r.slot*1000),observationTime(r.target_slot*1000),r.grid_age_minutes,r.eligible,r.paired,fmt(r.models[0]?.metrics.mae),fmt(r.models[1]?.metrics.mae),fmt(r.baseline?.mae),[r.reason,...Object.entries(r.model_reasons).map(([k,v])=>k+': '+v)].filter(Boolean).join('；')||'完成'])));$('btExport').disabled=false;
}
function btGridCSV(d){const lines=[['model',d.model],['retrospective',true],['K',d.config.diffusivity],['latitude',d.config.lat],['longitude',d.config.lon],['radius_km',d.config.radius],['horizon_min',d.config.minutes],['stride_min',d.config.stride],['cancelled',d.cancelled],['common_coverage',d.coverage],[],['model','n','MAE','RMSE','Bias','R2','own_paired','own_coverage','mae_skill','rmse_skill']];const vals=m=>['n','mae','rmse','bias','r2'].map(k=>m[k]);for(const m of d.models)lines.push([m.source,...vals(m.metrics),m.own_paired,m.own_coverage,m.mae_skill,m.rmse_skill]);lines.push(['persistence_common',...vals(d.baseline)],['persistence_all',...vals(d.all_eligible_baseline)],[],['grid_Taipei','ref_Taipei','forecast_hours','nx','ny','dx','dy','valid','fetched_Taipei','downloaded','unit_assumed','error']);for(const g of d.grid_blocks)lines.push([observationTime(g.slot*1000),g.ref_time==null?null:observationTime(g.ref_time*1000),g.forecast_hours,g.nx,g.ny,g.dx,g.dy,g.valid,g.fetched?observationTime(g.fetched*1000):null,g.downloaded,g.unit_assumed,g.error]);lines.push([],['origin_Taipei','target_Taipei','grid_age_minutes','eligible','common','IDW_MAE','grid_MAE','baseline_MAE','reason','IDW_reason','grid_reason']);for(const r of d.series)lines.push([observationTime(r.slot*1000),observationTime(r.target_slot*1000),r.grid_age_minutes,r.eligible,r.paired,r.models[0]?.metrics.mae,r.models[1]?.metrics.mae,r.baseline?.mae,r.reason,r.model_reasons.idw,r.model_reasons.grid]);return lines;}
function btEnvironmentTemplate(){
  // Empty rows are deliberate: never distribute invented observations as real data.
  const data={schema:'aq-environment-v1',crs:'EPSG:4326',sources:{provenance:'請填實際清冊、版本、來源類別及轉換方式',kind:'grid',pollutant:'PM2.5',unit:'kg/year',coverage_complete:false,bbox:[],available_at:null,valid_from:null,valid_to:null,rows:[]},terrain:{provenance:'請填實際 DTM 版本、坐標轉換及取樣方法',unit:'m',available_at:null,valid_from:null,valid_to:null,rows:[]},weather:{provenance:'請填實際 CODiS 來源、逐時雨量及公開時間證據',units:{temperature_c:'C',humidity_pct:'%',rain_1h_mm:'mm'},rows:[]},format_notes:{sources_row:{id:'識別碼',lat:'數字',lon:'數字',pm25_kg_year:'數字'},terrain_row:{lat:'數字',lon:'數字',elevation_m:'數字'},weather_row:{id:'站號',lat:'數字',lon:'數字',observed_at:'ISO 8601 含時區',available_at:'ISO 8601 含時區',temperature_c:'數字',humidity_pct:'數字',rain_1h_mm:'數字'},bbox:'[西,南,東,北]；須確認來源類別完整覆蓋才設 coverage_complete=true',validity:'valid_from 含、valid_to 不含；available_at 為有證據的公開時間，非推估年份；填妥所有必填值方可匯入'}};
  const url=URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:'application/json'}));const a=document.createElement('a');a.href=url;a.download='aq-environment-template.json';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
}
function btRenderEnvironment(d){const el=$('btResults'),pct=v=>v==null?'—':(100*v).toFixed(2)+'%',add=(tag,text)=>{const node=document.createElement(tag);node.textContent=text;el.append(node);return node};
  add('h3',`${d.cancelled?'已取消 · 部分結果':'環境因子比較完成'}｜${d.processed}/${d.config.total} 時點`);
  add('p',`資料集 SHA-256：${d.dataset_id}｜固定 K=${d.config.diffusivity}｜校準配對 ${d.fit_pairs}／${d.fit_origins} 時點｜${d.coefficients?'係數已鎖定':'校準資料不足，未建立修正模型'}`);
  add('p','排放為距離加權清冊指標，並非即時排放或擴散濃度；高程與氣象為起算位置鄰近取樣。校準殘差模型僅供回溯研究，未自動部署。');
  el.append(btTable(['資料層','來源／版本','筆數','公開時間','有效起迄'],Object.entries(d.dataset).map(([key,v])=>[key,v.provenance,v.count,v.available_at==null?'逐筆':observationTime(v.available_at*1000),v.valid_from==null?'逐筆':`${observationTime(v.valid_from*1000)} ～ ${observationTime(v.valid_to*1000)}`])));
  el.append(btTable(['特徵（固定尺度）','校準係數'],d.features.map((f,i)=>[f,fmt(d.coefficients?.[i],6)])));
  for(const [phase,p] of Object.entries(d.phases)){add('h3',phase==='calibration'?'校準資料（不呈現擬合內誤差）':'保留驗證期間');add('p',`時點 ${p.processed}/${p.total}｜可評估 ${p.counts.eligible||0}｜IDW 覆蓋 ${pct(p.idw_coverage)}｜完整特徵覆蓋 ${pct(p.feature_coverage)}｜共同配對 ${p.counts.paired||0}｜缺漏 ${JSON.stringify(p.missing)}`);if(phase==='validation'){const vals=m=>[m.n,fmt(m.mae),fmt(m.rmse),fmt(m.bias),fmt(m.r2,3)];el.append(btTable(['模型','共同配對','MAE','RMSE','Bias','R²'],[['IDW',...vals(p.metrics.idw)],['環境修正',...vals(p.metrics.environment)],['持續性（共同）',...vals(p.metrics.persistence)],['持續性（全部）',...vals(p.all_eligible_baseline)]]));add('p',`修正相對 IDW MAE 改善 ${pct(p.mae_vs_idw)}｜相對持續性 MAE 改善 ${pct(p.mae_skill)}｜共同覆蓋率 ${pct(p.coverage)}${(p.counts.paired||0)<30||(p.counts.scored_origins||0)<10?'｜樣本少，不宜下定論':''}`);}}
  el.append(btTable(['期間','起算','目標','可評估','IDW 配對','完整特徵','共同','IDW MAE','修正 MAE','持續性 MAE','狀態'],d.series.map(r=>[r.phase,observationTime(r.slot*1000),observationTime(r.target_slot*1000),r.eligible,r.idw_paired,r.feature_paired,r.paired,fmt(r.metrics.idw?.mae),fmt(r.metrics.environment?.mae),fmt(r.metrics.persistence?.mae),r.reason||'完成'])));$('btExport').disabled=false;
}
function btEnvironmentCSV(d){const lines=[['model',d.model],['dataset_sha256',d.dataset_id],['retrospective',true],['cancelled',d.cancelled],['latitude',d.config.lat],['longitude',d.config.lon],['radius_km',d.config.radius],['K',d.config.diffusivity],['horizon_min',d.config.minutes],['stride_min',d.config.stride],['validation_start_Taipei',observationTime(d.config.validation_start*1000)],['embargoed',d.config.embargoed],['fit_pairs',d.fit_pairs],['fit_origins',d.fit_origins],['ridge',d.ridge],['feature','coefficient'],...d.features.map((f,i)=>[f,d.coefficients?.[i]]),[],['dataset_layer','metadata_json'],...Object.entries(d.dataset).map(([k,v])=>[k,JSON.stringify(v)]),[],['phase','model','n','MAE','RMSE','Bias','R2','eligible','idw_coverage','feature_coverage','common_coverage','missing_json','MAE_vs_IDW','MAE_skill','RMSE_skill']];const vals=m=>['n','mae','rmse','bias','r2'].map(k=>m[k]);for(const [phase,p] of Object.entries(d.phases))for(const [m,v] of Object.entries({...p.metrics,persistence_all:p.all_eligible_baseline}))lines.push([phase,m,...vals(v),p.counts.eligible||0,p.idw_coverage,p.feature_coverage,p.coverage,JSON.stringify(p.missing),m==='environment'?p.mae_vs_idw:null,m==='environment'?p.mae_skill:null,m==='environment'?p.rmse_skill:null]);lines.push([],['phase','origin_Taipei','target_Taipei','eligible','idw_paired','feature_paired','common','IDW_MAE','environment_MAE','persistence_MAE','reason','missing_json']);for(const r of d.series)lines.push([r.phase,observationTime(r.slot*1000),observationTime(r.target_slot*1000),r.eligible,r.idw_paired,r.feature_paired,r.paired,r.metrics.idw?.mae,r.metrics.environment?.mae,r.metrics.persistence?.mae,r.reason,JSON.stringify(r.missing)]);return lines;}

function btRenderRelease(d){const el=$('btResults'),pct=v=>v==null?'—':(100*v).toFixed(2)+'%',add=(tag,text)=>{const node=document.createElement(tag);node.textContent=text;el.append(node);return node};
 const labels={calibration:'校準',screening:'篩選',test:'最終測試'},decisions={retrospective_pass:'回溯候選門檻通過（非正式部署驗證）',rejected:'候選未通過改善門檻',insufficient:'資料或覆蓋不足',cancelled:'已取消，無驗收結論'};
 add('h3',decisions[d.decision]||d.decision);add('p',`鎖定 K：${d.selected_k??'—'}｜處理 ${d.processed}/${d.config.total} 時點｜隔離 ${d.config.embargoed} 時點｜篩選起點 ${observationTime(d.config.validation_start*1000)}｜最終測試起點 ${observationTime(d.config.test_start*1000)}`);
 const checkLabels={completed:'完整處理',pairs:'共同配對 ≥100',origins:'有評分時點 ≥10',coverage:'共同覆蓋率 ≥80%',origin_coverage:'有評分時點覆蓋率 ≥80%',selected_present:'候選有評分',persistence_mae:'MAE 相對持續性改善 ≥5%',persistence_rmse:'RMSE 不劣於持續性',default_mae:'MAE 不劣於 K=50',default_rmse:'RMSE 不劣於 K=50'};
 for(const [phase,label] of Object.entries(labels)){const p=d.phases[phase];add('h3',label);if(!p){add('p','未執行（前階段未通過或已取消）');continue}add('p',`完成 ${p.processed}/${p.total}｜共同配對 ${p.counts.paired||0}/${p.counts.eligible||0}｜共同覆蓋 ${pct(p.coverage)}｜有效時點 ${p.counts.scored_origins||0}｜起算缺漏 ${p.counts.missing_origin||0}｜風標缺漏 ${p.counts.missing_wind||0}｜目標缺漏 ${p.counts.missing_target||0}｜清單座標配對 ${p.counts.catalog_pairs||0}`);
 const vals=m=>[m.n,fmt(m.mae),fmt(m.rmse),fmt(m.bias),fmt(m.r2,3)];const rows=p.models.map(m=>[String(m.k)+(m.k===d.selected_k?'（鎖定）':''),...vals(m.metrics),pct(m.own_coverage),pct(m.mae_skill),pct(m.rmse_skill)]);rows.push(['持續性（共同）',...vals(p.baseline),pct(p.coverage),'—','—'],['持續性（全部）',...vals(p.all_eligible_baseline),p.counts.eligible?'100%':'—','—','—']);el.append(btTable(['K／基準','n','MAE','RMSE','Bias','R²','各自覆蓋','MAE 改善','RMSE 改善'],rows));
 if(d.gates[phase])el.append(btTable(['驗收條件','結果'],Object.entries(d.gates[phase].checks).map(([k,v])=>[checkLabels[k]||k,v?'通過':'未通過'])));}
 add('h3','資料可追溯性');add('p',`協定 ${d.protocol}｜讀取快照 manifest SHA-256：${d.manifest_sha256}｜${Object.keys(d.manifest).length} 個清單／資料區塊紀錄。CSV 含各區塊雜湊及缺漏紀錄。`);
 add('p','只評估 IDW 擴散 K，不包含網格及環境模型。使用當前已封存的回溯資料，無法證明資料當時已公開。時間相關、空間相關及反覆調參仍可能造成偏差；門檻為工程篩選，非統計顯著性。未自動修改地圖 K。');
 add('h3','起算時點明細');el.append(btTable(['階段','起算','目標','可評估','共同','持續性 MAE','候選 MAE','K=50 MAE','狀態'],d.series.map(r=>[labels[r.phase],observationTime(r.slot*1000),observationTime(r.target_slot*1000),r.eligible,r.paired,fmt(r.baseline_mae),fmt(r.models.find(m=>m.k===d.selected_k)?.metrics.mae),fmt(r.models.find(m=>m.k===50)?.metrics.mae),r.reason||'完成'])));$('btExport').disabled=false;
}
function btReleaseCSV(d){const lines=[['protocol',d.protocol],['model',d.model],['decision',d.decision],['selected_k',d.selected_k],['cancelled',d.cancelled],['retrospective',true],['manifest_sha256',d.manifest_sha256],['started',observationTime(d.started*1000)],['config_json',JSON.stringify(d.config)],['thresholds_json',JSON.stringify(d.thresholds)],[],['phase','gate','passed']];for(const [phase,g] of Object.entries(d.gates))for(const [k,v] of Object.entries(g.checks))lines.push([phase,k,v]);lines.push([],['phase','model','n','MAE','RMSE','Bias','R2','own_coverage','common_coverage','mae_skill','rmse_skill','counts_json']);const vals=m=>['n','mae','rmse','bias','r2'].map(k=>m[k]);for(const [phase,p] of Object.entries(d.phases)){for(const m of p.models)lines.push([phase,m.k,...vals(m.metrics),m.own_coverage,p.coverage,m.mae_skill,m.rmse_skill,JSON.stringify(p.counts)]);lines.push([phase,'persistence_common',...vals(p.baseline),p.coverage,p.coverage,null,null,JSON.stringify(p.counts)],[phase,'persistence_all',...vals(p.all_eligible_baseline),p.counts.eligible?1:null,p.coverage,null,null,JSON.stringify(p.counts)]);}lines.push([],['phase','origin_Taipei','target_Taipei','eligible','common','K','own_paired','MAE','RMSE','Bias','R2','baseline_MAE','reason','model_reason']);for(const r of d.series)for(const m of r.models)lines.push([r.phase,observationTime(r.slot*1000),observationTime(r.target_slot*1000),r.eligible,r.paired,m.k,m.own_paired,...vals(m.metrics).slice(1),r.baseline_mae,r.reason,m.reason]);lines.push([],['input','sha256','fetched_epoch','mask','missing']);for(const [key,v] of Object.entries(d.manifest))lines.push([key,typeof v==='string'?v:v?.sha256,v?.fetched,v?.mask,v===null]);return lines;}

function btRenderUnified(d){const el=$('btResults'),pct=v=>v==null?'—':(100*v).toFixed(2)+'%',add=(tag,text)=>{const node=document.createElement(tag);node.textContent=text;el.append(node);return node};
 const labels={calibration:'校準（僅基準／訓練支持）',screening:'篩選（全部候選）',test:'最終測試（鎖定候選）'},decisions={retrospective_pass:'回溯候選門檻通過（非部署驗證）',rejected:'候選未通過改善門檻',insufficient:'資料或覆蓋不足',cancelled:'已取消，無驗收結論'};
 add('h3',decisions[d.decision]||d.decision);add('p',`鎖定模型：${d.selected_model??'—'}｜候選：${d.candidates.join('、')}｜處理 ${d.processed}/${d.config.total}｜隔離 ${d.config.embargoed}｜篩選 ${observationTime(d.config.validation_start*1000)}｜測試 ${observationTime(d.config.test_start*1000)}`);
 if(d.config.include_environment){add('p',`環境資料 ${d.config.environment_dataset_id}｜訓練 ${d.fit_pairs} 配對、${d.fit_origins} 時點｜Ridge ${d.ridge}`);if(d.coefficients)el.append(btTable(['特徵','係數'],d.features.map((f,i)=>[f,fmt(d.coefficients[i],6)])));}
 const vals=m=>[m.n,fmt(m.mae),fmt(m.rmse),fmt(m.bias),fmt(m.r2,3)];const checks={completed:'完整處理',pairs:'共同配對 ≥100',origins:'有效時點 ≥10',coverage:'共同覆蓋 ≥80%',origin_coverage:'時點覆蓋 ≥80%',selected_present:'候選有評分',environment_fit:'環境校準成功',persistence_mae:'MAE 改善 ≥5%',persistence_rmse:'RMSE 不劣於持續性',default_mae:'MAE 不劣於 IDW K=50',default_rmse:'RMSE 不劣於 IDW K=50'};
 for(const [phase,label] of Object.entries(labels)){const p=d.phases[phase];add('h3',label);if(!p){add('p','未執行');continue}add('p',`完成 ${p.processed}/${p.total}｜共同 ${p.counts.paired||0}/${p.counts.eligible||0}｜覆蓋 ${pct(p.coverage)}｜時點 ${p.counts.scored_origins||0}｜缺漏 ${JSON.stringify(p.counts)}｜環境缺漏 ${JSON.stringify(p.missing)}`);const rows=p.models.map(m=>[m.id,...vals(m.metrics),pct(m.own_coverage),pct(m.mae_skill),pct(m.rmse_skill)]);rows.push(['持續性（共同）',...vals(p.baseline),pct(p.coverage),'—','—'],['持續性（全部）',...vals(p.all_eligible_baseline),p.counts.eligible?'100%':'—','—','—']);el.append(btTable(['模型','n','MAE','RMSE','Bias','R²','個別覆蓋','MAE 改善','RMSE 改善'],rows));if(d.gates[phase])el.append(btTable(['驗收條件','結果'],Object.entries(d.gates[phase].checks).map(([k,v])=>[checks[k]||k,v?'通過':'未通過'])));}
 add('p',`快照 SHA-256：${d.manifest_sha256}。僅回溯研究，無法證明資料當時已公開；工程門檻非顯著性檢定。最終測試共同樣本只涵蓋鎖定候選與基準，不可跨階段直接比較 MAE。`);
 add('h3','逐時點明細');el.append(btTable(['階段','起算','目標','可評估','共同','模型','個別配對','MAE','持續性 MAE','原因'],d.series.flatMap(r=>r.models.map(m=>[labels[r.phase],observationTime(r.slot*1000),observationTime(r.target_slot*1000),r.eligible,r.paired,m.id,m.own_paired,fmt(m.metrics.mae),fmt(r.baseline_mae),m.reason||r.reason||'完成']))));$('btExport').disabled=false;
}
function btUnifiedCSV(d){const lines=[['protocol',d.protocol],['decision',d.decision],['selected_model',d.selected_model],['cancelled',d.cancelled],['retrospective',true],['manifest_sha256',d.manifest_sha256],['started_epoch',d.started],['config_json',JSON.stringify(d.config)],['thresholds_json',JSON.stringify(d.thresholds)],['candidates',d.candidates.join(' ')],['fit_pairs',d.fit_pairs],['fit_origins',d.fit_origins],['ridge',d.ridge],['features_json',JSON.stringify(d.features)],['coefficients_json',JSON.stringify(d.coefficients)],[],['phase','gate','passed']];for(const [phase,g] of Object.entries(d.gates))for(const [k,v] of Object.entries(g.checks))lines.push([phase,k,v]);const vals=m=>['n','mae','rmse','bias','r2'].map(k=>m[k]);lines.push([],['phase','model','n','MAE','RMSE','Bias','R2','own_coverage','common_coverage','mae_skill','rmse_skill','counts_json','missing_json']);for(const [phase,p] of Object.entries(d.phases)){for(const m of p.models)lines.push([phase,m.id,...vals(m.metrics),m.own_coverage,p.coverage,m.mae_skill,m.rmse_skill,JSON.stringify(p.counts),JSON.stringify(p.missing)]);lines.push([phase,'persistence_common',...vals(p.baseline),p.coverage,p.coverage,null,null,JSON.stringify(p.counts),JSON.stringify(p.missing)],[phase,'persistence_all',...vals(p.all_eligible_baseline),p.counts.eligible?1:null,p.coverage,null,null,JSON.stringify(p.counts),JSON.stringify(p.missing)]);}lines.push([],['phase','origin_Taipei','target_Taipei','eligible','common','model','own_paired','MAE','RMSE','Bias','R2','baseline_MAE','reason','model_reason','missing_json']);for(const r of d.series)for(const m of r.models)lines.push([r.phase,observationTime(r.slot*1000),observationTime(r.target_slot*1000),r.eligible,r.paired,m.id,m.own_paired,...vals(m.metrics).slice(1),r.baseline_mae,r.reason,m.reason,JSON.stringify(r.missing)]);lines.push([],['input','sha256','fetched_epoch','mask','missing','error']);for(const [key,v] of Object.entries(d.manifest))lines.push([key,typeof v==='string'?v:v?.sha256,v?.fetched,v?.mask,v===null,v?.error]);return lines;}

function btRender(d){btResult=d;const el=$('btResults');if(!el)return;el.replaceChildren();if(d.unified_validation){btRenderUnified(d);return}if(d.release_validation){btRenderRelease(d);return}if(d.environment_comparison){btRenderEnvironment(d);return}if(d.grid_comparison){btRenderGrid(d);return}if(d.comparison){btRenderComparison(d);btRenderStrata(d);return}const c=d.counts,m=d.model_metrics,p=d.baseline_metrics,all=d.all_eligible_baseline;const title=document.createElement('h3');title.textContent=`${d.cancelled?'已取消 · 部分結果':'回測完成'}｜${d.processed}/${d.config.total} 起算時點`;el.append(title);
  const pct=v=>v==null?'—':(100*v).toFixed(2)+'%';const summary=document.createElement('p');summary.textContent=`固定中心 ${d.config.lat}, ${d.config.lon}｜半徑 ${d.config.radius} km｜+${d.config.minutes} 分鐘｜K=${d.config.diffusivity}｜有效配對 ${m.n.toLocaleString()} / ${(c.eligible||0).toLocaleString()}｜模型覆蓋率 ${pct(d.coverage)}｜MAE 改善 ${pct(d.mae_skill)}｜RMSE 改善 ${pct(d.rmse_skill)}（負值表示劣於基準）`;el.append(summary);
  el.append(btTable(['模型','配對數','MAE','RMSE','Bias','R²'],[['V1.8 平流＋擴散',m.n,fmt(m.mae),fmt(m.rmse),fmt(m.bias),fmt(m.r2,3)],['持續性（共同樣本）',p.n,fmt(p.mae),fmt(p.rmse),fmt(p.bias),fmt(p.r2,3)],['持續性（所有可評估樣本）',all.n,fmt(all.mae),fmt(all.rmse),fmt(all.bias),fmt(all.r2,3)]]));
  const notes=document.createElement('p');notes.className='muted';notes.textContent=`有共同評分時點 ${c.scored_origins||0}｜起算缺漏 ${c.missing_origin||0}｜風標缺漏 ${c.missing_wind||0}｜驗證缺漏 ${c.missing_target||0}｜模型不支持 ${c.unsupported||0}｜排除位置變動配對 ${c.moved_pairs||0}｜共同配對使用清單座標 ${c.catalog_pairs||0}。缺漏原因可重疊。MAE/RMSE/Bias 單位 μg/m³；R² 無變異時不定義。`;el.append(notes);
  const h=document.createElement('h3');h.textContent='各起算時點誤差';el.append(h);
  // Compact SVG trend, rendered only when results exist. Gaps stay gaps.
  const chart=document.createElementNS('http://www.w3.org/2000/svg','svg');chart.setAttribute('viewBox','0 0 800 180');chart.setAttribute('role','img');chart.setAttribute('aria-label','各起算時間模型與持續性 MAE 比較');chart.style.cssText='width:100%;max-height:230px;background:var(--input);border:1px solid var(--border);border-radius:8px';
  const values=d.series.flatMap(r=>[r.model_mae,r.baseline_mae]).filter(v=>v!=null),max=Math.max(1,...values);const ns='http://www.w3.org/2000/svg';function svg(tag,attrs,text){const n=document.createElementNS(ns,tag);for(const [k,v] of Object.entries(attrs))n.setAttribute(k,v);if(text!=null)n.textContent=text;chart.append(n)}
  for(let i=0;i<=4;i++){const y=145-i*30;svg('line',{x1:45,x2:785,y1:y,y2:y,stroke:'var(--border)'});svg('text',{x:40,y:y+4,'text-anchor':'end',fill:'var(--muted)','font-size':10},(max*i/4).toFixed(1))}
  for(const [key,color] of [['model_mae','#369ef3'],['baseline_mae','#e6a23c']]){let path='',active=false;d.series.forEach((r,i)=>{if(r[key]==null){active=false;return}const x=45+740*i/Math.max(1,d.series.length-1),y=145-120*r[key]/max;path+=(active?' L':' M')+x+' '+y;active=true;svg('circle',{cx:x,cy:y,r:2,fill:color})});svg('path',{d:path,fill:'none',stroke:color,'stroke-width':1.8})}svg('text',{x:45,y:165,fill:'var(--muted)','font-size':10},'藍：模型 MAE　橘：持續性 MAE　缺漏不連線');el.append(chart);
  el.append(btTable(['起算時間','驗證時間','可評估','共同配對','模型 MAE','基準 MAE','狀態'],d.series.map(r=>[observationTime(r.slot*1000),observationTime(r.target_slot*1000),r.eligible,r.paired,fmt(r.model_mae),fmt(r.baseline_mae),r.reason||'完成'])));$('btExport').disabled=false;btRenderStrata(d);
}
function btStopPolling(){clearTimeout(btTimer);btTimer=null}
async function btPoll(g,id){if(g!==btGeneration||!$('btStatus'))return;try{const d=await request('/api/backtest/status?id='+encodeURIComponent(id));if(g!==btGeneration||!$('btStatus'))return;$('btProgress').max=d.total;$('btProgress').value=d.done;$('btStatus').textContent=`${d.phase==='running'?'回測中':d.phase==='completed'?'已完成':d.phase==='cancelled'?'已取消':'失敗'}｜${d.done}/${d.total}${d.last?'｜'+(d.last.phase==='calibration'?'校準 ':d.last.phase==='validation'?'驗證 ':d.last.phase==='screening'?'篩選 ':d.last.phase==='test'?'最終測試 ':'')+observationTime(d.last.slot*1000):''}${d.error?'｜'+d.error:''}`;if(d.phase==='running'){btTimer=setTimeout(()=>btPoll(g,id),700);return}btJob=null;btBusy=false;$('btRun').disabled=false;$('btCancel').disabled=true;if(d.result){btRender(d.result);if($('modelRegistry')?.open)registryRefresh()}}catch(e){if(g!==btGeneration||!$('btStatus'))return;$('btStatus').textContent='回測狀態讀取失敗：'+e.message;btTimer=setTimeout(()=>btPoll(g,id),2000);/* retain job ID and retry status */}}
async function btStart(){if(btBusy||btJob)return;btScope();if(mode!=='history'||!current||!current.center){$('btStatus').textContent='請先載入歷史地圖資料。';return}if(!$('btAssume').checked){$('btStatus').textContent='請先同意暫定風場假設。';return}const config={start:btDate('btStart'),end:btDate('btEnd'),minutes:Number($('btHorizon').value),stride:Number($('btStride').value),diffusivity:Number($('btK').value),lat:current.center.lat,lon:current.center.lon,radius:current.radius,assumption:'from_mps'};if($('btMode').value==='compare'){config.comparison=true;config.diffusivities=btSelectedKs();if(config.diffusivities.length<2){$('btStatus').textContent='至少選擇兩組 K。';return;}}if($('btMode').value==='release'){config.release_validation=true;config.diffusivities=btSelectedKs();if(config.diffusivities.length<2||!config.diffusivities.includes(50)){$('btStatus').textContent='候選驗證至少兩組 K 且必須包含 50。';return}}if($('btMode').value==='grid'){if(!$('btGridAssume').checked){$('btStatus').textContent='請確認網格風場假設。';return}config.grid_comparison=true;config.grid_assumption=true;config.grid_download=$('btGridDownload').checked;}const unified=$('btMode').value==='unified';if(unified){config.unified_validation=true;config.diffusivities=btSelectedKs();if(config.diffusivities.length<2||!config.diffusivities.includes(50)){$('btStatus').textContent='統一驗收至少兩組 K 且必須包含 50。';return}config.include_grid=$('btUnifiedGrid').checked;config.include_environment=$('btUnifiedEnvironment').checked;if(config.include_grid&&!$('btGridAssume').checked){$('btStatus').textContent='請確認網格風場假設。';return}config.grid_assumption=config.include_grid;}const envMode=$('btMode').value==='environment'||(unified&&config.include_environment);const envFile=envMode?$('btEnvironmentFile').files[0]:null;const envId=envMode?$('btEnvironmentId').value.trim():'';if(envMode){if(!$('btEnvironmentAssume').checked){$('btStatus').textContent='請確認環境資料假設。';return}if(Boolean(envFile)===Boolean(envId)||envFile?.size>8*1024*1024){$('btStatus').textContent='請擇一提供 8 MiB 以下 JSON 或資料集 SHA-256。';return}if(!unified)config.environment_comparison=true;config.environment_assumption=true;}if(!Number.isFinite(config.start)||!Number.isFinite(config.end)){$('btStatus').textContent='請輸入有效起算時間。';return}const g=++btGeneration;btBusy=true;btResult=null;$('btResults').replaceChildren();$('btExport').disabled=true;$('btRun').disabled=true;$('btStatus').textContent='建立本機回測工作…';$('btProgress').value=0;try{if(envMode){if(envFile)config.environment_data=JSON.parse(await envFile.text());else config.environment_dataset_id=envId;if(g!==btGeneration||!$('btStatus'))return;}const d=await btPost('/api/backtest/start',config);if(g!==btGeneration||!$('btStatus')){await btPost('/api/backtest/cancel',{id:d.id});return}btJob=d.id;$('btCancel').disabled=false;btPoll(g,d.id)}catch(e){if(g!==btGeneration||!$('btStatus'))return;btBusy=false;$('btRun').disabled=false;$('btStatus').textContent=e.message}}
function btComparisonCSV(d){const lines=[['model',d.model],['selected_k_calibration',d.selected_k],['cancelled',d.cancelled],['validation_start_Taipei',observationTime(d.config.validation_start*1000)],['latitude',d.config.lat],['longitude',d.config.lon],['radius_km',d.config.radius],['horizon_min',d.config.minutes],['stride_min',d.config.stride],['embargoed',d.config.embargoed],['candidates',d.config.diffusivities.join(' ')],[],['phase','model','n','MAE','RMSE','Bias','R2','own_paired','own_coverage','common_coverage','mae_skill','rmse_skill']];
  const vals=m=>['n','mae','rmse','bias','r2'].map(k=>m[k]);for(const [phase,p] of Object.entries(d.phases)){for(const x of p.models)lines.push([phase,x.k,...vals(x.metrics),x.own_paired,x.own_coverage,p.coverage,x.mae_skill,x.rmse_skill]);lines.push([phase,'persistence_common',...vals(p.baseline),p.counts.paired||0,p.coverage,p.coverage,null,null],[phase,'persistence_all',...vals(p.all_eligible_baseline),p.counts.eligible||0,p.counts.eligible?1:null,p.coverage,null,null]);}
  lines.push([],['phase','origin_Taipei','target_Taipei','eligible','common_pairs','K','own_paired','MAE','RMSE','Bias','R2','baseline_MAE','reason','model_reason']);for(const r of d.series)for(const m of r.models)lines.push([r.phase,observationTime(r.slot*1000),observationTime(r.target_slot*1000),r.eligible,r.paired,m.k,m.own_paired,m.metrics.mae,m.metrics.rmse,m.metrics.bias,m.metrics.r2,r.baseline_mae,r.reason,m.reason]);return lines;
}
function btCSV(){if(!btResult)return;const d=btResult;const lines=d.unified_validation?btUnifiedCSV(d):d.release_validation?btReleaseCSV(d):d.environment_comparison?btEnvironmentCSV(d):d.grid_comparison?btGridCSV(d):d.comparison?btComparisonCSV(d):[['model',d.model],['latitude',d.config.lat],['longitude',d.config.lon],['radius_km',d.config.radius],['horizon_min',d.config.minutes],['stride_min',d.config.stride],['diffusivity',d.config.diffusivity],['cancelled',d.cancelled],['coverage',d.coverage],['mae_skill',d.mae_skill],['rmse_skill',d.rmse_skill],['metric_set','n','MAE','RMSE','Bias','R2'],...['model_metrics','baseline_metrics','all_eligible_baseline'].map(k=>[k,...['n','mae','rmse','bias','r2'].map(x=>d[k][x])]),[],['origin_Taipei','target_Taipei','origin_count','eligible','paired','model_MAE','baseline_MAE','model_RMSE','baseline_RMSE','reason'],...d.series.map(r=>[observationTime(r.slot*1000),observationTime(r.target_slot*1000),r.origin_count,r.eligible,r.paired,r.model_mae,r.baseline_mae,r.model_rmse,r.baseline_rmse,r.reason])];if(!d.unified_validation&&!d.release_validation&&!d.grid_comparison&&!d.environment_comparison)lines.push(...btStrataCSV(d));const csv=lines.map(r=>r.map(v=>'"'+String(v??'').replaceAll('"','""')+'"').join(',')).join('\r\n');const url=URL.createObjectURL(new Blob(['\ufeff',csv],{type:'text/csv;charset=utf-8'}));const a=document.createElement('a');a.href=url;a.download=d.unified_validation?'air_quality_unified_validation.csv':d.release_validation?'air_quality_release_validation.csv':d.environment_comparison?'air_quality_environment_comparison.csv':d.grid_comparison?'air_quality_grid_comparison.csv':d.comparison?'air_quality_K_comparison.csv':'air_quality_backtest.csv';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000)}

let registryGeneration=0,registryBusy=false,registryCursor=null,registrySelection='';
async function registryRefresh(){
 const g=++registryGeneration;try{const d=await request('/api/models');if(g!==registryGeneration||!$('registryStatus'))return;
 const sel=$('registrySelect'),old=sel.value;sel.replaceChildren();for(const r of d.runs){const o=document.createElement('option');o.value=r.id;o.textContent=r.id.slice(0,8)+' · '+(r.selected_model||'無候選')+' · '+r.decision+(r.eligible?' · 可部署':'');sel.append(o);}if([...sel.options].some(o=>o.value===old))sel.value=old;
 if(registrySelection!==sel.value){registrySelection=sel.value;registryCursor=null;$('registryScores').replaceChildren();$('registryDiagnostics').replaceChildren();}
 $('registryStatus').textContent='目前部署：'+(d.active||'無（原 IDW 模型）')+'；顯示最新 100 筆驗收、30 筆部署事件。';
 const root=$('registryResults');root.replaceChildren();const ts=v=>v==null?'—':observationTime(v*1000);
 root.append(btTable(['紀錄','候選','驗收','可部署／原因','中心','半徑 km','預測分鐘','最終 MAE','前瞻已評／全部'],d.runs.map(r=>{const m=r.test?.models?.find(x=>x.id===r.selected_model),l=d.ledger.find(x=>x.run_id===r.id);return [r.id,r.selected_model||'—',r.decision,r.eligible?'是':r.reason,`${r.scope.lat}, ${r.scope.lon}`,r.scope.radius,r.scope.minutes,fmt(m?.metrics.mae),`${l?.scored||0}/${l?.total||0}`]})));
 root.append(btTable(['操作時間','動作','部署','前一版本'],d.events.map(e=>[ts(e.changed),e.action,e.run_id||'無',e.previous_id||'無'])));
 }catch(e){if(g===registryGeneration&&$('registryStatus'))$('registryStatus').textContent=e.message;}}
async function registryAction(action){if(registryBusy||!$('registryStatus'))return;const g=registryGeneration;registryBusy=true;try{const id=$('registrySelect').value;const confirm=$('registryConfirm').checked;if(action==='weather'||action==='reliability'){
 if(action==='reliability'&&!id)throw Error('請選擇驗收紀錄');const d=await request(action==='weather'?'/api/weather/live/status':'/api/models/reliability?id='+encodeURIComponent(id));if(g!==registryGeneration||!$('registryDiagnostics'))return;const root=$('registryDiagnostics');root.replaceChildren();const msg=document.createElement('p');
 if(action==='weather'){msg.textContent=`氣象擷取 ${d.enabled?'啟用':'停用'}｜有效測站時點 ${d.observations}｜原始回應 ${d.payloads}｜最後成功 ${d.last_success?observationTime(d.last_success*1000):'—'}｜${d.error||''}`;root.append(msg);return;}
 msg.textContent=`最近 28 個完整台灣日（${observationTime(d.start*1000)} 至 ${observationTime(d.end_exclusive*1000)} 不含）：${d.active_days} 個有效日，${d.scored}/${d.matured} 筆到期起算時點已評。${d.sufficient?'符合初始統計門檻':'樣本或覆蓋率不足，不產生信賴區間'}。${d.warning?'最近 7 日未優於持續性基準；建議人工審查。':d.recent_sufficient?'最近 7 日 MAE 優於基準。':'最近 7 日資料不足。'}${d.robust_worse?'三種區塊長度的 MAE 差區間均高於零。':''}不自動停用模型。`;
 const ci=(v,p=1)=>v?v.map(x=>fmt(x*p)).join(' ～ '):'—';root.append(msg,btTable(['期間','配對','MAE 差（模型−基準）','MAE Skill (%)'],[['28 日',d.metrics.paired,fmt(d.metrics.mae_delta),d.metrics.mae_skill==null?'—':fmt(100*d.metrics.mae_skill)],['7 日',d.recent.paired,fmt(d.recent.mae_delta),d.recent.mae_skill==null?'—':fmt(100*d.recent.mae_skill)]]),btTable(['區塊日數','重抽次數','MAE 差 95% 區間','Skill (%) 95% 區間'],d.intervals.map(i=>[i.block_days,i.repeats,ci(i.delta_ci),ci(i.skill_ci,100)])));return;
 }if(action==='score'){
 if(!id)throw Error('請選擇驗收紀錄');const d=await btPost('/api/models/score',{id,after:registryCursor??-1});if(g!==registryGeneration||!$('registryStatus'))return;registryCursor=d.next_after;const root=$('registryScores');root.replaceChildren();const msg=document.createElement('p');msg.textContent=`本批評分 ${d.scored} 筆，等待資料 ${d.waiting} 筆。${d.next_after!=null?'可再評分下一批。':'已走完本輪；下次由最早未評分開始。'}`;root.append(msg,btTable(['已評時點','可評估','配對','共同覆蓋率','模型 MAE','基準 MAE','模型 RMSE','基準 RMSE'],[[d.summary.origins,d.summary.eligible,d.summary.paired,d.summary.coverage==null?'—':fmt(100*d.summary.coverage)+'%',fmt(d.summary.model_mae),fmt(d.summary.baseline_mae),fmt(d.summary.model_rmse),fmt(d.summary.baseline_rmse)]]),btTable(['起算','目標','實際發出','評分時間','可評估','配對','覆蓋率','模型 MAE','基準 MAE','模型 RMSE'],d.reports.map(r=>[observationTime(r.slot*1000),observationTime(r.target*1000),observationTime(r.issued*1000),r.scored?observationTime(r.scored*1000):'等待',r.score?.eligible??'—',r.score?.model.n??'—',r.score?fmt(100*r.score.coverage)+'%':'—',fmt(r.score?.model.mae),fmt(r.score?.baseline.mae),fmt(r.score?.model.rmse)])));return;
 }if(action==='export'){if(!id)throw Error('請選擇驗收紀錄');const d=await request('/api/models/run?id='+encodeURIComponent(id));if(g!==registryGeneration||!$('registryStatus'))return;const url=URL.createObjectURL(new Blob([JSON.stringify(d,null,2)],{type:'application/json'}));const a=document.createElement('a');a.href=url;a.download='model-validation-'+id+'.json';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);return;}
 if(action==='deploy'&&!id)throw Error('請選擇驗收紀錄');await btPost('/api/models/change',{action,id,confirm});if($('forecastDeployed')?.checked){clearForecast('部署設定已更新');queueForecast(0);}if(g===registryGeneration&&$('registryStatus'))await registryRefresh();
 }catch(e){if(g===registryGeneration&&$('registryStatus'))$('registryStatus').textContent=e.message;}finally{registryBusy=false;}}
function bindRegistry(){registryCursor=null;registrySelection='';$('modelRegistry').ontoggle=()=>{if($('modelRegistry')?.open)registryRefresh()};$('registryRefresh').onclick=registryRefresh;$('registrySelect').onchange=()=>{registryGeneration++;registryCursor=null;registrySelection=$('registrySelect').value;$('registryScores').replaceChildren();$('registryDiagnostics').replaceChildren()};for(const [id,action] of [['registryDeploy','deploy'],['registryRollback','rollback'],['registryReset','reset'],['registryScore','score'],['registryExport','export'],['registryWeather','weather'],['registryReliability','reliability']])$(id).onclick=()=>registryAction(action);}

function bindBacktest(){bindRegistry();const end=Math.floor((lastStatus?.end??(Date.now()/1000-300))/300)*300-1800;$('btStart').value=dateInput(Math.max(lastStatus?.archive_floor??0,end-24*3600));$('btEnd').value=dateInput(end);for(const id of ['btStart','btEnd','btStride','btHorizon','btMode','btUnifiedGrid','btUnifiedEnvironment'])$(id).onchange=btUpdateCount;for(const el of $('btCandidates').querySelectorAll('input'))el.onchange=btUpdateCount;btUpdateCount();btScope();$('btRun').onclick=btStart;$('btCancel').onclick=async()=>{if(!btJob)return;try{await btPost('/api/backtest/cancel',{id:btJob});$('btStatus').textContent='取消中；目前時點完成後停止。'}catch(e){if($('btStatus'))$('btStatus').textContent=e.message}};$('btExport').onclick=btCSV;$('btEnvironmentTemplate').onclick=btEnvironmentTemplate;}
function releaseBacktest(){registryGeneration++;registryCursor=null;registrySelection='';btGeneration++;btStopPolling();if(btJob)fetch('/api/backtest/cancel',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:btJob}),keepalive:true}).catch(()=>{});btJob=null;btResult=null;btBusy=false;}
lazyPanel('backtest',bindBacktest,releaseBacktest);window.addEventListener('pagehide',releaseBacktest);

// V1.9.9: suspend browser work on pagehide; restart once on BFCache restoration.
let pageSuspended=false,pagePollInterval=null,pageWindInterval=null;
function startPageTimers(){
  clearInterval(pagePollInterval);clearInterval(pageWindInterval);
  pagePollInterval=setInterval(()=>poll(),5000);
  pageWindInterval=setInterval(()=>{if(windEnabled())queueWind()},5000);
}
function suspendPage(){
  pageSuspended=true;rangeChangeGeneration++;rangeChanging=false;locationGeneration++;
  clearInterval(pagePollInterval);clearInterval(pageWindInterval);pagePollInterval=pageWindInterval=null;
  stopPlay();clearTimeout(sliderTimer);sliderTimer=null;queryVersion++;if(queryController)queryController.abort();queryController=null;
  clearTimeout(fastTimer);fastTimer=null;if(fastWorker)fastWorker.terminate();fastWorker=null;fastBusy=null;
  clearForecast();forecastWarmed.clear();if(forecastLayer){forecastLayer.clearLayers();forecastMarkers.clear();forecastLayer=null;}
  clearWind();if(viewportFrame)cancelAnimationFrame(viewportFrame);viewportFrame=0;
  if(trendController){trendGeneration++;trendController.abort();trendController=null;trendBusy=false;trendKey='';}
}
window.addEventListener('pagehide',suspendPage);
window.addEventListener('pageshow',e=>{if(e.persisted){pageSuspended=false;startPageTimers();poll(true);}});
$('mapForecast').onchange();locateCurrent(true);poll(true);startPageTimers();
</script></body></html>'''


# Only present in development mode; each server process has a unique version.
DEV_SCRIPT = r"""<script>
(() => {
  const pageVersion = __DEV_VERSION__;
  const indicator = document.createElement('small');
  indicator.textContent = 'DEV · Live Reload 已啟用';
  indicator.style.display = 'block';
  document.querySelector('header').append(indicator);
  let paused=false,timer=null;
  async function checkVersion() {
    if(paused)return;
    try {
      const response = await fetch('/api/dev-version', {cache:'no-store', signal:AbortSignal.timeout(2500)});
      if (response.ok) {
        const data = await response.json();
        if (data.version && data.version !== pageVersion) {
          window.location.reload();
          return;
        }
        indicator.textContent = 'DEV · Live Reload 已啟用';
      }
    } catch (error) {
      indicator.textContent = 'DEV · 等待本機伺服器重新啟動…';
    }
    if(!paused)timer=setTimeout(checkVersion, 1000);
  }
  window.addEventListener('pagehide',()=>{paused=true;clearTimeout(timer)});
  window.addEventListener('pageshow',e=>{if(e.persisted){paused=false;clearTimeout(timer);checkVersion()}});
  checkVersion();
})();
</script>"""


def page_html():
    if not DEV_CHILD:
        return HTML
    script = DEV_SCRIPT.replace('__DEV_VERSION__', json.dumps(DEV_VERSION))
    return HTML.replace('</body>', script + '</body>', 1)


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
    # Watch only this source file. No packages, output files or other code entrypoints.
    source = Path(__file__).resolve()
    env = dict(os.environ, AIR_QUALITY_DEV_CHILD='1', PYTHONUNBUFFERED='1')
    command = [sys.executable, str(source), '--port', str(args.port),
               '--interval', str(args.interval), '--retry', str(args.retry)]
    if args.weather_archive:command.append('--weather-archive')
    if args.regional_auto_bbox:command.extend(['--regional-auto-bbox',args.regional_auto_bbox,'--regional-auto-spacing',str(args.regional_auto_spacing),'--regional-auto-sources',args.regional_auto_sources])
    if args.regional_auto_noncommercial:command.append('--regional-auto-noncommercial')
    if args.forecast_auto:command.extend(['--forecast-auto','--forecast-auto-stride',str(args.forecast_auto_stride)])
    if args.resource_monitor:command.append('--resource-monitor')
    for name in ('min_free_mib','max_archive_mib','wal_checkpoint_mib'):
        if getattr(args,name):command.extend(['--'+name.replace('_','-'),str(getattr(args,name))])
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
                raw = source.read_bytes()
            except OSError as exc:
                if not missing:
                    print(f'[DEV] 暫時無法讀取原始碼：{exc}', flush=True)
                missing = True
                time.sleep(0.25)
                continue
            missing = False
            digest = hashlib.sha256(raw).digest()
            if digest != observed:
                observed = digest
                pending = raw
                changed_at = time.monotonic()
            # Debounce editor saves and reject syntax errors before stopping the old server.
            if pending is not None and time.monotonic() - changed_at >= 0.5:
                candidate = pending
                pending = None
                try:
                    compile(candidate, str(source), 'exec')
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


class Handler(BaseHTTPRequestHandler):
    def log_request(self, code='-', size='-'):
        if self.path == '/api/dev-version' and DEV_CHILD and code == 200:
            return
        super().log_request(code, size)

    def reply(self, status, content, kind, encoding=None):
        self._rc12_status_code=status
        self.send_response(status)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(content)))
        if encoding:self.send_header('Content-Encoding',encoding)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        try: self.wfile.write(content)
        except (BrokenPipeError,ConnectionResetError): pass  # superseded browser request

    def reply_json(self, status, data):
        self.reply(status, json.dumps(data, ensure_ascii=False, allow_nan=False).encode('utf-8'), 'application/json; charset=utf-8')

    def do_GET(self):
        tracked=RC12_CONFIG['enabled'] and urlsplit(self.path).path in RC12_PATHS
        started=time.perf_counter() if tracked else None
        self._rc12_status_code=None
        try:
            url = urlsplit(self.path)
            if url.path == '/':
                self.reply(200, page_html().encode('utf-8'), 'text/html; charset=utf-8')
            elif url.path == '/api/dev-version' and DEV_CHILD:
                self.reply_json(200, {'version': DEV_VERSION})
            elif url.path == '/api/backtest/status':
                try:
                    self.reply_json(200,backtest_status(parse_qs(url.query)['id'][0]))
                except (KeyError,ValueError) as exc:
                    self.reply_json(400,{'error':str(exc)})
            elif url.path == '/api/resources/status':
                try:self.reply_json(200,rc12_status(parse_qs(url.query).get('samples',['0'])[0]=='1'))
                except (ValueError,OSError) as exc:self.reply_json(400,{'error':str(exc)})
            elif url.path == '/api/automation/status':
                try:self.reply_json(200,rc11_status())
                except (ValueError,sqlite3.Error,OSError) as exc:self.reply_json(400,{'error':str(exc)})
            elif url.path == '/api/regional/status':
                try:self.reply_json(200,regional_status())
                except (ValueError,sqlite3.Error,OSError) as exc:self.reply_json(400,{'error':str(exc)})
            elif url.path in ('/api/weather/live/status','/api/models/reliability'):
                try:
                    self.reply_json(200,weather_live_status() if url.path=='/api/weather/live/status' else registry_reliability(parse_qs(url.query)['id'][0]))
                except (ValueError,KeyError,TypeError,sqlite3.Error,OSError,EOFError) as exc:self.reply_json(400,{'error':str(exc)})
            elif url.path in ('/api/models','/api/models/run'):
                try:
                    if url.path=='/api/models':self.reply_json(200,registry_summary())
                    else:
                        init_model_registry()
                        with closing(db()) as conn:r,m=registry_read(conn,parse_qs(url.query)['id'][0])
                        self.reply_json(200,{'metadata':m,'result':r})
                except (ValueError,KeyError,sqlite3.Error,OSError,EOFError) as exc:self.reply_json(400,{'error':str(exc)})
            elif url.path == '/api/forecast':
                try:
                    q=parse_qs(url.query)
                    self.reply_json(200,local_forecast(int(q['slot'][0]),q.get('center',[DEFAULT_CENTER])[0],float(q.get('radius',['10'])[0]),int(q['minutes'][0]),int(q['diffusivity'][0]),q.get('assumption',[''])[0]))
                except (KeyError,ValueError,sqlite3.Error) as exc:
                    self.reply_json(400,{'error':str(exc)})
            elif url.path == '/api/wind/snapshot':
                try:
                    q=parse_qs(url.query)
                    self.reply_json(200,wind_snapshot(int(q['slot'][0])))
                except (KeyError,ValueError,sqlite3.Error) as exc:
                    self.reply_json(400,{'error':str(exc)})
            elif url.path == '/assets/history-cache-worker.js':
                self.reply(200,HISTORY_CACHE_WORKER.encode('utf-8'),'text/javascript; charset=utf-8')
            elif url.path == '/api/history/city-landmarks':
                self.reply_json(200,history_city_landmarks())
            elif url.path == '/api/history/raw-cache-hour':
                try:
                    q=parse_qs(url.query)
                    d=history_raw_cache_hour(int(q['hour'][0]))
                    raw=json.dumps(d,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode('utf-8')
                    if 'gzip' in self.headers.get('Accept-Encoding',''):
                        self.reply(200,gzip.compress(raw,compresslevel=1),'application/json; charset=utf-8','gzip')
                    else:self.reply(200,raw,'application/json; charset=utf-8')
                except (KeyError,ValueError,sqlite3.Error) as exc:
                    self.reply_json(400,{'error':str(exc)})
            elif url.path == '/api/history/cache-hour':
                try:
                    q=parse_qs(url.query)
                    d=history_cache_hour(int(q['hour'][0]),q.get('center',[DEFAULT_CENTER])[0],float(q.get('radius',['10'])[0]))
                    raw=json.dumps(d,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode('utf-8')
                    if 'gzip' in self.headers.get('Accept-Encoding',''):
                        self.reply(200,gzip.compress(raw,compresslevel=1),'application/json; charset=utf-8','gzip')
                    else:self.reply(200,raw,'application/json; charset=utf-8')
                except (KeyError,ValueError,sqlite3.Error) as exc:
                    self.reply_json(400,{'error':str(exc)})
            elif url.path == '/api/history/status':
                try:
                    q=parse_qs(url.query)
                    self.reply_json(200, history_status(int(q.get('hours',['24'])[0]),int(q['selected'][0]) if 'selected' in q else None,int(q['cache_end'][0]) if 'cache_end' in q else None))
                except (ValueError, sqlite3.Error) as exc:
                    self.reply_json(400, {'error':str(exc)})
            elif url.path == '/api/history/trend':
                try:
                    q=parse_qs(url.query)
                    self.reply_json(200,history_trend(int(q['start'][0]),int(q['end'][0]),float(q['lat'][0]),float(q['lon'][0]),float(q['radius'][0]),q['hardware'][0]))
                except (KeyError,ValueError,sqlite3.Error) as exc:
                    self.reply_json(400,{'error':str(exc)})
            elif url.path == '/api/history/search':
                try:
                    q=parse_qs(url.query)
                    self.reply_json(200,history_search(int(q['slot'][0]),q.get('center',[DEFAULT_CENTER])[0],float(q.get('radius',['10'])[0]),map_all=q.get('map_all',['0'])[0]=='1'))
                except (KeyError,ValueError,sqlite3.Error) as exc:
                    self.reply_json(400,{'error':str(exc)})
            elif url.path == '/api/status':
                self.reply_json(200, get_status())
            elif url.path == '/favicon.ico':
                self.reply(204, b'', 'image/x-icon')
            elif url.path == '/api/search':
                try:
                    params = parse_qs(url.query)
                    center = params.get('center', [DEFAULT_CENTER])[0].strip()
                    radius = float(params.get('radius', ['10'])[0])
                    with LOCK:
                        state = dict(STATE)
                    self.reply_json(200, search(state, center, radius,map_all=params.get('map_all',['0'])[0]=='1'))
                except ValueError as exc:
                    self.reply_json(400, {'error': str(exc)})
            else:
                self.reply_json(404, {'error': '找不到路徑'})
        finally:
            if tracked:rc12_record_request(urlsplit(self.path).path,time.perf_counter()-started,self._rc12_status_code)

    def do_POST(self):
        tracked=RC12_CONFIG['enabled'] and self.path=='/api/forecast/deployed'
        started=time.perf_counter() if tracked else None
        self._rc12_status_code=None
        try:
            if self.path not in ('/api/load', '/api/import', '/api/history/range', '/api/backtest/start', '/api/backtest/cancel', '/api/models/change', '/api/models/score', '/api/forecast/deployed'):
                self.reply_json(404, {'error': '找不到路徑'})
                return
            # Restrict browser POSTs to this local origin; never fetch an arbitrary URL.
            origin = self.headers.get('Origin')
            expected = f'http://{HOST}:{self.server.server_port}'
            if origin and origin != expected:
                self.reply_json(403, {'error': '僅接受本機介面發出的請求'})
                return
            if self.headers.get_content_type() != 'application/json':
                self.reply_json(415, {'error': 'Content-Type 必須是 application/json'})
                return
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= MAX_BYTES:
                    raise ValueError('請求大小不符限制（最多 10 MB）。')
                raw = self.rfile.read(length)
                if self.path == '/api/forecast/deployed':
                    q=json.loads(raw)
                    self.reply_json(200,deployed_forecast(int(q['slot']),q.get('center',DEFAULT_CENTER),float(q['radius']),int(q['minutes']),q.get('assumption','')));return
                if self.path == '/api/models/change':
                    self.reply_json(200,registry_change(json.loads(raw)));return
                if self.path == '/api/models/score':
                    self.reply_json(200,registry_score(json.loads(raw)));return
                if self.path == '/api/backtest/start':
                    self.reply_json(200,start_backtest(json.loads(raw)))
                    return
                if self.path == '/api/backtest/cancel':
                    self.reply_json(200,cancel_backtest(json.loads(raw)['id']))
                    return
                if self.path == '/api/history/range':
                    self.reply_json(200,ensure_range(int(json.loads(raw)['hours'])))
                    return
                if self.path == '/api/import':
                    state = load(json.loads(raw.decode('utf-8-sig')), '手動匯入 JSON')
                else:
                    try:
                        state = fetch_official()
                    except Exception as exc:
                        self.reply_json(502, {'error': f'官方資料擷取失敗：{exc}。程式將自動重試。'})
                        return
                self.reply_json(200, dict(total=len(state['rows']), **{k:v for k,v in state.items() if k!='rows'}))
            except (ValueError, UnicodeError, KeyError, TypeError, OverflowError, sqlite3.Error) as exc:
                self.reply_json(400, {'error': f'匯入失敗：{exc}'})
        finally:
            if tracked:rc12_record_request(self.path,time.perf_counter()-started,self._rc12_status_code)


# RC11: explicitly enabled, bounded Python-only collection and prospective scheduling.
RC11_STATE={'regional_enabled':False,'forecast_enabled':False,'regional':{},'forecast':{},'score':{}}
RC11_LOCK=threading.Lock()
RC11_RETRY=(900,1800,3600)


def rc11_update(section,**values):
    with RC11_LOCK:
        if section in ('forecast','score'):
            keep={k:v for k,v in RC11_STATE[section].items() if k=='stride_minutes'}
            RC11_STATE[section].clear();RC11_STATE[section].update(keep)
        RC11_STATE[section].update(values)


def init_rc11_jobs():
    with closing(db()) as conn,conn:
        conn.execute('''CREATE TABLE IF NOT EXISTS rc11_schedule_jobs (
          id TEXT PRIMARY KEY, source TEXT NOT NULL, cycle INTEGER NOT NULL,
          config TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL,
          retry_at INTEGER NOT NULL, updated INTEGER NOT NULL, message TEXT NOT NULL,
          attempt_id TEXT)''')
        conn.execute('CREATE INDEX IF NOT EXISTS rc11_schedule_recent ON rc11_schedule_jobs(updated)')


def rc11_config(bbox_text,spacing,sources,noncommercial):
    bbox=regional_bbox(bbox_text);sources=tuple(sources.split(','))
    if not sources or len(set(sources))!=len(sources) or any(s not in REGIONAL_SOURCES for s in sources):raise ValueError('自動來源須為 cams,geos,gfs,ifs 的不重複子集。')
    w,s,e,n=bbox
    if not 100<=w<e<=145 or not 15<=s<n<=50:raise ValueError('自動封存須限定在東亞研究範圍 100,15,145,50 內。')
    if not math.isfinite(spacing) or not .25<=spacing<=20:raise ValueError('自動取樣間距須 0.25～20 度。')
    if 'cams' in sources:
        if not noncommercial:raise ValueError('CAMS 自動擷取須確認非商業用途。')
        regional_targets(bbox,spacing,limit=40)
    ny=math.floor(n*4+1e-8)-math.ceil(s*4-1e-8)+1;nx=math.floor(e*4+1e-8)-math.ceil(w*4-1e-8)+1
    if any(k in sources for k in ('geos','gfs','ifs')) and not 1<=nx*ny<=2500:raise ValueError('自動封存原生 0.25 度網格須為 1～2500 點；請縮小 bbox。')
    return dict(bbox=bbox,spacing=spacing,sources=sources,noncommercial=noncommercial)


def rc11_plan(now,config):
    # UTC cycles; conservative initial delays are not assertions of availability.
    now=int(now);jobs=[]
    for source in config['sources']:
        if source=='cams':
            cycles=[(now//3600*3600,None,6,0)]
        elif source=='geos':
            run=(now-10*3600-9*3600)//86400*86400+9*3600
            cycles=[(run,run,72,0)]
        else:
            run=(now-6*3600)//21600*21600
            # Retain lead coverage into the following cycle; no backlog replay.
            cycles=[(run,run,1,h) for h in (6,9,12,15,18) if run+h*3600>=now-1800]
        for cycle,run,hours,step in cycles:
            args=dict(bbox=config['bbox'],spacing=config['spacing'],hours=hours,run_text=datetime.fromtimestamp(run,timezone.utc).isoformat() if run is not None else None,step=step,noncommercial=config['noncommercial'])
            key=hashlib.sha256(registry_json(['rc11-v1',source,cycle,args])).hexdigest()
            jobs.append(dict(id=key,source=source,cycle=cycle,args=args))
    # Interleave sources so one series of wind steps cannot delay other sources.
    order={s:i for i,s in enumerate(config['sources'])}
    return sorted(jobs,key=lambda j:(j['args']['step'] if j['source'] in ('gfs','ifs') else 0,order[j['source']]))


def rc11_claim(job,now):
    with closing(db()) as c,c:
        c.execute('BEGIN IMMEDIATE')
        row=c.execute('SELECT status,attempts,retry_at FROM rc11_schedule_jobs WHERE id=?',(job['id'],)).fetchone()
        if row and (row[0] in ('normalized','exhausted','decoder_required') or row[2]>now):return None
        if row and row[1]>=4:
            c.execute("UPDATE rc11_schedule_jobs SET status='exhausted',retry_at=0,updated=?,message=? WHERE id=?",(now,'最後一次工作租約已到期，停止重試。',job['id']));return None
        count=(row[1] if row else 0)+1
        if row:c.execute('UPDATE rc11_schedule_jobs SET status=?,attempts=?,retry_at=?,updated=? WHERE id=?',('running',count,now+1800,now,job['id']))
        else:c.execute('INSERT INTO rc11_schedule_jobs VALUES(?,?,?,?,?,?,?,?,?,?)',(job['id'],job['source'],job['cycle'],registry_json(job['args']).decode(),'running',count,now+1800,now,'',None))
        return count


def rc11_finish(job,count,result,now):
    status=result.get('status','failed');message=str(result.get('message',''))[:1000]
    if status=='normalized':state='normalized'
    elif status=='raw_only' and 'ecCodes' in message:state='decoder_required'
    else:state='exhausted' if count>=4 else 'retry'
    retry=now+RC11_RETRY[min(count-1,2)] if state=='retry' else 0
    with closing(db()) as c,c:
        cur=c.execute('UPDATE rc11_schedule_jobs SET status=?,retry_at=?,updated=?,message=?,attempt_id=? WHERE id=? AND attempts=? AND status=?',(state,retry,now,message,result.get('attempt_id'),job['id'],count,'running'))
        if not cur.rowcount:return 'stale_completion'
    rc11_update('regional',last_source=job['source'],last_attempt=now,last_status=state,last_error='' if state=='normalized' else message)
    return state


def rc11_collect_once(config,now=None,fetch=None):
    now=int(time.time() if now is None else now);fetch=regional_fetch if fetch is None else fetch
    for job in rc11_plan(now,config):
        count=rc11_claim(job,now)
        if count is None:continue
        rc11_update('regional',running=job['source'],started=now)
        try:
            try:r=fetch(job['source'],**job['args'])
            except Exception as exc:r=dict(status='failed',message=f'{type(exc).__name__}: {exc}')
            return rc11_finish(job,count,r,max(now,int(time.time())))
        finally:rc11_update('regional',running=None)
    return None


def rc11_regional_worker(stop,config):
    while not stop.is_set():
        if not rc12_background_allowed('regional'):
            stop.wait(30);continue
        try:rc11_collect_once(config)
        except Exception as exc:rc11_update('regional',last_error=f'{type(exc).__name__}: {exc}'[:1000])
        stop.wait(30) # one serial task at most per iteration, no browser work


def rc11_forecast_once(stride,now=None):
    now=int(time.time() if now is None else now)
    with closing(db()) as c:
        c.execute('BEGIN');ident=c.execute('SELECT run_id FROM model_deployment_state WHERE singleton=1').fetchone()[0]
        if not ident:return dict(status='idle',reason='沒有已部署模型。')
        r,m=registry_read(c,ident);ok,why=registry_eligible(r,m)
        if not ok:return dict(status='blocked',reason=why,run_id=ident)
        cfg=r['config'];slot=expected_slot(now)//(stride*60)*(stride*60);target=slot+cfg['minutes']*60
        out=dict(run_id=ident,slot=slot,target=target)
        if slot<=cfg['end']+cfg['minutes']*60 or now>=target:return dict(**out,status='expired',reason='尚無符合驗收範圍且目標未到的排程時點。')
        if c.execute('SELECT 1 FROM model_prediction_ledger WHERE run_id=? AND slot=?',(ident,slot)).fetchone():return dict(**out,status='already_recorded')
    try:
        result=deployed_forecast(slot,'',cfg['radius'],cfg['minutes'],'from_mps',scheduled_id=ident)
        return dict(**out,status='recorded' if result['ledger_recorded'] else 'already_recorded',predicted=result['predicted_count'])
    except (ValueError,KeyError,TypeError,OSError,sqlite3.Error,EOFError) as exc:return dict(**out,status='waiting',reason=str(exc)[:1000])


def rc11_score_once(cursors,last_id=None):
    # Round-robin over all matured, unscored runs, including retired models.
    with closing(db()) as c:
        ids=[r[0] for r in c.execute('SELECT DISTINCT run_id FROM model_prediction_ledger WHERE scored IS NULL AND target<=? ORDER BY run_id',(expected_slot(),))]
    if not ids:return None,dict(status='idle',scored=0)
    ident=next((i for i in ids if last_id is None or i>last_id),ids[0])
    try:
        result=registry_score({'id':ident,'after':cursors.get(ident,-1)})
        cursors[ident]=result['next_after'] if result['next_after'] is not None else -1
        return ident,dict(status='ok',run_id=ident,scored=result['scored'],waiting=result['waiting'])
    except Exception as exc:
        cursors[ident]=-1
        return ident,dict(status='error',run_id=ident,reason=str(exc)[:1000])


def rc11_forecast_worker(stop,stride):
    cursors={};last_id=None;next_score=0
    while not stop.is_set():
        if not rc12_background_allowed('forecast'):
            stop.wait(30);continue
        try:rc11_update('forecast',**rc11_forecast_once(stride),checked=int(time.time()))
        except Exception as exc:rc11_update('forecast',status='error',reason=str(exc)[:1000],checked=int(time.time()))
        if not stop.is_set() and time.monotonic()>=next_score:
            try:last_id,score=rc11_score_once(cursors,last_id);rc11_update('score',**score,checked=int(time.time()))
            except Exception as exc:rc11_update('score',status='error',reason=str(exc)[:1000])
            next_score=time.monotonic()+300
        stop.wait(60)


def rc11_status():
    with RC11_LOCK:out=json.loads(json.dumps(RC11_STATE))
    out['recent_jobs']=[];out['sources']={};out['status_scope']='running process state + persisted jobs; standalone CLI cannot see server memory'
    if not DB_PATH.is_file():return out
    with closing(sqlite3.connect(DB_PATH.resolve().as_uri()+'?mode=ro',uri=True,timeout=15)) as c:
        c.execute('BEGIN');tables={r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'rc11_schedule_jobs' in tables:
            out['recent_jobs']=[dict(id=k,source=s,cycle=t,config=json.loads(cfg),status=v,attempts=n,retry_at=r,updated=u,message=m,attempt_id=i) for k,s,t,cfg,v,n,r,u,m,i in c.execute('SELECT id,source,cycle,config,status,attempts,retry_at,updated,message,attempt_id FROM rc11_schedule_jobs ORDER BY updated DESC,rowid DESC LIMIT 50')]
        if 'regional_batches' in tables and 'regional_samples' in tables:
            for src in REGIONAL_SOURCES:
                row=c.execute('SELECT b.id,b.run,b.received,MIN(s.valid),MAX(s.valid) FROM regional_batches b JOIN regional_samples s ON s.batch_id=b.id WHERE b.id=(SELECT id FROM regional_batches WHERE source=? ORDER BY received DESC,id LIMIT 1) AND (s.pm25 IS NOT NULL OR (s.u IS NOT NULL AND s.v IS NOT NULL)) GROUP BY b.id',(src,)).fetchone()
                if row:out['sources'][src]=dict(batch_id=row[0],run=row[1],received=row[2],first_valid=row[3],last_valid=row[4],latest_batch_expired=row[4]<time.time())
    return out



# RC12: opt-in bounded process telemetry and cooperative background write guard.
RC12_LOCK=threading.Lock()
RC12_CONFIG={'enabled':False,'min_free_mib':0,'max_archive_mib':0,'wal_checkpoint_mib':0}
RC12_STATE={'started':None,'sample':None,'checkpoint':None,'workers':{},'guard':{}}
RC12_SAMPLES=deque(maxlen=1440)
RC12_REQUESTS={}
RC12_PATHS=frozenset(('/api/history/raw-cache-hour','/api/history/cache-hour','/api/history/status','/api/history/search','/api/history/trend','/api/wind/snapshot','/api/forecast','/api/forecast/deployed'))
RC12_MIB=1024*1024


def rc12_disk():
    files={}
    for name,suffix in (('database',''),('wal','-wal'),('shm','-shm'),('journal','-journal')):
        try:files[name]=Path(str(DB_PATH)+suffix).stat().st_size
        except FileNotFoundError:files[name]=0
    usage=shutil.disk_usage(DB_PATH.parent)
    return dict(files=files,archive_bytes=sum(files.values()),free_bytes=usage.free,total_bytes=usage.total)


def rc12_guard_reason(disk):
    if RC12_CONFIG['min_free_mib'] and disk['free_bytes']<RC12_CONFIG['min_free_mib']*RC12_MIB:return 'low_free_space'
    if RC12_CONFIG['max_archive_mib'] and disk['archive_bytes']>=RC12_CONFIG['max_archive_mib']*RC12_MIB:return 'archive_limit'
    return None


def rc12_background_allowed(name):
    if not (RC12_CONFIG['min_free_mib'] or RC12_CONFIG['max_archive_mib']):return True
    try:reason=rc12_guard_reason(rc12_disk())
    except OSError:reason='disk_status_unavailable'
    with RC12_LOCK:RC12_STATE['guard'][name]=dict(paused=bool(reason),reason=reason,checked=int(time.time()))
    return not reason


def rc12_memory():
    # Linux /proc is cheap; macOS ps returns KiB. Peak RSS differs by OS.
    rss=peak=None
    try:
        import resource
        peak=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*(1 if sys.platform=='darwin' else 1024) if sys.platform in ('darwin','linux') else None
    except (ImportError,OSError,ValueError):pass
    try:
        if sys.platform.startswith('linux'):
            with open('/proc/self/status') as f:
                for line in f:
                    if line.startswith('VmRSS:'):rss=int(line.split()[1])*1024;break
        elif sys.platform=='darwin':
            p=subprocess.run(['/bin/ps','-o','rss=','-p',str(os.getpid())],capture_output=True,text=True,timeout=2,check=True)
            rss=int(p.stdout.strip())*1024
    except (OSError,ValueError,subprocess.SubprocessError):pass
    return dict(rss_bytes=rss,peak_rss_bytes=peak)


def rc12_sample(previous=None):
    tick=time.monotonic();cpu=time.process_time()
    out=dict(at=int(time.time()),pid=os.getpid(),threads=threading.active_count(),**rc12_memory(),**rc12_disk())
    out['cpu_percent_one_core']=None if previous is None or tick<=previous[0] else round(max(0,(cpu-previous[1])/(tick-previous[0])*100),2)
    with HOUR_CACHE_LOCK:out['hour_cache_entries']=len(HOUR_CACHE)
    with TREND_CACHE_LOCK:out['trend_cache_entries']=len(TREND_CACHE)
    if FORECAST_LOCK.acquire(blocking=False):
        try:out.update(forecast_cache_entries=len(FORECAST_CACHE),forecast_cache_json_bytes=FORECAST_CACHE_BYTES)
        finally:FORECAST_LOCK.release()
    else:out.update(forecast_cache_entries=None,forecast_cache_json_bytes=None)
    with BACKTEST_LOCK:out['backtest_phase']=BACKTEST_JOB['phase'] if BACKTEST_JOB else None
    out['guard_reason']=rc12_guard_reason(out)
    with RC12_LOCK:RC12_STATE['sample']=out;RC12_SAMPLES.append(out)
    return tick,cpu


def rc12_checkpoint():
    # No TRUNCATE, VACUUM, journal-mode changes or blocking busy-handler wait.
    if not DB_PATH.is_file():return {'status':'missing'}
    with closing(sqlite3.connect(DB_PATH.resolve().as_uri()+'?mode=rw',uri=True,timeout=0)) as c:
        c.execute('PRAGMA busy_timeout=0')
        if c.execute('PRAGMA journal_mode').fetchone()[0].lower()!='wal':return {'status':'not_wal'}
        busy,log,done=c.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
    return dict(status='partial' if busy or done<log else 'complete',busy=busy,log_pages=log,checkpointed_pages=done,remaining_pages=max(0,log-done) if log>=0 and done>=0 else None)


def rc12_monitor_worker(stop):
    previous=None;next_checkpoint=0
    while not stop.is_set():
        try:
            previous=rc12_sample(previous)
            threshold=RC12_CONFIG['wal_checkpoint_mib']
            if threshold and time.monotonic()>=next_checkpoint:
                next_checkpoint=time.monotonic()+300
                disk=rc12_disk()
                with BACKTEST_LOCK:busy=bool(BACKTEST_JOB and BACKTEST_JOB['phase']=='running')
                if disk['files']['wal']>=threshold*RC12_MIB and not busy and not rc12_guard_reason(disk):
                    try:r=rc12_checkpoint()
                    except (OSError,sqlite3.Error) as exc:r=dict(status='error',error=type(exc).__name__)
                    with RC12_LOCK:RC12_STATE['checkpoint']=dict(at=int(time.time()),**r)
        except Exception as exc:
            with RC12_LOCK:RC12_STATE['sample_error']=type(exc).__name__
        else:
            with RC12_LOCK:RC12_STATE.pop('sample_error',None)
        stop.wait(60)


def rc12_supervised_worker(stop,name,target,args,delays=(5,15,60)):
    # Finite lifetime restart budget; unexpected return is also a failure.
    for attempt in range(len(delays)+1):
        if stop.is_set():break
        with RC12_LOCK:RC12_STATE['workers'].setdefault(name,{}).update(state='running',started=int(time.time()),restarts=attempt)
        try:
            target(stop,*args)
            error='unexpected_return'
        except Exception as exc:error=type(exc).__name__ # avoid exposing credentials/URLs
        if stop.is_set():break
        with RC12_LOCK:RC12_STATE['workers'][name].update(state='exhausted' if attempt==len(delays) else 'retry',last_error=error,ended=int(time.time()))
        if attempt==len(delays):return
        if stop.wait(delays[attempt]):break
    with RC12_LOCK:RC12_STATE['workers'].setdefault(name,{}).update(state='stopped',ended=int(time.time()))


def rc12_start_worker(stop,name,target,*args):
    th=threading.Thread(target=rc12_supervised_worker if RC12_CONFIG['enabled'] else target,args=(stop,name,target,args) if RC12_CONFIG['enabled'] else (stop,*args),daemon=True,name=name)
    th.start();return th


def rc12_record_request(path,elapsed,status):
    if not RC12_CONFIG['enabled'] or path not in RC12_PATHS:return
    with RC12_LOCK:
        item=RC12_REQUESTS.setdefault(path,{'count':0,'errors':0,'samples':deque(maxlen=512)})
        item['count']+=1;item['errors']+=int(status is None or status>=400);item['samples'].append(elapsed*1000)


def rc12_status(include_samples=False,standalone=False):
    # Status never opens SQLite, creates tables or triggers downloads.
    with RC12_LOCK:
        out=json.loads(json.dumps(RC12_STATE));out['config']=dict(RC12_CONFIG)
        requests={k:(v['count'],v['errors'],list(v['samples'])) for k,v in RC12_REQUESTS.items()}
        samples=list(RC12_SAMPLES)
    out['scope']='standalone CLI: disk only, not server memory' if standalone else 'current server process'
    out['disk']=rc12_disk();out['requests']={}
    for path,(count,errors,values) in requests.items():
        values.sort();n=len(values)
        out['requests'][path]=dict(count=count,errors=errors,window_samples=n,p50_ms=round(values[math.ceil(n*.5)-1],3),p95_ms=round(values[math.ceil(n*.95)-1],3),max_ms=round(values[-1],3))
    out['sample_count']=len(samples)
    if include_samples:out['samples']=samples
    if not standalone:
        with LOCK:out['city']=dict(AUTO)
        with HISTORY_LOCK:out['history']=dict(HISTORY)
        with WIND_LOCK:out['wind']=dict(WIND_STATUS)
        with WEATHER_LOCK:out['weather']=dict(WEATHER_STATUS)
        with RC11_LOCK:out['automation']=json.loads(json.dumps(RC11_STATE))
    return out


RC13_PROTOCOL = 'aq-sqlite-preservation-v1'
RC13_PARTIAL = '.rc13-partial-'
RC13_DB = 'air_quality.sqlite3'
RC13_KEY_COLUMNS = {
    'environment_datasets': 'sha256',
    'weather_live_payloads': 'sha256',
    'regional_raw': 'sha256',
    'regional_receipts': 'id,sha256',
    'regional_batches': 'id,receipt_ids',
    'model_validation_runs': 'id,code_sha,result_sha',
    'model_prediction_ledger': 'run_id,slot,prediction_sha',
}


def rc13_regular(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f'須為一般檔案（不接受連結）：{path}')
    return info


def rc13_check_time(deadline):
    if time.monotonic() >= deadline:
        raise TimeoutError('已達 RC13 操作時限。')


def rc13_fingerprint(path, deadline, destination=None):
    rc13_check_time(deadline)
    before = rc13_regular(path)
    digest = hashlib.sha256()
    size = 0
    with path.open('rb') as stream, (destination.open('xb') if destination else nullcontext()) as output:
        opened = os.fstat(stream.fileno())
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            rc13_check_time(deadline)
            digest.update(chunk)
            size += len(chunk)
            if output is not None:
                output.write(chunk)
        if output is not None:
            output.flush()
            os.fsync(output.fileno())
        after = os.fstat(stream.fileno())
    identity = lambda info: (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    if identity(before) != identity(opened) or identity(opened) != identity(after) or size != after.st_size:
        raise ValueError(f'檔案在讀取時變更：{path}')
    return {'sha256': digest.hexdigest(), 'bytes': size}


def rc13_sync_dir(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def rc13_sync_write(path, payload):
    with path.open('xb') as output:
        output.write(payload)
        output.flush()
        os.fsync(output.fileno())


def rc13_new_destination(path):
    if path.name.startswith(RC13_PARTIAL):
        raise ValueError('目的目錄名稱使用了 RC13 暫存前綴。')
    if path.exists() or path.is_symlink():
        raise FileExistsError(f'目的路徑已存在：{path}')
    if not path.parent.is_dir():
        raise FileNotFoundError(f'目的路徑的上層目錄不存在：{path.parent}')


@contextmanager
def rc13_stage(parent):
    stage = Path(tempfile.mkdtemp(prefix=RC13_PARTIAL, dir=parent))
    print(f'RC13 暫存位置 {stage}', file=sys.stderr, flush=True)
    try:
        yield stage
    except (Exception, KeyboardInterrupt):
        if stage.is_dir():
            print(f'RC13 操作中止，診斷檔保留於 {stage}', file=sys.stderr, flush=True)
        raise


def rc13_publish(stage, destination, deadline):
    rc13_sync_dir(stage)
    rc13_check_time(deadline)
    libc = ctypes.CDLL(None, use_errno=True)
    source_name, target_name = os.fsencode(stage), os.fsencode(destination)
    if sys.platform == 'darwin' and hasattr(libc, 'renamex_np'):
        rename = libc.renamex_np
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        result = rename(source_name, target_name, 0x00000004)  # RENAME_EXCL
    elif sys.platform.startswith('linux') and hasattr(libc, 'renameat2'):
        rename = libc.renameat2
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        result = rename(-100, source_name, -100, target_name, 1)  # AT_FDCWD, RENAME_NOREPLACE
    else:
        raise OSError('此系統不支援 RC13 的不可覆寫原子發布。')
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), destination)
    try:
        rc13_sync_dir(destination.parent)
    except OSError as exc:
        raise OSError(f'已發布但上層目錄同步失敗，請重新驗證 {destination}：{exc}') from exc


def rc13_disk_budget(path, remaining, reserve):
    free = shutil.disk_usage(path).free
    if free < remaining + reserve:
        raise OSError(f'可用空間不足：{free} bytes，至少需 {remaining + reserve} bytes。')


def rc13_database_header(path, *, standalone=False):
    rc13_regular(path)
    with path.open('rb') as stream:
        header = stream.read(20)
        if header[:16] != b'SQLite format 3\x00':
            raise ValueError(f'缺少有效的 SQLite 檔頭：{path}')
        if standalone and header[18:20] != b'\x01\x01':
            raise ValueError('備份 SQLite 檔頭必須為獨立 rollback journal 格式。')


def rc13_copy_database(source, destination, other_bytes, reserve, deadline):
    rc13_database_header(source)
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True, timeout=.2)) as current:
        current.execute('PRAGMA query_only=ON')
        current.execute('BEGIN')
        current.execute('SELECT count(*) FROM sqlite_schema').fetchone()
        page_size = current.execute('PRAGMA page_size').fetchone()[0]
        page_count = current.execute('PRAGMA page_count').fetchone()[0]
        captured_utc = datetime.now(timezone.utc).isoformat()
        rc13_disk_budget(destination.parent, page_size * page_count + other_bytes, reserve)
        busy_steps = 0
        next_update = 0

        def progress(status, remaining, total):
            nonlocal busy_steps, next_update
            rc13_check_time(deadline)
            if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                busy_steps += 1
                if busy_steps >= 40:
                    raise TimeoutError('SQLite 鎖定重試已達上限。')
            else:
                busy_steps = 0
            now = time.monotonic()
            if now >= next_update or status == sqlite3.SQLITE_DONE:
                rc13_disk_budget(destination.parent, remaining * page_size + other_bytes, reserve)
                print(f'SQLite 備份進度 {total - remaining}/{total} 頁', file=sys.stderr, flush=True)
                next_update = now + 1

        with closing(sqlite3.connect(destination, timeout=.2)) as backup:
            backup.execute('PRAGMA synchronous=FULL')
            current.backup(backup, pages=256, progress=progress, sleep=.05)
            if backup.execute('PRAGMA journal_mode=DELETE').fetchone()[0] != 'delete':
                raise ValueError('備份無法轉成獨立 SQLite 檔案。')
    with destination.open('rb') as copied:
        os.fsync(copied.fileno())
    return captured_utc


def rc13_database_summary(path, deadline, model_id=None):
    rc13_database_header(path, standalone=True)
    for suffix in ('-wal', '-shm', '-journal'):
        sidecar = path.with_name(path.name + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            raise ValueError(f'備份必須是獨立 SQLite 檔，發現 {sidecar.name}。')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as conn:
        conn.execute('PRAGMA trusted_schema=OFF')
        conn.set_progress_handler(lambda: time.monotonic() >= deadline, 10000)
        checks = {}
        for check in ('quick_check', 'integrity_check'):
            results = [row[0] for row in conn.execute(f'PRAGMA {check}')]
            if results != ['ok']:
                raise ValueError(f'SQLite {check} 失敗：{results[:3]}')
            checks[check] = 'ok'
        schema = [list(row) for row in conn.execute(
            'SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name')]
        counts = {}
        key_digests = {}
        for kind, name, _, _ in schema:
            if kind != 'table':
                continue
            rc13_check_time(deadline)
            table = '"' + name.replace('"', '""') + '"'
            counts[name] = conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
            columns = RC13_KEY_COLUMNS.get(name)
            if columns:
                digest = hashlib.sha256()
                for row in conn.execute(f'SELECT {columns} FROM {table} ORDER BY {columns}'):
                    rc13_check_time(deadline)
                    digest.update(registry_json(row) + b'\n')
                key_digests[name] = digest.hexdigest()
        model = None
        if model_id is not None:
            row = (conn.execute('SELECT code_sha,result_sha FROM model_validation_runs WHERE id=?',
                                (model_id,)).fetchone() if 'model_validation_runs' in counts else None)
            if row is None:
                raise ValueError(f'備份中找不到指定驗收模型：{model_id}')
            model = {'id': model_id, 'code_sha': row[0], 'result_sha': row[1]}
        return {'checks': checks, 'schema': schema, 'rows': counts, 'key_sha256': key_digests,
                'page_count': conn.execute('PRAGMA page_count').fetchone()[0],
                'page_size': conn.execute('PRAGMA page_size').fetchone()[0],
                'user_version': conn.execute('PRAGMA user_version').fetchone()[0],
                'application_id': conn.execute('PRAGMA application_id').fetchone()[0], 'model': model}


def rc13_safe_directory(path):
    if path.is_symlink() or not path.is_dir():
        raise ValueError(f'須為一般目錄（不接受連結）：{path}')


def rc13_verify(path, deadline, expected=None, *, staged=False):
    rc13_safe_directory(path)
    if path.name.startswith(RC13_PARTIAL) and not staged:
        raise ValueError('這是未發布的 RC13 暫存目錄。')
    manifest_path, seal_path = path / 'manifest.json', path / 'manifest.sha256'
    if rc13_regular(manifest_path).st_size > 16 * 1024 * 1024 or rc13_regular(seal_path).st_size != 65:
        raise ValueError('manifest 或 SHA-256 檔案大小異常。')
    payload = manifest_path.read_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    if seal_path.read_bytes() != (digest + '\n').encode('ascii') or (expected and digest != expected):
        raise ValueError('manifest SHA-256 不符。')
    manifest = json.loads(payload)
    if not isinstance(manifest, dict) or manifest.get('protocol') != RC13_PROTOCOL:
        raise ValueError('不支援的 RC13 manifest 協定。')
    if registry_json(manifest) + b'\n' != payload:
        raise ValueError('manifest 格式異常。')
    if (manifest['kind'] not in ('backup', 'model_inputs')
            or not isinstance(manifest['runtime']['python'], str)
            or not isinstance(manifest['runtime']['sqlite'], str)
            or not re.fullmatch(r'[0-9a-f]{64}', manifest['producer_code_sha256'])
            or datetime.fromisoformat(manifest['captured_utc']).utcoffset() != timedelta(0)):
        raise ValueError('manifest 版本或擷取時間異常。')
    files = manifest['files']
    if not isinstance(files, dict) or not {RC13_DB, 'app.py'} <= files.keys():
        raise ValueError('manifest 缺少 SQLite 或 app.py。')
    reports = set(files) - {RC13_DB, 'app.py'}
    if any(not re.fullmatch(r'reports/[0-9a-f]{64}', name) for name in reports):
        raise ValueError('manifest 報告路徑異常。')
    expected_entries = {RC13_DB, 'app.py', 'manifest.json', 'manifest.sha256'}
    if reports:
        expected_entries.add('reports')
        rc13_safe_directory(path / 'reports')
        if {p.name for p in (path / 'reports').iterdir()} != {Path(name).name for name in reports}:
            raise ValueError('報告目錄內容與 manifest 不符。')
    if {p.name for p in path.iterdir()} != expected_entries:
        raise ValueError('備份目錄內容與 manifest 不符。')
    for name, entry in files.items():
        actual = rc13_fingerprint(path / name, deadline)
        if actual != {'sha256': entry['sha256'], 'bytes': entry['bytes']} or (name in reports and Path(name).name != actual['sha256']):
            raise ValueError(f'檔案大小或 SHA-256 不符：{name}')
    claimed = manifest['database']
    model = claimed['model']
    summary = rc13_database_summary(path / RC13_DB, deadline, model['id'] if model else None)
    if summary != claimed or (model and model['code_sha'] != files['app.py']['sha256']):
        raise ValueError('SQLite 結構、統計或指定模型的程式版本與 manifest 不符。')
    return manifest, digest


def rc13_snapshot_objects(stage, objects, files, deadline):
    for name, details in files.items():
        path = stage / name
        obj = objects / details['sha256']
        path.chmod(0o400)
        try:
            os.link(path, obj)
        except FileExistsError:
            if (rc13_regular(obj).st_mode & 0o222
                    or rc13_fingerprint(obj, deadline) != {key: details[key] for key in ('sha256', 'bytes')}):
                raise ValueError(f'既存快照物件內容毀損：{obj}')
            path.unlink()
            os.link(obj, path)
    rc13_sync_dir(objects)


def rc13_preserve(source, code, destination, reports, model_id, reserve, deadline, *, snapshot=False):
    source, code = source.absolute(), code.absolute()
    rc13_database_header(source)
    other_bytes = rc13_regular(code).st_size + sum(rc13_regular(p).st_size for p in reports)
    if snapshot:
        if destination.resolve() == source.parent.resolve():
            raise ValueError('快照庫必須位於獨立目錄。')
        destination.mkdir(mode=0o700, exist_ok=True)
        rc13_safe_directory(destination)
        objects, snapshots = destination / 'objects', destination / 'snapshots'
        for directory in (objects, snapshots):
            directory.mkdir(mode=0o700, exist_ok=True)
            rc13_safe_directory(directory)
        rc13_sync_dir(destination)
        rc13_sync_dir(destination.parent)
    else:
        rc13_new_destination(destination)
    with rc13_stage(snapshots if snapshot else destination.parent) as stage:
        captured_utc = rc13_copy_database(source, stage / RC13_DB, other_bytes, reserve, deadline)
        files = {RC13_DB: rc13_fingerprint(stage / RC13_DB, deadline),
                 'app.py': rc13_fingerprint(code, deadline, stage / 'app.py')}
        if reports:
            reports_dir = stage / 'reports'
            reports_dir.mkdir()
            for number, report in enumerate(reports):
                pending = reports_dir / f'.report-{number}'
                entry = rc13_fingerprint(report, deadline, pending)
                name = 'reports/' + entry['sha256']
                if name in files:
                    pending.unlink()
                    files[name]['names'].append(report.name)
                else:
                    pending.rename(stage / name)
                    files[name] = {**entry, 'names': [report.name]}
        summary = rc13_database_summary(stage / RC13_DB, deadline, model_id)
        if code == Path(__file__).resolve() and files['app.py']['sha256'] != RC4_CODE_SHA:
            raise ValueError('執行中的 app.py 已變更，請重新執行備份。')
        if summary['model'] and summary['model']['code_sha'] != files['app.py']['sha256']:
            raise ValueError('指定模型的程式 SHA-256 不符，請用 --rc13-code 指定當時的完整程式。')
        try:
            eccodes_version = metadata.version('eccodes')
        except metadata.PackageNotFoundError:
            eccodes_version = None
        manifest = {'protocol': RC13_PROTOCOL, 'kind': 'model_inputs' if snapshot else 'backup',
                    'captured_utc': captured_utc, 'source': {'database': str(source), 'code': str(code)},
                    'runtime': {'python': sys.version, 'sqlite': sqlite3.sqlite_version, 'eccodes': eccodes_version},
                    'producer_code_sha256': RC4_CODE_SHA, 'files': files, 'database': summary}
        payload = registry_json(manifest) + b'\n'
        digest = hashlib.sha256(payload).hexdigest()
        rc13_sync_write(stage / 'manifest.json', payload)
        rc13_sync_write(stage / 'manifest.sha256', (digest + '\n').encode('ascii'))
        if snapshot:
            destination = snapshots / digest
            rc13_snapshot_objects(stage, objects, files, deadline)
            for name in ('manifest.json', 'manifest.sha256'):
                (stage / name).chmod(0o400)
        if reports:
            rc13_sync_dir(stage / 'reports')
        rc13_disk_budget(stage, 0, reserve)
        rc13_verify(stage, deadline, digest, staged=True)
        rc13_publish(stage, destination, deadline)
    return destination, digest


def rc13_restore(source, destination, reserve, deadline, expected):
    rc13_new_destination(destination)
    manifest, digest = rc13_verify(source, deadline, expected)
    names = [*manifest['files'], 'manifest.json', 'manifest.sha256']
    rc13_disk_budget(destination.parent, sum(rc13_regular(source / name).st_size for name in names), reserve)
    with rc13_stage(destination.parent) as stage:
        if (source / 'reports').is_dir():
            (stage / 'reports').mkdir()
        for name in names:
            rc13_fingerprint(source / name, deadline, stage / name)
        if (stage / 'reports').is_dir():
            rc13_sync_dir(stage / 'reports')
        rc13_disk_budget(stage, 0, reserve)
        rc13_verify(stage, deadline, digest, staged=True)
        rc13_publish(stage, destination, deadline)
    return destination, digest


def rc13_cli(argv):
    parser = argparse.ArgumentParser(description='RC13 SQLite 備份、模型輸入版本保全與災難復原', allow_abbrev=False)
    parser.add_argument('--rc13-help', action='help')
    operations = parser.add_mutually_exclusive_group(required=True)
    operations.add_argument('--rc13-backup', type=Path, metavar='NEW_DIR')
    operations.add_argument('--rc13-snapshot', type=Path, metavar='STORE')
    operations.add_argument('--rc13-verify', type=Path, metavar='BACKUP')
    operations.add_argument('--rc13-restore', type=Path, metavar='BACKUP')
    parser.add_argument('--rc13-restore-to', type=Path, metavar='NEW_DIR')
    parser.add_argument('--rc13-db', type=Path, help='備份來源 DB，預設為本程式同目錄')
    parser.add_argument('--rc13-code', type=Path, help='需一併保全的同版 app.py，預設為本程式')
    parser.add_argument('--rc13-report', type=Path, action='append', default=[], help='一併封存的模型報告，可重複指定')
    parser.add_argument('--rc13-model-id', help='核對指定永久驗收紀錄與 app.py 雜湊')
    parser.add_argument('--rc13-expect-sha', help='與獨立保管的 manifest SHA-256 核對')
    parser.add_argument('--rc13-min-free-mib', type=int, default=64, help='寫入磁碟後保留最低空間，預設 64 MiB')
    parser.add_argument('--rc13-timeout', type=float, default=300, help='作業時限秒數，預設 300')
    args = parser.parse_args(argv)
    preserve = args.rc13_backup is not None or args.rc13_snapshot is not None
    if bool(args.rc13_restore) != bool(args.rc13_restore_to):
        parser.error('還原須同時指定 --rc13-restore 與 --rc13-restore-to。')
    if not preserve and (args.rc13_db or args.rc13_code or args.rc13_report or args.rc13_model_id is not None):
        parser.error('來源 DB、程式、報告及模型 ID 只適用於備份與快照。')
    if args.rc13_expect_sha is not None and (preserve or not re.fullmatch(r'[0-9a-f]{64}', args.rc13_expect_sha)):
        parser.error('--rc13-expect-sha 只適用於驗證與還原，須為 64 位小寫十六進位。')
    if args.rc13_min_free_mib < 0 or not math.isfinite(args.rc13_timeout) or args.rc13_timeout <= 0:
        parser.error('磁碟預留須非負，作業時限須為正數。')
    deadline = time.monotonic() + args.rc13_timeout
    reserve = args.rc13_min_free_mib * 1024 * 1024
    try:
        if preserve:
            target = (args.rc13_backup or args.rc13_snapshot).absolute()
            path, digest = rc13_preserve(args.rc13_db or DB_PATH, args.rc13_code or Path(__file__).resolve(),
                                         target, args.rc13_report, args.rc13_model_id, reserve, deadline,
                                         snapshot=args.rc13_snapshot is not None)
            operation = 'snapshot' if args.rc13_snapshot else 'backup'
        elif args.rc13_restore:
            path, digest = rc13_restore(args.rc13_restore.absolute(), args.rc13_restore_to.absolute(),
                                        reserve, deadline, args.rc13_expect_sha)
            operation = 'restore'
        else:
            path = args.rc13_verify.absolute()
            _, digest = rc13_verify(path, deadline, args.rc13_expect_sha)
            operation = 'verify'
        print(json.dumps({'status': 'ok', 'operation': operation, 'path': str(path),
                          'manifest_sha256': digest}, ensure_ascii=False))
        return 0
    except KeyboardInterrupt:
        print('RC13 操作已取消。', file=sys.stderr)
        return 130
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        print(f'RC13 失敗：{type(exc).__name__}: {exc}', file=sys.stderr)
        return 1


def main():
    if any(arg.startswith('--rc13-') for arg in sys.argv[1:]):
        raise SystemExit(rc13_cli(sys.argv[1:]))
    parser = argparse.ArgumentParser(description='Air Quality Monitor local web server',
                                     epilog='RC13 備份、快照與還原：--rc13-help')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--resource-monitor',action='store_true',help='啟用每分鐘資源取樣、有限工作重啟及 API 延遲診斷')
    parser.add_argument('--resource-status',action='store_true',help='獨立唯讀磁碟狀態；伺服器記憶體請查 /api/resources/status')
    parser.add_argument('--min-free-mib',type=int,default=0,help='可用磁碟低於此 MiB 暫停背景封存及前瞻評分；0 停用')
    parser.add_argument('--max-archive-mib',type=int,default=0,help='SQLite 及 sidecar 達此 MiB 暫停背景寫入；0 停用')
    parser.add_argument('--wal-checkpoint-mib',type=int,default=0,help='WAL 達此 MiB 每五分鐘最多嘗試一次 PASSIVE checkpoint；0 停用')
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
    resource_options=(args.min_free_mib,args.max_archive_mib,args.wal_checkpoint_mib)
    if any(n<0 for n in resource_options):parser.error('資源門檻須為非負整數。')
    if any(resource_options) and not args.resource_monitor:parser.error('資源門檻須搭配 --resource-monitor。')
    if (args.resource_monitor or args.resource_status) and (cli or args.automation_status):parser.error('資源監控／查詢不可與獨立 CLI 併用。')
    if args.resource_status:
        if auto_enabled or args.dev or args.weather_archive or args.resource_monitor:parser.error('資源狀態查詢須獨立執行。')
        try:print(json.dumps(rc12_status(standalone=True),ensure_ascii=False,indent=2))
        except OSError as exc:parser.error(str(exc))
        return
    if (auto_enabled or args.automation_status) and cli:parser.error('自動排程／狀態與獨立 CLI 不可併用。')
    if args.automation_status:
        if auto_enabled or args.dev or args.weather_archive:parser.error('狀態查詢須獨立執行。')
        print(json.dumps(rc11_status(),ensure_ascii=False,indent=2));return
    if (args.regional_auto_noncommercial or args.regional_auto_spacing!=.5 or args.regional_auto_sources!='cams,geos,gfs,ifs') and not args.regional_auto_bbox:parser.error('須指定 --regional-auto-bbox。')
    if args.forecast_auto_stride!=60 and not args.forecast_auto:parser.error('須指定 --forecast-auto。')
    try:auto_config=rc11_config(args.regional_auto_bbox,args.regional_auto_spacing,args.regional_auto_sources,args.regional_auto_noncommercial) if args.regional_auto_bbox else None
    except ValueError as exc:parser.error(str(exc))
    if args.register_fusion_model:
        if not all((args.register_pm25_report,args.register_wind_report,args.register_confirm)) or any((args.dev,args.weather_archive,args.weather_export,args.weather_start,args.weather_end,args.environment_template,args.environment_manifest,args.environment_output,args.environment_import,args.fusion_transport_start,args.fusion_transport_model,args.release_audit_start,args.regional_output,args.regional_fusion_start)):
            parser.error('RC10 登錄須指定兩份來源報告及明確確認，且獨立執行。')
        try:print(json.dumps(rc10_register(args.register_fusion_model,args.register_pm25_report,args.register_wind_report),ensure_ascii=False,indent=2))
        except (ValueError,KeyError,TypeError,OSError,sqlite3.Error) as exc:parser.error(str(exc))
        return
    if args.register_pm25_report or args.register_wind_report or args.register_confirm:parser.error('登錄參數須搭配 --register-fusion-model。')
    if args.fusion_transport:
        if any((args.dev,args.weather_archive,args.weather_export,args.weather_start,args.weather_end,args.environment_template,args.environment_manifest,args.environment_output,args.environment_import,args.regional_output,args.release_audit_start,args.release_audit_end,args.release_audit_db,args.release_audit_output,args.release_audit_pm25_report,args.release_audit_wind_report,args.release_audit_model,args.regional_fusion_start,args.regional_fusion_end,args.regional_fusion_retrospective)):
            parser.error('RC9 為獨立唯讀 CLI，不與其他作業併用。')
        try:raise SystemExit(rc9_cli(args))
        except (ValueError,KeyError,TypeError,OSError,sqlite3.Error) as exc:parser.error(str(exc))
    if any(getattr(args,k) is not None for k in ('fusion_transport_pm25_report','fusion_transport_wind_report','fusion_transport_model','fusion_transport_start','fusion_transport_end','fusion_transport_db','fusion_transport_output','fusion_transport_lat','fusion_transport_lon')):
        parser.error('RC9 專用參數須搭配 --fusion-transport。')
    if args.release_audit:
        if args.dev or args.weather_archive or args.environment_template or args.environment_manifest or args.environment_output or args.environment_import or args.weather_export or args.weather_start or args.weather_end or args.regional_output or args.regional_fusion_start or args.regional_fusion_end:
            parser.error('RC8 驗收為獨立唯讀 CLI，不與其他作業併用。')
        try:raise SystemExit(release_audit_cli(args))
        except (ValueError,KeyError,TypeError,OSError,sqlite3.Error) as exc:parser.error(str(exc))
    if any((args.release_audit_start,args.release_audit_end,args.release_audit_db,args.release_audit_output,args.release_audit_pm25_report,args.release_audit_wind_report,args.release_audit_model)):
        parser.error('RC8 驗收專用參數須搭配 --release-audit。')
    if args.regional_fetch or args.regional_status or args.regional_compare or args.regional_redecode or args.regional_fusion:
        if args.dev or args.weather_archive or args.environment_template or args.environment_manifest or args.environment_output or args.environment_import or args.weather_export or args.weather_start or args.weather_end:
            parser.error('區域資料工具為獨立 CLI，不與伺服器、氣象封存或環境轉換同時啟動。')
        try:raise SystemExit(regional_cli(args))
        except (ValueError,KeyError,TypeError,OSError,sqlite3.Error) as exc:parser.error(str(exc))
    if args.regional_fusion_start or args.regional_fusion_end or args.regional_fusion_allow_unknown_run or args.regional_fusion_retrospective:
        parser.error('融合專用參數須搭配 --regional-fusion。')
    if args.weather_export or args.weather_start or args.weather_end:
        if not all((args.weather_export,args.weather_start,args.weather_end,args.environment_output)) or args.environment_template or args.environment_manifest or args.weather_archive:
            parser.error('氣象匯出須指定 --weather-export、--weather-start、--weather-end、--environment-output；不可與其他轉換或封存併用。')
        try:print(json.dumps(weather_live_export(args.weather_export,args.weather_start,args.weather_end,args.environment_output,args.environment_import),ensure_ascii=False,indent=2))
        except (ValueError,KeyError,TypeError,OSError,sqlite3.Error) as exc:parser.error(str(exc))
        return
    if args.environment_template or args.environment_manifest or args.environment_output or args.environment_import:
        try: env_converter_cli(args)
        except (ValueError,KeyError,TypeError,OSError,UnicodeError,csv.Error,sqlite3.Error) as exc: parser.error(str(exc))
        return
    if args.interval < 60 or args.retry < 10:
        parser.error('interval 至少 60 秒；retry 至少 10 秒。')
    if not 1 <= args.port <= 65535:
        parser.error('port 必須介於 1 至 65535。')
    if args.dev and not DEV_CHILD:
        dev_supervisor(args)
        return
    with LOCK:
        AUTO.update(interval=args.interval, retry=args.retry)
    init_history()
    init_wind()
    init_model_registry()
    if args.weather_archive:
        init_weather_archive()
        with WEATHER_LOCK:WEATHER_STATUS['enabled']=True
    if auto_config:
        init_regional_archive();init_rc11_jobs()
    with RC11_LOCK:
        RC11_STATE.update(regional_enabled=bool(auto_config),forecast_enabled=args.forecast_auto)
        if auto_config:RC11_STATE['regional']['config']=auto_config
        if args.forecast_auto:RC11_STATE['forecast']['stride_minutes']=args.forecast_auto_stride
    RC12_CONFIG.update(enabled=args.resource_monitor,min_free_mib=args.min_free_mib,max_archive_mib=args.max_archive_mib,wal_checkpoint_mib=args.wal_checkpoint_mib)
    if args.resource_monitor:RC12_STATE['started']=int(time.time())
    stop = threading.Event()
    with ThreadingHTTPServer((HOST, args.port), Handler) as server:
        print(f'Air Quality Monitor: http://{HOST}:{server.server_port}', flush=True)
        print('按 Ctrl+C 停止伺服器。', flush=True)
        print(f'臺中市備用即時來源：每 {args.interval} 秒，失敗後 {args.retry} 秒重試。', flush=True)
        print('WoT 全臺歷史：自動封存最近 30 天，不受頁籤影響；優先最近 72 小時，再補 7 天及 30 天。每區塊至少間隔 2 秒。',flush=True)
        if args.resource_monitor:rc12_start_worker(stop,'resource-monitor',rc12_monitor_worker)
        worker=rc12_start_worker(stop,'city',collector,args.interval,args.retry)
        history_thread=rc12_start_worker(stop,'history',history_worker)
        rc12_start_worker(stop,'wind',wind_worker)
        if args.weather_archive:
            rc12_start_worker(stop,'weather',weather_live_worker)
            print('CWA 逐時氣象封存：每 10 分鐘；不在 Chrome 預載。',flush=True)
        if auto_config:
            rc12_start_worker(stop,'regional',rc11_regional_worker,auto_config)
            print('RC11 區域自動封存已啟用：單一工作執行緒，不在 Chrome 預載。',flush=True)
        if args.forecast_auto:
            rc12_start_worker(stop,'forecast',rc11_forecast_worker,args.forecast_auto_stride)
            print('RC11 前瞻排程已啟用：僅已部署候選，無自動部署。',flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print('\n已停止。')
        finally:
            stop.set()
            HISTORY_WAKE.set()
            WIND_WAKE.set()


if __name__ == '__main__':
    main()
