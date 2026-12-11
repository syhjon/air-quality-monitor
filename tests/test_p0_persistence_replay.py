"""Check frozen cohort selection and retrospective receipt handling."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from scripts.p0_persistence_replay import (
    CATALOG_POSITION,
    DATABASE_NAME,
    score_pairs,
    slot_receipt,
    verify_restore,
)
from src.air_quality_monitor.domain.evaluation import ErrorMetrics


def station(ident, pm25, lat=24.18, *, position_source='歷史座標'):
    return dict(hardware_id=ident, pm25=pm25, lat=lat, lon=120.66,
                position_source=position_source)


class PersistenceReplayTests(unittest.TestCase):
    def test_cohort_matches_ids_excludes_moved_and_records_catalog_use(self):
        origin = {'rows': [station('2', 10), station('1', 8),
                           station('moved', 12), station('missing', 30)]}
        target = {'rows': [station('unrelated', 40), station('moved', 12, lat=24.19),
                           station('2', 12, position_source=CATALOG_POSITION), station('1', 9)]}
        total = ErrorMetrics()
        ids, counts, scores = score_pairs(origin, target, total)
        self.assertEqual(ids, ['1', '2'])
        self.assertEqual(dict(counts), dict(origin_rows=4, target_rows=4, missing_target=1,
                                           moved_over_limit=1, catalog_position_pairs=1,
                                           pairs=2, scored_origins=1))
        self.assertEqual(scores['mae'], 1.5)
        self.assertEqual(scores['bias'], -1.5)
        self.assertEqual(total.result(), scores)

    def test_receipt_distinguishes_missing_and_incompatible_inputs(self):
        hour, slot = 7200, 7500
        archive = SimpleNamespace(manifest={'wot_catalog': 'catalog', 'pm:7200': None})
        self.assertEqual(slot_receipt(archive, slot, slot)['timing_evidence'], 'missing_block')
        block = {'sha256': 'block', 'mask': 1, 'fetched': slot}
        archive.manifest[f'pm:{hour}'] = block
        self.assertEqual(slot_receipt(archive, slot, slot)['timing_evidence'], 'missing_slot_in_block')
        block['mask'] = 2
        for fetched, expected in ((slot - 1, 'block_fetched_before_slot_label'),
                                  (slot, 'timestamp_compatible_only'),
                                  (slot + 1, 'archived_version_after_issue')):
            with self.subTest(fetched=fetched):
                block['fetched'] = fetched
                self.assertEqual(slot_receipt(archive, slot, slot)['timing_evidence'], expected)

    def test_restore_requires_trusted_manifest_digest_and_no_sidecars(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            files = {}
            for name in ('app.py', DATABASE_NAME):
                contents = name.encode()
                (directory / name).write_bytes(contents)
                files[name] = {'bytes': len(contents), 'sha256': hashlib.sha256(contents).hexdigest()}
            manifest = json.dumps({'files': files}).encode()
            (directory / 'manifest.json').write_bytes(manifest)
            digest = hashlib.sha256(manifest).hexdigest()
            self.assertEqual(verify_restore(directory, digest), files)
            with self.assertRaisesRegex(ValueError, 'trusted digest'):
                verify_restore(directory, 'wrong')
            (directory / DATABASE_NAME).write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, 'does not match the manifest'):
                verify_restore(directory, digest)
            (directory / f'{DATABASE_NAME}-wal').touch()
            with self.assertRaisesRegex(ValueError, 'sidecar'):
                verify_restore(directory, digest)
