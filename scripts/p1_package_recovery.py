"""Bundle a committed RC11 package with a verified P0 SQLite restore."""

import argparse
import hashlib
import io
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path, PurePosixPath
from zipfile import BadZipFile, ZipFile

from releases.rc13 import app as rc13

from .p0_persistence_replay import DATABASE_NAME, emit, verify_restore


REPOSITORY = Path(__file__).resolve().parents[1]
PACKAGE = 'src/air_quality_monitor'
ROOT_FILES = ('app.py', 'aq_forecast.py', 'aq_schedule.py', 'aq_schedule_sqlite.py',
              'README.md', 'pyproject.toml')
REQUIRED = {*ROOT_FILES, f'{PACKAGE}/__init__.py', f'{PACKAGE}/app.py',
            f'{PACKAGE}/aq_rc11_compat.sha256', f'{PACKAGE}/web/index.html'}
BUNDLE_NAME = 'application.zip'
BUNDLE_LIMIT = 16 * 1024 * 1024
DEADLINE_SECONDS = 300
FREE_RESERVE = 64 * 1024 * 1024


def bundle_entries(bundle):
    """Validate ZIP paths and sizes before creating any application files."""
    entries = {}
    names = set()
    for item in bundle.infolist():
        name = item.filename.removesuffix('/')
        path = PurePosixPath(name)
        if (not name or path.as_posix() != name or path.is_absolute() or '..' in path.parts
                or any(character in name for character in ('\\', ':', '\x00'))):
            raise ValueError(f'Invalid bundle path: {item.filename}')
        folded = name.casefold()
        if folded in names:
            raise ValueError(f'Duplicate bundle path: {name}')
        names.add(folded)
        mode = stat.S_IFMT(item.external_attr >> 16)
        if item.is_dir():
            if mode not in (0, stat.S_IFDIR) or (
                    name not in ('src', PACKAGE) and not name.startswith(PACKAGE + '/')):
                raise ValueError(f'Unexpected bundle directory: {name}')
            continue
        if mode not in (0, stat.S_IFREG) or (name not in ROOT_FILES and not name.startswith(PACKAGE + '/')):
            raise ValueError(f'Unexpected bundle member: {name}')
        entries[name] = item
    if REQUIRED - entries.keys():
        raise ValueError(f'Bundle missing required files: {sorted(REQUIRED - entries.keys())}')
    if sum(item.file_size for item in entries.values()) > BUNDLE_LIMIT:
        raise ValueError('Unpacked application exceeds the bundle size limit.')
    return entries


def bundle_commit(bundle):
    revision = bundle.comment.decode('ascii')
    if not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', revision):
        raise ValueError('Bundle has no Git archive commit comment.')
    return revision


def create_backup(directory, expected_manifest_hash, revision, destination):
    verify_restore(directory, expected_manifest_hash)
    commit = subprocess.check_output(
        ['git', 'rev-parse', '--verify', '--end-of-options', f'{revision}^{{commit}}'],
        cwd=REPOSITORY, text=True).strip()
    with tempfile.TemporaryDirectory(prefix='aq-package-archive-') as temporary:
        bundle_path = Path(temporary) / BUNDLE_NAME
        subprocess.run(['git', 'archive', '--format=zip', '--output', str(bundle_path),
                        commit, '--', *ROOT_FILES, PACKAGE], cwd=REPOSITORY, check=True)
        with ZipFile(bundle_path) as bundle:
            bundle_entries(bundle)
            if bundle_commit(bundle) != commit:
                raise ValueError('Git bundle revision does not match the requested commit.')
            launcher = Path(temporary) / 'app.py'
            rc13.rc13_sync_write(launcher, bundle.read('app.py'))
        _, digest = rc13.rc13_preserve(
            directory / DATABASE_NAME, launcher, destination, [bundle_path], None,
            FREE_RESERVE, time.monotonic() + DEADLINE_SECONDS)
    verify_restore(directory, expected_manifest_hash)
    emit('backup', path=str(destination), manifest_sha256=digest, application_commit=commit)


def restore(backup, expected_manifest_hash, destination):
    deadline = time.monotonic() + DEADLINE_SECONDS
    rc13.rc13_new_destination(destination)
    manifest, digest = rc13.rc13_verify(backup, deadline, expected_manifest_hash)
    files = manifest['files']
    reports = [name for name, detail in files.items() if name.startswith('reports/')
               and BUNDLE_NAME in detail['names']]
    if len(reports) != 1:
        raise ValueError('Expected exactly one sealed application bundle.')
    with (backup / reports[0]).open('rb') as stream:
        payload = stream.read(BUNDLE_LIMIT + 1)
    sealed_bundle = files[reports[0]]
    if (len(payload) > BUNDLE_LIMIT or len(payload) != sealed_bundle['bytes']
            or hashlib.sha256(payload).hexdigest() != sealed_bundle['sha256']):
        raise ValueError('Application bundle does not match the sealed backup.')
    with ZipFile(io.BytesIO(payload)) as bundle:
        commit = bundle_commit(bundle)
        entries = bundle_entries(bundle)
        if bundle.read('app.py') != (backup / 'app.py').read_bytes():
            raise ValueError('Bundled launcher does not match the sealed RC13 launcher.')
        rc13.rc13_disk_budget(destination.parent,
                              files[DATABASE_NAME]['bytes'] + sum(item.file_size for item in entries.values()),
                              FREE_RESERVE)
        with rc13.rc13_stage(destination.parent) as stage:
            for name, item in entries.items():
                rc13.rc13_check_time(deadline)
                output = stage / name
                output.parent.mkdir(parents=True, exist_ok=True)
                rc13.rc13_sync_write(output, bundle.read(item))
            copied = rc13.rc13_fingerprint(backup / DATABASE_NAME, deadline, stage / DATABASE_NAME)
            if copied != files[DATABASE_NAME]:
                raise ValueError('Copied SQLite file does not match the sealed backup.')
            for directory in sorted((item for item in stage.rglob('*') if item.is_dir()),
                                    key=lambda path: len(path.parts), reverse=True):
                rc13.rc13_sync_dir(directory)
            rc13.rc13_publish(stage, destination, deadline)
    emit('restore', path=str(destination), manifest_sha256=digest,
         application_commit=commit, application_files=len(entries), database=copied)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True, dest='command')
    pack = commands.add_parser('backup')
    pack.add_argument('--restored-dir', type=Path, required=True)
    pack.add_argument('--p0-manifest-sha256', required=True)
    pack.add_argument('--revision', default='HEAD')
    pack.add_argument('--to', type=Path, required=True)
    unpack = commands.add_parser('restore')
    unpack.add_argument('--backup', type=Path, required=True)
    unpack.add_argument('--manifest-sha256', required=True)
    unpack.add_argument('--to', type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == 'backup':
            create_backup(args.restored_dir.resolve(strict=True), args.p0_manifest_sha256,
                          args.revision, args.to.absolute())
        else:
            if not re.fullmatch(r'[0-9a-f]{64}', args.manifest_sha256):
                raise ValueError('Restore requires a complete trusted manifest SHA-256.')
            restore(args.backup.absolute(), args.manifest_sha256, args.to.absolute())
    except (OSError, ValueError, KeyError, BadZipFile, subprocess.CalledProcessError) as error:
        parser.exit(1, f'Package recovery failed: {error}\n')


if __name__ == '__main__':
    main()
