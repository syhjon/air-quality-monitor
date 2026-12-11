"""SQLite location, connection settings and disk usage."""

import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path


def default_db_path():
    configured = os.environ.get('AIR_QUALITY_DB_PATH')
    if configured:
        return Path(configured).expanduser().resolve()
    package = Path(__file__).resolve().parents[2]
    root = package.parent.parent if package.parent.name == 'src' else Path.cwd()
    legacy = root / 'air_quality.sqlite3'
    if legacy.exists() or any(legacy.with_name(legacy.name + suffix).exists()
                              for suffix in ('-wal', '-shm', '-journal')):
        return legacy
    return root / 'var' / 'data' / legacy.name


DB_PATH = default_db_path()


def db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.execute('PRAGMA busy_timeout=15000')
    return conn


def archive_disk_bytes():
    size=0
    for p in (DB_PATH,Path(str(DB_PATH)+'-wal')):
        try: size+=p.stat().st_size
        except FileNotFoundError: pass  # WAL may be removed between connections.
    return size


@contextmanager
def open_readonly(path):
    uri = Path(path).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=15)) as conn:
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        yield conn
