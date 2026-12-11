"""WoT catalog refresh and background PM2.5 archive collection."""

import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Protocol
from urllib.error import HTTPError

from ..domain.observations import inspect_hour, parse_catalog
from ..domain.time_slots import (
    ARCHIVE_HOURS,
    HOUR,
    RANGES,
    STEP,
    expected_slot,
    history_job_hours,
    hour_of,
    iso_slot,
)
from .observations import now_text


class HistoryWriteArchive(Protocol):
    def initialize(self) -> tuple[dict, int]: ...
    def save_range(self, start: int, end: int) -> None: ...
    def save_catalog(self, parsed: dict, seen: int) -> None: ...
    def save_hour(self, hour: int, raw: bytes, fetched: int, mask: int,
                  devices: int, sealed: int) -> None: ...
    def job_inputs(self, endhour: int) -> tuple[int, dict, dict]: ...
    def catalog_fetched(self) -> int | None: ...
    def retry(self, hour: int, message: str, now: float) -> None: ...


HISTORY_LOCK = threading.RLock()


HISTORY_WAKE = threading.Event()


HISTORY = {'phase':'starting', 'error':'', 'last_success':'', 'working_hour':None, 'revision':0, 'catalog_error':'', 'catalog_count':0}


CATALOG = {}


CATALOG_LOCK = threading.Lock()


CATALOG_GENERATION = 0


def catalog_version():
    with CATALOG_LOCK:
        return CATALOG_GENERATION


def catalog_snapshot():
    with CATALOG_LOCK:
        return dict(CATALOG)


def catalog_state():
    with CATALOG_LOCK:
        return dict(CATALOG), CATALOG_GENERATION


def history_state():
    with HISTORY_LOCK:
        return dict(HISTORY)


class HistoryIngestion:
    def __init__(self, archive: HistoryWriteArchive, read_catalog: Callable[[], tuple],
                 read_hour: Callable[[int], tuple], wake_wind: Callable[[], None],
                 path: Callable[[], Path]):
        self.archive = archive
        self.read_catalog = read_catalog
        self.read_hour = read_hour
        self.wake_wind = wake_wind
        self.path = path

    def init_history(self):
        global CATALOG_GENERATION
        saved, count = self.archive.initialize()
        with CATALOG_LOCK:
            CATALOG.clear(); CATALOG.update(saved); CATALOG_GENERATION += 1
        with HISTORY_LOCK:
            HISTORY['catalog_count'] = len(saved)
        self.ensure_range(ARCHIVE_HOURS)
        print(f'[WoT] 本地資料庫：{self.path()}；已有 {count} 個小時區塊', flush=True)

    def ensure_range(self, hours, now=None):
        if hours not in RANGES:
            raise ValueError('只支援 24、72、168、720 小時。')
        end = expected_slot(now)
        start = hour_of(end-hours*HOUR)
        self.archive.save_range(start, end)
        HISTORY_WAKE.set()
        self.wake_wind()
        return {'start':end-hours*HOUR, 'end':end}

    def fetch_catalog(self):
        global CATALOG_GENERATION
        payload, _ = self.read_catalog()
        parsed = parse_catalog(payload)
        seen = int(time.time())
        for r in parsed.values(): r['catalog_seen']=seen
        self.archive.save_catalog(parsed, seen)
        with CATALOG_LOCK:
            # catalog_seen is bookkeeping, not a change in sensor identity/location.
            changed=any(i not in CATALOG or any(CATALOG[i].get(k)!=v for k,v in r.items() if k!='catalog_seen') for i,r in parsed.items())
            CATALOG.update(parsed)
            if changed: CATALOG_GENERATION += 1
            count=len(CATALOG)
        with HISTORY_LOCK:
            HISTORY.update(catalog_count=count,catalog_error='')
            HISTORY['revision']+=1
        print(f'[WoT] 裝置清單更新：{len(parsed):,} 台',flush=True)

    def fetch_hour(self, hour, now=None):
        payload, raw = self.read_hour(hour)
        data,mask=inspect_hour(payload)
        fetched=int(time.time() if now is None else now)
        sealed=int(mask==4095 and hour+HOUR+STEP<=fetched)
        self.archive.save_hour(hour, raw, fetched, mask, len(data), sealed)
        with HISTORY_LOCK:
            HISTORY.update(last_success=now_text(),error='')
            HISTORY['revision']+=1
        print(f'[WoT] {iso_slot(hour)}：{len(data):,} 台，{mask.bit_count()}/12 時點，'+('封存' if sealed else '待更新'),flush=True)

    def choose_job(self, now):
        end=expected_slot(now); endhour=hour_of(end)
        floor, rows, retries = self.archive.job_inputs(endhour)
        def due(h):
            if retries.get(h,0)>now: return False
            old=rows.get(h)
            if not old: return True
            if old[1]: return False
            return now-old[0]>=STEP
        # Never tie background collection to the browser tab.
        for h in history_job_hours(floor,endhour):
            if due(h): return h
        return None

    def history_worker(self, stop):
        fetched = self.archive.catalog_fetched()
        catalog_due = fetched + 86400 if fetched is not None else 0
        while not stop.is_set():
            try:
                now=time.time()
                if now>=catalog_due:
                    try:
                        self.fetch_catalog(); catalog_due=time.time()+86400
                    except Exception as exc:
                        catalog_due=time.time()+300
                        with HISTORY_LOCK: HISTORY['catalog_error']=str(exc)
                        print(f'[WoT] 裝置清單失敗：{exc}',flush=True)
                        if isinstance(exc,HTTPError) and exc.code in (401,403,429):
                            stop.wait(300); continue
                job=self.choose_job(time.time())
                if job is None:
                    with HISTORY_LOCK: HISTORY.update(phase='idle',working_hour=None)
                    HISTORY_WAKE.wait(5); HISTORY_WAKE.clear(); continue
                with HISTORY_LOCK: HISTORY.update(phase='fetching',working_hour=job)
                try:
                    self.fetch_hour(job)
                    delay=2
                except Exception as exc:
                    self.archive.retry(job, str(exc), time.time())
                    with HISTORY_LOCK: HISTORY.update(phase='retry',error=str(exc),working_hour=None)
                    print(f'[WoT] {iso_slot(job)} 擷取失敗：{exc}',flush=True)
                    delay=300 if isinstance(exc,HTTPError) and exc.code in (401,403,429) else 10
                stop.wait(delay)
            except Exception as exc:
                with HISTORY_LOCK: HISTORY.update(phase='retry',error=str(exc),working_hour=None)
                print(f'[WoT] 背景工作錯誤：{exc}',flush=True)
                stop.wait(30)
