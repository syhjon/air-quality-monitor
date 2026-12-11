"""Exercise application ports and verify that the dependency direction stays inward."""

import ast
import json
import sqlite3
import tempfile
import unittest
from collections import OrderedDict
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import app
from src.air_quality_monitor.application import automation, forecast, history_ingest, regional_ingest
from src.air_quality_monitor.adapters.sqlite import history as history_sqlite


class LayerBoundaries(unittest.TestCase):
    def test_application_and_domain_do_not_import_adapters_or_startup(self):
        package = Path(app.__file__).parent
        common = {'adapters', 'bootstrap', 'composition', 'app', 'legacy_exports', 'runtime', 'devserver'}
        for layer, forbidden in (('application', common), ('domain', common | {'application'})):
            for path in (package / layer).rglob('*.py'):
                with self.subTest(path=path.name):
                    for node in ast.walk(ast.parse(path.read_bytes())):
                        if isinstance(node, ast.Import):
                            targets = (item.name for item in node.names)
                        elif isinstance(node, ast.ImportFrom):
                            targets = (node.module,) if node.module else (item.name for item in node.names)
                        else:
                            continue
                        self.assertTrue(all(forbidden.isdisjoint(name.split('.')) for name in targets))

    def test_forecast_inputs_can_be_replaced_and_changed_during_calculation(self):
        point = {'id': 'A', 'device': 'A', 'lat': 24, 'lon': 120, 'pm25': 20}
        observations = Mock(return_value=dict(
            available=True, slot=600, center=point, rows=[point],
            map_points=[('A', 24, 120, 20, False), ('B', 24, 120.001, 20, False),
                        ('C', 24.001, 120, 20, False)],
        ))
        wind = Mock(return_value=dict(
            available=True, slot=600, wind_slot=600,
            points=[dict(lat=24, lon=120, speed=0, direction=None),
                    dict(lat=24, lon=120.001, speed=0, direction=None)],
        ))
        version = Mock(return_value=('initial',))
        dependencies = forecast.ForecastInputs(version, observations, wind)
        with patch.object(forecast, 'FORECAST_CACHE', OrderedDict()), patch.object(forecast, 'FORECAST_CACHE_BYTES', 0):
            args = (600, 'A', 10, 5, 0, 'from_mps')
            first = forecast.local_forecast(*args, inputs=dependencies)
            second = forecast.local_forecast(*args, inputs=dependencies)
            self.assertFalse(first['cache_hit'])
            self.assertEqual(second, {**first, 'cache_hit': True})
            observations.assert_called_once_with(600, 'A', 10, True)
            wind.assert_called_once_with(600)
            version.side_effect = [('new',), ('changed',)]
            with self.assertRaisesRegex(ValueError, '預測輸入資料更新中'):
                forecast.local_forecast(*args, inputs=dependencies)
            self.assertEqual(len(forecast.FORECAST_CACHE), 1)
            self.assertFalse(forecast.FORECAST_LOCK.locked())

    def test_regional_acquisition_preserves_response_before_failed_decoding(self):
        archive = Mock(spec=regional_ingest.RegionalArchive)
        request = Mock(return_value=(b'invalid payload', 200, 'text/plain', '', ''))

        def download(source, bbox, spacing, hours, run_text, step, noncommercial, read):
            self.assertEqual(read('https://fixture.invalid'), b'invalid payload')
            archive.save_receipt.assert_called_once()
            raise ValueError('fixture decode failed')

        acquisition = regional_ingest.RegionalIngestion(archive, request, download, Mock())
        result = acquisition.regional_fetch('gfs', (120, 24, 121, 25), 0.25, 1, None, 0)
        self.assertEqual((result['status'], result['receipts']), ('raw_only', 1))
        self.assertIn('fixture decode failed', result['message'])
        self.assertEqual([event[0] for event in archive.mock_calls],
                         ['initialize', 'save_receipt', 'save_attempt'])

    def test_scheduler_accepts_an_independent_job_store(self):
        jobs = Mock(spec=automation.ScheduleJobs)
        jobs.claim.return_value = 3
        jobs.finish.return_value = True
        fetch = Mock(side_effect=ValueError('fixture unavailable'))
        use_case = automation.Automation(jobs, Mock(), fetch, Mock(), Mock(), Mock(), clock=lambda: 200)
        config = app.rc11_config('120,24,120.25,24.25', .25, 'gfs', False)
        with patch.object(automation, 'rc11_plan', return_value=[
            {'id': 'sample', 'source': 'gfs', 'args': {'step': 0}},
        ]), patch.object(automation, 'rc11_update'):
            self.assertEqual(use_case.rc11_collect_once(config), 'retry')
        fetch.assert_called_once_with('gfs', step=0)
        self.assertEqual(jobs.finish.call_args.args,
                         ('sample', 3, 'retry', 3800, 200, 'ValueError: fixture unavailable', None))


class RegistryTransactions(unittest.TestCase):
    def test_event_failure_rolls_back_deployment_state(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
                app, 'DB_PATH', Path(directory) / 'fixture.sqlite3'):
            app.init_model_registry()
            with closing(app.db()) as conn, conn:
                conn.executescript("""
                    UPDATE model_deployment_state SET run_id='original' WHERE singleton=1;
                    CREATE TRIGGER deny_event BEFORE INSERT ON model_deployment_events
                    BEGIN SELECT RAISE(FAIL, 'event not saved'); END;
                """)
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'event not saved'):
                app.registry_change({'action': 'reset'})
            self.assertEqual(app.registry_summary()['active'], 'original')
            self.assertEqual(app.registry_summary()['events'], [])


class ObservationTransactions(unittest.TestCase):
    def test_partial_hour_cannot_overwrite_observations_or_invalidate_cache(self):
        hour = 1796900400
        full = {'status': 'success', 'data': {'10': '|'.join(['10'] * 12)}}
        partial = {'status': 'success', 'data': {'10': '20'}}
        reader = Mock(side_effect=[(data, json.dumps(data).encode()) for data in (full, partial)])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'fixture.sqlite3'
            with patch.object(app, 'DB_PATH', path), patch.object(history_sqlite, 'HOUR_CACHE', OrderedDict()):
                archive = history_sqlite.HistoryArchive(app.db)
                archive.initialize()
                use_case = history_ingest.HistoryIngestion(archive, Mock(), reader, Mock(), lambda: path)
                with patch.object(history_ingest, 'HISTORY', dict(history_ingest.HISTORY)):
                    use_case.fetch_hour(hour, now=hour+3900)
                    original = history_sqlite.archive_hour(hour)
                    cached = history_sqlite.local_hour(hour)
                    revision = history_ingest.HISTORY['revision']
                    with self.assertRaisesRegex(ValueError, '保留舊資料'):
                        use_case.fetch_hour(hour, now=hour+4200)
                    self.assertEqual(history_sqlite.archive_hour(hour), original)
                    self.assertIs(history_sqlite.local_hour(hour)[0], cached[0])
                    self.assertEqual(history_ingest.HISTORY['revision'], revision)
