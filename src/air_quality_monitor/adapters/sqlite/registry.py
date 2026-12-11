"""Persistence for model validation, deployment and the prediction ledger."""

import gzip
import hashlib
import json
import time
from contextlib import closing, contextmanager, nullcontext

from ...adapters.sqlite.database import db
from ...domain.model_protocols import RC10_PROTOCOL
from ...model_version import RC4_CODE_SHA
from ...serialization import registry_json
from .replay import ReleaseArchive, UnifiedArchive


def init_model_registry():
    with closing(db()) as conn, conn:
        conn.executescript('''CREATE TABLE IF NOT EXISTS model_validation_runs (
            id TEXT PRIMARY KEY, saved INTEGER NOT NULL, code_sha TEXT NOT NULL,
            result_sha TEXT NOT NULL, payload BLOB NOT NULL, fresh_test INTEGER NOT NULL,
            test_start INTEGER, test_end INTEGER, exposed_start INTEGER, exposed_end INTEGER);
        CREATE TABLE IF NOT EXISTS model_deployment_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, changed INTEGER NOT NULL,
            run_id TEXT, previous_id TEXT, action TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS model_deployment_state (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), run_id TEXT);
        INSERT OR IGNORE INTO model_deployment_state VALUES(1,NULL);
        CREATE TABLE IF NOT EXISTS model_prediction_ledger (
            run_id TEXT NOT NULL, slot INTEGER NOT NULL, target INTEGER NOT NULL,
            issued INTEGER NOT NULL, prediction BLOB NOT NULL, prediction_sha TEXT NOT NULL,
            scored INTEGER, score BLOB, PRIMARY KEY(run_id,slot));''')


def save_model_validation(ident,result):
    if not result.get('unified_validation'): return
    init_model_registry()
    raw=registry_json(result);digest=hashlib.sha256(raw).hexdigest();cfg=result['config']
    series=result['series'];test=[x for x in series if x['phase']=='test']
    ts=min((x['slot'] for x in test),default=None);te=max((x['target_slot'] for x in test),default=None)
    es=min((x['slot'] for x in series),default=None);ee=max((x['target_slot'] for x in series),default=None)
    if result.get('protocol')==RC10_PROTOCOL:
        es=min(es,*(v['config']['start'] for v in result['source_fits'].values()))
    with closing(db()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        # Conservative across regions and candidate types: a previously exposed time interval
        # is not considered a fresh holdout even if its samples or parameters differ.
        overlap=ts is not None and conn.execute('SELECT 1 FROM model_validation_runs WHERE exposed_start<=? AND exposed_end>=? LIMIT 1',(te,ts)).fetchone() is not None
        conn.execute('INSERT INTO model_validation_runs VALUES(?,?,?,?,?,?,?,?,?,?)',
            (ident,int(time.time()),RC4_CODE_SHA,digest,gzip.compress(raw),int(bool(test) and not overlap),ts,te,es,ee))


def registry_read(conn,ident):
    row=conn.execute('SELECT saved,code_sha,result_sha,payload,fresh_test FROM model_validation_runs WHERE id=?',(ident,)).fetchone()
    if not row:raise ValueError('找不到永久驗收紀錄。')
    saved,code,digest,payload,fresh=row;raw=gzip.decompress(payload)
    if hashlib.sha256(raw).hexdigest()!=digest:raise ValueError('驗收紀錄雜湊不符。')
    return json.loads(raw),dict(id=ident,saved=saved,code_sha=code,result_sha=digest,fresh_test=bool(fresh))


class RegistrySession:
    """Storage operations on one caller-owned model/observation transaction."""

    def __init__(self, connection, replay_hybrid=None):
        self.connection = connection
        self.replay_hybrid = replay_hybrid

    def active_id(self):
        return self.connection.execute(
            'SELECT run_id FROM model_deployment_state WHERE singleton=1'
        ).fetchone()[0]

    def read_run(self, ident):
        return registry_read(self.connection, ident)

    def validation_ids(self):
        return (ident for (ident,) in self.connection.execute(
            'SELECT id FROM model_validation_runs ORDER BY saved DESC,rowid DESC LIMIT 100'
        ))

    def deployment_events(self):
        return self.connection.execute(
            'SELECT seq,changed,run_id,previous_id,action FROM model_deployment_events ORDER BY seq DESC LIMIT 30'
        )

    def ledger_counts(self):
        return self.connection.execute(
            'SELECT run_id,COUNT(*),COUNT(scored) FROM model_prediction_ledger GROUP BY run_id'
        )

    def previous_deployment(self):
        return self.connection.execute(
            'SELECT previous_id FROM model_deployment_events ORDER BY seq DESC LIMIT 1'
        ).fetchone()

    def change_deployment(self, ident, previous, action, changed):
        self.connection.execute('UPDATE model_deployment_state SET run_id=? WHERE singleton=1', (ident,))
        self.connection.execute(
            'INSERT INTO model_deployment_events(changed,run_id,previous_id,action) VALUES(?,?,?,?)',
            (changed, ident, previous, action),
        )

    def has_prediction(self, ident, slot):
        return self.connection.execute(
            'SELECT 1 FROM model_prediction_ledger WHERE run_id=? AND slot=?', (ident, slot)
        ).fetchone() is not None

    def archive(self, *, unified=False):
        return (UnifiedArchive if unified else ReleaseArchive)(self.connection)

    def hybrid_result(self, result, slot, center):
        return self.replay_hybrid(self.connection, result, slot, center)

    def insert_prediction(self, ident, slot, target, issued, payload):
        cursor = self.connection.execute(
            'INSERT OR IGNORE INTO model_prediction_ledger'
            '(run_id,slot,target,issued,prediction,prediction_sha) VALUES(?,?,?,?,?,?)',
            (ident, slot, target, issued, gzip.compress(payload), hashlib.sha256(payload).hexdigest()),
        )
        return cursor.rowcount == 1

    def pending_scores(self, ident, end, after):
        return self.connection.execute(
            'SELECT slot,target,prediction,prediction_sha FROM model_prediction_ledger '
            'WHERE run_id=? AND scored IS NULL AND target<=? AND slot>? ORDER BY slot LIMIT 20',
            (ident, end, after),
        )

    def save_score(self, ident, slot, scored, score):
        self.connection.execute(
            'UPDATE model_prediction_ledger SET scored=?,score=? WHERE run_id=? AND slot=? AND scored IS NULL',
            (scored, gzip.compress(registry_json(score)), ident, slot),
        )

    def scores(self, ident):
        return self.connection.execute(
            'SELECT score FROM model_prediction_ledger WHERE run_id=? AND scored IS NOT NULL', (ident,)
        )

    def recent_scores(self, ident):
        return self.connection.execute(
            'SELECT slot,target,issued,scored,score FROM model_prediction_ledger '
            'WHERE run_id=? ORDER BY slot DESC LIMIT 100', (ident,),
        )


class ModelRegistry:
    def __init__(self, connect, initialize, replay_hybrid):
        self.connect = connect
        self.initialize = initialize
        self.replay_hybrid = replay_hybrid

    def read_model(self, ident):
        with closing(self.connect()) as conn:
            return registry_read(conn, ident)

    @contextmanager
    def snapshot(self):
        with closing(self.connect()) as conn:
            conn.execute('BEGIN')
            yield RegistrySession(conn, self.replay_hybrid)

    @contextmanager
    def transaction(self):
        with closing(self.connect()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            yield RegistrySession(conn, self.replay_hybrid)


@contextmanager
def read_reliability_scores(ident, start, midnight, now, audit_conn):
    with (closing(db()) if audit_conn is None else nullcontext(audit_conn)) as conn:
        if audit_conn is None:
            conn.execute('BEGIN')
        registry_read(conn, ident)
        yield conn.execute(
            'SELECT slot,scored,score FROM model_prediction_ledger '
            'WHERE run_id=? AND slot>=? AND slot<? AND target<=? ORDER BY slot',
            (ident, start, midnight, now),
        )
