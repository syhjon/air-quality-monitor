"""Bounded reading of evidence files."""

import json
from pathlib import Path


def rc8_json_file(path,limit=64*1024*1024):
    with Path(path).open('rb') as f:raw=f.read(limit+1)
    if len(raw)>limit:raise ValueError('驗收 JSON 超過 64 MiB。')
    return json.loads(raw)
