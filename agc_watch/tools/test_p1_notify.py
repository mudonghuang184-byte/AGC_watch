# -*- coding: utf-8 -*-
"""合成地址、内存回执、临时配置；不访问网络、摄像头或现场配置。"""
import json
import os
import unittest
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from agc_watch import config, protected
from agc_watch.alarm.notify import (WebhookChannel, _NoRedirect, approval_key,
                                    check_target, check_url)
from agc_watch.source.stream import StreamSource, probe_stream
from agc_watch.ui.settings_dialog import QApplication, QMessageBox, SettingsDialog


def response(data, status=200):
    reply = BytesIO(data)
    reply.getcode = lambda: status
    return reply


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.url = 'https://notify.invalid/topic'
        self.approved = approval_key(self.url, 'ntfy')
        with patch('urllib.request.build_opener') as opener:
            self.ch = WebhookChannel(self.url, 'ntfy', token='old', approved=self.approved)
            self.post = opener.return_value.open
        self.ch._ensure_thread = Mock()

    def test_queue_pressure_and_stop(self):
        for _ in range(56):
            self.assertTrue(self.ch.send({'repeat': True}))
        self.assertFalse(self.ch.send({'repeat': True}))
        for _ in range(8):
            self.assertTrue(self.ch.send({'task_id': 't1'}))
        self.assertFalse(self.ch.send({}))
        self.assertIn('队列已满', self.ch.last_error)
        self.assertEqual(self.ch.stats()['rejected'], 2)
        self.assertEqual(self.ch.stats()['pending'], 64)
        self.assertEqual(self.ch._q.get_nowait()[-1]['task_id'], 't1')
        self.assertEqual(self.ch.stop(0), 64)
        self.assertEqual(self.ch.stats()['failed'], 63)
        self.assertFalse(self.ch.send({}))
        self.post.assert_not_called()

    def test_reload_discards_waiting_and_dequeued_items(self):
        self.ch.send({})
        item = self.ch._q.get_nowait()
        self.ch.send({})
        self.ch.set_config(self.url, 'ntfy', 'new', self.approved)
        self.ch._post(item)
        self.assertEqual(self.ch.stats()['failed'], 2)
        self.post.assert_not_called()
        self.ch.send({})
        self.post.return_value = response(b'{"topic":"topic","event":"message"}')
        self.ch._post(self.ch._q.get_nowait())
        req = self.post.call_args.args[0]
        self.assertEqual(req.get_header('Authorization'), 'Bearer new')
        self.assertEqual(req.full_url, 'https://notify.invalid/')
        self.assertEqual(self.ch.stats()['sent'], 1)
        self.ch.send({})
        self.ch.set_config('https://other.invalid/topic', 'ntfy', 'new', self.approved)
        self.assertFalse(self.ch.send({}))
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(self.ch.stats()['pending'], 0)

    def test_bounded_receipts_and_persistent_sanitized_failure(self):
        self.ch.set_config('https://qyapi.weixin.qq.com/hook?key=secret', 'wecom')
        large = response(b'x' * 65538)
        large.read = Mock(wraps=large.read)
        self.post.side_effect = [response(b'{"errcode":1,"errmsg":"secret"}'),
                                 response(b'invalid'), large, response(b'', 302),
                                 OSError('secret'), response(b'{"errcode":0}')]
        for _ in range(6):
            self.assertTrue(self.ch.send({}))
            self.ch._post(self.ch._q.get_nowait())
            self.assertNotIn('secret', self.ch.last_error)
        large.read.assert_called_once_with(65537)
        self.assertEqual((self.ch.sent, self.ch.failed), (1, 5))
        self.assertTrue(self.ch.last_error)

    def test_expired_notification_is_not_delivered(self):
        with patch('time.monotonic', return_value=1):
            self.ch.send({})
        with patch('time.monotonic', return_value=92):
            self.ch._post(self.ch._q.get_nowait())
        self.assertEqual(self.ch.failed, 1)
        self.post.assert_not_called()

    def test_target_policy(self):
        for url in ('ftp://example.invalid/a', 'https://example.invalid:0/a',
                    'https://example.invalid:65536/a', 'https://[::1]/a',
                    'https://user:pass@example.invalid/a', 'https://[bad',
                    'https://localhost/a', 'http://10.2.3.4/a?key=secret',
                    'https://example.invalid/a\nb', 'https://example.invalid/a/b'):
            with self.subTest(url=url):
                self.assertFalse(check_url(url, 'ntfy')[0])
        url = 'http://10.2.3.4:8080/notice'
        approved = approval_key(url, 'generic')
        self.assertFalse(check_target(url, 'generic')[0])
        self.assertTrue(check_target(url, 'generic', approved=approved)[0])
        self.assertFalse(check_target(url, 'generic', 'secret', approved)[0])
        self.assertFalse(check_target(url + '2', 'generic', approved=approved)[0])
        self.assertFalse(check_target('https://ntfy.sh.example.invalid/a', 'ntfy')[0])
        self.assertIsNone(_NoRedirect().redirect_request(None, None, 302, '', {}, url))

    def test_stream_description_and_error(self):
        url = 'rtsp://user:secret@example.invalid/path?key=secret'
        with patch('agc_watch.source.stream.apply_ffmpeg_options'), \
                patch('cv2.VideoCapture', side_effect=RuntimeError(url)):
            self.assertEqual(StreamSource(url).describe(), '网络流')
            result = probe_stream(url)
        self.assertFalse(result['ok'])
        self.assertNotIn('secret', result['err'])


class NotifyDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(os.environ, QT_QPA_PLATFORM='offscreen'):
            cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.save = Mock(return_value=True)
        with patch('agc_watch.source.winsnap.list_windows', return_value=[]):
            self.dlg = SettingsDialog(config.DEFAULT_CONFIG, save_inline=self.save)
        self.addCleanup(self.dlg.deleteLater)
        self.dlg.ed_hook.setText('https://example.invalid/topic')
        self.dlg.cmb_hook_kind.setCurrentIndex(self.dlg.cmb_hook_kind.findData('ntfy'))

    def test_inline_save_scopes_and_declined_authorization(self):
        self.dlg.sp_usb_index.setValue(4)
        self.dlg.ed_stream.setText('rtsp://camera.invalid/test')
        self.assertTrue(self.dlg._save_inline(self.dlg.lbl_stream_state))
        first = self.save.call_args.args[0]
        self.assertEqual(first['notify']['webhook'], '')
        self.assertEqual(first['source']['stream']['url'], 'rtsp://camera.invalid/test')
        self.dlg.ed_stream.setText('rtsp://camera.invalid/other')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.No):
            self.assertFalse(self.dlg._save_inline(self.dlg.lbl_hook_state))
        self.save.assert_called_once()
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Yes):
            self.assertTrue(self.dlg._save_inline(self.dlg.lbl_hook_state))
        second = self.save.call_args.args[0]
        self.assertEqual(second['source'], first['source'])
        self.assertEqual(second['source']['usb'], config.DEFAULT_CONFIG['source']['usb'])
        self.assertEqual(second['notify']['approved'], approval_key(self.dlg.ed_hook.text(), 'ntfy'))

    def test_test_buttons_dont_commit_and_pending_is_not_success(self):
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Yes), \
                patch('agc_watch.ui.settings_dialog.WebhookChannel') as channel:
            self.dlg._test_webhook()
            channel.return_value.stats.return_value = dict(sent=0, last_error='')
            self.dlg._test_webhook_result()
            self.assertFalse(self.dlg.btn_test_hook.isEnabled())
            self.dlg._hook_deadline = 0
            self.dlg._test_webhook_result()
            self.assertIn('超时', self.dlg.lbl_hook_state.text())
            self.assertTrue(self.dlg.btn_test_hook.isEnabled())
        self.dlg.ed_stream.setText('rtsp://camera.invalid/test')
        with patch('threading.Thread'):
            self.dlg._test_stream()
            self.dlg._stream_timer.stop()
        self.save.assert_not_called()


class ProtectedConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'config.json'
        self.cfg = deepcopy(config.DEFAULT_CONFIG)
        self.url = 'https://private.invalid/secret'
        self.cfg['notify'].update(webhook=self.url, webhook_kind='ntfy', ntfy_token='secret')
        self.cfg['source']['stream']['url'] = 'rtsp://user:secret@camera.invalid/stream'

    def test_legacy_load_and_protected_backup(self):
        self.path.write_text(json.dumps(self.cfg), encoding='utf-8')
        loaded = config.load_config(self.path)
        self.assertEqual(loaded['notify']['webhook'], self.url)
        loaded['notify']['approved'] = approval_key(self.url, 'ntfy')
        with patch.object(protected, '_crypt', side_effect=lambda data, decrypt=False: data[::-1]):
            config.save_config(loaded, self.path)
            previous = self.path.with_suffix('.json.bak')
            for path in (self.path, previous):
                self.assertNotIn(b'secret', path.read_bytes())
                self.assertEqual(config.load_config(path)['source']['stream'],
                                 self.cfg['source']['stream'])
            self.assertEqual(config.load_config(self.path), loaded)
            self.assertNotIn('approved', config.load_config(previous)['notify'])
            backup = previous.read_bytes()
            config.save_config(loaded, self.path)
            self.assertEqual(previous.read_bytes(), backup)

    def test_new_unapproved_target_or_protection_failure_does_not_overwrite(self):
        config.save_config(deepcopy(config.DEFAULT_CONFIG), self.path)
        original = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, '确认'):
            config.save_config(self.cfg, self.path)
        self.cfg['notify']['approved'] = approval_key(self.url, 'ntfy')
        with patch.object(protected, '_crypt', side_effect=ValueError('保护失败')):
            with self.assertRaisesRegex(ValueError, '保护失败'):
                config.save_config(self.cfg, self.path)
        self.assertEqual(self.path.read_bytes(), original)

    @unittest.skipUnless(os.name == 'nt', 'DPAPI 仅 Windows 支持')
    def test_current_user_protection(self):
        data = b'AGC synthetic credentials'
        encrypted = protected._crypt(data)
        self.assertNotIn(data, encrypted)
        self.assertEqual(protected._crypt(encrypted, decrypt=True), data)
