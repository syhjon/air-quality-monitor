"""Geographic coordinate parsing, distance and observation selection."""

import math
import re
import unicodedata

from ..aq_forecast import number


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
