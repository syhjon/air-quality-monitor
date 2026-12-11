"""Build, install, and smoke-test the sealed application from a restored tree."""

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from zipfile import ZipFile

from releases.rc13 import app as rc13

from .p0_persistence_replay import DATABASE_NAME, emit, sha256
from .p1_package_recovery import BUNDLE_NAME, PACKAGE, bundle_commit, bundle_entries


BUILD_TOOLS = ('setuptools==80.9.0', 'wheel==0.45.1')
LEGACY_MODEL_ID = '3d00aeae58022b7f22ab97f51f1de89049794bb1a3af320681e930b6bd5140ba'


def restored_files(restored, backup, seal):
    manifest, _ = rc13.rc13_verify(backup, time.monotonic() + 60, seal)
    reports = [name for name, entry in manifest['files'].items()
               if name.startswith('reports/') and BUNDLE_NAME in entry['names']]
    if len(reports) != 1:
        raise ValueError('Expected one sealed application ZIP.')
    payload = (backup / reports[0]).read_bytes()
    if hashlib.sha256(payload).hexdigest() != manifest['files'][reports[0]]['sha256']:
        raise ValueError('Source ZIP hash differs from the sealed backup.')
    with ZipFile(io.BytesIO(payload)) as bundle:
        entries = {name: hashlib.sha256(bundle.read(item)).hexdigest()
                   for name, item in bundle_entries(bundle).items()}
        commit = bundle_commit(bundle)
    entries[DATABASE_NAME] = manifest['files'][DATABASE_NAME]['sha256']
    actual = {p.relative_to(restored).as_posix(): sha256(p)
              for p in restored.rglob('*') if p.is_file()}
    if actual != entries:
        raise ValueError('Restored application files or database differ from the sealed backup.')
    return commit, entries


def command(args, cwd, environment):
    print('+', *map(str, args), file=sys.stderr, flush=True)
    return subprocess.check_output(args, cwd=cwd, env=environment, text=True)


def request(port, path):
    with closing(HTTPConnection('127.0.0.1', port, timeout=5)) as client:
        client.request('GET', path)
        response = client.getresponse()
        if response.status != 200:
            raise ValueError(f'{path}: HTTP {response.status}')
        return response.read()


def smoke(launcher, working, environment, log_path, expected_html):
    with closing(sqlite3.connect((working / DATABASE_NAME).as_uri() + '?mode=ro&immutable=1',
                                uri=True)) as database:
        hour, fetched, mask = database.execute(
            'SELECT hour,fetched,mask FROM history_hours WHERE sealed=1 ORDER BY hour DESC LIMIT 1').fetchone()
    with socket.socket() as reservation:
        reservation.bind(('127.0.0.1', 0))
        port = reservation.getsockname()[1]
    command_line = [str(launcher), '--port', str(port)]
    with log_path.open('xb') as log:
        process = subprocess.Popen(command_line, cwd=working, env=environment,
                                   stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 15
            ready = f'Air Quality Monitor: http://127.0.0.1:{port}'.encode()
            while ready not in log_path.read_bytes():
                if process.poll() is not None:
                    raise ValueError('Installed launcher exited during startup.')
                if time.monotonic() >= deadline:
                    raise TimeoutError('Installed launcher did not start.')
                time.sleep(.1)
            html = request(port, '/')
            worker = request(port, '/assets/history-cache-worker.js')
            status = json.loads(request(port, '/api/history/status?hours=72'))
            raw = json.loads(request(port, f'/api/history/raw-cache-hour?hour={hour}'))
            automation = json.loads(request(port, '/api/automation/status'))
            if (html != expected_html or b'self.onmessage=' not in worker
                    or status['db_path'] != str(working / DATABASE_NAME)
                    or raw['hour'] != hour or raw['version'] != [fetched, mask]
                    or len(raw['frames']) != 12 or automation['forecast_enabled']
                    or automation['regional_enabled']):
                raise ValueError('Installed HTTP responses do not match the recovered package and data.')
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if process.returncode:
            raise ValueError(f'Installed launcher exit status {process.returncode}.')
    return dict(frames=len(raw['frames']), archive_hour=hour,
                html_sha256=hashlib.sha256(html).hexdigest(),
                history_worker_sha256=hashlib.sha256(worker).hexdigest(), server_exit=process.returncode)


def drill(restored, backup, seal, wheelhouse, guard, output):
    commit, entries = restored_files(restored, backup, seal)
    environment = {key: value for key, value in os.environ.items()
                   if not key.lower().endswith('_proxy')
                   and not key.startswith(('AIR_QUALITY_', 'PYTHON', 'PIP_'))}
    environment.update(PIP_CONFIG_FILE=os.devnull, PYTHONDONTWRITEBYTECODE='1')
    package_entries = {name.removeprefix('src/'): digest for name, digest in entries.items()
                       if name.startswith(PACKAGE + '/')}
    with tempfile.TemporaryDirectory(prefix='aq-installed-recovery-') as temporary:
        root = Path(temporary).resolve()
        source, working = root / 'build-source', root / 'runtime'
        working.mkdir()
        for name in entries.keys() - {DATABASE_NAME}:
            target = source / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(restored / name, target)
        for purpose in ('builder', 'installed'):
            command([sys.executable, '-I', '-m', 'venv', root / purpose], working, environment)
        builder = root / 'builder/bin/python'
        runtime = root / 'installed/bin/python'
        installer = ['-I', '-m', 'pip', '--disable-pip-version-check', '--no-cache-dir']
        print(command([builder, *installer, 'install', '--no-index', '--no-deps',
                       '--find-links', wheelhouse, *BUILD_TOOLS], working, environment),
              file=sys.stderr, end='')
        print(command([builder, *installer, 'wheel', '--no-index', '--no-deps', '--no-build-isolation',
                       '--wheel-dir', root, source], working, environment), file=sys.stderr, end='')
        wheel, = root.glob('air_quality_monitor-*.whl')
        with ZipFile(wheel) as archive:
            actual = {name: hashlib.sha256(archive.read(name)).hexdigest()
                      for name in archive.namelist() if name.startswith('air_quality_monitor/')}
        if actual != package_entries:
            raise ValueError('Wheel package bytes differ from the recovered source.')
        print(command([runtime, *installer, 'install', '--no-index', '--no-deps', wheel],
                      working, environment), file=sys.stderr, end='')
        launcher = root / 'installed/bin/air-quality-monitor'
        command([launcher, '--help'], working, environment)
        if any(working.iterdir()):
            raise ValueError('Installed --help wrote files into the empty runtime directory.')
        details = json.loads(command([runtime, '-B', '-c',
                                      'import json, air_quality_monitor; '
                                      'from air_quality_monitor.model_version import RC4_CODE_SHA; '
                                      'print(json.dumps([air_quality_monitor.__file__, RC4_CODE_SHA]))'],
                                     working, environment))
        site_packages = Path(details[0]).resolve().parents[1]
        if not site_packages.is_relative_to(root / 'installed') or details[1] != LEGACY_MODEL_ID:
            raise ValueError('Runtime package location or model identity is incorrect.')
        if any(sha256(site_packages / name) != digest for name, digest in package_entries.items()):
            raise ValueError('Installed package bytes differ from the recovered source.')
        shutil.copyfile(restored / DATABASE_NAME, working / DATABASE_NAME)
        environment['PYTHONPATH'] = str(guard)
        guard_path = command([runtime, '-B', '-c', 'import sitecustomize; print(sitecustomize.__file__)'],
                             working, environment).strip()
        if Path(guard_path).resolve() != guard / 'sitecustomize.py':
            raise ValueError('Expected the loopback-only fixture to be active.')
        result = smoke(launcher, working, environment, output / 'server.log',
                       (source / PACKAGE / 'web/index.html').read_bytes())
        if restored_files(restored, backup, seal) != (commit, entries):
            raise ValueError('Restore changed during the installed drill.')
        with (output / wheel.name).open('xb') as target, wheel.open('rb') as artifact:
            shutil.copyfileobj(artifact, target)
        emit('installed_recovery', **result, application_commit=commit,
             wheel=wheel.name, wheel_sha256=sha256(wheel), runtime_model_sha256=details[1],
             package_files=len(package_entries), source_preserved=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('restored', 'backup', 'wheelhouse', 'guard', 'output'):
        parser.add_argument(f'--{name}', type=Path, required=True)
    parser.add_argument('--manifest-sha256', required=True)
    args = parser.parse_args()
    if not re.fullmatch(r'[0-9a-f]{64}', args.manifest_sha256):
        parser.error('Expected a complete trusted manifest SHA-256.')
    try:
        drill(args.restored.resolve(strict=True), args.backup.resolve(strict=True), args.manifest_sha256,
              args.wheelhouse.resolve(strict=True), args.guard.resolve(strict=True),
              args.output.resolve(strict=True))
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f'Installed recovery failed: {error}\n')


if __name__ == '__main__':
    main()
