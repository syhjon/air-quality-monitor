"""Queue and cancel a single background evaluation."""

import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class BacktestMode:
    flag: str | None
    validate: Callable[[dict], dict]
    run: Callable[[dict, threading.Event, Callable[[int, dict], None]], dict]


# V1.9: retrospective local-only verification of the unchanged V1.8 model.
# One bounded, cancellable job; no automatic training, downloads, or DB writes.
BACKTEST_LOCK = threading.Lock()


BACKTEST_JOB = None


def start_backtest(q, *, modes: tuple[BacktestMode, ...], default: BacktestMode,
                   save_model_validation: Callable[[str, dict], None]):
    global BACKTEST_JOB
    mode = next((mode for mode in modes if mode.flag and q.get(mode.flag) is True), default)
    config = mode.validate(q)
    with BACKTEST_LOCK:
        if BACKTEST_JOB and BACKTEST_JOB['phase']=='running': raise ValueError('已有回測執行中，請先取消。')
        job={'id':uuid.uuid4().hex,'phase':'running','done':0,'total':config['total'],'last':None,'result':None,'error':'','cancel':threading.Event()}
        BACKTEST_JOB=job
    def progress(done,last):
        with BACKTEST_LOCK: job.update(done=done,last=last)
    def worker():
        try:
            result = mode.run(config, job['cancel'], progress)
            if config.get('unified_validation'):save_model_validation(job['id'],result)
            with BACKTEST_LOCK: job.update(result=result,phase='cancelled' if result['cancelled'] else 'completed')
        except Exception as exc:
            with BACKTEST_LOCK: job.update(phase='failed',error=str(exc))
    threading.Thread(target=worker,daemon=True,name='backtest').start()
    return {'id':job['id'],'total':job['total']}


def backtest_status(ident):
    with BACKTEST_LOCK:
        if not BACKTEST_JOB or BACKTEST_JOB['id']!=ident: raise ValueError('回測工作不存在（可能已重啟或被新工作取代）。')
        return {k:v for k,v in BACKTEST_JOB.items() if k!='cancel'}


def cancel_backtest(ident):
    with BACKTEST_LOCK:
        if BACKTEST_JOB and BACKTEST_JOB['id']==ident and BACKTEST_JOB['phase']=='running':
            BACKTEST_JOB['cancel'].set()
    return {'ok':True}
