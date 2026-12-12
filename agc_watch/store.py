# -*- coding: utf-8 -*-
"""事件日志落盘：一天一个文件，按保留天数自动清理。

界面里那张表只在内存里留最近 500 条，关掉程序就没了。现场要查"昨晚 3 点
压板退出过没有"，必须有落盘日志。

不用数据库：一天一个纯文本文件，tab 分隔、UTF-8，双击用 Excel/记事本都能看。
    logs/AGC-2026-12-10.log
    2026-12-10 19:45:12  严重  时钟秒位  数据卡死：画面 122 秒无变化  D:/...jpg

保留策略只做两件事，都是"按天整文件淘汰"，不重写已有文件：
1. 日志文件：文件名里的日期超过 keep_days 天 -> 整份删除；
2. 现场截图：只删本程序生成的命名（YYYYMMDD_HHMMSS_xxx.jpg）且超期的，
   用户误把日志目录指到别的文件夹也不会误伤无关文件。
"""

import datetime
import io
import os
import re
import time

LOG_PREFIX = 'AGC-'
LOG_EXT = '.log'
SHOT_RE = re.compile(r'^(?:TB_)?\d{8}_\d{6}_.+\.jpe?g$', re.IGNORECASE)
_DAY_RE = re.compile(r'^AGC-(\d{4}-\d{2}-\d{2})\.log$')


def _abs(root, path):
    p = path or ''
    if not p:
        return root
    return p if os.path.isabs(p) else os.path.join(root, p)


def _clean(text):
    """一条事件的说明里若混入 tab/换行，会把一行拆成两行，读回来就串行了。"""
    return ' '.join(str(text or '').split())


class EventStore(object):
    def __init__(self, root, log_dir='logs', keep_days=30, snap_dir='events'):
        self.root = root
        self.log_dir = _abs(root, log_dir)
        self.snap_dir = _abs(root, snap_dir)
        self.keep_days = max(1, int(keep_days or 30))
        self._day = ''

    # ------------------------------------------------------------------
    def _ensure(self):
        if not os.path.isdir(self.log_dir):
            os.makedirs(self.log_dir)

    def today(self):
        return time.strftime('%Y-%m-%d')

    def today_path(self):
        return os.path.join(self.log_dir, LOG_PREFIX + self.today() + LOG_EXT)

    def rel_today_path(self):
        try:
            return os.path.relpath(self.today_path(), self.root).replace('\\', '/')
        except Exception:
            return self.today_path()

    # ------------------------------------------------------------------
    def append(self, ev):
        """追加一条事件，返回写到的文件路径（失败返回空串）。"""
        try:
            self._ensure()
            day = self.today()
            if day != self._day:
                # 每天第一次写（或跨零点后的第一条）顺手清一次过期文件
                self._day = day
                self.prune()
            stamp = time.strftime('%Y-%m-%d %H:%M:%S',
                                  time.localtime(float(ev.get('ts') or time.time())))
            line = '\t'.join([stamp,
                              _clean(ev.get('level')),
                              _clean(ev.get('task')),
                              _clean(ev.get('text')),
                              _clean(ev.get('shot')),
                              # 第 6 列（V7 追加）：这条事件发生在哪种采集方式下。
                              # 视频与桌面是两套任务，但日志仍写在同一个当日文件里，
                              # 靠这一列区分。老日志只有 5 列，读回时按空处理。
                              _clean(ev.get('scope_label'))])
            with io.open(self.today_path(), 'a', encoding='utf-8') as f:
                f.write(line + '\n')
            return self.today_path()
        except Exception:
            return ''

    # ------------------------------------------------------------------
    def prune(self):
        """删除超期日志与超期截图，返回 (删日志数, 删截图数)。"""
        n_log = 0
        n_shot = 0
        cutoff = (datetime.date.today()
                  - datetime.timedelta(days=self.keep_days - 1))
        if os.path.isdir(self.log_dir):
            for name in os.listdir(self.log_dir):
                m = _DAY_RE.match(name)
                if not m:
                    continue
                try:
                    day = datetime.date(*[int(x) for x in m.group(1).split('-')])
                except Exception:
                    continue
                if day < cutoff:
                    try:
                        os.remove(os.path.join(self.log_dir, name))
                        n_log += 1
                    except OSError:
                        pass
        if os.path.isdir(self.snap_dir):
            limit = time.mktime(cutoff.timetuple())
            for name in os.listdir(self.snap_dir):
                if not SHOT_RE.match(name):
                    continue
                path = os.path.join(self.snap_dir, name)
                try:
                    if os.path.getmtime(path) < limit:
                        os.remove(path)
                        n_shot += 1
                except OSError:
                    pass
        return n_log, n_shot

    # ------------------------------------------------------------------
    def days(self):
        """已有日志的日期列表，从新到旧。"""
        out = []
        if os.path.isdir(self.log_dir):
            for name in os.listdir(self.log_dir):
                m = _DAY_RE.match(name)
                if m:
                    out.append(m.group(1))
        return sorted(out, reverse=True)

    def tail(self, n=200, day=None):
        """读某天日志的最后 n 条，按时间正序返回（可直接插到表格里）。"""
        n = max(1, int(n))
        path = (os.path.join(self.log_dir, LOG_PREFIX + day + LOG_EXT)
                if day else self.today_path())
        if not os.path.exists(path):
            return []
        rows = []
        try:
            with io.open(path, 'r', encoding='utf-8', errors='replace') as f:
                for line in f:
                    parts = line.rstrip('\n').split('\t')
                    if len(parts) < 4:
                        continue
                    stamp = parts[0]
                    rows.append({
                        'time': stamp[11:19] if len(stamp) >= 19 else stamp,
                        'level': parts[1],
                        'task': parts[2],
                        'text': parts[3],
                        'shot': parts[4] if len(parts) > 4 else '',
                        # V7 起第 6 列记采集方式；更早的日志没有这一列，
                        # 留空（界面显示"—"），不影响那几天的记录
                        'scope_label': parts[5] if len(parts) > 5 else '',
                    })
        except OSError:
            return []
        return rows[-n:]
