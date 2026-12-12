# -*- coding: utf-8 -*-
"""报警通知通道：弹窗 / 声音 / 托盘由界面实现，这里管"往外发"的部分。

Webhook 支持三种格式，填个地址就能用：
    wecom    企业微信群机器人   {"msgtype":"text","text":{"content":...}}
    dingtalk 钉钉群机器人       同上
    generic  自定义接口         {"text":..., "level":..., "task":...}

不发代理：单位内网的 webhook 走本地代理必然失败，所以显式用空 ProxyHandler。
发送放在独立线程 + 队列里，网络卡住也不会阻塞判据与界面。
"""

import json
import queue
import threading
import time
import urllib.error
import urllib.request


def build_text(event, host='AGC 盯屏守护'):
    """拼一条适合发到群里的中文消息。"""
    return ('【%s】%s\n时间：%s\n任务：%s\n级别：%s\n说明：%s'
            % (host, event.get('level', '报警'), event.get('time', ''),
               event.get('task', '-'), event.get('kind', ''), event.get('text', '')))


class WebhookChannel(object):
    def __init__(self, url='', kind='wecom', timeout=6.0):
        self.url = (url or '').strip()
        self.kind = kind or 'wecom'
        self.timeout = timeout
        self._q = queue.Queue(maxsize=64)
        self._thread = None
        self._lock = threading.Lock()
        self.last_error = ''
        self.sent = 0
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    # ------------------------------------------------------------------
    def set_config(self, url, kind):
        self.url = (url or '').strip()
        self.kind = kind or 'wecom'

    def enabled(self):
        return bool(self.url)

    def _payload(self, event):
        text = build_text(event)
        if self.kind in ('wecom', 'dingtalk'):
            return {'msgtype': 'text', 'text': {'content': text}}
        return {'text': text, 'level': event.get('level', ''),
                'task': event.get('task', ''), 'time': event.get('time', '')}

    def send(self, event):
        if not self.enabled():
            return False
        try:
            self._q.put_nowait(dict(event))
        except queue.Full:
            pass
        self._ensure_thread()
        return True

    def _ensure_thread(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._loop, name='webhook')
            self._thread.daemon = True
            self._thread.start()

    def _loop(self):
        while True:
            try:
                event = self._q.get(timeout=5.0)
            except queue.Empty:
                with self._lock:
                    if self._q.empty():
                        self._thread = None
                        return
                continue
            self._post(event)

    def _post(self, event):
        body = json.dumps(self._payload(event), ensure_ascii=False).encode('utf-8')
        req = urllib.request.Request(
            self.url, data=body, method='POST',
            headers={'Content-Type': 'application/json; charset=utf-8'})
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                resp.read()
            self.sent += 1
            self.last_error = ''
        except (urllib.error.URLError, urllib.error.HTTPError, OSError) as exc:
            self.last_error = '%s %s' % (time.strftime('%H:%M:%S'), exc)


class Notifier(object):
    """统一入口：界面从 cfg 构造，收到事件调 notify()。"""

    def __init__(self, cfg=None):
        self.webhook = WebhookChannel()
        self.sound = True
        self.popup = True
        self.tray = True
        if cfg:
            self.set_config(cfg)

    def set_config(self, cfg):
        n = cfg.get('notify', {}) if cfg else {}
        self.popup = bool(n.get('popup', True))
        self.sound = bool(n.get('sound', True))
        self.tray = bool(n.get('tray', True))
        self.webhook.set_config(n.get('webhook', ''), n.get('webhook_kind', 'wecom'))

    def notify(self, event):
        """只负责"发出去"；界面内的弹窗、声音、托盘由 MainWindow 处理。"""
        if event.get('level') in ('信息', '恢复'):
            return False
        return self.webhook.send(event)

    def status(self):
        if not self.webhook.enabled():
            return '外部通知未配置'
        err = self.webhook.last_error
        return '外部通知已发送 %d 条%s' % (self.webhook.sent,
                                       ('，最近失败：' + err) if err else '')
