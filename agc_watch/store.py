# -*- coding: utf-8 -*-
"""事件日志落盘：一天一个文件，按保留天数自动清理。

界面里那张表只在内存里留最近 500 条，关掉程序就没了。现场要查"昨晚 3 点
压板退出过没有"，必须有落盘日志。

不用数据库：一天一个纯文本文件，tab 分隔、UTF-8，双击用 Excel/记事本都能看。
    logs/AGC-2026-12-10.log
    2026-12-10 19:45:12  严重  时钟秒位  数据卡死：画面 122 秒无变化  D:/...jpg

只清理本版独占新建、有本目录 agc2 标记的过期文件。旧记录不补标、不迁移、不删除。
"""

import datetime
import io
import os
import re
import time
from collections import deque
from pathlib import Path

from . import evidence

LOG_PREFIX = 'AGC-'
LOG_EXT = '.log'
# 时间戳和原有五个字段的位置不变。只给新行追加判据与告警轮次，不重写旧文件。
_FIELDS = ('level', 'task', 'text', 'shot', 'scope_label',
           'task_id', 'kind', 'incident', 'action', 'scope')
_DAY_RE = re.compile(r'^AGC-(\d{4}-\d{2}-\d{2})\.log$', re.ASCII)


class _ClockChanged(Exception):
    """校时或时区改变时，日志仍按现场钟点写，不能据此提前删除。"""


def clock_reference():
    wall = time.time()
    return wall - time.monotonic(), time.localtime(wall).tm_gmtoff


def _abs(root, path):
    p = Path(path or '')
    # 保留有歧义的盘符、根相对写法，由使用前的目录检查拒绝。
    return str(p if p.anchor else Path(root).absolute() / p)


def _clean(text):
    """一条事件的说明里若混入 tab/换行，会把一行拆成两行，读回来就串行了。"""
    return ' '.join(str(text or '').split())


class EventStore(object):
    def __init__(self, root, log_dir='logs', keep_days=30, snap_dir='events', *, clock=None):
        self.root = root
        self.log_dir = _abs(root, log_dir)
        self.snap_dir = _abs(root, snap_dir)
        self.keep_days = max(1, int(keep_days or 30))
        self._clock = clock or clock_reference()
        self._day = ''
        self._next_cleanup = 0
        self._sweep = None
        self.cleanup_error = ''

    # ------------------------------------------------------------------
    def log_folder(self):
        return Path(evidence.checked_dir(self.log_dir, self.root))

    def log_path(self, day=None):
        return evidence.checked_log(self.log_dir, day or self.today(), self.root)

    def today(self):
        return time.strftime('%Y-%m-%d', time.localtime(time.time()))

    def today_path(self):
        return os.path.join(self.log_dir, LOG_PREFIX + self.today() + LOG_EXT)

    def rel_today_path(self):
        try:
            return os.path.relpath(self.today_path(), self.root).replace('\\', '/')
        except Exception:
            return self.today_path()

    # ------------------------------------------------------------------
    def append(self, ev, *, maintain=True):
        """追加一条事件，返回写到的文件路径（失败返回空串）。"""
        try:
            day = self.today()
            path = self.log_path(day)
            evidence.require_separate(Path(self.snap_dir), path.parent)
            token = evidence.owner(path.parent, 'logs', create=True)
            stamp = time.strftime('%Y-%m-%d %H:%M:%S',
                                  time.localtime(float(ev.get('ts') or time.time())))
            line = '\t'.join([stamp] + [_clean(ev.get(k)) for k in _FIELDS])
            try:
                stream = io.open(path, 'xb')
            except FileExistsError:
                # 旧版同日日志只能追加，不能把原有文件登记成可清理的新日志。
                stream = io.open(self.log_path(day), 'a+b')
            else:
                line += '\tagc2:%s:%s' % (token, day)
            with stream as f:
                if f.tell():
                    f.seek(-1, os.SEEK_END)
                    if f.read(1) != b'\n':
                        f.write(b'\n')
                f.write((line + os.linesep).encode('utf-8'))
        except (OSError, ValueError, OverflowError):
            return ''
        # 日志已经落盘，维护失败不能使一次已写入的确认变成“失败”。
        if maintain:
            self.maintain()
        return str(path)

    def maintain(self, *, budget=None):
        """首写和无事件定时检查共用同一日标记、重试期限。"""
        if self._sweep is None and (time.monotonic() < self._next_cleanup or self._day == self.today()):
            return 0, 0
        return self.prune(budget=budget)

    def _check_cleanup_clock(self, day):
        # 比较启动基准而非上一次滴答：连续停留在错误日期也不能恢复删除。
        offset, zone = clock_reference()
        if (abs(offset - self._clock[0]) > 60 or zone != self._clock[1]
                or day != self.today()):
            raise _ClockChanged

    def prune(self, *, budget=None):
        """默认完成整轮；界面在文件之间让出事件循环，返回 None 表示下次继续。"""
        if self._sweep is None:
            self._sweep = self._prune_files()
        start = time.monotonic()
        try:
            while True:
                next(self._sweep)
                if budget is not None and time.monotonic() - start >= budget:
                    return None
        except StopIteration as done:
            self._sweep = None
            return done.value

    def _prune_files(self):
        """只处理新建的受管文件；任一检查或删除失败时稍后重试。"""
        n_log = n_shot = 0
        today = self.today()
        self.cleanup_error = ''
        try:
            self._check_cleanup_clock(today)
            cutoff = datetime.date.fromisoformat(today) - datetime.timedelta(days=self.keep_days - 1)
            logs = self.log_folder()
            evidence.require_separate(Path(self.snap_dir), logs)
            token = evidence.owner(logs, 'logs')
            if token:
                for day in self.days():
                    if day >= cutoff.isoformat():
                        continue
                    path = self.log_path(day)
                    with path.open('rb') as f:
                        header = f.readline(65536).rstrip(b'\r\n').split(b'\t')
                    marker = ('agc2:%s:%s' % (token, day)).encode('ascii')
                    if len(header) == 12 and header[-1] == marker:
                        path = self.log_path(day)
                        self._check_cleanup_clock(today)
                        path.unlink()
                        n_log += 1
                    yield
            limit = time.mktime(cutoff.timetuple())
            for path in evidence.managed_shots(self.snap_dir, self.root, for_cleanup=True):
                if os.lstat(path).st_mtime < limit:
                    path = evidence.checked_shot(path, self.snap_dir, managed_only=True)
                    self._check_cleanup_clock(today)
                    os.remove(path)
                    n_shot += 1
                yield
        except _ClockChanged:
            self.cleanup_error = '系统时间有变，已暂停清理，请核对日期和时区'
        except (OSError, evidence.EvidenceError):
            self.cleanup_error = '存证维护未完成，请检查目录设置、权限或文件占用'
        if self.cleanup_error:
            self._day = ''
            self._next_cleanup = time.monotonic() + 300
        else:
            self._day = today
            self._next_cleanup = 0
        return n_log, n_shot

    def days(self):
        """已有日志的日期列表，从新到旧。"""
        out = []
        folder = self.log_folder()
        if folder.is_dir():
            for name in os.listdir(folder):
                m = _DAY_RE.match(name)
                if m:
                    out.append(m.group(1))
        return sorted(out, reverse=True)

    def iter_day(self, day):
        """按写入顺序逐条读取。冻结首报时间可能回溯，不能按时间戳排序。"""
        path = self.log_path(day)
        with io.open(path, 'r', encoding='utf-8', errors='replace') as f:
            for number, line in enumerate(f, 1):
                parts = line.rstrip('\n').split('\t')
                if len(parts) < 4:
                    continue
                stamp = parts[0]
                ev = dict(zip(_FIELDS, parts[1:]))
                ev['time'] = stamp[11:19] if len(stamp) >= 19 else stamp
                ev['day'] = day
                ev.setdefault('shot', '')
                ev.setdefault('scope_label', '')
                if ev['level'] == '严重' and not ev.get('incident'):
                    # 无轮次的旧行：用追加式日志中的固定位置区分同文复发。
                    ev.update(incident='legacy:%s:%d' % (day, number), action='open')
                elif len(parts) <= 6 and ev['level'] == '信息' and ev['text'].startswith('值班已确认：'):
                    ev['action'] = 'legacy_ack'
                yield ev

    def tail(self, n=200, day=None):
        """读某天日志的最后 n 条，按写入正序返回。"""
        try:
            return list(deque(self.iter_day(day or self.today()), maxlen=max(1, int(n))))
        except (OSError, evidence.EvidenceError):
            return []
