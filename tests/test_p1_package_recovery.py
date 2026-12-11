"""Check the package extraction boundary for standalone recovery."""

import io
import stat
import unittest
import warnings
from zipfile import ZipFile, ZipInfo

from scripts.p1_package_recovery import PACKAGE, REQUIRED, bundle_commit, bundle_entries


class PackageRecoveryTests(unittest.TestCase):
    def make_bundle(self, *, omit=None, extra=None):
        buffer = io.BytesIO()
        with ZipFile(buffer, 'w') as archive:
            archive.comment = b'1' * 40
            for name in sorted(REQUIRED - {omit}):
                archive.writestr(name, b'example')
            if extra is not None:
                with warnings.catch_warnings():
                    warnings.simplefilter('ignore', UserWarning)
                    archive.writestr(extra, b'example')
        return ZipFile(buffer)

    def test_valid_git_bundle_requires_launcher_web_and_compatibility_file(self):
        with self.make_bundle() as bundle:
            self.assertEqual(set(bundle_entries(bundle)), REQUIRED)
            self.assertEqual(bundle_commit(bundle), '1' * 40)
        with self.make_bundle(omit=f'{PACKAGE}/web/index.html') as bundle:
            with self.assertRaisesRegex(ValueError, 'missing required files'):
                bundle_entries(bundle)

    def test_paths_and_case_collisions_are_rejected(self):
        for path in ('../../app.py', f'{PACKAGE}/../app.py', '/app.py', 'APP.py', 'app.py'):
            with self.subTest(path=path), self.make_bundle(extra=path) as bundle:
                with self.assertRaises(ValueError):
                    bundle_entries(bundle)

    def test_symlink_entries_are_rejected(self):
        entry = ZipInfo(f'{PACKAGE}/linked.py')
        entry.create_system = 3
        entry.external_attr = (stat.S_IFLNK | 0o777) << 16
        with self.make_bundle(extra=entry) as bundle:
            with self.assertRaisesRegex(ValueError, 'Unexpected bundle member'):
                bundle_entries(bundle)
