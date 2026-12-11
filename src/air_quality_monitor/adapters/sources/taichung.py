"""Taichung official real-time observations."""

import json
import urllib.request

from ...settings import MAX_BYTES

API_URL = 'https://newdatacenter.taichung.gov.tw/api/v1/no-auth/resource.download?rid=5a16b622-95ca-4e80-9d9f-e62a42962f4e'


def read_payload():
    request = urllib.request.Request(API_URL, headers={
        'Accept': 'application/json', 'User-Agent': 'AirQualityMonitor/1.3',
    })
    with urllib.request.urlopen(request, timeout=20) as response:
        raw = response.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError('官方回應超過 10 MB。')
    return json.loads(raw.decode('utf-8-sig'))
