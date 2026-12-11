"""Experimental candidate eligibility and deployment selection."""

import hashlib
import json
import math
import time
from contextlib import AbstractContextManager
from typing import Protocol

from ..application.hybrid import rc10_eligible
from ..aq_forecast import FORECAST_DIFFUSIVITIES
from ..domain.environment import ENV_FEATURES
from ..domain.evaluation import UNIFIED_PROTOCOL
from ..domain.model_protocols import RC10_PROTOCOL
from ..model_version import RC4_CODE_SHA


class RegistrySnapshot(Protocol):
    def active_id(self) -> str | None: ...
    def read_run(self, ident: str) -> tuple[dict, dict]: ...
    def validation_ids(self): ...
    def deployment_events(self): ...
    def ledger_counts(self): ...
    def previous_deployment(self) -> tuple | None: ...
    def change_deployment(self, ident: str | None, previous: str | None, action: str, changed: int) -> None: ...


class RegistryStore(Protocol):
    def initialize(self) -> None: ...
    def snapshot(self) -> AbstractContextManager[RegistrySnapshot]: ...
    def transaction(self) -> AbstractContextManager[RegistrySnapshot]: ...
    def read_model(self, ident: str) -> tuple[dict, dict]: ...


def registry_eligible(result,meta):
    if meta['code_sha']!=RC4_CODE_SHA:return False,'程式版本不同，須重新驗收。'
    if not meta['fresh_test']:return False,'最終測試期間缺少或與本登錄簿既有暴露期間重疊。'
    if result.get('protocol')==RC10_PROTOCOL:return rc10_eligible(result)
    if result.get('cancelled') or result.get('decision')!='retrospective_pass' or result.get('protocol')!=UNIFIED_PROTOCOL:return False,'未通過統一回溯驗收。'
    selected=result.get('selected_model');cfg=result['config']
    if selected not in result.get('candidates',[]) or selected not in [*(f'idw:{k}' for k in FORECAST_DIFFUSIVITIES),'grid:50','environment:50']:return False,'候選模型不支援。'
    if not all(result.get('gates',{}).get(p,{}).get('passed') for p in ('calibration','screening','test')) or result.get('processed')!=cfg['total']:return False,'驗收階段未完成。'
    if hashlib.sha256(json.dumps(result['manifest'],sort_keys=True,separators=(',',':')).encode()).hexdigest()!=result['manifest_sha256']:return False,'資料清單雜湊不符。'
    if selected=='environment:50' and (not cfg.get('environment_dataset_id') or result.get('features')!=list(ENV_FEATURES) or len(result.get('coefficients') or [])!=len(ENV_FEATURES) or not all(map(math.isfinite,result['coefficients']))):return False,'環境係數不完整。'
    return True,''


def registry_summary(*, store: RegistryStore):
    store.initialize()
    with store.snapshot() as conn:
        active=conn.active_id()
        rows=[]
        for ident in conn.validation_ids():
            r,m=conn.read_run(ident);ok,why=registry_eligible(r,m);c=r['config']
            rows.append({**m,'selected_model':r.get('selected_model'),'decision':r['decision'],'eligible':ok,'reason':why,'scope':{k:c[k] for k in ('lat','lon','radius','minutes','start','end')},'test':r['phases'].get('test')})
        events=[dict(seq=s,changed=t,run_id=i,previous_id=p,action=a) for s,t,i,p,a in conn.deployment_events()]
        stats=[dict(run_id=i,total=n,scored=s) for i,n,s in conn.ledger_counts()]
        return dict(active=active,runs=rows,events=events,ledger=stats)


def registry_change(q, *, store: RegistryStore):
    action=q.get('action');ident=q.get('id');store.initialize()
    with store.transaction() as conn:
        previous=conn.active_id()
        if action=='reset':ident=None
        elif action=='rollback':
            row=conn.previous_deployment()
            if not row:raise ValueError('沒有可回復的部署紀錄。')
            ident=row[0]
        elif action!='deploy':raise ValueError('未知部署操作。')
        elif not isinstance(ident,str) or not ident:raise ValueError('須指定驗收紀錄。')
        if ident is not None:
            if q.get('confirm') is not True:raise ValueError('須確認真實資料來源及實驗性部署限制。')
            r,m=conn.read_run(ident);ok,why=registry_eligible(r,m)
            if not ok:raise ValueError(why)
        if previous!=ident:
            conn.change_deployment(ident, previous, action, int(time.time()))
    return {'active':ident}


def model_run(ident, *, store: RegistryStore):
    store.initialize()
    result, metadata = store.read_model(ident)
    return {'metadata': metadata, 'result': result}
