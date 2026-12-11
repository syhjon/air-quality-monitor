"""Consistent SQLite replay snapshots and exact input receipts."""

import gzip
import hashlib
import json
from collections import OrderedDict
from contextlib import closing, contextmanager, nullcontext

from ...aq_forecast import WindGrid, grid_time
from ...domain.environment import validate_environment_data
from ...domain.observations import fixed_region_snapshot
from ...domain.time_slots import WIND_STEP, hour_of
from .database import db
from .regional import comparison_rows, fusion_source_rows


class ReleaseArchive:
    """One SQLite read snapshot, small decoded LRU, exact compressed-input hashes."""
    def __init__(self,conn):
        self.conn=conn;self.cache=OrderedDict();self.manifest={}
        self.catalog=self.read_catalog('wot_catalog');self.wind_catalog=self.read_catalog('wind_catalog')

    def read_catalog(self,table):
        rows=list(self.conn.execute('SELECT id,data FROM '+table+' ORDER BY id'))
        self.manifest[table]=hashlib.sha256(json.dumps(rows,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
        return {ident:json.loads(data) for ident,data in rows}

    def regional_rows(self, source, valid, cut, bounds, tolerance, allow_unknown):
        return fusion_source_rows(self.conn, source, valid, cut, bounds, tolerance, allow_unknown)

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
        block = self.block('pm', hour_of(slot))
        return fixed_region_snapshot(slot, lat, lon, radius, self.catalog, all_points, block)

    def wind(self,slot):
        hour=hour_of(slot);index=(slot-hour)//WIND_STEP;block=self.block('wind',hour);points=[]
        if block and block[1]&(1<<index):
            for ident,values in block[0].items():
                v=values[index];station=self.wind_catalog.get(ident)
                if v is None or not station:continue
                speed,direction=v
                points.append({'id':ident,'name':station['id'],'lat':station['lat'],'lon':station['lon'],'speed':speed,'direction':direction,'calm':speed<.3})
        return {'slot':slot,'wind_slot':hour+index*WIND_STEP,'available':bool(points),'points':points}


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


@contextmanager
def open_archive(audit_conn=None, *, unified=False):
    archive = UnifiedArchive if unified else ReleaseArchive
    if audit_conn is not None:
        yield archive(audit_conn)
        return
    with closing(db()) as conn:
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        yield archive(conn)
        conn.rollback()


class RegionalSnapshot:
    def __init__(self, connection):
        self.connection = connection

    def observations(self):
        return ReleaseArchive(self.connection)

    def comparison_rows(self, source, valid, cut, bounds, tolerance):
        return comparison_rows(self.connection, source, valid, cut, bounds, tolerance)

    def regional_rows(self, source, valid, cut, bounds, tolerance, allow_unknown):
        return fusion_source_rows(self.connection, source, valid, cut, bounds, tolerance, allow_unknown)


@contextmanager
def regional_snapshot(audit_conn=None, *, query_only=False):
    with (closing(db()) if audit_conn is None else nullcontext(audit_conn)) as conn:
        if audit_conn is None:
            if query_only:
                conn.execute('PRAGMA query_only=ON')
            conn.execute('BEGIN')
        yield RegionalSnapshot(conn)
