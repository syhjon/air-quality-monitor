"""Historical wind collection and snapshots."""

import gzip
import json
import threading
import time
from collections.abc import Callable
from typing import Protocol
from urllib.error import HTTPError

from ..domain.observations import parse_catalog, parse_wind_hour
from ..domain.time_slots import (
    HOUR,
    STEP,
    WIND_STEP,
    expected_slot,
    history_job_hours,
    hour_of,
    iso_slot,
)


class WindArchive(Protocol):
    def save_catalog(self, parsed: dict, now: int) -> None: ...
    def save_hour(self, hour: int, raw: bytes, samples: dict, fetched: int) -> tuple[int, int]: ...
    def job_inputs(self, endhour: int) -> tuple[int, dict, dict]: ...
    def catalog_fetched(self) -> int | None: ...
    def read_snapshot(self, hour: int) -> tuple: ...
    def read_snapshots(self, start: int, end: int) -> tuple: ...
    def retry(self, hour: int, message: str, now: float) -> None: ...


WIND_WAKE = threading.Event()


WIND_LOCK = threading.Lock()


WIND_STATUS = {'phase':'starting','error':'','working_hour':None}


class WindObservations:
    def __init__(self, archive: WindArchive, read_catalog: Callable[[], tuple],
                 read_hour: Callable[[int], tuple]):
        self.archive = archive
        self.read_catalog = read_catalog
        self.read_hour = read_hour

    def fetch_wind_catalog(self):
        payload, _ = self.read_catalog()
        parsed=parse_catalog(payload)
        now=int(time.time())
        self.archive.save_catalog(parsed, now)
        return len(parsed)

    def fetch_wind_hour(self, hour,now=None):
        payload, raw = self.read_hour(hour)
        samples=parse_wind_hour(payload)
        fetched=int(time.time() if now is None else now)
        count, mask = self.archive.save_hour(hour, raw, samples, fetched)
        print(f'[Wind] {iso_slot(hour)}：{count} 站，{mask.bit_count()}/6 時點',flush=True)

    def choose_wind_job(self, now):
        endhour=hour_of(expected_slot(now))
        floor, rows, retries = self.archive.job_inputs(endhour)
        def due(h):
            if retries.get(h,0)>now: return False
            old=rows.get(h)
            return not old or (not old[1] and now-old[0]>=WIND_STEP)
        for h in history_job_hours(floor,endhour):
            if due(h): return h
        return None

    def wind_worker(self, stop):
        # PM collection starts first. Wind has its own retry state and never blocks page or PM requests.
        if stop.wait(15): return
        fetched = self.archive.catalog_fetched()
        catalog_due = fetched + 86400 if fetched is not None else 0
        while not stop.is_set():
            try:
                now=time.time()
                if now>=catalog_due:
                    try:
                        count=self.fetch_wind_catalog();catalog_due=time.time()+86400
                        print(f'[Wind] 測站清單：{count} 站',flush=True)
                        with WIND_LOCK: WIND_STATUS['error']=''
                    except Exception as exc:
                        catalog_due=time.time()+300
                        with WIND_LOCK: WIND_STATUS.update(phase='retry',error='風標清單：'+str(exc))
                        print(f'[Wind] 測站清單失敗：{exc}',flush=True)
                        # Hour samples can be archived before positions are available.
                        if isinstance(exc, HTTPError) and exc.code in (401,403,429):
                            stop.wait(300)
                            continue
                    else:
                        if stop.wait(3): return
                job=self.choose_wind_job(time.time())
                if job is None:
                    with WIND_LOCK: WIND_STATUS.update(phase='idle',working_hour=None)
                    WIND_WAKE.wait(10);WIND_WAKE.clear();continue
                with WIND_LOCK: WIND_STATUS.update(phase='fetching',working_hour=job)
                try:
                    self.fetch_wind_hour(job)
                    with WIND_LOCK: WIND_STATUS.update(error='')
                    delay=3
                except Exception as exc:
                    self.archive.retry(job, str(exc), time.time())
                    with WIND_LOCK: WIND_STATUS.update(phase='retry',error=str(exc),working_hour=None)
                    print(f'[Wind] {iso_slot(job)} 失敗：{exc}',flush=True)
                    delay=300 if isinstance(exc,HTTPError) and exc.code in (401,403,429) else 10
                stop.wait(delay)
            except Exception as exc:
                with WIND_LOCK: WIND_STATUS.update(phase='retry',error=str(exc),working_hour=None)
                stop.wait(30)

    def wind_snapshot(self, slot):
        if slot%STEP or slot>expected_slot(): raise ValueError('無效風標查詢時間。')
        hour=hour_of(slot)
        row, catalog, counts, retry, catalog_fetched = self.archive.read_snapshot(hour)
        index = (slot-hour)//WIND_STEP
        samples = json.loads(gzip.decompress(row[0])) if row and row[2] & (1 << index) else {}
        return self._snapshot(slot, row, samples, catalog, counts, retry, catalog_fetched)

    def wind_timeline(self, start, end):
        latest = expected_slot()
        if start % HOUR or end % HOUR or not 0 <= end-start < 12*HOUR or end > hour_of(latest):
            raise ValueError('無效風標預載範圍。')
        rows, catalog, counts, retry, catalog_fetched = self.archive.read_snapshots(start, end)
        hours = {}
        for hour, row in rows.items():
            samples = json.loads(gzip.decompress(row[0]))
            hours[hour] = {'mask': row[2], 'frames': [
                self._snapshot(slot, row, samples, catalog, counts, retry, catalog_fetched)
                for slot in range(hour, min(hour+HOUR-1, latest)+1, WIND_STEP)
            ]}
        return {'hours': hours}

    @staticmethod
    def _snapshot(slot, row, samples, catalog, counts, retry, catalog_fetched):
        hour=hour_of(slot); index=(slot-hour)//WIND_STEP; observed=hour+index*WIND_STEP
        with WIND_LOCK: status=dict(WIND_STATUS)
        result={'slot':slot,'wind_slot':observed,'offset_seconds':slot-observed,'fetched':row[1] if row else None,
                'available':False,'points':[],'missing_position':0,'catalog_count':len(catalog),
                'stored_hours':counts[0],'sealed_hours':counts[1],'retry_hours':retry,'status':status,
                'catalog_fetched':catalog_fetched[0] if catalog_fetched else None}
        if not row or not row[2]&(1<<index): return result
        for ident,values in samples.items():
            v=values[index]
            if v is None: continue
            station=catalog.get(ident)
            if not station: result['missing_position']+=1;continue
            speed,direction=v
            result['points'].append({'id':ident,'name':station['id'],'lat':station['lat'],'lon':station['lon'],
                'speed':speed,'direction':direction,'calm':speed<0.3})
        result['available']=bool(result['points'])
        return result
