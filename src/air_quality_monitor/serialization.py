"""Deterministic JSON bytes for persisted evidence and content hashes."""

import gzip
import io
import json


def registry_json(value):
    return json.dumps(value,ensure_ascii=False,allow_nan=False,sort_keys=True,separators=(',',':')).encode()


def rc8_unzip(blob,limit):
    with gzip.GzipFile(fileobj=io.BytesIO(blob)) as f:
        raw=f.read(limit+1)
    if len(raw)>limit:raise ValueError('解壓後資料超過驗收安全上限。')
    return raw
