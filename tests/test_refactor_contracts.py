from argparse import Namespace
from contextlib import closing, ExitStack, redirect_stdout
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import app
import aq_forecast
import aq_schedule
from src.air_quality_monitor import devserver


def stage_package_sources(source, destination):
    for name in ('app.py', *app.APP_MODULES):
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source.parent / name, target)


class ForecastContracts(unittest.TestCase):
    def test_public_forecast_uses_independent_rules(self):
        self.assertIs(app.forecast_model, aq_forecast.forecast_model)
        self.assertIs(app.WindGrid, aq_forecast.WindGrid)
        with self.assertRaisesRegex(ValueError, '^預測時間或擴散參數不支援。$'):
            aq_forecast.forecast_model({}, {}, 0, 0)
        center = dict(id='center', device='center', lat=24, lon=120, pm25=20)
        snapshot = dict(available=True, slot=600, center=center, rows=[center],
                        map_points=[('center', 24, 120, 20, False),
                                    ('east', 24, 120.001, 20, False),
                                    ('north', 24.001, 120, 20, False)])
        wind = dict(available=True, slot=600, wind_slot=600,
                    points=[dict(lat=24, lon=120, speed=0, direction=None),
                            dict(lat=24, lon=120.001, speed=0, direction=None)])
        result = aq_forecast.forecast_model(snapshot, wind, minutes=5, diffusivity=0)
        self.assertEqual(result['predicted_count'], 1)
        self.assertAlmostEqual(result['center_prediction']['pm25'], 20)
        self.assertEqual(result['target_slot'], 900)

    def test_rc11_model_identity_is_retained_only_for_the_verified_build(self):
        previous = '3d00aeae58022b7f22ab97f51f1de89049794bb1a3af320681e930b6bd5140ba'
        source = Path(app.__file__).resolve()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            files = ('app.py', *app.APP_MODULES)
            stage_package_sources(source, root)
            build = sha256(b''.join(sha256((root / name).read_bytes()).digest() for name in files))
            (root / 'aq_rc11_compat.sha256').write_text(build.hexdigest() + '\n')
            self.assertEqual(app._model_code_sha(root / source.name), previous)
            model = root / 'application' / 'forecast.py'
            model.write_bytes(model.read_bytes() + b'\n')
            self.assertNotEqual(app._model_code_sha(root / source.name), previous)


class DevelopmentReloadContracts(unittest.TestCase):
    def test_module_edit_restarts_only_after_valid_syntax(self):
        source = Path(app.__file__).resolve()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            stage_package_sources(source, root)
            module = root / 'application' / 'forecast.py'
            original = module.read_bytes()
            ticks = 0

            def tick(_):
                nonlocal ticks
                ticks += 1
                if ticks == 3:
                    module.write_bytes(original + b'\ninvalid =\n')
                elif ticks == 6:
                    module.write_bytes(original + b'\nvalid = None\n')
                elif ticks == 9:
                    raise KeyboardInterrupt

            args = Namespace(port=8000, interval=60, retry=15, weather_archive=False,
                             regional_auto_bbox=None, regional_auto_noncommercial=False,
                             forecast_auto=False)
            messages = io.StringIO()
            with ExitStack() as contexts:
                contexts.enter_context(patch.object(devserver, 'SOURCE', root / source.name))
                contexts.enter_context(patch.object(app.time, 'monotonic', side_effect=lambda: ticks * .3))
                contexts.enter_context(patch.object(app.time, 'sleep', side_effect=tick))
                start = contexts.enter_context(patch.object(app.subprocess, 'Popen'))
                contexts.enter_context(patch.object(app, 'stop_child'))
                contexts.enter_context(redirect_stdout(messages))
                start.return_value.poll.return_value = None
                app.dev_supervisor(args)
            self.assertEqual(start.call_count, 2)
            self.assertIn('語法錯誤，保留現有伺服器', messages.getvalue())
            self.assertIn('偵測到程式碼變更，重新啟動', messages.getvalue())


class SchedulingContracts(unittest.TestCase):
    def setUp(self):
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        root = contexts.enter_context(tempfile.TemporaryDirectory())
        self.path = Path(root) / 'archive.sqlite3'
        contexts.enter_context(patch.object(app, 'DB_PATH', self.path))
        self.now = 1796904000
        self.config = app.rc11_config('118,22,123,26', 1, 'cams,geos,gfs,ifs', True)
        self.job = app.rc11_plan(self.now, self.config)[0]

    def test_rule_boundaries(self):
        self.assertEqual(aq_schedule.completion({'status': 'failed'}, 3, 100, app.RC11_RETRY),
                         ('retry', 3700, ''))
        self.assertEqual(aq_schedule.completion({'status': 'raw_only', 'message': 'ecCodes'}, 4, 100,
                                                 app.RC11_RETRY),
                         ('decoder_required', 0, 'ecCodes'))
        self.assertIsNone(aq_schedule.claim_transition(('running', 1, 101), 100))
        self.assertEqual(aq_schedule.claim_transition(('running', 1, 101), 101), ('running', 2))
        self.assertEqual(aq_schedule.claim_transition(('running', 4, 101), 101), ('exhausted', 4))

    def test_claim_and_finish_are_transactional(self):
        self.assertEqual(app.rc11_status()['recent_jobs'], [])
        self.assertFalse(self.path.exists())
        app.init_rc11_jobs()
        with closing(app.db()) as c, c:
            c.executescript("""
                CREATE TABLE effect (id TEXT);
                CREATE TRIGGER interrupted_claim AFTER INSERT ON rc11_schedule_jobs
                BEGIN
                    INSERT INTO effect VALUES (new.id);
                    SELECT RAISE(FAIL, 'interrupted');
                END;
            """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'interrupted'):
            app.rc11_claim(self.job, self.now)
        with closing(app.db()) as c, c:
            self.assertEqual(c.execute('SELECT * FROM effect').fetchall(), [])
            self.assertEqual(c.execute('SELECT * FROM rc11_schedule_jobs').fetchall(), [])
            c.execute('DROP TRIGGER interrupted_claim')
        self.assertEqual(app.rc11_claim(self.job, self.now), 1)
        at_expiry = self.now + aq_schedule.LEASE_SECONDS
        self.assertEqual(app.rc11_claim(self.job, at_expiry), 2)
        with patch.object(app, 'rc11_update') as update:
            result = app.rc11_finish(self.job, 1, {'status': 'normalized'}, at_expiry)
            self.assertEqual(result, 'stale_completion')
            update.assert_not_called()
        self.assertEqual(app.rc11_status()['recent_jobs'][0]['status'], 'running')
        with patch.object(app, 'rc11_update') as update:
            def committed(*args, **kwargs):
                self.assertEqual(app.rc11_status()['recent_jobs'][0]['status'], 'normalized')

            update.side_effect = committed
            self.assertEqual(app.rc11_finish(self.job, 2, {'status': 'normalized'}, at_expiry),
                             'normalized')
            update.assert_called_once()

    def test_cli_status_envelope_without_creating_a_database(self):
        launcher = Path(__file__).resolve().parents[1] / 'app.py'
        result = subprocess.run([sys.executable, '-B', str(launcher), '--automation-status'],
                                env=dict(os.environ, AIR_QUALITY_DB_PATH=str(self.path)),
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, '')
        self.assertEqual(json.loads(result.stdout), app.rc11_status())
        self.assertFalse(self.path.exists())
