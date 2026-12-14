"""离屏验证任务列表、工具栏和多周期判定时刻。不启动采集或通知。"""

import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import numpy as np
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication

from agc_watch import config
from agc_watch.runner import Monitor
from agc_watch.ui import main_window as ui


class ConsoleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ['QT_QPA_PLATFORM'] = 'offscreen'
        cls.app = QApplication.instance() or QApplication([])
        # Windows 离屏插件不加载系统字库，空白占位符的宽度与真实中文不同。
        if os.name == 'nt':
            for font in ('msyh.ttc', 'msyhbd.ttc'):
                path = Path(os.environ['WINDIR']) / 'Fonts' / font
                font_id = QFontDatabase.addApplicationFont(str(path))
                if font_id >= 0:
                    cls.addClassCleanup(QFontDatabase.removeApplicationFont, font_id)

    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        path = Path(root) / 'config.json'
        cfg = config.load_config(path)
        cfg['source']['type'] = 'external'
        config.save_config(cfg, path)
        self.enterContext(patch.object(ui, 'ROOT', root))
        self.enterContext(patch.object(ui.QSystemTrayIcon, 'isSystemTrayAvailable', return_value=False))
        self.win = ui.MainWindow(str(path))
        self.win.setFont(QFont('Microsoft YaHei UI', 9))
        self.addCleanup(self.win.deleteLater)
        self.addCleanup(self.win.close)

    def tasks(self, count):
        w = self.win
        w.cfg['tasks'] = [
            config.make_task(str(i), '测试任务' * 8, [0, 0, 0.5, 0.5],
                             {'freeze': {'on': True, 'D': 180}},
                             scope=config.SCOPE_VIDEO, T_s=59 if i else 10)
            for i in range(count)]
        w.refresh_tasks()
        if count:
            w.select_task('0')
        # 滚动区要在任务行的新布局生效后才能更新范围。
        self.app.processEvents()
        self.app.processEvents()

    def test_empty_three_and_scrollable_tasks(self):
        w = self.win
        w.resize(1000, 620)
        w.show()
        self.app.processEvents()
        self.assertFalse(w.rows)
        self.assertTrue(w.empty_tasks.isVisible())
        self.assertFalse(w.btn_cfg_sel.isEnabled())
        self.tasks(3)
        self.assertFalse(w.empty_tasks.isVisible())
        self.assertTrue(w.btn_cfg_sel.isEnabled())
        self.assertEqual(w.task_area.verticalScrollBar().maximum(), 0)
        self.assertLess(w.lbl_scope.geometry().right(), w.btn_cfg_sel.x())
        self.assertEqual(w.lbl_name.toolTip(), w.cfg['tasks'][0]['name'])
        self.tasks(10)
        self.assertGreater(w.task_area.verticalScrollBar().maximum(), 0)
        self.tasks(0)
        self.assertFalse(w.btn_locate.isEnabled())

    def test_narrow_toolbar_keeps_running_status_and_icon_actions(self):
        w = self.win
        w.resize(1000, 620)
        w.show()
        w.act_frames.setVisible(True)
        w._apply_lock(True, persist=False, quiet=True)
        w._start_ts = time.monotonic() - 120
        with patch.object(w, 'worker', Mock()):
            w._refresh_badge()
            self.app.processEvents()
            self.assertTrue(w.badge.isVisible())
            self.assertIn('运行中', w.badge.text())
            for button in (*w._compact_tools, w.btn_panel, w.btn_hide_tasks):
                self.assertTrue(button.isVisible() and button.accessibleName() and button.toolTip())
                self.assertFalse(button.icon().pixmap(16, 16).isNull())
            w.resize(1280, 900)
            self.assertEqual(w.btn_settings.text(), '设置')

    def test_live_time_is_sample_not_gui_delivery_or_another_task(self):
        self.tasks(2)
        w = self.win
        monitor = Monitor(w.cfg)
        frame = np.zeros((96, 160, 3), np.uint8)
        for t in (0, 10):
            w.on_tasks(monitor.offer(frame, t, wall=1700000000 + t))
        self.assertEqual(w.rows['1'].badge.text(), '初始化')
        for i, t in enumerate((10, 0)):
            self.assertEqual(w.tbl_judge.item(i, 2).text(),
                             time.strftime('%H:%M:%S', time.localtime(1700000000 + t)))

    def test_hidden_replay_keeps_media_time_including_zero(self):
        self.tasks(2)
        w = self.win
        w.playbar.show()
        self.assertFalse(w.isVisible())
        monitor = Monitor(w.cfg)
        frame = np.zeros((96, 160, 3), np.uint8)
        for t in (0, 10, 59):
            w.on_tasks(monitor.offer(frame, t))
            self.assertEqual(w.tbl_judge.item(1, 2).text(), '00:59' if t == 59 else '00:00')
