# -*- coding: utf-8 -*-
"""迁移只操作匿名合成配置，禁止覆盖不识别的配置。"""

import json
import os
import subprocess
import sys
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from agc_watch import config, gui


class MigrationTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'agc_config.json'

    def test_future_migration_never_rewrites_checks(self):
        future = {'version': config.CFG_VERSION + 1,
                  'tasks': [{'id': 'a', 'checks': {'future': {'on': True}}}]}
        original = deepcopy(future)
        with self.assertRaisesRegex(ValueError, '新版程序'):
            config.migrate(future)
        self.assertEqual(future, original)
        future['version'] = config.CFG_VERSION
        with self.assertRaisesRegex(ValueError, '不支持的判据'):
            config.save_config(future, self.path)
        self.assertFalse(self.path.exists())

    def test_missing_regions_is_not_explicit_empty(self):
        rect = [0.1, 0.2, 0.3, 0.4]
        for version in (None, 5, 8):
            with self.subTest(version=version):
                sc = {'mode': 'region', 'rect': rect}
                raw = {'source': {'type': 'screen', 'screen': sc}}
                if version:
                    raw['version'] = version
                self.path.write_text(json.dumps(raw), encoding='utf-8')
                cfg = config.load_config(self.path)
                self.assertEqual(config.screen_regions(cfg), [{'id': 'r1', 'rect': rect}])
                cfg['source']['screen']['regions'] = []
                config.save_config(cfg, self.path)
                screen = config.load_config(self.path)['source']['screen']
                self.assertEqual(screen['regions'], [])
                self.assertIsNone(screen['rect'])

    def test_coordinates_only_migrate_once(self):
        rect = [0.2, 0.1, 0.6, 0.8]
        for version in (5, 6, 7, 8, 9, None):
            with self.subTest(version=version):
                sc = {'mode': 'regions', 'regions': [{'id': 'r1', 'rect': rect}]}
                task = {'id': 'x', 'name': 'x', 'region': 'r1', 'enabled': True,
                        'rect': [0, 0, 1, 1] if version == 5 else rect,
                        'checks': {'state': {'on': True, 'mode': 'color'}}}
                raw = {'source': {'type': 'screen', 'screen': sc}, 'tasks': [task]}
                if version:
                    raw['version'] = version
                self.path.write_text(json.dumps(raw), encoding='utf-8')
                for _ in range(2):
                    cfg = config.load_config(self.path)
                    t, = cfg['tasks']
                    self.assertEqual((t['id'], t['region'], t['rect'], t['enabled']),
                                     ('x', 'r1', rect, True))
                    self.assertEqual(t['checks']['state']['mode'], 'color')
                    config.save_config(cfg, self.path)

    def test_invalid_regions_never_shrink_monitoring_silently(self):
        good = {'id': 'r1', 'rect': [0, 0, 1, 1]}
        for bad in (good, [0, 0, 0, 1], [0.6, 0, 0.5, 1], [0, 0, 1, 'bad']):
            with self.subTest(bad=bad):
                sc = {'mode': 'regions', 'regions': [good, bad]}
                raw = {'source': {'type': 'screen', 'screen': sc}}
                self.path.write_text(json.dumps(raw), encoding='utf-8')
                with self.assertRaisesRegex(ValueError, '区域'):
                    config.load_config(self.path)
                self.assertEqual(json.loads(self.path.read_bytes()), raw)

    def test_process_lock_survives_replace_and_recovers_after_exit(self):
        script = """
import os
from agc_watch.config import ConfigBusyError, config_lock
try:
    with config_lock('agc_config.json'):
        os._exit(43)
except ConfigBusyError:
    raise SystemExit(42)
"""
        def attempt():
            paths = os.pathsep.join(os.path.abspath(p) for p in sys.path)
            return subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', script],
                                  cwd=self.path.parent, env=dict(os.environ, PYTHONPATH=paths),
                                  timeout=30).returncode

        with config.config_lock(self.path):
            config.save_config(config.load_config(self.path), self.path)
            self.assertEqual(attempt(), 42)
            with config.config_lock(self.path.with_name('other.json')):
                self.assertTrue(self.path.is_file())
        self.assertEqual(attempt(), 43)
        with config.config_lock(self.path):
            self.assertEqual(config.load_config(self.path)['tasks'], [])
        self.assertFalse(Path(str(self.path) + '.lock').exists())

    def test_busy_gui_does_not_construct_window_even_if_wakeup_times_out(self):
        window = Mock()
        with patch.multiple(gui, CFG_PATH=str(self.path), MainWindow=window, QApplication=Mock(),
                            QFont=Mock(), QMessageBox=Mock(), app_icon=Mock(),
                            _set_app_user_model_id=Mock(), _notify_running_instance=Mock()):
            with config.config_lock(self.path):
                for wake, exit_code in ((True, 0), (False, 1)):
                    gui._notify_running_instance.return_value = wake
                    self.assertEqual(gui._run([]), exit_code)
                    window.assert_not_called()
        self.assertFalse(self.path.exists())


if __name__ == '__main__':
    unittest.main()
