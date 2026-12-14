# -*- coding: utf-8 -*-
"""报警通知通道：弹窗 / 声音 / 托盘由界面实现，这里管"往外发"的部分。

Webhook 支持四种格式，填个地址就能用：
    wecom    企业微信群机器人   {"msgtype":"text","text":{"content":...}}
    dingtalk 钉钉群机器人       同上
    generic  自定义接口         {"text":..., "level":..., "task":...}
    ntfy     ntfy 手机推送       POST 到服务器根地址，主题/标题/优先级走 JSON

ntfy 两种服务器共用一套代码：
    公共实例  https://ntfy.sh/<随机topic>          —— 免费、免注册、无 token
    自建私服  https://你的域名/<topic>              —— 配 token 走 Bearer 认证
区别只在 URL 和可选的 token，代码不用改。

优先级映射：严重=5（强制响铃）、警告=4、其余=3。手机端按优先级选铃声/震动。
合规：所有通道只发固定类别、匿名编号、时间和级别，不转发本地任务名或告警详情。

不发代理：单位内网的 webhook 走本地代理必然失败，所以显式用空 ProxyHandler。
公网 ntfy.sh 实测直连 ~2s、走本机代理 ~10s，禁代理反而更快，故统一处理。
发送放在独立线程 + 队列里，网络卡住也不会阻塞判据与界面。
"""

import hashlib
import http.client
import ipaddress
import json
import queue
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


# ntfy 优先级：数字越大越打扰。5 可绕过静音强制响铃，值班告警要这个。
_NTFY_PRIORITY = {'严重': 5, '警告': 4, '测试': 3}
_CATEGORIES = {'freeze': '卡死监测', 'state': '状态监测', 'text': '文字监测',
               'device': '采集监测', 'test': '通知测试'}


def _outbound_fields(event):
    """所有协议共用同一份白名单，标题和结构化字段也不读本地文案。"""
    level = str(event.get('level'))
    if level not in _NTFY_PRIORITY:
        level = '报警'
    category = _CATEGORIES.get(str(event.get('kind')), '监测异常')
    # 只认 next_task_id 生成的短编号；导入配置的自定义 ID 不能直接外发。
    number = re.fullmatch(r't([1-9][0-9]{0,5})', str(event.get('task_id')))
    task = '任务 ' + number.group(1) if number else '本机监测'
    stamp = str(event.get('time'))
    if not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]', stamp):
        stamp = time.strftime('%H:%M:%S')
    text = '【AGC 盯屏守护】%s\n时间：%s\n%s · %s' % (
        level, stamp, task, category)
    return {'text': text, 'level': level, 'task': task, 'time': stamp}


def build_text(event):
    return _outbound_fields(event)['text']


def normalize_url(url):
    """仅修正现场已知的缺协议、ps:// 粘贴错误，不猜其他协议。"""
    u = str(url or '').strip()
    if u.startswith('//'):
        return 'https:' + u
    if u[:5].lower() == 'ps://':
        return 'https://' + u[5:]
    return 'https://' + u if u and '://' not in u else u


_PUBLIC_HOSTS = {'wecom': 'qyapi.weixin.qq.com', 'dingtalk': 'oapi.dingtalk.com',
                 'ntfy': 'ntfy.sh'}
_TOPIC = re.compile(r'[A-Za-z0-9_-]{1,64}')


def check_url(url, kind='', token=''):
    """语法和协议检查；自建服务还须在设置中确认本次目的地址。"""
    u = normalize_url(url)
    if not u:
        return True, ''
    if kind and kind not in (*_PUBLIC_HOSTS, 'generic'):
        return False, '请选择支持的通知类型'
    if not u.isascii() or re.search(r'[\x00-\x20\x7f\\#]', u):
        return False, '地址不能包含空格、控制字符、反斜杠或片段，请核对编码'
    try:
        p = urllib.parse.urlsplit(u)
        host, port = p.hostname, p.port
    except ValueError:
        return False, '服务器地址或端口格式错误'
    if p.scheme not in ('http', 'https'):
        return False, '地址要以 http:// 或 https:// 开头'
    if not host or p.username is not None or port == 0 or p.netloc.endswith(':'):
        return False, '请检查服务器名和端口（1–65535），地址里不能放账号密码'
    private = False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        labels = host.split('.')
        if (len(host) > 253 or host == 'localhost' or host.endswith('.localhost')
                or all(re.fullmatch(r'0x[0-9a-f]+|[0-9]+', label) for label in labels)
                or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label)
                       for label in labels)):
            return False, '请填写有效的服务器域名或 IP 地址，不支持本机地址'
    else:
        if (ip.is_loopback or ip.is_multicast or ip.is_link_local or ip.is_unspecified
                or ip.is_reserved or '%' in host or getattr(ip, 'ipv4_mapped', None)):
            return False, '不允许向本机、链路或特殊地址发送通知'
        private = ip.is_private
    if p.scheme != 'https' and not (private and kind == 'generic' and not token and not p.query):
        return False, '请使用 HTTPS；仅无密钥的自定义内网 IP 接口可使用 HTTP'
    if host == 'ntfy.sh' and kind and kind != 'ntfy':
        return False, '这是 ntfy 主题地址，接口类型要选「ntfy 手机推送（免费）」'
    if kind == 'ntfy' and (not p.path.startswith('/') or '?' in u
                           or not _TOPIC.fullmatch(p.path[1:].removesuffix('/'))):
        return False, 'ntfy 地址只能有一个主题名（字母、数字、短横线、下划线）'
    if token and (kind != 'ntfy' or not re.fullmatch(r'[!-~]+', token)):
        return False, '仅 ntfy 可使用令牌，请检查令牌格式'
    return True, ''


def approval_key(url, kind):
    """授权绑定到类型和完整地址，不在授权字段中另存带密钥的 URL。"""
    return hashlib.sha256((kind + '\n' + normalize_url(url)).encode('utf-8')).hexdigest()


def check_target(url, kind, token='', approved=''):
    ok, why = check_url(url, kind, token)
    if not ok or not url:
        return ok, why
    p = urllib.parse.urlsplit(normalize_url(url))
    if p.hostname == _PUBLIC_HOSTS.get(kind) and p.port in (None, 443):
        return True, ''
    if approved != approval_key(url, kind):
        return False, '请在设置的通知页核对并确认自建服务地址'
    return True, ''


def looks_ntfy(url):
    try:
        return urllib.parse.urlsplit(normalize_url(url)).hostname == 'ntfy.sh'
    except ValueError:
        return False


def ntfy_topic(url):
    return _split_ntfy_url(normalize_url(url))[1] if check_url(url, 'ntfy')[0] else ''


def _split_ntfy_url(url):
    u = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((u.scheme, u.netloc, '/', '', '')), u.path.strip('/')


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _ntfy_payload(event):
    fields = _outbound_fields(event)
    level = fields['level']
    return {
        'topic': '',
        'title': 'AGC 盯屏守护 · %s · %s' % (level, fields['task']),
        'message': fields['text'],
        'priority': _NTFY_PRIORITY.get(level, 3),
        'tags': ['rotating_light'] if level == '严重' else ['warning'],
    }


class WebhookChannel(object):
    def __init__(self, url='', kind='wecom', timeout=6.0, token='', approved=''):
        self.timeout = timeout
        self._q = queue.PriorityQueue(maxsize=64)
        self._thread = None
        self._lock = threading.Lock()
        self._closed = False
        self._generation = 0
        self._config = None
        self.last_error = ''
        self.sent = self.accepted = self.failed = self.rejected = 0
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        self.set_config(url, kind, token, approved)

    @property
    def url(self):
        return self._config[0]

    @property
    def kind(self):
        return self._config[1]

    def enabled(self):
        return bool(self.url)

    def stats(self):
        with self._lock:
            return dict(sent=self.sent, accepted=self.accepted, failed=self.failed,
                        rejected=self.rejected, last_error=self.last_error,
                        pending=self.accepted - self.sent - self.failed)

    def _discard_waiting(self, reason):
        count = 0
        while True:
            try:
                self._q.get_nowait()
            except queue.Empty:
                break
            count += 1
        if count:
            self.failed += count
            self.last_error = '%s，取消 %d 条待发通知' % (reason, count)

    def set_config(self, url, kind, token='', approved=''):
        config = (normalize_url(url), kind or 'wecom', (token or '').strip(), approved)
        with self._lock:
            if self._config == config:
                return
            self._config = config
            self._generation += 1
            ok, why = check_target(*config)
            if not ok:
                self.last_error = why
            self._discard_waiting('通知设置已更改')

    def send(self, event):
        with self._lock:
            if not self.enabled():
                return False
            ok, why = check_target(*self._config)
            repeat = bool(event.get('repeat'))
            if self._closed:
                why = '通知通道正在关闭'
            elif ok and repeat and self._q.qsize() >= 56:
                why = '通知队列繁忙，已为首报预留位置'
            elif ok:
                # 同级按入队序号稳定排序；队列里不保存令牌、原文或图片。
                data = {k: event.get(k) for k in ('level', 'kind', 'task_id', 'time')}
                item = (repeat, self.accepted, self._generation, time.monotonic(), data)
                try:
                    self._q.put_nowait(item)
                    self.accepted += 1
                except queue.Full:
                    why = '通知队列已满，请检查网络'
            if why:
                self.rejected += 1
                self.last_error = why
                return False
        self._ensure_thread()
        return True

    def _ensure_thread(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._loop, name='webhook', daemon=True)
            self._thread.start()

    def _loop(self):
        while True:
            try:
                item = self._q.get(timeout=0.2)
            except queue.Empty:
                with self._lock:
                    if self._q.empty():
                        self._thread = None
                        return
                continue
            self._post(item)

    def stop(self, timeout=0.3):
        """停止接收，给在途请求有限时间，返回退出时仍未确认的条数。"""
        with self._lock:
            self._closed = True
            thread = self._thread
        if thread is not None:
            thread.join(timeout=max(0.0, timeout))
        with self._lock:
            pending = self.accepted - self.sent - self.failed
            self._discard_waiting('程序退出')
            return pending

    def _post(self, item):
        _, _, generation, queued, event = item
        with self._lock:
            config = self._config
            if generation != self._generation:
                self.failed += 1
                self.last_error = '通知设置已更改，旧通知未发送'
                return
        try:
            if time.monotonic() - queued > 90:
                error = '通知等待超过 90 秒，已取消'
            else:
                error = self._deliver(config, event)
        except urllib.error.HTTPError as exc:
            exc.close()
            error = '通知服务拒绝请求（HTTP %d）' % exc.code
        except (urllib.error.URLError, OSError, http.client.HTTPException):
            error = '无法连接通知服务，请检查网络和服务器状态'
        except Exception:
            # 单条构造、编码或第三方回执异常不能中断后续通知，也不能回显地址。
            error = '通知请求或回执异常，请核对接口设置'
        with self._lock:
            if error:
                self.failed += 1
                self.last_error = error
            else:
                self.sent += 1

    def _deliver(self, config, event):
        url, kind, token, _ = config
        ok, why = check_target(*config)
        if not ok:
            return why
        headers = {'Content-Type': 'application/json; charset=utf-8'}
        if kind == 'ntfy':
            url, topic = _split_ntfy_url(url)
            payload = _ntfy_payload(event)
            payload['topic'] = topic
            if token:
                headers['Authorization'] = 'Bearer ' + token
        elif kind in ('wecom', 'dingtalk'):
            payload = {'msgtype': 'text', 'text': {'content': build_text(event)}}
        else:
            payload = _outbound_fields(event)
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        req = urllib.request.Request(url, data=body, method='POST', headers=headers)
        with self._opener.open(req, timeout=self.timeout) as resp:
            if not 200 <= resp.getcode() < 300:
                return '通知服务未受理，请核对接口地址'
            data = resp.read(65537)
        if len(data) > 65536:
            return '通知服务回执过长，请核对接口地址'
        if kind == 'generic':
            return ''
        reply = json.loads(data)
        if not isinstance(reply, dict):
            return '通知服务未返回有效回执'
        if kind == 'ntfy':
            if reply.get('event') != 'message' or reply.get('topic') != topic:
                return 'ntfy 未确认目标主题，请核对通知设置'
        elif reply.get('errcode') != 0:
            return '群机器人未接受通知，请核对地址和群设置'
        return ''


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
                                n.get('ntfy_token', ''), n.get('approved', ''))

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
