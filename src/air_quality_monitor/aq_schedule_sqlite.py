"""SQLite access for regional scheduling and its read-only status snapshot."""

from contextlib import closing
import json
import sqlite3

from .aq_schedule import LEASE_SECONDS, claim_transition


def initialize(connect):
    with closing(connect()) as conn, conn:
        conn.execute('''CREATE TABLE IF NOT EXISTS rc11_schedule_jobs (
          id TEXT PRIMARY KEY, source TEXT NOT NULL, cycle INTEGER NOT NULL,
          config TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL,
          retry_at INTEGER NOT NULL, updated INTEGER NOT NULL, message TEXT NOT NULL,
          attempt_id TEXT)''')
        conn.execute('CREATE INDEX IF NOT EXISTS rc11_schedule_recent ON rc11_schedule_jobs(updated)')


def claim(connect, job, now, encode):
    with closing(connect()) as c, c:
        c.execute('BEGIN IMMEDIATE')
        row = c.execute('SELECT status,attempts,retry_at FROM rc11_schedule_jobs WHERE id=?',
                        (job['id'],)).fetchone()
        transition = claim_transition(row, now)
        if transition is None:
            return None
        state, count = transition
        if state == 'exhausted':
            c.execute("UPDATE rc11_schedule_jobs SET status='exhausted',retry_at=0,updated=?,message=? WHERE id=?",
                      (now, '最後一次工作租約已到期，停止重試。', job['id']))
            return None
        retry_at = now + LEASE_SECONDS
        if row:
            c.execute('UPDATE rc11_schedule_jobs SET status=?,attempts=?,retry_at=?,updated=? WHERE id=?',
                      (state, count, retry_at, now, job['id']))
        else:
            c.execute('INSERT INTO rc11_schedule_jobs VALUES(?,?,?,?,?,?,?,?,?,?)',
                      (job['id'], job['source'], job['cycle'], encode(job['args']).decode(),
                       state, count, retry_at, now, '', None))
        return count


def finish(connect, job_id, count, state, retry, now, message, attempt_id):
    with closing(connect()) as c, c:
        cur = c.execute(
            'UPDATE rc11_schedule_jobs SET status=?,retry_at=?,updated=?,message=?,attempt_id=? '
            'WHERE id=? AND attempts=? AND status=?',
            (state, retry, now, message, attempt_id, job_id, count, 'running'))
        return bool(cur.rowcount)


def status(path, sources, clock):
    out = {'recent_jobs': [], 'sources': {}}
    if not path.is_file():
        return out
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=15)) as c:
        c.execute('BEGIN')
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'rc11_schedule_jobs' in tables:
            rows = c.execute(
                'SELECT id,source,cycle,config,status,attempts,retry_at,updated,message,attempt_id '
                'FROM rc11_schedule_jobs ORDER BY updated DESC,rowid DESC LIMIT 50')
            out['recent_jobs'] = [
                dict(id=ident, source=source, cycle=cycle, config=json.loads(config),
                     status=state, attempts=count, retry_at=retry, updated=updated,
                     message=message, attempt_id=attempt)
                for ident, source, cycle, config, state, count, retry, updated, message, attempt in rows
            ]
        if 'regional_batches' in tables and 'regional_samples' in tables:
            for source in sources:
                row = c.execute('''
                    SELECT b.id, b.run, b.received, MIN(s.valid), MAX(s.valid)
                    FROM regional_batches b JOIN regional_samples s ON s.batch_id=b.id
                    WHERE b.id=(SELECT id FROM regional_batches WHERE source=?
                                ORDER BY received DESC,id LIMIT 1)
                    AND (s.pm25 IS NOT NULL OR (s.u IS NOT NULL AND s.v IS NOT NULL))
                    GROUP BY b.id
                ''', (source,)).fetchone()
                if row:
                    ident, run, received, first, last = row
                    out['sources'][source] = dict(
                        batch_id=ident, run=run, received=received, first_valid=first,
                        last_valid=last, latest_batch_expired=last < clock())
    return out
