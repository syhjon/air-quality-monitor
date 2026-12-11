"""Exercise RC13 snapshot recovery while a verified SQLite copy receives writes."""

import argparse
import re
import shutil
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from releases.rc13 import app as rc13

from .p0_persistence_replay import DATABASE_NAME, emit, sha256
from .p1_package_recovery import BUNDLE_NAME, FREE_RESERVE, restore


PROBE_KEY = '__aq_recovery_drill_generation__'
SETTINGS = ('history_settings', 'wind_settings')
DEADLINE_SECONDS = 60


def probe_values(connection):
    return [connection.execute(f'SELECT value FROM {table} WHERE key=?', (PROBE_KEY,)).fetchone()
            for table in SETTINGS]


def generation(connection, value):
    for table in SETTINGS:
        connection.execute(f'UPDATE {table} SET value=? WHERE key=?', (value, PROBE_KEY))


def backup_during_writes(source, launcher, bundle, destination):
    with closing(sqlite3.connect(source)) as writer:
        if writer.execute('PRAGMA journal_mode=WAL').fetchone()[0] != 'wal':
            raise ValueError('Could not enable WAL on the disposable copy.')
        writer.execute('PRAGMA wal_autocheckpoint=0')
        if probe_values(writer) != [None, None]:
            raise ValueError('The reserved drill marker already exists.')
        with writer:
            for table in SETTINGS:
                writer.execute(f'INSERT INTO {table}(key,value) VALUES (?,1)', (PROBE_KEY,))
        writer.execute('BEGIN IMMEDIATE')
        generation(writer, 2)
        original_budget = rc13.rc13_disk_budget
        active_step = {}
        budget_calls = 0

        def pause_for_writer(path, remaining, reserve):
            nonlocal budget_calls
            original_budget(path, remaining, reserve)
            budget_calls += 1
            # The first budget call checks the source size. The next comes
            # from SQLite's first progress callback after the reader is pinned.
            if budget_calls == 2 and remaining > 0:
                start = time.monotonic()
                writer.commit()
                first_commit = probe_values(writer)
                writer.execute('BEGIN IMMEDIATE')
                writer.execute('UPDATE history_settings SET value=3 WHERE key=?', (PROBE_KEY,))
                writer.rollback()
                after_rollback = probe_values(writer)
                with writer:
                    generation(writer, 4)
                active_step.update(remaining_bytes=remaining,
                                   generation_after_first_commit=first_commit,
                                   generation_after_rollback=after_rollback,
                                   latest_generation=probe_values(writer),
                                   writer_elapsed_ms=(time.monotonic() - start) * 1000,
                                   checkpoint=writer.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone(),
                                   wal_bytes=source.with_name(source.name + '-wal').stat().st_size)

        with patch.object(rc13, 'rc13_disk_budget', side_effect=pause_for_writer):
            _, digest = rc13.rc13_preserve(
                source, launcher, destination, [bundle], None, FREE_RESERVE,
                time.monotonic() + DEADLINE_SECONDS)
        if (not active_step or active_step['generation_after_first_commit'] != [(2,), (2,)]
                or active_step['generation_after_rollback'] != [(2,), (2,)]
                or active_step['latest_generation'] != [(4,), (4,)]):
            raise ValueError('Expected two commits and one rollback during backup.')
        _, wal_pages, checkpointed = active_step['checkpoint']
        if wal_pages <= checkpointed:
            raise ValueError('Expected the active snapshot to pin WAL pages.')
        after = writer.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
        if after[0] != 0 or after[1] != after[2]:
            raise ValueError('WAL checkpoint remained incomplete after backup.')
        emit('writer', **active_step, checkpoint_after_backup=after)
    return digest


def drill(sealed_backup, trusted_seal, output):
    manifest, _ = rc13.rc13_verify(sealed_backup, time.monotonic() + DEADLINE_SECONDS, trusted_seal)
    files = manifest['files']
    name, = (name for name, entry in files.items() if name.startswith('reports/')
             and BUNDLE_NAME in entry['names'])
    original_path = sealed_backup / DATABASE_NAME
    emit('input', source_manifest_sha256=trusted_seal,
         database=files[DATABASE_NAME], sqlite_version=sqlite3.sqlite_version)
    with tempfile.TemporaryDirectory(prefix='aq-wal-drill-') as temporary:
        work = Path(temporary).resolve()
        source = work / DATABASE_NAME
        bundle = work / BUNDLE_NAME
        shutil.copyfile(original_path, source)
        shutil.copyfile(sealed_backup / name, bundle)
        if sha256(source) != files[DATABASE_NAME]['sha256'] or sha256(bundle) != files[name]['sha256']:
            raise ValueError('Disposable database or package copy did not match the verified source.')
        backup = output / 'backup'
        digest = backup_during_writes(source, sealed_backup / 'app.py', bundle, backup)
    restored = output / 'restored'
    restore(backup, digest, restored)
    restored_db = restored / DATABASE_NAME
    with closing(sqlite3.connect(restored_db.as_uri() + '?mode=ro&immutable=1', uri=True)) as snapshot:
        values = probe_values(snapshot)
        if values != [(1,), (1,)]:
            raise ValueError('Restored snapshot included post-boundary or partial writes.')
        if snapshot.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ValueError('Restored snapshot failed integrity_check.')
    new_manifest, _ = rc13.rc13_verify(backup, time.monotonic() + DEADLINE_SECONDS, digest)
    if sha256(restored_db) != new_manifest['files'][DATABASE_NAME]['sha256']:
        raise ValueError('Restored snapshot file does not match its sealed backup.')
    rc13.rc13_verify(sealed_backup, time.monotonic() + DEADLINE_SECONDS, trusted_seal)
    emit('result', manifest_sha256=digest, captured_utc=new_manifest['captured_utc'],
         restored_generation=values, source_seal_reverified=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sealed-backup', type=Path, required=True)
    parser.add_argument('--manifest-sha256', required=True)
    parser.add_argument('--output', type=Path, required=True, help='A new, empty evidence directory')
    args = parser.parse_args()
    if not re.fullmatch(r'[0-9a-f]{64}', args.manifest_sha256):
        parser.error('Expected a complete trusted manifest SHA-256.')
    try:
        output = args.output.resolve(strict=True)
        if any((output / name).exists() or (output / name).is_symlink() for name in ('backup', 'restored')):
            raise ValueError('Choose an evidence directory without a backup or restore destination.')
        drill(args.sealed_backup.absolute(), args.manifest_sha256, output)
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        parser.exit(1, f'WAL drill failed: {error}\n')


if __name__ == '__main__':
    main()
