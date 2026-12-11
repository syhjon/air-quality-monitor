"""Historical observation lookup and display metadata."""

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..domain.geo import DEFAULT_CENTER, DEFAULT_CENTER_COORDS, distance_m, search
from ..domain.observations import decode_item, split_slots
from ..domain.time_slots import (
    ARCHIVE_HOURS,
    HOUR,
    RANGES,
    RECENT_CACHE_HOURS,
    STEP,
    expected_slot,
    hour_of,
    iso_slot,
)
from .history_ingest import catalog_state, catalog_version, history_state
from .observations import city_revision, official_catalog


@dataclass(frozen=True)
class HistoryStatusInputs:
    coverage: Callable[[int], tuple]
    catalog_fetched: Callable[[], int | None]
    wind_versions: Callable[[int, int], tuple]
    path: Callable[[], Path]
    disk_bytes: Callable[[], int]


def history_status(hours=24, selected=None, cache_end=None, *, inputs: HistoryStatusInputs):
    if hours not in RANGES: raise ValueError('不支援的時間範圍')
    end=expected_slot(); start=end-hours*HOUR; endhour=hour_of(end)
    floor, records, failures = inputs.coverage(endhour)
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
    result = history_state()
    result['city_revision'] = city_revision()
    result['catalog_fetched'] = inputs.catalog_fetched()
    result['catalog_generation'] = catalog_version()
    anchor=hour_of(selected if selected is not None else end)
    view_end=hour_of(min(end,cache_end if cache_end is not None else end))
    view_start=view_end-hours*HOUR
    result['hour_versions']={str(h):[f,m] for h,m,_,f in records if (view_start<=h<=view_end and abs(h-anchor)<=RECENT_CACHE_HOURS*HOUR) or abs(h-anchor)<=HOUR or h==view_end+HOUR or endhour-RECENT_CACHE_HOURS*HOUR<=h<=endhour}
    wind_versions, wind_catalog_version = inputs.wind_versions(max(floor, view_start-HOUR), view_end)
    result['wind_hour_versions'] = {str(h):[f,m] for h,f,m in wind_versions if view_start-HOUR<=h<=view_end}
    result['wind_catalog_version'] = wind_catalog_version[0] if wind_catalog_version else None
    result['archive_target_hours']=ARCHIVE_HOURS
    result['recent_coverage']={str(hours):sum(1 for slot in range(end-hours*HOUR,end+1,STEP) if masks.get(hour_of(slot),0)&(1<<((slot%HOUR)//STEP))) for hours in (RECENT_CACHE_HOURS,ARCHIVE_HOURS)}
    result.update(start=start,end=end,latest=newest,earliest=first,archive_floor=floor,
                  archive_hours=(endhour-floor)//HOUR+1,stored_hours=len(records),sealed_hours=sum(s for _,_,s,_ in records),retry_hours=failures,
                  range_slots=hours*12+1,available_slots=slots,db_path=str(inputs.path()),
                  latest_fetched=fetched.get(hour_of(newest)) if newest is not None else None, selected_fetched=fetched.get(hour_of(selected)) if selected is not None else None,
                  db_bytes=inputs.disk_bytes())
    return result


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
    catalog, generation = catalog_state()
    city_rows, city_revision = official_catalog()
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


def history_search(slot, center, radius, map_all=False, _prepared=None, *, read_hour):
    if slot%STEP or slot>expected_slot() or slot<0:
        raise ValueError('時間須為已到達的五分鐘刻度。')
    hour=hour_of(slot); index=(slot-hour)//STEP
    block=read_hour(hour) if _prepared is None else (_prepared[0],_prepared[1])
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


def history_city_landmarks():
    rows, revision = official_catalog()
    counts=Counter(r['id'].strip().casefold() for r in rows)
    return {'revision':revision,'rows':[[r['id'],r['lat'],r['lon'],r.get('landmark','')] for r in rows if counts[r['id'].strip().casefold()]==1 and r.get('landmark','').strip()]}
