"""Central Weather Administration request and response format."""

import os
import urllib.request
from urllib.parse import urlencode

from ...domain.environment import env_num, env_text, env_time
from ...settings import MAX_BYTES

# V2.0 RC5: optional CWA observation collection and independent ledger diagnostics.
CWA_WEATHER_URL = 'https://opendata.cwa.gov.tw/api/v1/rest/datastore/O-A0001-001'


# Public data.gov.tw resource URL, not a personal credential. Availability is not guaranteed.
CWA_PUBLIC_AUTH = 'rdec-key-123-45678-011121314'


def read_payload():
    # Credentials stay in environment variables and out of diagnostics.
    token = os.environ.get('CWA_API_KEY') or CWA_PUBLIC_AUTH
    url = CWA_WEATHER_URL + '?' + urlencode({'Authorization': token, 'format': 'JSON'})
    req = urllib.request.Request(url, headers={
        'Accept': 'application/json', 'User-Agent': 'AirQualityMonitor/2.0-RC5',
    })
    with urllib.request.urlopen(req, timeout=25) as response:
        return response.read(MAX_BYTES + 1)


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
