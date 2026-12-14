# -*- coding: utf-8 -*-
"""报警通知通道：弹窗 / 声音 / 托盘由界面实现，这里管"往外发"的部分。

Webhook 支持四种格式，填个地址就能用：
    wecom    企业微信群机器人   {"msgtype":"text","text":{"content":...}}
    dingtalk 钉钉群机器人       同上
    generic  自定义接口         {"text":..., "level":..., "task":...}
    ntfy     ntfy 手机推送       POST 到 topic URL，标题/优先级走 HTTP 头

ntfy 两种服务器共用一套代码：
    公共实例  https://ntfy.sh/<随机topic>          —— 免费、免注册、无 token
    自建私服  https://你的域名/<topic>              —— 配 token 走 Bearer 认证
区别只在 URL 和可选的 token，代码不用改。

优先级映射：严重=5（强制响铃）、警告=4、其余=3。手机端按优先级选铃声/震动。
合规：所有通道都只发 build_text() 拼的文字，截图路径 shot 一律不进 payload。

不发代理：单位内网的 webhook 走本地代理必然失败，所以显式用空 ProxyHandler。
公网 ntfy.sh 实测直连 ~2s、走本机代理 ~10s，禁代理反而更快，故统一处理。
发送放在独立线程 + 队列里，网络卡住也不会阻塞判据与界面。
"""

import json
import queue
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


def build_text(event, host='AGC 盯屏守护'):
    """拼一条适合发到群里的中文消息。"""
    return ('【%s】%s\n时间：%s\n任务：%s\n级别：%s\n说明：%s'
            % (host, event.get('level', '报警'), event.get('time', ''),
               event.get('task', '-'), event.get('kind', ''), event.get('text', '')))


# ntfy 优先级：数字越大越打扰。5 可绕过静音强制响铃，值班告警要这个。
_NTFY_PRIORITY = {'严重': 5, '警告': 4, '测试': 3}


def normalize_url(url):
    """把填进来的地址规整成能发出去的样子。

    现场踩过两种写法，以前都是**静默失败**（手机上一直收不到、界面上没动静）：
        ntfy.sh/agc-xxxx    少了协议 —— urllib 抛 unknown url type
        ps://ntfy.sh/agc-xx 协议被吃掉/写坏 —— 同上
    后者只要 `://` 后面那截像个主机名，就按 https 补回来（粘贴时最容易丢字符）。
    """
    u = ''.join(str(url or '').split())      # 去掉空白与换行
    if not u:
        return ''
    if u.startswith('//'):
        return 'https:' + u
    if '://' not in u:
        return 'https://' + u.lstrip('/')
    scheme, rest = u.split('://', 1)
    if scheme.lower() in ('http', 'https'):
        return u
    if rest and '.' in rest.split('/')[0]:
        return 'https://' + rest
    return u


def check_url(url, kind=''):
    """地址能不能用。返回 (是否可用, 说明)。留空算可用（=不发外部通知）。"""
    u = normalize_url(url)
    if not u:
        return True, ''
    p = urllib.parse.urlsplit(u)
    if p.scheme not in ('http', 'https'):
        return False, '地址要以 http:// 或 https:// 开头'
    if not p.netloc:
        return False, '地址缺少服务器名'
    host = p.netloc.lower()
    parts = [x for x in p.path.split('/') if x]
    if 'ntfy' in host and kind and kind != 'ntfy':
        return False, '这是 ntfy 主题地址，接口类型要选「ntfy 手机推送（免费）」'
    if kind == 'ntfy' and not parts:
        return False, 'ntfy 地址要带 topic，例如 https://ntfy.sh/agc-xxxx'
    return True, ''


def _ntfy_payload(event):
    """把告警事件转成 ntfy 的 JSON body。

    标题/正文都走 JSON（UTF-8），不走 HTTP 头——urllib 的 header 只认
    latin-1，塞中文会 UnicodeEncodeError 直接抛异常，告警就发不出去了。
    """
    level = event.get('level', '报警')
    return {
        'topic': '',  # 由 _post_ntfy 从 URL 拆出后填入
        'title': 'AGC 盯屏守护 · %s · %s' % (level, event.get('task', '-')),
        'message': build_text(event),
        'priority': _NTFY_PRIORITY.get(level, 3),
        'tags': ['rotating_light'] if level == '严重' else ['warning'],
    }


def looks_ntfy(url):
    """地址看起来是不是 ntfy 主题（公共实例，或自建域名里带 ntfy）。

    用来兜一个现场高频错误：地址填了 ntfy 主题、接口类型还留着"企业微信"，
    发出去的是企微报文，ntfy 直接 400，手机一条也收不到。
    """
    try:
        p = urllib.parse.urlsplit(normalize_url(url))
    except Exception:
        return False
    return 'ntfy' in (p.netloc or '').lower()


class WebhookChannel(object):
    def __init__(self, url='', kind='wecom', timeout=6.0, token=''):
        self.url = normalize_url(url)
        self.kind = kind or 'wecom'
        self.timeout = timeout
        self.token = (token or '').strip()
        self._q = queue.Queue(maxsize=64)
        self._thread = None
        self._lock = threading.Lock()
        self.last_error = ''
        self.sent = 0
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    # ------------------------------------------------------------------
    def set_config(self, url, kind, token=''):
        self.url = normalize_url(url)
        self.kind = kind or 'wecom'
        self.token = (token or '').strip()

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
        if self.kind == 'ntfy':
            self._post_ntfy(event)
            return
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

    def _post_ntfy(self, event):
        """ntfy JSON 发布：POST 到服务器根地址，topic 放 body。

        用户填的是完整 topic 地址（如 https://ntfy.sh/abc），这里自动拆成
        "根地址 + topic"。自建私服开了认证时带 Bearer；公共实例 token 为空
        就不带，两种服务器共用此方法。
        """
        base, topic = _split_ntfy_url(self.url)
        if not topic:
            self.last_error = '%s ntfy 地址缺少 topic' % time.strftime('%H:%M:%S')
            return
        payload = _ntfy_payload(event)
        payload['topic'] = topic
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        headers = {'Content-Type': 'application/json; charset=utf-8'}
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        req = urllib.request.Request(base, data=body, method='POST',
                                     headers=headers)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                resp.read()
            self.sent += 1
            self.last_error = ''
        except (urllib.error.URLError, urllib.error.HTTPError, OSError,
                UnicodeError, ValueError) as exc:
            self.last_error = '%s %s' % (time.strftime('%H:%M:%S'), exc)


def ntfy_topic(url):
    """只取 topic 名（手机 App 里要订阅的那串字符）。

    现场最容易错的地方不在软件，而在手机：手敲 topic 时把 test 打成 text
    这种，服务器上两边的消息各自都在、谁都看不出错——所以界面要能把主题名
    直接复制出来粘过去，而不是让人照着截图敲。
    """
    try:
        return _split_ntfy_url(normalize_url(url))[1]
    except Exception:
        return ''


def _split_ntfy_url(url):
    """从 'https://host:port/topic' 拆出 (根地址, topic)。

    只取路径第一段当 topic，多余层级忽略；没有路径则 topic 为空（发不出去，
    由调用方报错）。查索引时 path 里可能带尾部斜杠，统一剥掉。
    """
    u = urllib.parse.urlsplit(url.strip())
    parts = [p for p in u.path.split('/') if p]
    topic = urllib.parse.unquote(parts[0]) if parts else ''
    base = urllib.parse.urlunsplit((u.scheme, u.netloc, '/', '', ''))
    return base, topic


class Notifier(object):
    """统一入口：界面从 cfg 构造，收到事件调 notify()。

    **间隔口径（和"下一次报警间隔"的关系）**：
    · 异常第一次出现 —— 判据刚成立那一刻立刻发，不等任何间隔；
    · 同一条异常还在持续 —— 弹窗按「下一次报警间隔」重复（界面的事），
      手机通知默认**不重复**（repeat_push=False），否则 5 分钟一次响铃，
      值班第一个动作就是把通知关掉；需要的话在设置里勾上，也就是"和告警
      间隔一致"；
    · 恢复 —— 不单独推（保持原样），界面上横幅和托盘会转绿。
    """

    def __init__(self, cfg=None):
        self.webhook = WebhookChannel()
        self.sound = True
        self.popup = True
        self.tray = True
        self.repeat_push = False
        if cfg:
            self.set_config(cfg)

    def set_config(self, cfg):
        n = cfg.get('notify', {}) if cfg else {}
        self.popup = bool(n.get('popup', True))
        self.sound = bool(n.get('sound', True))
        self.tray = bool(n.get('tray', True))
        self.repeat_push = bool(n.get('repeat_push', False))
        self.webhook.set_config(n.get('webhook', ''), n.get('webhook_kind', 'wecom'),
                                n.get('ntfy_token', ''))

    def notify(self, event):
        """只负责"发出去"；界面内的弹窗、声音、托盘由 MainWindow 处理。"""
        if event.get('level') in ('信息', '恢复'):
            return False
        if event.get('repeat') and not self.repeat_push:
            # 持续中的重复提醒只走弹窗/横幅，不再占手机的响铃
            return False
        return self.webhook.send(event)

    def status(self):
        if not self.webhook.enabled():
            return '外部通知未配置'
        err = self.webhook.last_error
        where = 'ntfy' if self.webhook.kind == 'ntfy' else '外部'
        return '%s通知已发送 %d 条%s' % (where, self.webhook.sent,
                                     ('，最近失败：' + err) if err else '')
