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
from pathlib import Path

from .config import (ConfigLockError, _valid_rect, active_tasks, config_lock,
                     load_config, save_config, task_by_id)
from .evidence import EvidenceError, save_snapshot
from .runner import Monitor
from .source import create_source
from .source.base import FrameFreshness
from .source.replay import ReplaySource
from .store import EventStore
from .vision import roi


def log(msg):
    sys.stdout.write('[%s] %s\n' % (time.strftime('%H:%M:%S'), msg))
    sys.stdout.flush()


def _print_events(events, frame, out_dir, cfg, root=None):
    store = cfg.get('store') or {}
    if out_dir is None:
        out_dir = store.get('dir', 'events')
    for ev in events:
        shot = ''
        if (store.get('save_snapshot', True)
                and ev['level'] in ('严重', '警告') and not ev.get('repeat')
                and ev.get('kind') != 'device'):
            task = task_by_id(cfg, ev.get('task_id'))
            rect = task.get('rect') if task else None
            try:
                if not _valid_rect(rect):
                    raise ValueError('任务区域无效')
                shot = save_snapshot(roi.crop(frame, rect), out_dir, task['id'],
                                     root=root, log_dir=store.get('log_dir', 'logs'))
            except EvidenceError as exc:
                log('未保存报警截图：%s' % exc)
            except Exception as exc:
                log('未保存报警截图（%s），请检查任务区域、目录权限和磁盘空间'
                    % type(exc).__name__)
        log('【%s】%s：%s %s' % (ev['level'], ev['task'], ev['text'],
                               ('截图 ' + os.path.basename(shot)) if shot else ''))


def run_replay(args, cfg, root=None):
    if args.csv and (os.path.splitext(args.csv)[1].lower() != '.csv'
                     or ':' in os.path.splitdrive(args.csv)[1]):
        log('回放结果只能新建 .csv 文件，请检查 --csv 文件名。')
        return 2
    # 只跑当前这套任务：视频与桌面是两套坐标系，混着跑会把框对到错的画面上
    cfg = dict(cfg, source=dict(cfg['source'], type='replay'))
    cfg['tasks'] = active_tasks(cfg)
    monitor = Monitor(cfg)
    src = ReplaySource(args.replay)
    try:
        csv_f = io.open(args.csv, 'x', encoding='utf-8') if args.csv else None
    except OSError:
        src.close()
        log('无法新建 CSV，请使用尚不存在的文件名，并检查目录写入权限。')
        return 2
    if csv_f:
        head = ['t', 'task', 'check', 'state', 'healthy', 'ratio', 'silence']
        csv_f.write(','.join(head) + '\n')

    n = 0
    for t, frame in src.frames(step_s=0):
        res = monitor.offer(frame, t)
        if res is None:
            continue
        n += 1
        if csv_f:
            for tid, v in res['tasks'].items():
                if tid not in res['sampled']:
                    continue    # 其他任务沿用的旧结论不是本次采样
                for kind, c in (v.get('checks') or {}).items():
                    csv_f.write('%s,%s,%s,%s,%s,%.4f,%.0f\n'
                                % ('%.1f' % t, tid, kind, c['state'],
                                   c['healthy'], c['ratio'], c['silence']))
        _print_events(res['events'], frame, args.events, cfg, root)
        if args.verbose and n % 12 == 0:
            parts = ['%s=%s' % (v['name'], v['state']) for v in res['tasks'].values()]
            log('t=%.0fs  %s' % (t, '  '.join(parts)))
    if csv_f:
        csv_f.close()
    log('回放结束，共 %d 个采样点' % n)
    return 0


def run_live(args, cfg, root=None):
    if (cfg.get('source') or {}).get('type') == 'screen':
        log('桌面实时采集仅支持图形界面，请打开图形界面开始监测；视频回放可使用 --replay。')
        return 2
    cfg['tasks'] = active_tasks(cfg)      # 只跑当前这套（见 run_replay 的说明）
    monitor = Monitor(cfg)
    T_s = monitor.tick()
    storage = cfg.get('store', {})
    store = EventStore(root or os.getcwd(), log_dir=storage.get('log_dir', 'logs'),
                       keep_days=storage.get('keep_days', 30),
                       snap_dir=args.events if args.events is not None else storage.get('dir', 'events'))
    next_check = 0
    src = create_source(cfg).start()
    log('来源：%s；采样周期 %.0fs；任务 %d 个（启用 %d 个）；Ctrl+C 退出'
        % (src.describe(), T_s, len(monitor.tasks), monitor.enabled_count()))
    log('任务清单：\n' + monitor.describe())
    offline_reported = False
    freshness = FrameFreshness()
    try:
        while True:
            # 控制台没有 Qt 定时器；无任务、断流或整天无事件也要检查日切。
            tick = time.monotonic()
            if tick >= next_check:
                previous = store.cleanup_error
                result = store.maintain(budget=0.010)
                next_check = tick + (0.020 if result is None else 60)
                if store.cleanup_error and store.cleanup_error != previous:
                    log(store.cleanup_error)
            frame, ts, seq = src.read()
            now, wall = time.monotonic(), time.time()
            state = freshness.check(frame, ts, seq, wall, 3 * T_s)
            if state == 'offline':
                if not offline_reported:
                    log('画面未就绪或已断流，等待重连（%s）' % src.describe())
                    offline_reported = True
                time.sleep(0.5)
                continue
            if state == 'duplicate':
                time.sleep(0.05)
                continue
            if offline_reported or state == 'gap':
                monitor.reset_evidence()
                offline_reported = False
            # 仅新帧入栈。任务独立到期，不能把 59 秒的任务量化成 6 个 10 秒。
            res = monitor.offer(frame, now, wall=wall)
            if res is None:
                time.sleep(0.05)
                continue
            _print_events(res['events'], frame, args.events, cfg, root)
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
    ap.add_argument('--events', default=None, help='报警截图目录（默认使用配置中的目录）')
    ap.add_argument('--csv', default=None, help='回放模式新建逐采样 CSV，不覆盖已有文件')
    ap.add_argument('--verbose', action='store_true')
    args = ap.parse_args(argv)
    # 配置内路径以配置文件为基准；显式命令行路径仍相对本次调用位置。
    root = Path(args.config).absolute().parent
    if args.events and not Path(args.events).anchor:
        args.events = Path.cwd() / args.events

    try:
        with config_lock(args.config):
            if not os.path.exists(args.config):
                save_config(load_config(args.config), args.config)
                log('已生成默认配置：%s' % args.config)
            cfg = load_config(args.config)
            if args.replay:
                return run_replay(args, cfg, root)
            return run_live(args, cfg, root)
    except (ConfigLockError, EvidenceError) as exc:
        log(str(exc))
        return 2


if __name__ == '__main__':
    sys.exit(main())
