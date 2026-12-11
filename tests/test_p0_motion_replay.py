"""Synthetic checks for the optional motion research environment."""

import importlib.util
import unittest

HAS_RESEARCH_DEPS = all(importlib.util.find_spec(name) for name in ('numpy', 'scipy', 'skimage'))

if HAS_RESEARCH_DEPS:
    import numpy as np
    from scipy.ndimage import shift

    from scripts.pm25_motion import GridSpec, concentration_grid, displacement, motion_screen
    from scripts.p0_motion_replay import grouped_readings


@unittest.skipUnless(HAS_RESEARCH_DEPS, 'optional motion research dependencies are unavailable')
class MotionReplayTests(unittest.TestCase):
    def setUp(self):
        north, east = np.mgrid[-10:11, -10:11]
        self.field = (12 * np.exp(-((north + 3) ** 2 + (east - 1) ** 2) / 11)
                      + 7 * np.exp(-((north - 3) ** 2 + (east + 4) ** 2) / 6))

    def test_shift_recovers_north_and_east_signs(self):
        result = displacement(self.field, shift(self.field, (1, -1), order=0))
        self.assertEqual(result['global_ne'], [1, -1])
        np.testing.assert_allclose(result['local_ne'], [1, -1], atol=0.45)
        self.assertEqual(motion_screen({'primary': result}), 'repeatable')

    def test_stationary_hotspot_and_uniform_intensity_change_are_not_motion(self):
        for target in (self.field, self.field * 1.5 + 3):
            with self.subTest(maximum=target.max()):
                self.assertEqual(motion_screen({'primary': displacement(self.field, target)}),
                                 'primary:stationary_or_out_of_range')

    def test_dropout_does_not_create_motion_and_low_support_abstains(self):
        masked = self.field.copy()
        masked[:, :5] = np.nan
        self.assertEqual(motion_screen({'primary': displacement(self.field, masked)}),
                         'primary:stationary_or_out_of_range')
        masked[:, 5:19] = np.nan
        self.assertEqual(displacement(self.field, masked)['status'], 'insufficient_support')

    def test_grid_masks_unsupported_cells_and_preserves_constant_values(self):
        groups = np.array([[-100, 0], [100, 0], [0, 200]])
        result = concentration_grid(groups, np.full(3, 12.0), GridSpec())
        self.assertAlmostEqual(result[10, 10], 12.0)
        self.assertTrue(np.isnan(result[10, 12]))
        self.assertTrue(np.isnan(result[0, 0]))

    def test_spatial_groups_merge_nearby_sensors_and_exclude_movement(self):
        def reading(ident, pm, lat=24.1781):
            return {'hardware_id': ident, 'lat': lat, 'lon': 120.6651, 'pm25': pm}

        first = [reading('a', 2), reading('b', 4), reading('moved', 10), reading('missing', 5)]
        second = [reading('a', 6), reading('b', 8), reading('moved', 10, lat=24.19)]
        groups, folds, paired = grouped_readings(first, second)
        self.assertEqual(paired, 2)
        self.assertEqual(len(folds), 1)
        np.testing.assert_array_equal(groups[:, 2:], [[3, 7]])
