"""离屏验证截图墙和告警弹窗，只读取临时合成图，不启动看图程序或系统回收站。"""

import os
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QApplication, QMessageBox

from agc_watch.config import DEFAULT_CONFIG
from agc_watch.evidence import save_snapshot
from agc_watch.store import EventStore
from agc_watch.ui import shots_dialog
from agc_watch.ui.alarm_dialog import AlarmDialog
from agc_watch.ui.main_window import MainWindow


class EvidenceGalleryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.folder = self.root / 'events'
        self.store = SimpleNamespace(snap_dir=str(self.folder))
        self.frame = np.full((50, 100, 3), 170, np.uint8)
        self.shot = save_snapshot(self.frame, self.folder, 't_1', root=self.root)
        self.legacy = self.folder / '20231012_010203_t1.jpg'
        self.legacy.write_bytes(Path(self.shot).read_bytes())
        self.launch = self.enterContext(patch.object(os, 'startfile', create=True))
        self.trash = self.enterContext(patch.object(shots_dialog, '_to_trash', return_value=False))
        self.warning = self.enterContext(patch.object(QMessageBox, 'warning'))
        self.info = self.enterContext(patch.object(QMessageBox, 'information'))
        self.ask = self.enterContext(patch.object(QMessageBox, 'question', return_value=QMessageBox.Yes))
        self.gallery = shots_dialog.ShotsDialog(self.store, [{'id': 't_1', 'name': '区域一'}])
        self.addCleanup(self.gallery.close)
        self.deleted = []
        self.gallery.deleted.connect(self.deleted.append)

    def test_gallery_shows_only_managed_files_including_bench(self):
        bench = save_snapshot(self.frame, self.folder, 't_1', bench=True, root=self.root)
        other = save_snapshot(self.frame, self.root / 'other', 'x', root=self.root)
        for name in (Path(other).name, 'unrelated.jpg'):
            (self.folder / name).write_bytes(Path(other).read_bytes())
        self.gallery.reload()
        listing = self.gallery.list
        rows = {listing.item(i).data(Qt.UserRole): listing.item(i) for i in range(listing.count())}
        self.assertEqual(set(rows), {self.shot, bench})
        self.assertTrue(rows[self.shot].text().endswith('区域一'))
        self.assertIn('测试台 · 区域一', rows[bench].text())
        self.assertTrue(all(not it.icon().isNull() for it in rows.values()))
        self.assertIn('旧图不会自动迁移或删除', self.gallery.lbl_hint.text())

    def test_directory_checked_before_reload_and_open(self):
        self.gallery._open_dir()
        self.launch.assert_called_once_with(str(self.folder))
        self.launch.reset_mock()
        self.store.snap_dir = str(self.folder / '..' / 'events')
        self.gallery._open_dir()
        self.launch.assert_not_called()
        self.warning.assert_called_once()
        self.gallery.reload()
        self.assertEqual(self.gallery.list.count(), 0)
        self.assertFalse(self.gallery.btn_dir.isEnabled())
        self.assertIn('目录', self.gallery.lbl_info.text())

    def test_legacy_selection_cannot_open_or_delete_from_gallery(self):
        item = self.gallery.list.item(0)
        item.setSelected(True)
        self.gallery._open_selected()
        self.launch.assert_called_once_with(self.shot)
        self.launch.reset_mock()
        item.setData(Qt.UserRole, str(self.legacy))
        self.gallery._open_selected()
        self.gallery._delete_selected()
        self.launch.assert_not_called()
        self.ask.assert_not_called()
        self.trash.assert_not_called()
        self.assertTrue(self.legacy.is_file())

    def test_selection_rechecked_after_confirmation(self):
        def switch_directory(*args):
            self.store.snap_dir = str(self.root / 'other')
            return QMessageBox.Yes

        self.gallery.list.item(0).setSelected(True)
        self.ask.side_effect = switch_directory
        self.gallery._delete_selected()
        self.ask.assert_called_once()
        self.trash.assert_not_called()
        self.assertTrue(Path(self.shot).is_file())
        self.assertEqual(self.deleted, [])

    def test_failed_trash_never_retries_with_permanent_delete(self):
        self.gallery.list.item(0).setSelected(True)
        self.gallery._delete_selected()
        self.ask.assert_called_once()
        self.trash.assert_called_once_with([self.shot])
        self.warning.assert_called_once()
        self.info.assert_not_called()
        self.assertEqual(self.deleted, [])
        self.assertTrue(Path(self.shot).is_file())

    def test_cancel_then_confirm_only_the_managed_shot(self):
        self.gallery.list.item(0).setSelected(True)
        self.ask.return_value = QMessageBox.No
        self.gallery._delete_selected()
        self.trash.assert_not_called()

        def simulate(paths):
            self.assertEqual(paths, [self.shot])
            Path(self.shot).rename(self.root / 'recycled.jpg')
            return True

        self.ask.return_value = QMessageBox.Yes
        self.trash.side_effect = simulate
        self.gallery._delete_selected()
        self.assertEqual(self.deleted, [1])
        self.assertEqual(self.gallery.list.count(), 0)
        self.assertTrue(self.legacy.is_file())
        self.info.assert_called_once()

    def test_switching_folders_invalidates_cached_gallery_and_alarm_without_ack(self):
        dlg = AlarmDialog()
        self.addCleanup(dlg.dismiss)
        dlg.show_alarm({'shot': self.shot}, QPixmap(self.shot), self.folder)
        ack = Mock()
        dlg.confirmed.connect(ack)
        win = Mock(cfg=deepcopy(DEFAULT_CONFIG), alarm_dlg=dlg, _shots_dlg=self.gallery)
        win._make_store.return_value = EventStore(self.root, snap_dir='new')
        cfg = deepcopy(win.cfg)
        cfg['store']['dir'] = 'new'
        self.assertTrue(MainWindow._apply_settings(win, cfg))
        self.assertEqual(self.gallery.list.count(), 0)
        self.assertFalse(dlg.btn_shot.isEnabled())
        dlg._open_shot()
        self.launch.assert_not_called()
        ack.assert_not_called()
        self.assertTrue(Path(self.shot).is_file())
        self.assertFalse((self.root / 'new').exists())

    def test_popup_validates_at_display_and_before_open(self):
        dlg = AlarmDialog()
        self.addCleanup(dlg.dismiss)
        pixmap = QPixmap(self.shot)
        dlg.show_alarm({'shot': self.shot}, pixmap, self.folder)
        self.assertTrue(dlg.btn_shot.isEnabled())
        dlg._open_shot()
        self.launch.assert_called_once_with(self.shot)
        self.launch.reset_mock()
        Path(self.shot).rename(self.root / 'moved.jpg')
        dlg._open_shot()
        self.assertFalse(dlg.btn_shot.isEnabled())
        dlg.show_alarm({'shot': str(self.legacy)}, pixmap, self.folder)
        self.assertFalse(dlg.btn_shot.isEnabled())
        self.assertTrue(dlg.lbl_shot.text())
        dlg._open_shot()
        self.launch.assert_not_called()
