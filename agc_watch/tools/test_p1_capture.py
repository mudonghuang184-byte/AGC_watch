# -*- coding: utf-8 -*-
"""使用模拟驱动验证设备、预取和临时回放资源的释放。"""
import threading
import unittest
from unittest.mock import Mock, patch

from agc_watch.source import winsnap
from agc_watch.source.replay import ReplaySource
from agc_watch.source.usb import CaptureSource
from agc_watch.ui.prefetch import FramePrefetch


class CaptureTests(unittest.TestCase):
    def test_failed_open_and_configuration_release_each_candidate(self):
        first, second = Mock(), Mock()
        first.isOpened.return_value = False
        second.set.side_effect = RuntimeError('配置异常')
        with patch('cv2.VideoCapture', side_effect=[first, second]):
            with self.assertRaises(RuntimeError):
                CaptureSource(0, backend=1)._open()
        first.release.assert_called_once()
        second.release.assert_called_once()

    def test_driver_read_failure_releases_capture(self):
        src = CaptureSource()
        cap = Mock()
        src._open = Mock(return_value=cap)
        cap.read.side_effect = RuntimeError('secret')
        cap.release.side_effect = src._stop.set
        src._loop()
        self.assertNotIn('secret', src.note)
        cap.release.assert_called_once()
        self.assertIsNone(src._cap)

    def test_stop_interrupts_backoff(self):
        src = CaptureSource()
        waiting = threading.Event()
        src._open = Mock(return_value=None)
        wait = src._stop.wait

        def entered(timeout):
            waiting.set()
            return wait(timeout)

        with patch.object(src._stop, 'wait', side_effect=entered):
            src.start()
            self.addCleanup(src.stop)
            self.assertTrue(waiting.wait(2))
            self.assertTrue(src.stop(0.5))
            self.assertIsNone(src._thread)

    def test_blocking_open_prevents_double_start_and_late_read(self):
        src = CaptureSource()
        active, resume = threading.Event(), threading.Event()
        cap = Mock()

        def blocked(*args):
            active.set()
            resume.wait(3)
            return cap

        with patch('cv2.VideoCapture', side_effect=blocked):
            src.start()
            try:
                self.assertTrue(active.wait(2))
                self.assertFalse(src.stop(0))
                self.assertTrue(src._thread.is_alive())
                with self.assertRaises(RuntimeError):
                    src.start()
            finally:
                resume.set()
                self.assertTrue(src.stop(2))
        cap.read.assert_not_called()
        cap.release.assert_called_once()

    def test_prefetch_failure_and_stop_timeout(self):
        fetch = FramePrefetch()
        with patch('agc_watch.ui.prefetch.create_source') as create:
            device = create.return_value
            device.read.side_effect = RuntimeError('模拟读取异常')
            with self.assertRaises(RuntimeError):
                fetch._from_capture({}, 'usb')
            device.stop.assert_called_once()
            device.stop.side_effect = [False, False, False, True]
            with self.assertRaises(TimeoutError):
                fetch._from_capture({}, 'usb')
            self.assertFalse(fetch.wait_idle(0))
            self.assertFalse(fetch.grab({'source': {'type': 'usb'}}))
            self.assertTrue(fetch.wait_idle(0))
        fetch._thread = Mock()
        fetch._thread.is_alive.return_value = True
        self.assertFalse(fetch.wait_idle(0))

    def test_replay_constructor_generator_and_prefetch_release(self):
        with patch('cv2.VideoCapture') as capture:
            cap = capture.return_value
            cap.get.side_effect = RuntimeError('模拟元数据异常')
            with self.assertRaises(RuntimeError):
                ReplaySource('synthetic.mp4')
            cap.release.assert_called_once()
            cap.release.reset_mock()
            cap.get.side_effect = None
            cap.get.return_value = 25
            cap.read.return_value = (True, object())
            replay = ReplaySource('synthetic.mp4')
            frames = replay.frames()
            next(frames)
            frames.close()
            replay.close()
            cap.release.assert_called_once()
            cap.release.reset_mock()
            cap.read.side_effect = RuntimeError('模拟读取异常')
            with self.assertRaises(RuntimeError):
                FramePrefetch()._from_file({'replay': {'path': 'synthetic.mp4'}})
            cap.release.assert_called_once()

    def test_partial_window_allocation_failure(self):
        for dc, bitmap, old in ((0, 3, 4), (2, 0, 4), (2, 3, 0), (2, 3, 4)):
            with self.subTest(dc=dc, bitmap=bitmap, old=old), \
                    patch.object(winsnap, 'IS_WINDOWS', True), \
                    patch.object(winsnap, 'is_window', return_value=True), \
                    patch.object(winsnap, 'window_rect', return_value=(0, 0, 320, 240)), \
                    patch.object(winsnap, '_user32', create=True) as user, \
                    patch.object(winsnap, '_gdi32', create=True) as gdi:
                user.GetWindowDC.return_value = 1
                user.PrintWindow.return_value = 0
                gdi.CreateCompatibleDC.return_value = dc
                gdi.CreateCompatibleBitmap.return_value = bitmap
                gdi.SelectObject.return_value = old
                self.assertIsNone(winsnap.grab_window(5))
                user.ReleaseDC.assert_called_once()
                self.assertEqual(gdi.CreateCompatibleBitmap.called, bool(dc))
                self.assertEqual(gdi.DeleteObject.called, bool(dc and bitmap))
                self.assertEqual(gdi.DeleteDC.called, bool(dc))
                if dc and bitmap and old:
                    self.assertEqual(gdi.SelectObject.call_count, 2)
