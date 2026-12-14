# -*- coding: utf-8 -*-
"""配置持久化回归：只使用临时文件，不构造真实窗口。"""

import errno
import hashlib
import json
import os
import subprocess
import sys
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agc_watch import config
from agc_watch.alarm.notify import Notifier
from agc_watch.ui.main_window import ConfigLoadError, MainWindow, QMessageBox


class ConfigPersistenceTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'agc_config.json'
        self.backup = Path(str(self.path) + '.bak')
        self.cfg = config.load_config(self.path)
        self.cfg['tasks'] = [config.make_task(
            't1', '测试任务', [0, 0, 1, 1], {'freeze': {'on': True}})]
        self.win = SimpleNamespace(cfg_path=self.path, cfg=self.cfg)

    def test_first_start_and_restore(self):
        cfg = MainWindow._load_cfg(self.win)
        self.assertEqual(json.loads(self.path.read_bytes()), cfg)
        self.assertEqual(cfg['tasks'], [])
        self.assertEqual(cfg['notify']['webhook'], '')
        self.assertEqual(cfg['notify']['ntfy_token'], '')
        self.assertEqual(cfg['source']['stream']['url'], '')
        notifier = Notifier(cfg)
        self.assertFalse(notifier.webhook.enabled())
        self.assertFalse(notifier.notify({'level': '严重'}))
        self.win._ready = False
        self.win._save_cfg = Mock()
        MainWindow._persist_window(self.win)
        self.win._save_cfg.assert_not_called()
        self.assertFalse(self.backup.exists())

    def test_backup_is_previous_valid_file_even_after_noop_save(self):
        config.save_config(self.cfg, self.path)
        original = self.path.read_bytes()
        self.cfg['tasks'][0]['name'] = '改名'
        config.save_config(self.cfg, self.path)
        config.save_config(self.cfg, self.path)
        self.assertEqual(self.backup.read_bytes(), original)
        self.assertEqual(config.load_config(self.backup)['tasks'][0]['name'], '测试任务')
        self.assertEqual(config.load_config(self.path)['tasks'][0]['name'], '改名')

    def test_invalid_original_blocks_start_and_overwrite(self):
        config.save_config(self.cfg, self.backup)
        original_backup = self.backup.read_bytes()
        future = json.dumps({'version': config.CFG_VERSION + 1}).encode()
        for raw in (b'{', b'\xff', b'[]', b'{"tasks":[null]}', b'{"source":null}',
                    b'{"source":{"screen":null}}', b'{"source":{"type":"unknown"}}',
                    b'{"source":{"screen":{"mode":"invalid"}}}',
                    b'{"window":null}', b'{"judge":{"R_move":NaN}}',
                    b'{"timing":{"fps":Infinity}}', b'{"timing":{"fps":1e400}}',
                    b'{"tasks":[{"name":"","rect":[0,0,1,1]}]}', future):
            with self.subTest(raw=raw):
                self.path.write_bytes(raw)
                for _ in range(2):
                    with self.assertRaisesRegex(ConfigLoadError, r'监测未启动[\s\S]*\.bak'):
                        MainWindow._load_cfg(self.win)
                    with self.assertRaises(ValueError):
                        config.save_config(self.cfg, self.path)
                    self.assertEqual(self.path.read_bytes(), raw)
                    self.assertEqual(self.backup.read_bytes(), original_backup)

    def test_missing_main_with_backup_is_not_first_start(self):
        config.save_config(self.cfg, self.backup)
        with self.assertRaisesRegex(ConfigLoadError, '主配置缺失'):
            MainWindow._load_cfg(self.win)
        self.assertFalse(self.path.exists())

    def test_invalid_or_unserializable_candidate_keeps_original(self):
        config.save_config(self.cfg, self.path)
        original = self.path.read_bytes()
        for changes in ({'version': config.CFG_VERSION + 1}, {'store': {'keep_days': 366}},
                        {'source': None}, {'judge': {'R_move': float('nan')}}):
            with self.assertRaises(ValueError):
                config.save_config(dict(self.cfg, **changes), self.path)
        self.cfg['tasks'][0]['cooldown'] = 1
        candidate = deepcopy(self.cfg)
        with patch.object(config.json, 'dumps', side_effect=ValueError('序列化失败')):
            with self.assertRaisesRegex(ValueError, '序列化失败'):
                config.save_config(self.cfg, self.path)
        self.assertEqual(self.cfg, candidate)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse(self.backup.exists())

    def test_disk_full_cancels_save(self):
        config.save_config(self.cfg, self.path)
        original = self.path.read_bytes()
        self.cfg['tasks'].clear()
        with patch.object(os, 'fsync', side_effect=OSError(errno.ENOSPC, '磁盘已满')):
            with self.assertRaises(OSError):
                config.save_config(self.cfg, self.path)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse(self.backup.exists())
        self.assertFalse(list(self.path.parent.glob('*.tmp')))

    def test_locked_destination_preserves_original_and_warns(self):
        config.save_config(self.cfg, self.path)
        original = self.path.read_bytes()
        self.cfg['tasks'].clear()
        replace = os.replace

        def locked(src, dst):
            self.assertEqual(Path(src).parent, self.path.parent)
            if Path(dst) == self.path:
                raise PermissionError('文件被占用')
            replace(src, dst)

        with patch.object(os, 'replace', locked), patch.object(QMessageBox, 'warning') as warn:
            self.assertFalse(MainWindow._save_cfg(self.win))
            self.assertIn('文件被占用', warn.call_args.args[2])
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.backup.read_bytes(), original)
        self.assertFalse(list(self.path.parent.glob('*.tmp')))

    @unittest.skipUnless(os.name == 'nt', '文件打开时禁止替换是 Windows 特性')
    def test_windows_open_file_blocks_replace(self):
        config.save_config(self.cfg, self.path)
        self.cfg['tasks'].clear()
        with self.path.open('rb') as held:
            with self.assertRaises(PermissionError):
                config.save_config(self.cfg, self.path)
            self.assertEqual(self.path.read_bytes(), held.read())
        self.assertEqual(len(config.load_config(self.path)['tasks']), 1)
        self.assertFalse(list(self.path.parent.glob('*.tmp')))

    def test_process_exit_before_main_replace(self):
        config.save_config(self.cfg, self.path)
        digest = hashlib.sha256(self.path.read_bytes()).digest()
        # 真正中止子进程，绕过 finally；只有临时目录内的主件替换会触发退出。
        script = """
import os
from pathlib import Path
from agc_watch import config

path = Path.cwd() / 'agc_config.json'
cfg = config.load_config(path)
cfg['tasks'][0]['id'] = 'new'
replace = os.replace
def interrupt(src, dst):
    if Path(dst) == path:
        os._exit(73)
    replace(src, dst)
os.replace = interrupt
config.save_config(cfg, path)
"""
        paths = os.pathsep.join(os.path.abspath(p) for p in sys.path)
        result = subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', script],
                                cwd=self.path.parent, env=dict(os.environ, PYTHONPATH=paths),
                                timeout=30)
        self.assertEqual(result.returncode, 73)
        for path in (self.path, self.backup):
            self.assertEqual(hashlib.sha256(path.read_bytes()).digest(), digest)
            self.assertEqual([t['id'] for t in config.load_config(path)['tasks']], ['t1'])

    def test_v5_v9_regions_survive_second_load(self):
        screen = [[0.1, 0.1, 0.4, 0.2], [0.6, 0.6, 0.2, 0.2]]
        canvas = [[0, 0, 1, 0.5], [0, 0.5, 0.5, 0.5]]
        regions = [{'id': 'r1', 'rect': screen[0]}, {'id': 'r2', 'rect': screen[1]}]
        expected = [('a', screen[0], True), ('b', screen[1], False)]
        for version, rects in ((5, canvas), (9, screen)):
            with self.subTest(version=version):
                tasks = [{'id': tid, 'name': tid, 'rect': rect, 'region': region['id'],
                          'enabled': enabled, 'checks': {'freeze': {'on': True}}}
                         for (tid, _, enabled), rect, region in zip(expected, rects, regions)]
                source = {'type': 'screen', 'screen': {'mode': 'regions', 'regions': regions}}
                old = {'version': version, 'source': source, 'tasks': tasks}
                self.path.write_text(json.dumps(old), encoding='utf-8')
                for _ in range(2):
                    cfg = config.load_config(self.path)
                    self.assertEqual(cfg['version'], config.CFG_VERSION)
                    self.assertEqual([(t['id'], t['rect'], t['enabled']) for t in cfg['tasks']],
                                     expected)
                    config.save_config(cfg, self.path)

    def test_v1_v2_tasks_survive_loading(self):
        for key, name in (('rois', 'label'), ('tasks', 'name')):
            with self.subTest(key=key):
                old = {key: [{name: '原任务', 'kind': 'freeze', 'rect': [0, 0, 1, 1]}]}
                self.path.write_text(json.dumps(old), encoding='utf-8')
                cfg = MainWindow._load_cfg(self.win)
                self.assertEqual(cfg['tasks'][0]['name'], '原任务')
                self.assertTrue(cfg['tasks'][0]['checks']['freeze']['on'])
                self.assertEqual(json.loads(self.path.read_bytes()), old)


if __name__ == '__main__':
    unittest.main()
