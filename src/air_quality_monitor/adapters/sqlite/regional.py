"""Persistence for raw regional receipts, samples and attempts."""

import gzip
import hashlib
import json
from contextlib import closing

from ...adapters.sqlite.database import db
from ...domain.environment import env_num, env_time
from ...domain.regional import REGIONAL_MAX_ROWS, REGIONAL_SOURCES
from ...serialization import registry_json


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


def regional_status():
    init_regional_archive();out={}
    with closing(db()) as c:
        for source,meta in REGIONAL_SOURCES.items():
            batches,rows,missing,first,last=c.execute('SELECT COUNT(*),COALESCE(SUM(rows),0),COALESCE(SUM(missing),0),MIN(received),MAX(received) FROM regional_batches WHERE source=?',(source,)).fetchone()
            a=c.execute('SELECT finished,status,message,id FROM regional_attempts WHERE source=? ORDER BY finished DESC,rowid DESC LIMIT 1',(source,)).fetchone()
            out[source]=dict(**meta,batches=batches,rows=rows,missing=missing,first=first,last=last,receipts=c.execute('SELECT COUNT(*) FROM regional_receipts WHERE source=?',(source,)).fetchone()[0],last_attempt=dict(finished=a[0],status=a[1],message=a[2],id=a[3]) if a else None)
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


def save_receipt(ident, source, url, received, digest, kind, status, range_header, raw):
    with closing(db()) as c,c:
        c.execute('INSERT OR IGNORE INTO regional_raw VALUES (?,?,?)',(digest,gzip.compress(raw),len(raw)))
        c.execute('INSERT INTO regional_receipts VALUES (?,?,?,?,?,?,?,?)',(ident,source,url,received,digest,kind,status,range_header))


def save_attempt(ident, source, started, finished, status, message, ids, result, config):
    with closing(db()) as c,c:
        c.execute('INSERT INTO regional_attempts VALUES (?,?,?,?,?,?,?,?,?)',(ident,source,started,finished,status,message,registry_json(ids).decode(),result['batch_id'] if result else None,registry_json(config).decode()))


def decode_inputs(attempt_id):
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
    return source, config, ids, stored, receipts


class RegionalArchive:
    initialize = staticmethod(init_regional_archive)
    save_batch = staticmethod(regional_batch)
    save_receipt = staticmethod(save_receipt)
    save_attempt = staticmethod(save_attempt)
    decode_inputs = staticmethod(decode_inputs)


def comparison_rows(conn, source, t, cut, bounds, tolerance):
    # newest received eligible batch with valid time in tolerance; exclude
    # unknown run identity for strict historical as-of use.
    q='''SELECT b.id,b.run,b.received FROM regional_batches b WHERE b.source=? AND EXISTS(SELECT 1 FROM regional_samples s WHERE s.batch_id=b.id AND s.valid BETWEEN ? AND ? AND s.lat BETWEEN ? AND ? AND s.lon BETWEEN ? AND ? AND (s.pm25 IS NOT NULL OR s.u IS NOT NULL))'''
    params=[source,t-tolerance,t+tolerance,*bounds]
    if cut is not None:q+=' AND b.run IS NOT NULL AND b.run<=? AND b.received<=?';params.extend((cut,cut))
    row=conn.execute(q+' ORDER BY b.received DESC,b.id LIMIT 1',params).fetchone()
    if not row:
        return [], {'reason':'沒有符合時間與可用性條件的批次'}
    bid,run,received=row;times=conn.execute('SELECT DISTINCT valid FROM regional_samples WHERE batch_id=? AND valid BETWEEN ? AND ? AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ? AND (pm25 IS NOT NULL OR u IS NOT NULL) ORDER BY ABS(valid-?),valid',(bid,t-tolerance,t+tolerance,*bounds,t)).fetchall();vt=times[0][0]
    rows=[r for r in conn.execute('SELECT valid,lat,lon,pm25,u,v FROM regional_samples WHERE batch_id=? AND valid=? AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?',(bid,vt,*bounds)) if r[3] is not None or r[4] is not None]
    return rows, dict(batch_id=bid,run=run,received=received,valid=vt)
