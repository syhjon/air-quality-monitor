"""Normalize and decode Taiwanese measurement payloads."""

import re
from datetime import datetime

from ..aq_forecast import number
from .geo import distance_m
from .time_slots import STEP, TAIPEI, hour_of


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


def fixed_region_snapshot(slot, lat, lon, radius, catalog, all_points, block):
    """Project a PM block into a fixed region with stable hardware IDs."""
    index = (slot - hour_of(slot)) // STEP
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
