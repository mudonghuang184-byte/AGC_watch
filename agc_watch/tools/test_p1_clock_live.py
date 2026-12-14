"""Realtime clocks under forward/backward corrections, without hardware."""

import threading
import time
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import numpy as np

from agc_watch import app
from agc_watch.config import make_task
from agc_watch.runner import Monitor
from agc_watch.source.base import FrameFreshness, LatestFrame
from agc_watch.ui import test_dialog
from agc_watch.ui.worker import MonitorWorker


EPOCH = 2_000_000_000
FRAME = np.zeros((32, 80, 3), np.uint8)
FRAME[:, 40:] = 255


def wall(t):
    return EPOCH + t + (3600 if 20 <= t < 80 or 120 <= t < 170 else 0)


class LiveClockTests(unittest.TestCase):
    def setUp(self):
        self.cfg = {'tasks': [make_task('a', 'test', [0, 0, 1, 1],
                             {'freeze': dict(on=True, D=121, ocr_text=False)},
                             T_s=10, cooldown=60)], 'store': {'save_snapshot': False}}
        self.tick = 0
        self.clock = Mock(wraps=time)
        self.clock.time.side_effect = lambda: wall(self.tick)
        self.clock.monotonic.side_effect = lambda: self.tick
        self.clock.sleep = Mock()
        self.enterContext(patch('agc_watch.source.base.time', self.clock))

    def read(self):
        self.tick += 10
        if self.tick > 260:
            raise KeyboardInterrupt
        return (FRAME if self.tick < 260 else 255 - FRAME), wall(self.tick), self.tick

    def check_events(self, events):
        self.assertEqual([e['action'] for e in events], ['open', 'repeat', 'repeat', 'recover'])
        # First detected at 130 s, but the 121 s threshold was crossed 9 s earlier.
        times = [wall(130) - 9, wall(190), wall(250), wall(260)]
        self.assertEqual([e['ts'] for e in events], times)
        self.assertEqual([e['time'] for e in events],
                         [time.strftime('%H:%M:%S', time.localtime(t)) for t in times])

    def test_live_worker_keeps_sampling_and_cooldown_across_clock_steps(self):
        src = Mock()
        src.read.side_effect = self.read
        worker = MonitorWorker(self.cfg, source=src)
        worker.msleep = lambda _: worker.stop() if self.tick == 260 else None
        events, samples = [], []
        worker.event_ready.connect(events.append)
        worker.tasks_ready.connect(samples.append)
        self.tick = -10
        with patch('agc_watch.ui.worker.time', self.clock):
            worker._run_live()
        self.assertEqual([s['t'] for s in samples], [wall(t) for t in range(0, 261, 10)])
        self.assertEqual([s['tasks']['a']['silence'] for s in samples[:-1]], list(range(0, 260, 10)))
        self.check_events(events)

    def test_cli_first_sample_at_zero_and_wall_clock_logs(self):
        self.tick = -10
        with patch.object(app, 'create_source') as source, patch.object(app, 'time', self.clock), \
                patch.object(app, '_print_events') as log, patch.object(app, 'log'):
            source.return_value.start.return_value.read.side_effect = self.read
            with TemporaryDirectory() as root:
                self.assertEqual(app.run_live(Mock(verbose=False, events=None), self.cfg, root), 0)
        self.assertEqual(log.call_count, 27)
        self.check_events([e for call in log.call_args_list for e in call.args[0]])

    def test_default_step_uses_monotonic_but_explicit_time_stays_virtual(self):
        live, replay = Monitor(self.cfg), Monitor(self.cfg)
        events, media = [], []
        with patch('agc_watch.runner.time', self.clock):
            for self.tick in range(0, 261, 10):
                frame = FRAME if self.tick < 260 else 255 - FRAME
                events.extend(live.step(frame)['events'])
                media.extend(replay.step(frame, self.tick)['events'])
        self.check_events(events)
        self.assertEqual([e['ts'] for e in media], [121, 190, 250, 260])

    def test_cached_frame_age_and_gap_do_not_follow_wall_clock(self):
        buf, gate = LatestFrame(), FrameFreshness()
        buf.put(FRAME)
        for tick, expected in ((20, 'fresh'), (29, 'duplicate'), (30, 'offline'),
                               (80, 'offline')):
            self.tick = tick
            self.assertEqual(buf.age(), tick)
            self.assertEqual(gate.check(*buf.get(), wall(tick), 30), expected)
            self.assertEqual(gate.age, tick)
        buf.put(FRAME)
        self.assertEqual(gate.check(*buf.get(), wall(80), 30), 'gap')

    def test_external_age_at_push_is_preserved_and_invalid_stamps_stay_invalid(self):
        for stamp in (0, float('nan'), EPOCH + 1, EPOCH - 10):
            buf = LatestFrame()
            self.tick = 0
            buf.put(FRAME, stamp)
            self.tick = 20
            self.assertEqual(FrameFreshness().check(*buf.get(), wall(20), 30), 'offline')

    def test_bench_manual_and_background_use_the_same_timebase(self):
        dlg = Mock(_step_lock=threading.Lock(), _samples=0)
        dlg._grab.return_value.isNull.return_value = False
        self.tick = 20
        with patch.object(test_dialog, 'time', self.clock), \
                patch.object(test_dialog, 'qimage_to_bgr', return_value=FRAME):
            test_dialog.TestDialog._tick(dlg, manual=True)
            test_dialog.TestDialog._tick(dlg)
        dlg.monitor.step.assert_called_once_with(FRAME, 20, force=True, wall=wall(20))
        dlg._worker.submit.assert_called_once_with(FRAME, 20, wall(20))

    def test_stream_probe_timeout_does_not_wait_for_wall_clock(self):
        from agc_watch.source import stream

        self.clock.monotonic.side_effect = [0, 1, 2, 6, 6]
        with patch.object(stream, 'time', self.clock), patch.object(stream, 'apply_ffmpeg_options'), \
                patch('cv2.VideoCapture') as video:
            cap = video.return_value
            cap.get.return_value = 0
            cap.read.return_value = False, None
            result = stream.probe_stream('rtsp://fixture.invalid', max_seconds=6)
        self.assertIn('6.0 秒', result['err'])
        self.assertEqual(cap.read.call_count, 2)
        cap.release.assert_called_once()
