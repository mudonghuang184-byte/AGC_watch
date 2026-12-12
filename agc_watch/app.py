# -*- coding: utf-8 -*-
"""控制台入口（无 GUI）：现场不装界面时也能跑，或用于批量回归。

用法（在项目根目录）：
    python -m agc_watch.app                       # 按配置里的来源采集
    python -m agc_watch.app --replay test.mp4     # 离线回放，跑得比实时快
    python -m agc_watch.app --csv out.csv --verbose

判据与界面版完全同一套（runner.Monitor），只是把结果打到控制台。
"""

import argparse
import io
import os
import sys
import time

import cv2

from .config import active_tasks, load_config, save_config
from .runner import Monitor
from .source import create_source
from .source.replay import ReplaySource


def log(msg):
    sys.stdout.write('[%s] %s\n' % (time.strftime('%H:%M:%S'), msg))
    sys.stdout.flush()


def save_snapshot(frame, out_dir, tag):
    if not os.path.isdir(out_dir):
        os.makedirs(out_dir)
    name = time.strftime('%Y%m%d_%H%M%S') + '_' + tag + '.jpg'
    path = os.path.join(out_dir, name)
    ok, buf = cv2.imencode('.jpg', frame)
    if ok:
        buf.tofile(path)
        return path
    return ''


def _print_events(events, frame, out_dir):
    for ev in events:
        shot = save_snapshot(frame, out_dir, ev.get('task_id') or 'event')
        log('【%s】%s：%s %s' % (ev['level'], ev['task'], ev['text'],
                               ('截图 ' + os.path.basename(shot)) if shot else ''))


def run_replay(args, cfg):
    # 只跑当前这套任务：视频与桌面是两套坐标系，混着跑会把框对到错的画面上
    cfg['tasks'] = active_tasks(cfg)
    T_s = float(cfg['timing']['T_s'])
    monitor = Monitor(cfg)
    src = ReplaySource(args.replay)
    csv_f = io.open(args.csv, 'w', encoding='utf-8') if args.csv else None
    if csv_f:
        head = ['t', 'task', 'check', 'state', 'healthy', 'ratio', 'silence']
        csv_f.write(','.join(head) + '\n')

    n = 0
    for t, frame in src.frames(step_s=T_s):
        res = monitor.step(frame, t)
        n += 1
        if csv_f:
            for tid, v in res['tasks'].items():
                for kind, c in (v.get('checks') or {}).items():
                    csv_f.write('%s,%s,%s,%s,%s,%.4f,%.0f\n'
                                % ('%.1f' % t, tid, kind, c['state'],
                                   c['healthy'], c['ratio'], c['silence']))
        _print_events(res['events'], frame, args.events)
        if args.verbose and n % 12 == 0:
            parts = ['%s=%s' % (v['name'], v['state']) for v in res['tasks'].values()]
            log('t=%.0fs  %s' % (t, '  '.join(parts)))
    if csv_f:
        csv_f.close()
    log('回放结束，共 %d 个采样点' % n)
    return 0


def run_live(args, cfg):
    cfg['tasks'] = active_tasks(cfg)      # 只跑当前这套（见 run_replay 的说明）
    T_s = float(cfg['timing']['T_s'])
    monitor = Monitor(cfg)
    # 桌面画面来源依赖 QScreen，必须有 QGuiApplication 实例（控制台模式也要建一个）
    if (cfg.get('source') or {}).get('type') == 'screen':
        from PySide6.QtWidgets import QApplication
        _app = QApplication.instance() or QApplication([])
    src = create_source(cfg).start()
    log('来源：%s；采样周期 %.0fs；任务 %d 个（启用 %d 个）；Ctrl+C 退出'
        % (src.describe(), T_s, len(monitor.tasks), monitor.enabled_count()))
    log('任务清单：\n' + monitor.describe())
    offline_reported = False
    last_tick = 0.0
    try:
        while True:
            now = time.time()
            frame, ts, _ = src.read()
            if frame is None or (ts and now - ts > 3 * T_s):
                if not offline_reported:
                    log('画面未就绪或已断流，等待重连（%s）' % src.describe())
                    offline_reported = True
                time.sleep(0.5)
                continue
            offline_reported = False
            if now - last_tick < T_s:
                time.sleep(min(0.2, T_s))
                continue
            last_tick = now
            res = monitor.step(frame, now)
            _print_events(res['events'], frame, args.events)
            if args.verbose:
                parts = ['%s=%s' % (v['name'], v['state'])
                         for v in res['tasks'].values()]
                log('  '.join(parts))
    except KeyboardInterrupt:
        log('停止')
    finally:
        src.stop()
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description='AGC 盯屏守护（控制台版）')
    ap.add_argument('--config', default='agc_config.json')
    ap.add_argument('--replay', default=None, help='视频文件路径，离线回放')
    ap.add_argument('--events', default='events', help='报警截图目录')
    ap.add_argument('--csv', default=None, help='回放模式输出逐采样 CSV')
    ap.add_argument('--verbose', action='store_true')
    args = ap.parse_args(argv)

    if not os.path.exists(args.config):
        save_config(load_config(args.config), args.config)
        log('已生成默认配置：%s' % args.config)
    cfg = load_config(args.config)

    if args.replay:
        return run_replay(args, cfg)
    return run_live(args, cfg)


if __name__ == '__main__':
    sys.exit(main())
