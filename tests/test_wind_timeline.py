import gzip
import json
import unittest
from unittest.mock import Mock, patch

from src.air_quality_monitor.adapters.http import Handler
from src.air_quality_monitor.application.wind import WindObservations


class WindTimelineTests(unittest.TestCase):
    def test_batch_preserves_snapshot_shape_and_missing_slots(self):
        hour = 3600
        samples = {'s': [[2, 90], None, None, None, None, None],
                   'unlocated': [[1, None], None, None, None, None, None]}
        row = (gzip.compress(json.dumps(samples).encode()), 7200, 1)
        shared = {'s': {'id': 'Station', 'lat': 24, 'lon': 120}}, (1, 0), 0, (1800,)
        archive = Mock()
        archive.read_snapshot.return_value = (row, *shared)
        archive.read_snapshots.return_value = ({hour: row}, *shared)
        wind = WindObservations(archive, Mock(), Mock())
        with patch('src.air_quality_monitor.application.wind.expected_slot', return_value=4500):
            result = wind.wind_timeline(hour, hour)
            present, missing = result['hours'][hour]['frames']
            self.assertEqual(present, wind.wind_snapshot(hour))
            self.assertEqual(missing, wind.wind_snapshot(4200))
            self.assertEqual(present['missing_position'], 1)
            self.assertFalse(missing['available'])
            self.assertEqual(wind.wind_snapshot(3900)['offset_seconds'], 300)
            with self.assertRaises(ValueError):
                wind.wind_timeline(hour, hour+3600)
        archive.read_snapshots.assert_called_once_with(hour, hour)

    def test_batch_is_capped_at_twelve_aligned_hours(self):
        archive = Mock()
        wind = WindObservations(archive, Mock(), Mock())
        for start, end in ((0, 43200), (300, 3600), (3600, 0)):
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                wind.wind_timeline(start, end)
        archive.read_snapshots.assert_not_called()

    def test_route_compresses_batch_and_rejects_missing_bounds(self):
        handler = Handler.__new__(Handler)
        handler.operations = Mock()
        handler.operations.wind_timeline.return_value = {'hours': {}}
        handler.headers = {'Accept-Encoding': 'gzip'}
        handler.reply = Mock()
        handler.reply_json = Mock()
        handler.path = '/api/wind/timeline?start=3600&end=7200'
        handler.do_GET()
        handler.operations.wind_timeline.assert_called_once_with(3600, 7200)
        status, content, mime, encoding = handler.reply.call_args.args
        self.assertEqual((status, mime, encoding), (200, 'application/json; charset=utf-8', 'gzip'))
        self.assertEqual(json.loads(gzip.decompress(content)), {'hours': {}})

        handler.path = '/api/wind/timeline?start=3600'
        handler.do_GET()
        self.assertEqual(handler.reply_json.call_args.args[0], 400)
