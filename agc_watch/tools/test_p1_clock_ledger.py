"""Replay real temporary day files after a clock correction across midnight."""

from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from agc_watch.alarm.ledger import ack_key, restore
from agc_watch.store import EventStore


class ClockLedgerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = EventStore(self.root)
        midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        self.before = midnight + timedelta(days=1, minutes=5)
        self.after = self.before - timedelta(hours=1) + timedelta(minutes=5)
        self.alarm = dict(incident=uuid4().hex, task='A', task_id='t1', kind='freeze',
                          scope='video', scope_label='视频', text='测试报警')
        self.key = ack_key(self.alarm)
        self.write(self.before, 'open')

    def write(self, when, action, **fields):
        level = {'open': '严重', 'repeat': '严重', 'ack': '信息', 'recover': '恢复'}[action]
        ev = dict(self.alarm, ts=when.timestamp(), action=action, level=level)
        ev.update(fields)
        with patch.object(self.store, 'today', return_value=when.date().isoformat()):
            self.assertTrue(self.store.append(ev))

    def restart(self):
        logs = {p: p.read_bytes() for p in self.root.glob('logs/*.log')}
        self.assertEqual(len(logs), 2)
        pending, acked, _, incomplete = restore(EventStore(self.root))
        self.assertFalse(incomplete)
        self.assertEqual({p: p.read_bytes() for p in logs}, logs)
        return pending, acked

    def test_recovery_before_open_keeps_recovered_alarm_pending(self):
        self.write(self.after, 'recover')
        pending, acked = self.restart()
        self.assertEqual(pending[self.key]['state'], '已恢复')
        self.assertFalse(acked)

    def test_ack_then_recovery_before_open_stays_closed(self):
        self.write(self.before + timedelta(minutes=1), 'repeat')
        self.write(self.after, 'ack')
        self.write(self.after + timedelta(minutes=1), 'recover')
        self.assertEqual(self.restart(), ({}, set()))

    def test_recovery_then_ack_before_open_does_not_leave_suppression(self):
        self.write(self.after, 'recover')
        self.write(self.after + timedelta(minutes=1), 'ack')
        self.assertEqual(self.restart(), ({}, set()))

    def test_ack_is_not_lost_when_a_different_round_opens(self):
        self.write(self.after, 'ack')
        new = uuid4().hex
        self.write(self.after + timedelta(minutes=1), 'open', incident=new)
        pending, _ = self.restart()
        self.assertEqual(set(pending), {ack_key(dict(self.alarm, incident=new))})

    def test_rehearsal_and_unrelated_criterion_do_not_resolve_real_alarm(self):
        self.write(self.after, 'ack', scope_label='回放演练')
        self.write(self.after, 'recover', kind='state')
        pending, _ = self.restart()
        self.assertEqual(pending[self.key]['state'], '待确认')
