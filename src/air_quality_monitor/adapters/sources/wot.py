"""WoT endpoint configuration and bounded HTTP reads."""

import json
import urllib.request
from datetime import datetime
from urllib.parse import urlencode

from ...domain.time_slots import TAIPEI
from ...settings import MAX_BYTES

# WoT public map endpoints, as used by the site's government layer.
WOT_ROOT = 'https://wot.moenv.gov.tw/Layer/'


WOT_CATALOG_URL = WOT_ROOT + 'get_json?' + urlencode({'url': 'http://10.0.18.30/api/v1/device/iot?fields=lon,lat,desc,name&display=true'})


def read_json_url(url):
    req = urllib.request.Request(url, headers={'Accept':'application/json','User-Agent':'AirQualityMonitor/1.4','Referer':'https://wot.moenv.gov.tw/'})
    with urllib.request.urlopen(req, timeout=25) as resp:
        raw = resp.read(MAX_BYTES+1)
    if len(raw)>MAX_BYTES:
        raise ValueError('WoT 回應超過 10 MiB')
    return json.loads(raw.decode('utf-8-sig')), raw


# V1.7: independent wind archive; source follows the public WoT wind marker layer.
WIND_CATALOG_URL = WOT_ROOT + 'get_json?' + urlencode({'url':'http://10.0.18.30/api/v1/device/14'})


# V1.12: WoT regular lat/lon U/V grid, explicitly requested in research backtest.
GRID_URL = 'https://wotgac.moenv.gov.tw/wind/api/get_gribjson/'


def read_pm_catalog():
    return read_json_url(WOT_CATALOG_URL)


def read_pm_hour(hour):
    stamp = datetime.fromtimestamp(hour, TAIPEI).strftime('%Y-%m-%d %H:%M')
    url = WOT_ROOT + 'get_device_data?' + urlencode({'time': stamp, 'type': 'government'})
    return read_json_url(url)


def read_wind_catalog():
    return read_json_url(WIND_CATALOG_URL)


def read_wind_hour(hour):
    stamp = datetime.fromtimestamp(hour, TAIPEI).strftime('%Y-%m-%d %H:%M')
    url = WOT_ROOT + 'get_wind_marker?' + urlencode({'time': stamp, 'save': 'Y'})
    return read_json_url(url)


def read_grid(slot):
    stamp = datetime.fromtimestamp(slot, TAIPEI).strftime('%Y-%m-%d %H:%M')
    url = GRID_URL + '?' + urlencode({'format': 'json', 'start': stamp, 'end': stamp})
    return read_json_url(WOT_ROOT + 'get_json?' + urlencode({'url': url}))
