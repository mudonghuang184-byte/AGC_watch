"""离屏验证正式告警、查看历史、人工确认和重新打开主窗口。"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from PySide6.QtWidgets import QApplication

from agc_watch import config
from agc_watch.ui import main_window as ui


def alarm():
    return dict(time='12:00:00', level='严重', task='时钟', task_id='a',
                scope='video', kind='freeze', action='open', incident=uuid4().hex,
                text='画面 130 秒无变化', shot='')


class AlarmWindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'fixture.json'
        cfg = config.load_config(self.path)
        cfg['source']['type'] = 'external'
        cfg['notify'].update(popup=True, repopup=True, tray=False, sound=False)
        config.save_config(cfg, self.path)
        self.enterContext(patch.object(ui, 'ROOT', tmp.name))
        self.enterContext(patch.object(ui.QSystemTrayIcon, 'isSystemTrayAvailable', return_value=False))
        self.enterContext(patch.object(ui.Notifier, 'notify'))
        self.win = self.open_window()

    def open_window(self):
        win = ui.MainWindow(str(self.path))
        self.addCleanup(win.deleteLater)
        self.addCleanup(win.close)
        return win

    def test_view_history_and_exit_do_not_acknowledge(self):
        w = self.win
        first, second = alarm(), alarm()
        w.on_event(first)
        w.alarm_dlg.btn_history.click()
        self.assertFalse(w.alarm_dlg.isVisible())
        self.assertEqual(w.table.item(0, ui.LOG_COL_ACK).text(), '未确认')
        w.on_event(second)
        self.assertTrue(w.alarm_dlg.isVisible())
        w.close()
        new = self.open_window()
        self.assertEqual(set(new._pending), {w._ack_key(first), w._ack_key(second)})
        self.assertFalse(new.alarm_dlg.isVisible())
        self.assertEqual(len(new.event_store.tail()), 2)

    def test_changed_seconds_table_ack_and_new_round(self):
        w = self.win
        event = alarm()
        w.on_event(event)
        for sec in (430, 730, 1030):
            w.on_event(dict(event, repeat=True, action='repeat', text='画面 %d 秒无变化' % sec))
        w.ck_only_unacked.setChecked(True)
        self.assertEqual(w.table.rowCount(), 1)
        self.assertIn('1030', w.table.item(0, ui.LOG_COL_TEXT).text())
        w._on_log_clicked(0, ui.LOG_COL_ACK)
        self.assertFalse(w.alarm_dlg.isVisible())
        self.assertEqual(w.table.rowCount(), 0)
        w.on_event(dict(event, action='repeat', repeat=True))
        self.assertFalse(w.alarm_dlg.isVisible())
        w.on_event(dict(event, level='恢复', action='recover'))
        w.on_event(alarm())
        self.assertTrue(w.alarm_dlg.isVisible())
        w.alarm_dlg.reject()
        self.assertFalse(w._pending)
        self.assertEqual(sum(e.get('action') == 'ack' for e in w.event_store.tail()), 2)

    def test_pending_outside_recent_rows_can_be_selected(self):
        w = self.win
        for _ in range(25):
            w.event_store.append(alarm())
        for i in range(250):
            w.event_store.append(dict(level='信息', text=str(i)))
        w._load_today_log()
        self.assertEqual(w.table.rowCount(), 200)
        w.table.selectRow(0)
        w._confirm_selected()
        self.assertEqual(len(w._pending), 25)
        w.ck_only_unacked.setChecked(True)
        self.assertEqual(w.table.rowCount(), 25)
        w.table.selectRow(0)
        w._confirm_selected()
        self.assertEqual(w.table.rowCount(), 24)
        w.ck_only_unacked.setChecked(False)
        self.assertEqual(w.table.item(0, ui.LOG_COL_LEVEL).text(), '信息')
        w._load_today_log()
        self.assertEqual(len(w._pending), 24)
