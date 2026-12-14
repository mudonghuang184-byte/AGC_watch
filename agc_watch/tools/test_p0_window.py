# -*- coding: utf-8 -*-
"""仅用合成帧和模拟窗口验证采集边界，不枚举真实窗口或抓屏。"""
import os
import sys
import unittest
from unittest.mock import DEFAULT, Mock, patch

import numpy as np

from agc_watch.source import winsnap
from agc_watch.source.screen import ScreenSource


class WindowTests(unittest.TestCase):
    def setUp(self):
        self.pid = os.getpid() + 1
        self.src = ScreenSource(mode='window', hwnd=5, pid=self.pid, title='目标')
        self.frame = np.full((8, 12, 3), 64, dtype=np.uint8)
        self.qt = Mock()
        self.desktop = Mock()
        self.qt.QGuiApplication.screens.return_value = [self.desktop]
        gui = patch.dict(sys.modules, {'PySide6.QtGui': self.qt})
        gui.start()
        self.addCleanup(gui.stop)
        api = patch.multiple(winsnap, is_window=DEFAULT, window_pid=DEFAULT,
                             window_title=DEFAULT, list_windows=DEFAULT, grab_window=DEFAULT)
        api.start()
        self.addCleanup(api.stop)
        winsnap.is_window.return_value = True
        winsnap.window_pid.return_value = self.pid
        winsnap.window_title.return_value = '目标'
        winsnap.grab_window.return_value = self.frame

    def test_wrong_display_does_not_use_primary_or_negative_index(self):
        for index in (-1, 1, 10):
            src = ScreenSource(index=index)
            src.latest.put(self.frame)
            src._grab()
            self.assertEqual(src.read()[:2], (None, 0.0))
            self.assertIn('重新选择显示器', src.note)
        self.desktop.grabWindow.assert_not_called()

    def test_unconfirmed_or_reused_target(self):
        for hwnd, pid, title in ((0, self.pid, '目标'), (5, 0, '目标'),
                                 (5, os.getpid(), '目标'), (5, self.pid + 1, '目标'),
                                 (5, self.pid, '目'), (5, self.pid, '')):
            with self.subTest(hwnd=hwnd, pid=pid, title=title):
                winsnap.window_pid.return_value = pid if pid == os.getpid() else self.pid
                src = ScreenSource(mode='window', hwnd=hwnd, pid=pid, title=title)
                src._grab()
                self.assertIsNone(src.read()[0])
                self.assertIn('没找到窗口', src.note)
        winsnap.is_window.return_value = False
        self.src._grab()
        self.assertEqual(self.src.hwnd, 5)
        winsnap.list_windows.assert_not_called()
        winsnap.grab_window.assert_not_called()

    def test_lookup_requires_unique_exact_title(self):
        winsnap.list_windows.return_value = [{'hwnd': 5, 'title': '目标'}]
        self.assertEqual(winsnap.find_by_title('目'), 0)
        self.assertEqual(winsnap.find_by_title('目标'), 5)
        winsnap.list_windows.return_value.append({'hwnd': 7, 'title': '目标'})
        self.assertEqual(winsnap.find_by_title('目标'), 0)

    def test_identity_changes_during_capture(self):
        self.src._grab()
        np.testing.assert_array_equal(self.src.read()[0], self.frame)
        winsnap.window_pid.side_effect = [self.pid, self.pid + 1]
        self.src._grab()
        self.assertEqual(self.src.read()[:2], (None, 0.0))
        self.assertIn('重新选择', self.src.note)
        winsnap.window_pid.side_effect = None
        winsnap.window_title.side_effect = ['目标', '别的窗口']
        self.src._grab()
        self.assertIsNone(self.src.read()[0])
        self.assertIn('重新选择', self.src.note)

    def test_failed_capture_discards_cache_without_screen_crop(self):
        self.src._grab()
        winsnap.grab_window.return_value = None
        self.src._grab()
        self.assertIsNone(self.src.read()[0])
        self.assertIn('无法直接抓取', self.src.note)
        self.qt.QGuiApplication.screens.assert_not_called()


class PixelBudgetTests(unittest.TestCase):
    def test_oversize_rejected_before_allocation(self):
        with patch.object(winsnap, 'IS_WINDOWS', True), \
                patch.object(winsnap, 'is_window', return_value=True), \
                patch.object(winsnap, 'window_rect', return_value=(0, 0, 8192, 8192)), \
                patch.object(winsnap, '_user32', create=True) as api:
            api.GetWindowDC.return_value = None
            self.assertIsNone(winsnap.grab_window(5))
            api.GetWindowDC.assert_not_called()
