"""Persistence for wind observations and archive retries."""

import gzip
import json
from contextlib import closing

from ...adapters.sqlite.database import db
from ...domain.observations import wind_mask
from ...domain.time_slots import HOUR, WIND_STEP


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


def wind_retry(conn,hour,error,now):
    row=conn.execute('SELECT attempts FROM wind_retry WHERE hour=?',(hour,)).fetchone()
    attempts=(row[0] if row else 0)+1
    delay=min(21600,60*2**min(attempts-1,9))
    conn.execute('INSERT INTO wind_retry VALUES(?,?,?,?) ON CONFLICT(hour) DO UPDATE SET attempts=excluded.attempts,retry_at=excluded.retry_at,error=excluded.error',
                 (hour,attempts,int(now)+delay,str(error)[:1000]))


class WindArchive:
    def __init__(self, connect):
        self.connect = connect

    def save_catalog(self, parsed, now):
        with closing(self.connect()) as conn, conn:
            conn.executemany('INSERT INTO wind_catalog VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data,seen=excluded.seen',
                [(i,json.dumps(r,ensure_ascii=False),now) for i,r in parsed.items()])
            conn.execute("INSERT INTO wind_settings VALUES('catalog_fetched',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(now,))

    def save_hour(self, hour, raw, samples, fetched):
        with closing(self.connect()) as conn, conn:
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
        return len(samples), mask

    def job_inputs(self, endhour):
        with closing(self.connect()) as conn:
            floor=conn.execute("SELECT value FROM history_settings WHERE key='floor'").fetchone()[0]
            rows={h:(f,s) for h,f,s in conn.execute('SELECT hour,fetched,sealed FROM wind_hours WHERE hour BETWEEN ? AND ?',(floor,endhour))}
            retries=dict(conn.execute('SELECT hour,retry_at FROM wind_retry WHERE hour BETWEEN ? AND ?',(floor,endhour)))
        return floor, rows, retries

    def catalog_fetched(self):
        with closing(self.connect()) as conn:
            row=conn.execute("SELECT value FROM wind_settings WHERE key='catalog_fetched'").fetchone()
        return row[0] if row else None

    def read_snapshot(self, hour):
        rows, catalog, counts, retry, catalog_fetched = self.read_snapshots(hour, hour)
        return rows.get(hour), catalog, counts, retry, catalog_fetched

    def read_snapshots(self, start, end):
        with closing(self.connect()) as conn:
            conn.execute('BEGIN')
            rows = {h: (samples, fetched, mask) for h, samples, fetched, mask in conn.execute(
                'SELECT hour,samples,fetched,mask FROM wind_hours WHERE hour BETWEEN ? AND ?', (start, end))}
            catalog={i:json.loads(r) for i,r in conn.execute('SELECT id,data FROM wind_catalog')}
            counts=conn.execute('SELECT COUNT(*),COALESCE(SUM(sealed),0) FROM wind_hours').fetchone()
            retry=conn.execute('SELECT COUNT(*) FROM wind_retry').fetchone()[0]
            catalog_fetched=conn.execute("SELECT value FROM wind_settings WHERE key='catalog_fetched'").fetchone()
        return rows, catalog, counts, retry, catalog_fetched

    def retry(self, hour, message, now):
        with closing(self.connect()) as conn, conn:
            wind_retry(conn, hour, message, now)

    def versions(self, start, end):
        with closing(self.connect()) as conn:
            wind_versions = conn.execute('SELECT hour,fetched,mask FROM wind_hours WHERE hour BETWEEN ? AND ?', (start,end)).fetchall()
            wind_catalog_version = conn.execute("SELECT value FROM wind_settings WHERE key='catalog_fetched'").fetchone()
        return wind_versions, wind_catalog_version
