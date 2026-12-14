# -*- coding: utf-8 -*-
"""网络流采集（RTSP / HTTP / RTMP）—— 面向多厂商的通用实现。

用户只要把厂商给的流地址粘进来就能连，是这里唯一的设计目标。为此统一兜住
几类在各家设备上反复出现的坑：

1. 密码含特殊字符（@ : / # ? 中文等）：URL 里 user:pass@host 的第一个 @ 是
   分隔符，密码里再有 @ 会让解析器把后半截当主机名。这里用 urllib 按 RFC 3986
   把 userinfo 正确转义，host / path / query 原样保留。
2. scheme 缺失：用户漏写 rtsp:// 时按默认端口补上。
3. 认证 Basic/Digest：不手写——FFmpeg 会自动协商，手搓反而容易错。
4. 连接超时：FFmpeg 默认卡 30 秒，界面像"打不开"；统一 5 秒快速失败。
5. 兼容性：规范化地址连不上时，回退原始地址、再回退默认后端。

"测试连接"与实际上采集共用本模块的 normalize / probe，保证所见即所得。
"""

import re
import time

from .usb import CaptureSource, apply_ffmpeg_options


# 各主流厂商 RTSP 路径模板。仅作引导，不强制——用户粘任何合法 URL 都能用。
# 子码流普遍够盯屏判据用（省带宽），主码流画质更高。
VENDOR_TEMPLATES = (
    ('海康威视 Hikvision', 'rtsp://user:pass@192.168.1.64:554/Streaming/Channels/101',
     '子码流把末尾 101 改成 102'),
    ('大华 Dahua', 'rtsp://user:pass@192.168.1.64:554/cam/realmonitor?channel=1&subtype=0',
     '子码流把 subtype=0 改成 1'),
    ('TP-Link / Tapo', 'rtsp://user:pass@192.168.1.64:554/stream1',
     '子码流用 stream2'),
    ('宇视 Uniview', 'rtsp://user:pass@192.168.1.64:554/media/video1',
     '子码流用 video2'),
    ('安讯士 Axis', 'rtsp://user:pass@192.168.1.64:554/axis-media/media.amp',
     ''),
    ('博世 Bosch', 'rtsp://user:pass@192.168.1.64:554/rtspv1.cgi?channel=1&stream=1',
     ''),
    ('华为 Huawei', 'rtsp://user:pass@192.168.1.64:554/Live/0/MAIN',
     '子码流用 SUB'),
    ('其他 / 自定义', '', '直接粘贴厂商提供的完整 RTSP 地址'),
)

def _escape_userinfo(text):
    """把用户名/密码里的危险字符按 RFC 3986 转义，已转义的 %XX 不重复处理。

    不用 urllib.quote/unquote：unquote 会把密码里字面的 "%cd" 当 UTF-8 解码成
    乱码，quote 又会把 "%" 二次编码。这里逐字节处理，只动该动的字符。

    危险字符：@ : / ? # [ ] 空格 与所有非 ASCII（按 UTF-8 逐字节 %XX）。
    这些在 URL 里要么会破坏 userinfo/host 切分，要么某些解析器不接受。
    """
    if text is None:
        return ''
    out = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        # 已是合法的 %XX 转义序列：原样保留（保证幂等、不破坏用户手转义）
        if ch == '%' and re.match(r'[0-9A-Fa-f]{2}', text[i + 1:i + 3]):
            out.append(text[i:i + 3])
            i += 3
            continue
        # ASCII 安全字符原样；危险 ASCII 与所有非 ASCII 逐字节转义
        if 0x20 < ord(ch) < 0x7F and ch not in '@/:?#[]':
            out.append(ch)
            i += 1
        else:
            for b in ch.encode('utf-8'):
                out.append('%%%02X' % b)
            i += 1
    return ''.join(out)


def normalize_stream_url(url):
    """把流地址规范成各厂商/各播放器无歧义的形式。

    按 authority 切分而非 urlsplit：密码里常含 "/?#:" 等字符，urlsplit 会把它们
    误当成路径/查询/片段分隔符，导致 userinfo 提取不全。这里以"最后一个 @"
    为 userinfo 与 host 的分界——密码里的 @ 必然在它之前，因此天然正确。

    - 缺 scheme：补 rtsp://（多数 IPC/NVR 的默认协议）
    - userinfo：用户名与密码分别转义（@ → %40、中文 → %E4...）
    - host/path/query：原样拼接，不改动厂商特有路径与查询串
    幂等：normalize(normalize(url)) == normalize(url)。
    """
    if not url or not str(url).strip():
        return url
    s = str(url).strip()
    if '://' not in s:
        s = 'rtsp://' + s
    scheme, rest = s.split('://', 1)
    at = rest.rfind('@')
    if at < 0:
        return s  # 匿名流，无凭据需转义
    userinfo, hostpart = rest[:at], rest[at + 1:]
    if ':' in userinfo:
        user, pwd = userinfo.split(':', 1)
        userinfo = '%s:%s' % (_escape_userinfo(user), _escape_userinfo(pwd))
    else:
        userinfo = _escape_userinfo(userinfo)
    return '%s://%s@%s' % (scheme, userinfo, hostpart)


def url_candidates(url):
    """返回按优先级排序的候选地址列表：规范化优先，原始写法兜底。"""
    norm = normalize_stream_url(url)
    out = [norm]
    raw = str(url).strip() if url else url
    if raw and raw != norm:
        out.append(raw)
    return out


def probe_stream(url, max_seconds=6.0):
    """取几帧验证地址能否使用。与 StreamSource 共用候选与 FFmpeg 选项。

    返回 {'ok':bool, 'w','h','fps','n','cost'} 或 {'ok':False, 'err':...}。
    """
    import cv2
    apply_ffmpeg_options()
    t0 = time.monotonic()
    cap = None
    try:
        for candidate in url_candidates(url):
            cap = cv2.VideoCapture(candidate, cv2.CAP_FFMPEG)
            if not cap.isOpened():
                try:
                    cap.release()
                except Exception:
                    pass
                cap = None
            if cap is not None:
                break
        if cap is None:
            return {'ok': False, 'err': '打不开（检查地址、账号密码、网络，'
                                        '或该地址不是视频流）'}
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0)
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        n = 0
        deadline = t0 + max_seconds
        while time.monotonic() < deadline:
            ok, frame = cap.read()
            if ok and frame is not None:
                n += 1
                h, w = frame.shape[:2]
                if n >= 3:
                    break
            else:
                time.sleep(0.05)
        cost = time.monotonic() - t0
        if not n:
            return {'ok': False, 'err': '连上了但取不到画面（%.1f 秒内 0 帧）' % cost}
        return {'ok': True, 'w': w, 'h': h, 'fps': fps, 'n': n, 'cost': cost}
    except Exception:
        # 解码器异常可能包含完整流地址（含用户名、密码和查询参数）。
        return {'ok': False, 'err': '取流异常，请检查设备、流地址和账号权限'}
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass


class StreamSource(CaptureSource):
    kind = 'stream'
    title = '网络流'

    def __init__(self, url):
        apply_ffmpeg_options()
        cands = url_candidates(url)
        super(StreamSource, self).__init__(cands[0], mjpg=False)
        self._url_candidates = cands

    def describe(self):
        return '网络流'
