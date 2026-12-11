"""Persistence for particulate observations and archive retries."""

import gzip
import json
import threading
from collections import OrderedDict
from contextlib import closing

from ...adapters.sqlite.database import db
from ...domain.time_slots import HOUR, STEP

HOUR_CACHE = OrderedDict()


HOUR_CACHE_LOCK = threading.Lock()


def record_retry(conn,hour,error,now):
    row=conn.execute('SELECT attempts FROM history_retry WHERE hour=?',(hour,)).fetchone()
    attempts=(row[0] if row else 0)+1
    delay=min(21600,60*2**min(attempts-1,9))
    conn.execute('INSERT INTO history_retry VALUES(?,?,?,?) ON CONFLICT(hour) DO UPDATE SET attempts=excluded.attempts,retry_at=excluded.retry_at,error=excluded.error',(hour,attempts,int(now)+delay,str(error)[:1000]))


def local_hour(hour):
    row = archive_hour(hour)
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


def forecast_versions(hour):
    with closing(db()) as conn:
        pm = conn.execute('SELECT payload,fetched,mask FROM history_hours WHERE hour=?', (hour,)).fetchone()
        wind = conn.execute('SELECT samples,fetched,mask FROM wind_hours WHERE hour=?', (hour,)).fetchone()
        wc = conn.execute("SELECT value FROM wind_settings WHERE key='catalog_fetched'").fetchone()
    return pm, wind, wc


class HistoryArchive:
    """PM2.5 storage and the transaction boundaries for the acquisition worker."""

    def __init__(self, connect):
        self.connect = connect

    def initialize(self):
        with closing(self.connect()) as conn, conn:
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
        return saved, count

    def save_range(self, start, end):
        with closing(self.connect()) as conn, conn:
            conn.execute("INSERT INTO history_settings(key,value) VALUES('floor',?) ON CONFLICT(key) DO UPDATE SET value=min(value,excluded.value)", (start,))
            conn.execute("INSERT INTO history_settings(key,value) VALUES('latest_requested',?) ON CONFLICT(key) DO UPDATE SET value=max(value,excluded.value)", (end,))

    def save_catalog(self, parsed, seen):
        with closing(self.connect()) as conn, conn:
            conn.executemany('INSERT INTO wot_catalog VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data,seen=excluded.seen',[(i,json.dumps(r,ensure_ascii=False),seen) for i,r in parsed.items()])
            conn.execute("INSERT INTO history_settings VALUES('catalog_fetched',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(seen,))

    def save_hour(self, hour, raw, fetched, mask, devices, sealed):
        with closing(self.connect()) as conn, conn:
            old=conn.execute('SELECT mask,sealed FROM history_hours WHERE hour=?',(hour,)).fetchone()
            # Never replace a cached hour with a response missing previously available time slots.
            if old and (old[0]&mask)!=old[0]:
                raise ValueError('新回應缺少已保存的時間位置，保留舊資料並重試。')
            conn.execute('INSERT INTO history_hours VALUES(?,?,?,?,?,?) ON CONFLICT(hour) DO UPDATE SET payload=excluded.payload,fetched=excluded.fetched,mask=excluded.mask,devices=excluded.devices,sealed=excluded.sealed',(hour,gzip.compress(raw,compresslevel=3),fetched,mask,devices,sealed))
            if sealed or hour+HOUR+STEP>fetched:
                conn.execute('DELETE FROM history_retry WHERE hour=?',(hour,))
            else:
                # A partial historical hour remains visible but is not considered fully backfilled.
                record_retry(conn,hour,'歷史小時缺少部分五分鐘位置',fetched)
        with HOUR_CACHE_LOCK: HOUR_CACHE.pop(hour,None)

    def job_inputs(self, endhour):
        with closing(self.connect()) as conn, conn:
            floor=conn.execute("SELECT value FROM history_settings WHERE key='floor'").fetchone()[0]
            rows={h:(f,s) for h,f,s in conn.execute('SELECT hour,fetched,sealed FROM history_hours WHERE hour BETWEEN ? AND ?',(floor,endhour))}
            retries=dict(conn.execute('SELECT hour,retry_at FROM history_retry WHERE hour BETWEEN ? AND ?',(floor,endhour)))
        return floor, rows, retries

    def catalog_fetched(self):
        with closing(self.connect()) as conn:
            r=conn.execute("SELECT value FROM history_settings WHERE key='catalog_fetched'").fetchone()
        return r[0] if r else None

    def retry(self, hour, message, now):
        with closing(self.connect()) as conn, conn:
            record_retry(conn, hour, message, now)


def archive_hour(hour):
    with closing(db()) as conn:
        return conn.execute('SELECT payload,fetched,mask FROM history_hours WHERE hour=?',
                            (hour,)).fetchone()


def coverage(endhour):
    with closing(db()) as conn:
        floor = conn.execute("SELECT value FROM history_settings WHERE key='floor'").fetchone()[0]
        records = list(conn.execute(
            'SELECT hour,mask,sealed,fetched FROM history_hours WHERE hour BETWEEN ? AND ? ORDER BY hour',
            (floor, endhour),
        ))
        failures = conn.execute(
            'SELECT COUNT(*) FROM history_retry WHERE hour BETWEEN ? AND ?', (floor, endhour)
        ).fetchone()[0]
    return floor, records, failures


def trend_blocks(start_hour, end_hour):
    with closing(db()) as conn:
        return {h: (f, p) for h, f, p in conn.execute(
            'SELECT hour,fetched,payload FROM history_hours WHERE hour BETWEEN ? AND ?',
            (start_hour, end_hour),
        )}
