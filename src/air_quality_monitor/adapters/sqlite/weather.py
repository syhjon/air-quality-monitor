"""Persistence for CWA weather observations and raw payloads."""

import gzip
import hashlib
import json
from contextlib import closing
from datetime import datetime

from ...adapters.sources.cwa import weather_live_parse
from ...adapters.sqlite.database import db
from ...domain.geo import distance_m
from ...domain.time_slots import TAIPEI
from ...settings import MAX_BYTES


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


def weather_live_store(raw,fetched):
    if not isinstance(raw,bytes) or not 0<len(raw)<=MAX_BYTES:raise ValueError('氣象原始回應容量異常。')
    rows,skipped=weather_live_parse(json.loads(raw.decode('utf-8-sig')),fetched)
    digest=hashlib.sha256(raw).hexdigest();init_weather_archive()
    with closing(db()) as c,c:
        c.execute('INSERT OR IGNORE INTO weather_live_payloads VALUES (?,?,?)',(digest,fetched,gzip.compress(raw)))
        cur=c.executemany('INSERT OR IGNORE INTO weather_live_observations VALUES (?,?,?,?,?,?,?,?,?)',[(*r,digest) for r in rows])
        return dict(valid=len(rows),skipped=skipped,inserted=cur.rowcount,sha256=digest)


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


def statistics():
    with closing(db()) as c:
        n, first, last = c.execute(
            'SELECT COUNT(*),MIN(observed),MAX(observed) FROM weather_live_observations'
        ).fetchone()
        count = c.execute('SELECT COUNT(*) FROM weather_live_payloads').fetchone()[0]
    return dict(observations=n, first=first, last=last, payloads=count)
