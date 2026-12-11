"""Persistence for immutable environmental datasets."""

import gzip
import json
import re
import time
from contextlib import closing

from ...adapters.sqlite.database import db
from ...domain.environment import validate_environment_data


def environment_archive(data=None,ident=None):
    with closing(db()) as c,c:
        c.execute('CREATE TABLE IF NOT EXISTS environment_datasets (sha256 TEXT PRIMARY KEY, payload BLOB NOT NULL, imported INTEGER NOT NULL)')
        if data is None:
            if not isinstance(ident,str) or not re.fullmatch('[0-9a-f]{64}',ident): raise ValueError('須提供環境 JSON 或 64 字元資料集 SHA-256。')
            row=c.execute('SELECT payload FROM environment_datasets WHERE sha256=?',(ident,)).fetchone()
            if row is None: raise ValueError('本機找不到此環境資料集。')
            raw=gzip.decompress(row[0]); data=json.loads(raw)
            normalized,raw,digest=validate_environment_data(data)
            if digest!=ident: raise ValueError('環境封存雜湊不一致。')
        else:
            normalized,raw,digest=validate_environment_data(data)
            c.execute('INSERT OR IGNORE INTO environment_datasets VALUES (?,?,?)',(digest,gzip.compress(raw),int(time.time())))
    return normalized,digest
