"""Opt-in regional acquisition and prospective forecast scheduling."""

import json
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Protocol

from .. import aq_schedule as schedule
from ..aq_schedule import RC11_RETRY
from ..domain.time_slots import expected_slot
from ..serialization import registry_json


class ScheduleJobs(Protocol):
    def initialize(self) -> None: ...
    def claim(self, job: dict, now: int) -> int | None: ...
    def finish(self, job_id: str, count: int, state: str, retry: int, now: int,
               message: str, attempt_id: str | None) -> bool: ...
    def status(self) -> dict: ...


class DeploymentSnapshot(Protocol):
    def active_id(self) -> str | None: ...
    def read_run(self, ident: str) -> tuple[dict, dict]: ...
    def has_prediction(self, ident: str, slot: int) -> bool: ...


class PredictionSchedule(Protocol):
    def snapshot(self) -> AbstractContextManager[DeploymentSnapshot]: ...
    def scorable_runs(self, end: int) -> list[str]: ...


class IssueForecast(Protocol):
    def __call__(self, slot: int, center: str, radius: float, minutes: int,
                 assumption: str, *, scheduled_id: str) -> dict: ...


# RC11: explicitly enabled, bounded Python-only collection and prospective scheduling.
RC11_STATE={'regional_enabled':False,'forecast_enabled':False,'regional':{},'forecast':{},'score':{}}


RC11_LOCK=threading.Lock()


def configure_automation(auto_config, forecast_enabled, stride):
    with RC11_LOCK:
        RC11_STATE.update(regional_enabled=bool(auto_config), forecast_enabled=forecast_enabled)
        if auto_config:
            RC11_STATE['regional']['config'] = auto_config
        if forecast_enabled:
            RC11_STATE['forecast']['stride_minutes'] = stride


def rc11_update(section,**values):
    with RC11_LOCK:
        if section in ('forecast','score'):
            keep={k:v for k,v in RC11_STATE[section].items() if k=='stride_minutes'}
            RC11_STATE[section].clear();RC11_STATE[section].update(keep)
        RC11_STATE[section].update(values)


def rc11_plan(now,config):
    return schedule.plan(now, config, registry_json)

class Automation:
    def __init__(self, jobs: ScheduleJobs, predictions: PredictionSchedule,
                 fetch: Callable[..., dict], issue: IssueForecast,
                 score: Callable[[dict], dict], eligible: Callable[[dict, dict], tuple[bool, str]],
                 clock: Callable[[], float] | None = None,
                 monotonic: Callable[[], float] | None = None):
        self.jobs = jobs
        self.predictions = predictions
        self.fetch = fetch
        self.issue = issue
        self.score = score
        self.eligible = eligible
        self.clock = clock if clock is not None else lambda: time.time()
        self.monotonic = monotonic if monotonic is not None else lambda: time.monotonic()

    def init_rc11_jobs(self):
        self.jobs.initialize()

    def rc11_claim(self, job,now):
        return self.jobs.claim(job, now)


    def rc11_finish(self, job,count,result,now):
        state, retry, message = schedule.completion(result, count, now, RC11_RETRY)
        if not self.jobs.finish(job['id'], count, state, retry, now, message, result.get('attempt_id')):
            return 'stale_completion'
        rc11_update('regional',last_source=job['source'],last_attempt=now,last_status=state,last_error='' if state=='normalized' else message)
        return state


    def rc11_collect_once(self, config,now=None,fetch=None):
        now=int(self.clock() if now is None else now);fetch=self.fetch if fetch is None else fetch
        for job in rc11_plan(now,config):
            count=self.rc11_claim(job,now)
            if count is None:continue
            rc11_update('regional',running=job['source'],started=now)
            try:
                try:r=fetch(job['source'],**job['args'])
                except Exception as exc:r=dict(status='failed',message=f'{type(exc).__name__}: {exc}')
                return self.rc11_finish(job,count,r,max(now,int(self.clock())))
            finally:rc11_update('regional',running=None)
        return None


    def rc11_regional_worker(self, stop,config):
        while not stop.is_set():
            try:self.rc11_collect_once(config)
            except Exception as exc:rc11_update('regional',last_error=f'{type(exc).__name__}: {exc}'[:1000])
            stop.wait(30) # one serial task at most per iteration, no browser work


    def rc11_forecast_once(self, stride,now=None):
        now=int(self.clock() if now is None else now)
        with self.predictions.snapshot() as c:
            ident = c.active_id()
            if not ident:return dict(status='idle',reason='沒有已部署模型。')
            r,m=c.read_run(ident);ok,why=self.eligible(r,m)
            if not ok:return dict(status='blocked',reason=why,run_id=ident)
            cfg=r['config'];slot=expected_slot(now)//(stride*60)*(stride*60);target=slot+cfg['minutes']*60
            out=dict(run_id=ident,slot=slot,target=target)
            if slot<=cfg['end']+cfg['minutes']*60 or now>=target:return dict(**out,status='expired',reason='尚無符合驗收範圍且目標未到的排程時點。')
            if c.has_prediction(ident, slot):return dict(**out,status='already_recorded')
        try:
            result=self.issue(slot,'',cfg['radius'],cfg['minutes'],'from_mps',scheduled_id=ident)
            return dict(**out,status='recorded' if result['ledger_recorded'] else 'already_recorded',predicted=result['predicted_count'])
        except (ValueError,KeyError,TypeError,OSError,sqlite3.Error,EOFError) as exc:return dict(**out,status='waiting',reason=str(exc)[:1000])


    def rc11_score_once(self, cursors,last_id=None):
        # Round-robin over all matured, unscored runs, including retired models.
        ids = self.predictions.scorable_runs(expected_slot(self.clock()))
        if not ids:return None,dict(status='idle',scored=0)
        ident=next((i for i in ids if last_id is None or i>last_id),ids[0])
        try:
            result=self.score({'id':ident,'after':cursors.get(ident,-1)})
            cursors[ident]=result['next_after'] if result['next_after'] is not None else -1
            return ident,dict(status='ok',run_id=ident,scored=result['scored'],waiting=result['waiting'])
        except Exception as exc:
            cursors[ident]=-1
            return ident,dict(status='error',run_id=ident,reason=str(exc)[:1000])


    def rc11_forecast_worker(self, stop,stride):
        cursors={};last_id=None;next_score=0
        while not stop.is_set():
            try:rc11_update('forecast',**self.rc11_forecast_once(stride),checked=int(self.clock()))
            except Exception as exc:rc11_update('forecast',status='error',reason=str(exc)[:1000],checked=int(self.clock()))
            if not stop.is_set() and self.monotonic()>=next_score:
                try:last_id,score=self.rc11_score_once(cursors,last_id);rc11_update('score',**score,checked=int(self.clock()))
                except Exception as exc:rc11_update('score',status='error',reason=str(exc)[:1000])
                next_score=self.monotonic()+300
            stop.wait(60)


    def rc11_status(self):
        with RC11_LOCK:
            out = json.loads(json.dumps(RC11_STATE))
        out.update(self.jobs.status())
        out['status_scope'] = 'running process state + persisted jobs; standalone CLI cannot see server memory'
        return out
