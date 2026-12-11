"""Exercise snapshot prefix and receipt verification without a timed workload."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from scripts.p1_wal_load import validate_snapshot


class WalLoadTests(unittest.TestCase):
    def test_snapshot_requires_contiguous_matching_tables_and_expected_boundary(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary).resolve() / 'fixture.sqlite3'
            with closing(sqlite3.connect(path)) as database, database:
                database.executescript(
                    'CREATE TABLE recovery_load_payload(generation INTEGER PRIMARY KEY, payload BLOB);'
                    'CREATE TABLE recovery_load_receipt(generation INTEGER PRIMARY KEY, bytes INTEGER);'
                    "INSERT INTO recovery_load_payload VALUES (1, X'6162');"
                )
            with self.assertRaisesRegex(ValueError, 'transaction boundary'):
                validate_snapshot(path, path, b'ab', 1, 1)
            with closing(sqlite3.connect(path)) as database, database:
                database.execute('INSERT INTO recovery_load_receipt VALUES (1, 2)')
            self.assertEqual(validate_snapshot(path, path, b'ab', 1, 1), 1)
            with self.assertRaisesRegex(ValueError, 'observed read boundary'):
                validate_snapshot(path, path, b'ab', 2, 3)
            with closing(sqlite3.connect(path)) as database, database:
                database.execute('UPDATE recovery_load_payload SET generation=2')
            with self.assertRaisesRegex(ValueError, 'complete committed prefix'):
                validate_snapshot(path, path, b'ab', 1, 1)
