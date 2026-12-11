"""Verify a hybrid experiment before registering a candidate."""

import hashlib
import uuid

from ..application.fusion_transport import RC9_PROTOCOL, rc9_digest
from ..application.hybrid import rc10_config
from ..application.registry import registry_eligible
from ..domain.model_protocols import RC10_PROTOCOL
from ..model_version import RC4_CODE_SHA
from ..serialization import registry_json

RC9_ORIGINAL_CODE='47c99cb6fb51076b896555381001a5d4e0c3b07d037bbe9dc8b397bcafd23c31'


def rc10_canonical(r):
    return hashlib.sha256(registry_json({k:v for k,v in r.items() if k not in ('code_sha256','result_sha256')})).hexdigest()


def rc10_register(model_path,pm_path,wind_path, *, read_report, database_path,
                  open_readonly, rc9_load_fits, rc9_backtest, save_model_validation, read_model):
    old=read_report(model_path);cfg=rc10_config(old['config'])
    if old.get('protocol')!=RC9_PROTOCOL or old.get('code_sha256') not in (RC9_ORIGINAL_CODE,'f22ff55a46f8c652abb5c624ffad17af2b76342a83261a0e505dfe56157657d0',RC4_CODE_SHA) or old.get('result_sha256')!=rc9_digest(old) or old.get('decision')!='diagnostic_pass':raise ValueError('RC9 報告版本、雜湊或驗收結果不符。')
    if not database_path.is_file():raise ValueError('本機資料庫不存在。')
    with open_readonly(database_path) as conn:
        fits,earliest=rc9_load_fits(conn,pm_path,wind_path,cfg['minutes'],cfg['lat'],cfg['lon'],cfg['radius'])
        replay=rc9_backtest(conn,fits,earliest,cfg)
        if replay['decision']!='diagnostic_pass' or rc10_canonical(replay)!=rc10_canonical(old):raise ValueError('RC9 報告無法在本版精確重現。')
    # Store complete replay, plus minimal adapter for shared registry and UI.
    result=dict(protocol=RC10_PROTOCOL,unified_validation=True,config=cfg,decision='retrospective_pass',selected_model='hybrid:50',source_fits=fits,alpha=replay['alpha'],series=replay['series'],phases={**replay['phases'],'test':{**replay['phases']['test'],'models':[dict(id='hybrid:50',metrics=replay['phases']['test']['metrics']['hybrid'])]}},replay=replay,original_report_sha256=old['result_sha256'],warning='實驗性部署，真實來源及保留期獨立性需人工確認；非科學驗證。')
    ident=uuid.uuid4().hex
    save_model_validation(ident,result)
    r,m=read_model(ident);ok,why=registry_eligible(r,m)
    return dict(id=ident,eligible=ok,reason=why,active_unchanged=True,alpha=replay['alpha'])
