"""Regional acquisition workflow and receipt publication."""

import hashlib
import math
import re
import time
import uuid
from collections.abc import Callable
from typing import Protocol

from ..domain.regional import REGIONAL_MAX_BYTES


class RegionalArchive(Protocol):
    def initialize(self) -> None: ...
    def save_receipt(self, ident, source, url, received, digest, kind, status, range_header, raw) -> None: ...
    def save_batch(self, source, run, rows, receipts, metadata) -> dict: ...
    def save_attempt(self, ident, source, started, finished, status, message, ids, result, config) -> None: ...
    def decode_inputs(self, attempt_id: str) -> tuple: ...


class RegionalIngestion:
    def __init__(self, archive: RegionalArchive, request: Callable, download: Callable, decode: Callable):
        self.archive = archive
        self.request = request
        self.download = download
        self.decode = decode

    def regional_http(self, source, url, receipts, byte_range=None):
        raw, status, kind, cr, range_header = self.request(url, byte_range)
        if not 0 < len(raw) <= REGIONAL_MAX_BYTES:
            raise ValueError('原始回應空白或超過 32 MiB。')
        received = int(math.ceil(time.time()))
        digest = hashlib.sha256(raw).hexdigest()
        ident = uuid.uuid4().hex
        # Preserve incompatible responses for diagnostics before rejecting them.
        self.archive.save_receipt(ident, source, url, received, digest, kind, status, range_header, raw)
        receipts.append((ident, received, digest))
        if byte_range:
            a, b = byte_range
            if status != 206 or not re.fullmatch(rf'bytes {a}-{b}/(?:\d+|\*)', cr) or len(raw) != b-a+1:
                raise ValueError('HTTP Range 回應不符合請求。')
        elif status != 200:
            raise ValueError(f'非預期 HTTP {status}')
        return raw

    def regional_fetch(self, source, bbox, spacing, hours, run_text, step, noncommercial=False):
        self.archive.initialize()
        receipts = []
        started = int(time.time())
        ident = uuid.uuid4().hex
        result = None
        config = dict(bbox=bbox, spacing=spacing, hours=hours, run_text=run_text, step=step,
                      noncommercial=noncommercial)
        try:
            def read(url, byte_range=None):
                return self.regional_http(source, url, receipts, byte_range)

            run, rows, meta = self.download(source, bbox, spacing, hours, run_text, step, noncommercial, read)
            result = self.archive.save_batch(source, run, rows, receipts, meta)
            status = 'normalized'
            message = '標準化成功；不代表預報準確率已驗證。'
        except Exception as exc:
            status = 'raw_only' if receipts else 'failed'
            message = f'{type(exc).__name__}: {exc}'[:1000]
        self.archive.save_attempt(ident, source, started, int(time.time()), status, message,
                                  [r[0] for r in receipts], result, config)
        return dict(attempt_id=ident, source=source, status=status, message=message,
                    receipts=len(receipts), result=result)

    def regional_redecode(self, attempt_id):
        self.archive.initialize()
        started = int(time.time())
        ident = uuid.uuid4().hex
        source, config, ids, stored, receipts = self.archive.decode_inputs(attempt_id)
        result = None
        try:
            run, rows, meta = self.decode(source, config, stored)
            result = self.archive.save_batch(source, run, rows, receipts, meta)
            status = 'normalized'
            message = '離線解碼成功；保留原始取得時間。'
        except Exception as exc:
            status = 'raw_only'
            message = f'{type(exc).__name__}: {exc}'[:1000]
        self.archive.save_attempt(ident, source, started, int(time.time()), status, message,
                                  ids, result, config)
        return dict(attempt_id=ident, original_attempt_id=attempt_id, source=source, status=status,
                    message=message, receipts=len(receipts), result=result)
