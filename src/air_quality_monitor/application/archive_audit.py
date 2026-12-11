"""Audit historical observations and regional source completeness."""

import hashlib
import json
import time
from urllib.parse import urlsplit

from ..aq_forecast import wind_vector
from ..domain.environment import env_num
from ..domain.observations import (
    decode_item,
    inspect_hour,
    parse_wind_hour,
    split_slots,
    wind_mask,
)
from ..domain.regional import (
    REGIONAL_MAX_BYTES,
    REGIONAL_MAX_ROWS,
    REGIONAL_SOURCES,
)
from ..domain.time_slots import HOUR, STEP, WIND_STEP, hour_of, iso_slot
from ..serialization import rc8_unzip, registry_json
from ..settings import MAX_BYTES

RC8_MAX_BATCHES=1000  # per source in selected interval; never silently truncate


RC8_MIN_SLOT_COVERAGE=.8


def rc8_history_audit(reads,tables,start,end,kind):
    table,cat,step,slots=('history_hours','wot_catalog',STEP,12) if kind=='pm25' else ('wind_hours','wind_catalog',WIND_STEP,6)
    times=list(range((start+step-1)//step*step,end+1,step))
    result=dict(expected_slots=len(times),usable_slots=0,coverage=0.,catalog_size=0,blocks=0,missing_hours=0,invalid_blocks=0,errors=[],min_usable_devices=None,median_usable_devices=None,max_usable_devices=None,manifest_sha256=None,passed=False)
    if not {table,cat}<=tables:
        result['errors'].append('缺少 '+table+' 或 '+cat);return result
    catalog={};manifest={};catalog_rows=[];counts={t:0 for t in times}
    for ident,data in reads.catalog(cat):
        try:
            row=json.loads(data);env_num(row['lat'],-90,90);env_num(row['lon'],-180,180)
            catalog[ident]=row;catalog_rows.append((ident,data))
        except (ValueError,TypeError,KeyError):result['errors'].append('無效裝置清單項目 '+str(ident)[:80])
    result['catalog_size']=len(catalog)
    manifest['catalog_sha256']=hashlib.sha256(registry_json(catalog_rows)).hexdigest()
    for h in range(hour_of(start),hour_of(end)+1,HOUR):
        row=reads.hour(kind, h)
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


def rc8_source_audit(reads,tables,start,end,source, *, redecode, ifs_ranges):
    result=dict(batches=0,verified_batches=0,valid_samples=0,distinct_valid_times=0,last_attempt=None,errors=[],passed=False)
    required={'regional_raw','regional_receipts','regional_batches','regional_samples','regional_attempts'}
    if not required<=tables:result['errors'].append('缺少區域來源封存表。');return result
    a=reads.last_attempt(source)
    if a:result['last_attempt']=dict(id=a[0],finished=a[1],status=a[2])
    # Audit all relevant batches, not only the newest successful download.
    selected=reads.batches(source, start, end, RC8_MAX_BATCHES+1)
    if len(selected)>RC8_MAX_BATCHES:result['errors'].append('超過單來源 1000 批次驗收上限，請縮短期間。');return result
    result['batches']=len(selected);valid_times=set()
    if not selected:result['errors'].append('驗收期間沒有標準化資料批次。')
    for ident,run,received,meta,receipt_ids,expected_rows,expected_missing in selected:
        try:
            ids=json.loads(receipt_ids);metadata=json.loads(meta)
            if not isinstance(ids,list) or not ids or len(ids)>5 or len(set(ids))!=len(ids):raise ValueError('回應識別清單異常。')
            if not isinstance(metadata,dict) or metadata.get('unit')!=REGIONAL_SOURCES[source]['unit'] or metadata.get('product')!=REGIONAL_SOURCES[source]['product']:raise ValueError('產品或單位不符。')
            attempt=reads.successful_attempt(ident, source, receipt_ids)
            if not attempt:raise ValueError('缺少標準化成功的擷取紀錄。')
            config=json.loads(attempt[0]);raws=[];hashes=[];stamps=[];ranges=[]
            expected_host=urlsplit(REGIONAL_SOURCES[source]['url']).hostname
            for rid in ids:
                rec=reads.receipt(rid, source)
                if not rec:raise ValueError('原始回應缺漏。')
                url,stamp,digest,status,header,blob,size=rec
                parts=urlsplit(url)
                if parts.scheme!='https' or parts.hostname!=expected_host or not parts.path.startswith(urlsplit(REGIONAL_SOURCES[source]['url']).path):raise ValueError('來源網址非預期官方端點。')
                if (status!=206 if header else status!=200):raise ValueError('HTTP 狀態與 range 不符。')
                raw=rc8_unzip(blob,REGIONAL_MAX_BYTES)
                if not raw or len(raw)!=size or hashlib.sha256(raw).hexdigest()!=digest:raise ValueError('原始資料大小或雜湊不符。')
                raws.append(raw);hashes.append(digest);stamps.append(stamp);ranges.append(header)
            if source=='ifs':
                expected=['']+[f'bytes={lo}-{hi}' for lo,hi in ifs_ranges(raws[0])]
                if ranges!=expected:raise ValueError('IFS range 記錄不符。')
            elif any(ranges):raise ValueError('非 IFS 來源出現非預期 range。')
            if received!=max(stamps) or received>time.time()+1 or (run is not None and run>received):raise ValueError('取得時間不一致。')
            rows=redecode(source,run,config,raws)
            if not 0<len(rows)<=REGIONAL_MAX_ROWS or len(rows)!=expected_rows:raise ValueError('重解碼筆數不符。')
            # Batch ID is computed over original order, before SQLite numeric coercion.
            if hashlib.sha256(registry_json([source,run,meta,hashes,rows])).hexdigest()!=ident:raise ValueError('重解碼批次識別不符。')
            stored=reads.samples(ident)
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
