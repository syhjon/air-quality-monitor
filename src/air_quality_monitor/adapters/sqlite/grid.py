"""Persistence for frozen wind grids."""

from contextlib import closing

from ...adapters.sqlite.database import db


def init_grid():
    with closing(db()) as conn, conn:
        conn.execute('CREATE TABLE IF NOT EXISTS wind_grid_hours (slot INTEGER PRIMARY KEY, payload BLOB NOT NULL, fetched INTEGER NOT NULL)')


def load(slot):
    with closing(db()) as conn:
        return conn.execute('SELECT payload,fetched FROM wind_grid_hours WHERE slot=?', (slot,)).fetchone()


def save(slot, payload, fetched):
    with closing(db()) as conn, conn:
        conn.execute('INSERT OR IGNORE INTO wind_grid_hours VALUES(?,?,?)', (slot, payload, fetched))
