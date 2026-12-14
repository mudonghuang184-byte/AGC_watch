"""Restart from real daily logs without starting Qt, capture or notification threads."""

import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import uuid4

from agc_watch.store import EventStore
from agc_watch.ui.main_window import MainWindow


def alarm(tid='a', kind='freeze'):
    return dict(level='严重', task='同名任务', task_id=tid, kind=kind, text='同一说明',
                scope='video', scope_label='视频', incident=uuid4().hex, action='open')


class RestartTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = EventStore(tmp.name)

    def restart(self):
        win = Mock(event_store=EventStore(self.store.root), _acked=set(), _pending={})
        win._ack_key = MainWindow._ack_key
        win._record = MainWindow._record.__get__(win)
        win._stamp_scope = MainWindow._stamp_scope.__get__(win)
        win._task.return_value = None
        win.cfg = {'source': {'type': 'usb'}}
        MainWindow._load_today_log(win)
        win.notifier.notify.assert_not_called()
        win._alarm.assert_not_called()
        return win

    def test_confirmation_is_scoped_to_one_task_and_criterion(self):
        a, b, c = alarm(), alarm('b'), alarm('a', 'state')
        for ev in (a, b, c):
            self.assertTrue(self.store.append(ev))
        win = self.restart()
        self.assertEqual(len(win._pending), 3)
        self.assertEqual(MainWindow._confirm_keys(win, [win._ack_key(a)]), 1)
        ack = self.store.tail(1)[0]
        self.assertEqual(ack['action'], 'ack')
        for field in ('incident', 'task_id', 'kind', 'scope_label'):
            self.assertEqual(ack[field], a[field])
        win = self.restart()
        self.assertEqual(set(win._pending), {win._ack_key(b), win._ack_key(c)})

    def test_midnight_and_display_limit_do_not_drop_pending(self):
        midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        yesterday = midnight - timedelta(seconds=1)
        alarms = [alarm(str(i)) for i in range(25)]
        with patch.object(self.store, 'today', return_value=yesterday.date().isoformat()):
            for ev in alarms:
                self.assertTrue(self.store.append(dict(ev, ts=yesterday.timestamp())))
        for sec in (130, 430, 730):
            self.assertTrue(self.store.append(dict(alarms[0], action='repeat', repeat=True,
                                                   text='画面 %d 秒无变化' % sec)))
        for i in range(250):
            self.assertTrue(self.store.append(dict(level='信息', text=str(i))))
        win = self.restart()
        self.assertEqual(len(win._pending), 25)
        self.assertEqual(set(win._pending), {win._ack_key(e) for e in alarms})
        first = win._pending[win._ack_key(alarms[0])]
        self.assertEqual(first['n'], 4)
        self.assertIn('730', first['ev']['text'])

    def test_late_ack_of_recovered_incident_leaves_new_alarm_pending(self):
        first, second = alarm(), alarm()
        self.store.append(first)
        self.store.append(dict(first, action='recover', level='恢复', text='恢复'))
        self.store.append(second)
        win = self.restart()
        old = win._ack_key(first)
        self.assertEqual(win._pending[old]['state'], '已恢复')
        self.assertEqual(MainWindow._confirm_keys(win, [old]), 1)
        win = self.restart()
        self.assertEqual(set(win._pending), {win._ack_key(second)})
        self.assertEqual(win._pending[win._ack_key(second)]['state'], '待确认')

    def test_repeat_after_ack_stays_closed_but_recurrence_is_new(self):
        first, second = alarm(), alarm()
        self.store.append(first)
        win = self.restart()
        self.assertEqual(MainWindow._confirm_keys(win, [win._ack_key(first)]), 1)
        self.store.append(dict(first, action='repeat', repeat=True, text='画面 430 秒无变化'))
        self.store.append(dict(alarm(), source='replay', scope_label='回放演练'))
        self.assertFalse(self.restart()._pending)
        self.store.append(dict(first, action='recover', level='恢复', text='恢复'))
        self.store.append(second)
        win = self.restart()
        self.assertEqual(set(win._pending), {win._ack_key(second)})

    def write_old_rows(self, *rows):
        day = self.store.today()
        path = Path(self.store.today_path())
        path.parent.mkdir(exist_ok=True)
        with path.open('a', encoding='utf-8') as log:
            for row in rows:
                log.write(day + ' ' + row + '\n')
        return path

    def test_old_five_and_six_column_rows_are_confirmable_without_rewriting(self):
        path = self.write_old_rows(
            '09:00:00\t严重\t同名任务\t同一说明\t',
            '09:01:00\t严重\t同名任务\t同一说明\t\t桌面')
        original = path.read_bytes()
        win = self.restart()
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(len(win._pending), 2)
        self.assertEqual(MainWindow._confirm_keys(win, list(win._pending)), 2)
        self.assertTrue(path.read_bytes().startswith(original))
        self.assertFalse(self.restart()._pending)

    def test_old_ack_matches_only_prior_same_source_despite_backdated_recurrence(self):
        self.write_old_rows(
            '09:00:00\t严重\t同名任务\t同一说明\t\t桌面',
            '09:01:00\t严重\t同名任务\t同一说明\t\t视频',
            '09:02:00\t信息\t同名任务\t值班已确认：同一说明\t\t视频',
            '08:59:00\t严重\t同名任务\t同一说明\t\t视频')
        win = self.restart()
        rows = [(it['ev']['scope_label'], it['ev']['time']) for it in win._pending.values()]
        self.assertCountEqual(rows, [('桌面', '09:00:00'), ('视频', '08:59:00')])

    def test_ambiguous_old_ack_cannot_clear_multiple_old_or_modern_rows(self):
        modern = alarm()
        self.assertTrue(self.store.append(modern))
        self.write_old_rows(
            '09:00:00\t严重\t同名任务\t同一说明\t\t视频',
            '09:01:00\t严重\t同名任务\t同一说明\t\t视频',
            '09:02:00\t信息\t同名任务\t值班已确认：同一说明\t\t视频')
        win = self.restart()
        self.assertEqual(len(win._pending), 3)
        self.assertIn(win._ack_key(modern), win._pending)
        older = next(k for k, it in win._pending.items() if it['ev']['time'] == '09:00:00'
                     and k != win._ack_key(modern))
        self.assertEqual(MainWindow._confirm_keys(win, [older]), 1)
        self.assertEqual(set(self.restart()._pending), set(win._pending))

    def test_failed_ack_is_pending_until_retry_is_persisted(self):
        ev = alarm()
        self.assertTrue(self.store.append(ev))
        win = self.restart()
        key = win._ack_key(ev)
        with patch('agc_watch.store.io.open', side_effect=PermissionError('fixture')):
            self.assertEqual(MainWindow._confirm_keys(win, [key]), 0)
        self.assertIn(key, win._pending)
        self.assertNotIn(key, win._acked)
        self.assertIn(key, self.restart()._pending)
        self.assertEqual(MainWindow._confirm_keys(win, [key, key]), 1)
        self.assertEqual(len(self.store.tail()), 2)
        self.assertFalse(self.restart()._pending)

    def test_interrupted_last_line_cannot_absorb_next_alarm(self):
        path = Path(self.store.today_path())
        path.parent.mkdir()
        prefix = b'00:00:00\tinfo\ttask\tpartial'
        path.write_bytes(prefix)
        ev = alarm()
        self.assertTrue(self.store.append(ev))
        self.assertTrue(path.read_bytes().startswith(prefix))
        self.assertEqual(set(self.restart()._pending), {MainWindow._ack_key(ev)})

    def test_one_unreadable_day_does_not_hide_other_days(self):
        ev = alarm()
        self.assertTrue(self.store.append(ev))
        original = EventStore.iter_day

        def read(store, day):
            if day == 'previous':
                raise PermissionError('fixture')
            return original(store, day)

        with patch.object(EventStore, 'days', return_value=[self.store.today(), 'previous']), \
                patch.object(EventStore, 'iter_day', read):
            win = self.restart()
        self.assertTrue(win._log_incomplete)
        self.assertEqual(set(win._pending), {MainWindow._ack_key(ev)})
