"""SQLite read-only access for the release evidence audit."""

from contextlib import contextmanager

from .database import open_readonly
from .registry import RegistrySession


class AuditReads:
    def __init__(self, connection):
        self.connection = connection
        self.registry = RegistrySession(connection)

    def active_id(self):
        return self.registry.active_id()

    def read_run(self, ident):
        return self.registry.read_run(ident)

    def archive(self):
        return self.registry.archive()

    def tables(self):
        return {row[0] for row in self.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def integrity(self):
        return [row[0] for row in self.connection.execute('PRAGMA quick_check')]

    def catalog(self, name):
        if name == 'wot_catalog':
            return self.connection.execute('SELECT id,data FROM wot_catalog ORDER BY id')
        if name == 'wind_catalog':
            return self.connection.execute('SELECT id,data FROM wind_catalog ORDER BY id')
        raise ValueError('未知的裝置清單。')

    def hour(self, kind, hour):
        query = (
            'SELECT payload,fetched,mask,devices,sealed FROM history_hours WHERE hour=?'
            if kind == 'pm25' else
            'SELECT raw,samples,fetched,mask,sealed FROM wind_hours WHERE hour=?'
        )
        return self.connection.execute(query, (hour,)).fetchone()

    def last_attempt(self, source):
        return self.connection.execute(
            'SELECT id,finished,status FROM regional_attempts WHERE source=? ORDER BY finished DESC,rowid DESC LIMIT 1',
            (source,),
        ).fetchone()

    def batches(self, source, start, end, limit):
        return self.connection.execute(
            'SELECT b.id,b.run,b.received,b.metadata,b.receipt_ids,b.rows,b.missing FROM regional_batches b '
            'WHERE source=? AND EXISTS(SELECT 1 FROM regional_samples s WHERE s.batch_id=b.id AND valid BETWEEN ? AND ?) '
            'ORDER BY b.id LIMIT ?', (source, start, end, limit),
        ).fetchall()

    def successful_attempt(self, ident, source, receipt_ids):
        return self.connection.execute(
            "SELECT config FROM regional_attempts WHERE batch_id=? AND source=? AND status='normalized' "
            "AND receipts=? ORDER BY finished,rowid LIMIT 1", (ident, source, receipt_ids),
        ).fetchone()

    def receipt(self, ident, source):
        return self.connection.execute(
            'SELECT r.url,r.received,r.sha256,r.http_status,r.range_header,p.payload,p.size FROM regional_receipts r '
            'JOIN regional_raw p ON p.sha256=r.sha256 WHERE r.id=? AND r.source=?', (ident, source),
        ).fetchone()

    def samples(self, ident):
        return self.connection.execute(
            'SELECT valid,lat,lon,pm25,u,v FROM regional_samples WHERE batch_id=? ORDER BY valid,lat,lon',
            (ident,),
        ).fetchall()

    def ledger(self, ident, start, end):
        return self.connection.execute(
            'SELECT slot,target,issued,prediction,prediction_sha,scored,score FROM model_prediction_ledger '
            'WHERE run_id=? AND slot>=? AND slot<? ORDER BY slot', (ident, start, end),
        )


@contextmanager
def open_audit(path):
    with open_readonly(path) as connection:
        yield AuditReads(connection)
