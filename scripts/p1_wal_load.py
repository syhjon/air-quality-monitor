"""Measure a bounded concurrent SQLite backup workload on a disposable copy."""

import argparse
import math
import re
import shutil
import sqlite3
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from queue import Empty, Queue

from releases.rc13 import app as rc13

from .p0_persistence_replay import DATABASE_NAME, emit, sha256
from .p1_package_recovery import BUNDLE_NAME, FREE_RESERVE, restore


TRANSACTIONS = 80
PERIOD_SECONDS = 0.075
BACKUP_TRIGGERS = (10, 30, 50)
DEADLINE_SECONDS = 60


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def writer(source, payload, progress):
    wal = source.with_name(source.name + '-wal')
    samples = []
    with closing(sqlite3.connect(source, timeout=.5)) as connection:
        if connection.execute('PRAGMA journal_mode=WAL').fetchone()[0] != 'wal':
            raise ValueError('WAL mode could not be enabled.')
        connection.execute('PRAGMA wal_autocheckpoint=1000')
        connection.executescript(
            'CREATE TABLE recovery_load_payload (generation INTEGER PRIMARY KEY, payload BLOB NOT NULL);'
            'CREATE TABLE recovery_load_receipt (generation INTEGER PRIMARY KEY, bytes INTEGER NOT NULL);')
        phase_start = time.monotonic()
        for generation in range(1, TRANSACTIONS + 1):
            due = phase_start + (generation - 1) * PERIOD_SECONDS
            time.sleep(max(0, due - time.monotonic()))
            started_utc = utc_now()
            started = time.monotonic()
            with connection:
                connection.execute('INSERT INTO recovery_load_payload VALUES (?,?)', (generation, payload))
                connection.execute('INSERT INTO recovery_load_receipt VALUES (?,?)', (generation, len(payload)))
            finished = time.monotonic()
            samples.append(dict(generation=generation, started_utc=started_utc, finished_utc=utc_now(),
                                elapsed_ms=(finished - started) * 1000,
                                start_delay_ms=(started - due) * 1000, wal_bytes=wal.stat().st_size))
            progress.put(generation)
    return samples


def percentile_95(values):
    return sorted(values)[math.ceil(.95 * len(values)) - 1]


def phase(source, payload, *, output=None, launcher=None, bundle=None):
    progress = Queue()
    backups = []
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(writer, source, payload, progress)
        if output is not None:
            observed = 0
            for trigger in BACKUP_TRIGGERS:
                while observed < trigger:
                    try:
                        observed = progress.get(timeout=5)
                    except Empty:
                        if pending.done():
                            pending.result()
                        raise ValueError('Writer stalled before the backup trigger.') from None
                path = output / f'backup-{trigger:02d}'
                started = time.monotonic()
                started_utc = utc_now()
                _, seal = rc13.rc13_preserve(source, launcher, path, [bundle], None, FREE_RESERVE,
                                             started + DEADLINE_SECONDS)
                backups.append(dict(trigger=trigger, path=path, seal=seal, started_utc=started_utc,
                                    finished_utc=utc_now(), elapsed_ms=(time.monotonic() - started) * 1000))
        samples = pending.result()
    label = 'backup' if output is not None else 'control'
    for sample in samples:
        emit('write', phase=label, **sample)
    latencies = [sample['elapsed_ms'] for sample in samples]
    emit('phase', phase=label, transactions=len(samples), p95_ms=percentile_95(latencies),
         max_ms=max(latencies), peak_sampled_wal_bytes=max(s['wal_bytes'] for s in samples))
    return samples, backups


def validate_snapshot(original, snapshot, payload, lower, upper):
    uri = snapshot.as_uri() + '?mode=ro&immutable=1'
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        rows = connection.execute('SELECT generation, payload FROM recovery_load_payload ORDER BY generation')
        count = 0
        for count, (generation, data) in enumerate(rows, start=1):
            if generation != count or data != payload:
                raise ValueError('Snapshot payloads are not a complete committed prefix.')
        receipts = connection.execute(
            'SELECT generation, bytes FROM recovery_load_receipt ORDER BY generation').fetchall()
        if receipts != [(generation, len(payload)) for generation in range(1, count + 1)]:
            raise ValueError('Snapshot payloads and receipts cross a transaction boundary.')
        if not lower <= count <= upper:
            raise ValueError('Snapshot generation does not fit the observed read boundary.')
    if sha256(original) != sha256(snapshot):
        raise ValueError('Restored SQLite bytes differ from the sealed snapshot.')
    return count


def drill(sealed, trusted_seal, output):
    manifest, _ = rc13.rc13_verify(sealed, time.monotonic() + DEADLINE_SECONDS, trusted_seal)
    files = manifest['files']
    bundle_name, = (name for name, entry in files.items() if name.startswith('reports/')
                    and BUNDLE_NAME in entry['names'])
    original = sealed / DATABASE_NAME
    with closing(sqlite3.connect(original.as_uri() + '?mode=ro&immutable=1', uri=True)) as connection:
        hour, payload = connection.execute(
            'SELECT hour,payload FROM history_hours WHERE sealed=1 ORDER BY hour DESC LIMIT 1').fetchone()
    emit('input', transactions_per_phase=TRANSACTIONS, period_seconds=PERIOD_SECONDS,
         backup_triggers=BACKUP_TRIGGERS, archive_hour=hour, payload_bytes=len(payload),
         source_manifest_sha256=trusted_seal, sqlite_version=sqlite3.sqlite_version)
    with tempfile.TemporaryDirectory(prefix='aq-wal-load-') as temporary:
        work = Path(temporary).resolve()
        control, source, bundle = (work / name for name in ('control.sqlite3', DATABASE_NAME, BUNDLE_NAME))
        for path in (control, source):
            shutil.copyfile(original, path)
            if sha256(path) != files[DATABASE_NAME]['sha256']:
                raise ValueError('Disposable database does not match the verified source.')
        shutil.copyfile(sealed / bundle_name, bundle)
        if sha256(bundle) != files[bundle_name]['sha256']:
            raise ValueError('Application bundle copy failed verification.')
        phase(control, payload)
        writes, backups = phase(source, payload, output=output, launcher=sealed / 'app.py', bundle=bundle)
        for item in backups:
            verify_backup(item, writes, payload, output)
    rc13.rc13_verify(sealed, time.monotonic() + DEADLINE_SECONDS, trusted_seal)
    emit('result', source_seal_reverified=True, verified_backups=len(backups))


def verify_backup(item, writes, payload, output):
    path, seal = item['path'], item['seal']
    manifest, _ = rc13.rc13_verify(path, time.monotonic() + DEADLINE_SECONDS, seal)
    captured = manifest['captured_utc']
    lower = sum(row['finished_utc'] <= item['started_utc'] for row in writes)
    upper = sum(row['started_utc'] <= captured for row in writes)
    overlap = sum(item['started_utc'] <= row['finished_utc'] <= item['finished_utc']
                  for row in writes)
    if not overlap:
        raise ValueError('No writer commits overlapped the backup operation.')
    restored = output / f"restored-{item['trigger']:02d}"
    restore(path, seal, restored)
    generation = validate_snapshot(path / DATABASE_NAME, restored / DATABASE_NAME, payload, lower, upper)
    emit('verified_backup', **{key: value for key, value in item.items() if key != 'path'},
         captured_utc=captured, committed_prefix=generation, eligible_prefix_range=[lower, upper],
         overlapping_commits=overlap)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sealed-backup', type=Path, required=True)
    parser.add_argument('--manifest-sha256', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if not re.fullmatch(r'[0-9a-f]{64}', args.manifest_sha256):
        parser.error('Expected a complete trusted manifest SHA-256.')
    try:
        output = args.output.resolve(strict=True)
        if any((output / f'{kind}-{trigger:02d}').exists() or
               (output / f'{kind}-{trigger:02d}').is_symlink()
               for kind in ('backup', 'restored') for trigger in BACKUP_TRIGGERS):
            raise ValueError('Choose a new output directory for all backup and restore destinations.')
        drill(args.sealed_backup.absolute(), args.manifest_sha256, output)
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        parser.exit(1, f'WAL load drill failed: {error}\n')


if __name__ == '__main__':
    main()
