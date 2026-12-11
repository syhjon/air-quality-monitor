"""Check episode selection, input integrity, and pooled error reporting."""

import importlib.util
import unittest
from datetime import timezone

HAS_RESEARCH_DEPS = all(importlib.util.find_spec(name) for name in ('numpy', 'scipy', 'skimage'))

if HAS_RESEARCH_DEPS:
    from scripts.p0_motion_replication import EPISODE_SECONDS, aggregate, episode_cutoffs, parse_episodes


@unittest.skipUnless(HAS_RESEARCH_DEPS, 'optional motion research dependencies are unavailable')
class MotionReplicationTests(unittest.TestCase):
    def test_complete_episodes_exclude_original_and_leading_partial(self):
        before = 2 * EPISODE_SECONDS + 4 * 3600
        self.assertEqual(episode_cutoffs(0, before), (3600, [before - EPISODE_SECONDS, before]))
        with self.assertRaisesRegex(ValueError, 'hourly anchor'):
            episode_cutoffs(0, before + 1)
        with self.assertRaisesRegex(ValueError, 'one complete earlier episode'):
            episode_cutoffs(0, EPISODE_SECONDS)

    def test_parser_rejects_duplicate_hours_and_missing_completion(self):
        cutoff = EPISODE_SECONDS + 3600
        plan = dict(record='replication_plan', first_archive_block_epoch=0, first_eligible_origin_epoch=3600,
                    original_first_origin_epoch=cutoff, episode_cutoffs_epoch=[cutoff], first_origin_epoch=3600,
                    restore_manifest_sha256='fixture')
        header = dict(record='input', restore_manifest_sha256='fixture', first_origin_epoch=3600,
                      last_origin_epoch=cutoff - 3600, environment={}, center=[], group_m=250,
                      primary={}, alternate={}, lag_seconds=900)
        windows = [dict(record='window', origin_epoch=t, earlier_epoch=t - 900, screen='repeatable')
                   for t in range(3600, cutoff, 3600)]
        summary = dict(record='summary', windows=72, restore_verified_after_replay=True,
                       screen_counts={'repeatable': 72})
        records = [plan, header, *windows, summary, dict(record='replication_complete', episodes=1)]
        self.assertEqual(parse_episodes(iter(records)), (plan, [windows]))
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            parse_episodes(iter(records[:-1]))
        records[3] = windows[0]
        with self.assertRaisesRegex(ValueError, 'out-of-order'):
            parse_episodes(iter(records))

    def test_summary_weights_errors_by_scored_rows(self):
        def window(n, mae, rmse, screen, vector, timestamp):
            return dict(screen=screen, origin_epoch=timestamp, spatial_groups=4,
                        variants={'primary': {'status': 'estimated', 'global_ne': vector}},
                        holdout=[dict(n=n, mae=mae, rmse=rmse)] * 2)

        result = aggregate([[window(1, 1, 1, 'repeatable', [1, 0], 3600)],
                            [window(3, 3, 3, 'primary:stationary_or_out_of_range', [0, 0], 90000)]], timezone.utc)
        self.assertEqual(result['windows'], 2)
        self.assertEqual(result['holdout'][0]['coverage'], 0.5)
        self.assertEqual(result['holdout'][0]['mae'], 2.5)
        self.assertAlmostEqual(result['holdout'][0]['rmse'], 7 ** 0.5)
        self.assertEqual(result['repeatable_days'], ['1970-01-01'])
        self.assertEqual(result['primary_outcomes'], {'within_shift_range': 1, 'zero_shift': 1})
