# -*- coding: utf-8 -*-
"""离屏验证任务参数、演示和测试台收尾，不访问真实来源。"""
import os
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2
import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QPushButton

from agc_watch.config import make_task, validate
from agc_watch.runner import Monitor
from agc_watch.ui import test_dialog as bench
from agc_watch.ui.task_dialog import TaskDialog
from agc_watch.ui.task_row import TaskRow
from agc_watch.vision import ocr


class TaskTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        cls.app = QApplication.instance() or QApplication([])

    def test_bench_uses_judged_frame_and_rect_not_later_preview(self):
        frame = np.zeros((80, 160, 3), np.uint8)
        frame[20:60, 40:120] = 200
        worker = bench.JudgeWorker()
        monitor = Mock()
        event = dict(level='严重', kind='freeze', task_id='a', text='alarm', shot='')
        res = dict(tasks={'a': {'rect': [0.25, 0.25, 0.5, 0.5]}}, events=[event])
        monitor.step.return_value = res
        worker.set_monitor(monitor)
        worker.submit(frame, 2)
        received = []

        def collect(*args):
            received.append(args)
            worker.stop()

        worker.done.connect(collect, Qt.DirectConnection)
        worker.run()
        with TemporaryDirectory() as directory:
            dlg = Mock(_worker=worker, _quiet_until=0, _samples=0)
            dlg.sender.return_value = worker
            dlg.main.cfg = {'store': {'save_snapshot': True}}
            dlg.main.event_store.snap_dir = Path(directory) / 'events'
            dlg.main.event_store.log_dir = Path(directory) / 'logs'
            dlg._apply_result = bench.TestDialog._apply_result.__get__(dlg)
            dlg._snapshot = bench.TestDialog._snapshot.__get__(dlg)
            bench.TestDialog._on_judged(dlg, *received[0])
            dlg._grab.assert_not_called()
            shot, = dlg.main.event_store.snap_dir.glob('testbench/TB_*.jpg')
            image = cv2.imdecode(np.fromfile(shot, np.uint8), cv2.IMREAD_COLOR)
            self.assertEqual(image.shape, (40, 80, 3))
            self.assertEqual(image.min(), 200)

    def test_bench_respects_save_switch_and_never_falls_back_to_full_frame(self):
        dlg = Mock(_quiet_until=0)
        dlg.main.cfg = {'store': {'save_snapshot': False}}
        ev = dict(level='严重', task_id='a', text='alarm')
        res = dict(events=[ev], tasks={'a': {'rect': [0, 0, 0.5, 1]}})
        frame = np.zeros((48, 80, 3), np.uint8)
        bench.TestDialog._apply_result(dlg, res, frame, 1)
        dlg.main.cfg['store']['save_snapshot'] = True
        res['tasks'].clear()
        bench.TestDialog._apply_result(dlg, res, frame, 2)
        dlg._snapshot.assert_not_called()
        self.assertEqual(dlg._push_event.call_count, 2)
        self.assertIn('截图未保存', ev['text'])

    def test_task_id_must_be_a_short_safe_filename_part(self):
        for tid in ('../x', 'x\\y', 'a:b', ' ', 'NuL', 'com1', 'LPT9', 'a' * 49, [], 1):
            with self.subTest(tid=tid):
                task = make_task(tid, '区域', [0, 0, 1, 1])
                ok, errors = validate({'tasks': [task]})
                self.assertFalse(ok)
                self.assertIn('编号无效', ''.join(errors))
        task = make_task('demo_1-2', '区域', [0, 0, 1, 1])
        self.assertTrue(validate({'tasks': [task]})[0])

    @patch.object(ocr, 'status', return_value={'available': False, 'label': '离线'})
    def test_keyword_validation_and_no_inactive_calibration(self, _status):
        task = make_task('t1', '文字', [0, 0, 1, 1],
                         {'text': dict(on=True, mode='ocr', keyword=' ｜ ，、; ')})
        self.assertFalse(validate({'tasks': [task]})[0])
        self.assertIn('待填关键字', TaskRow.scope_text(task))
        dialog = TaskDialog(task, {})
        self.addCleanup(dialog.close)
        self.assertFalse(dialog._check())
        self.assertEqual(dialog.tabs.currentIndex(), 3)
        self.assertFalse(any('记录当前为' in b.text() for b in dialog.findChildren(QPushButton)))
        dialog.ed_keyword.setText('AGC、TRIP')
        self.assertTrue(dialog._check())
        self.assertIn('AGC 等2项', TaskRow.scope_text(dialog.result_task()))
        dialog.g_state.setChecked(True)
        dialog.ck_hint.setChecked(True)
        dialog.ed_hint.setText('；，')
        self.assertFalse(dialog._check())
        self.assertFalse(validate({'tasks': [dialog.result_task()]})[0])
        dialog.ed_hint.setText('退出')
        self.assertTrue(dialog._check())
        self.assertTrue(validate({'tasks': [dialog.result_task()]})[0])

    def test_demo_normal_trip_recovery(self):
        pattern = bench.DemoPattern()
        tasks = bench.demo_tasks()[1:3]
        for task in tasks:
            self.assertEqual(task['checks']['state']['mode'], 'color')
            task['T_s'] = 2
        monitor = Monitor({'tasks': tasks})
        events = []
        for t in range(0, 12, 2):
            pattern.tripped = 4 <= t < 8
            result = monitor.step(bench.qimage_to_bgr(pattern.render()), t)
            events.extend((t, event['level']) for event in result['events'])
        self.assertEqual(events, [(4, '严重')] * 2 + [(8, '恢复')] * 2)
        self.assertEqual(bench.demo_tasks('example.png')[2]['checks']['state']['mode'], 'ref')

    def test_mine_uses_current_scope_and_temporary_intervals(self):
        cfg = {'source': {'type': 'screen'}, 'tasks': [
            make_task(scope, scope, [0, 0, 1, 1], scope=scope, T_s=30, cooldown=600,
                      checks={'freeze': dict(on=True, D=121), 'state': dict(on=True, every=45)})
            for scope in ('desk', 'video')]}
        original = deepcopy(cfg)
        owner = SimpleNamespace(main=SimpleNamespace(cfg=cfg),
                                cmb_tasks=SimpleNamespace(currentData=lambda: 'mine'))
        selected = bench.TestDialog._pick_cfg(owner)['tasks']
        self.assertEqual([task['id'] for task in selected], ['desk'])
        self.assertEqual((selected[0]['T_s'], selected[0]['cooldown']), (2, 0))
        self.assertEqual(selected[0]['checks']['state']['every'], 0)
        self.assertEqual(selected[0]['checks']['freeze']['D'], 15)
        self.assertEqual(cfg, original)
        cfg['tasks'].pop(0)
        self.assertEqual(bench.TestDialog._pick_cfg(owner)['tasks'], [])

    def test_stop_before_thread_start_is_not_lost(self):
        worker = bench.JudgeWorker()
        worker.stop()
        worker.start()
        self.assertTrue(worker.wait(1000))
        self.assertFalse(worker.submit(None, 0))

    def test_timeout_preserves_worker_and_refuses_replacement(self):
        owner = Mock()
        worker = owner._worker
        worker.wait.return_value = False
        self.assertFalse(bench.TestDialog._end_session(owner))
        self.assertIs(owner._worker, worker)
        worker.deleteLater.assert_not_called()

    @patch.object(bench, 'demo_ref_path', return_value='')
    @patch.object(ocr, 'available', return_value=False)
    @patch.object(ocr, 'status', return_value={'available': False, 'label': '离线'})
    def test_empty_scope_and_reopen_demo(self, *_mocks):
        dialog = bench.TestDialog()
        self.addCleanup(dialog.close)
        dialog.cmb_tasks.setCurrentIndex(1)
        self.assertIn('没有任务', dialog.lbl_state.text())
        self.assertIsNone(dialog._worker)
        dialog.cmb_tasks.setCurrentIndex(0)
        self.assertEqual(len(dialog.monitor.tasks), 4)
        task = dialog.monitor.tasks[0]
        dialog._on_roi_changed(task.id, [0, 0, 0.2, 0.2])
        self.assertEqual(task.rect, [0, 0, 0.2, 0.2])
        dialog.reject()
        self.assertIsNone(dialog._worker)


if __name__ == '__main__':
    unittest.main()
