# -*- coding: utf-8 -*-
"""网络流地址解析自测：不需要摄像头，纯验证多厂商 URL 规范化。

跑法：
    python -m agc_watch.tools.test_stream_url

覆盖：主流厂商路径、密码特殊字符、中文、缺 scheme、匿名流、幂等、
候选回退顺序。任何一项 FAIL 都说明解析逻辑回归了。
"""

import sys

from ..source.stream import normalize_stream_url, url_candidates

# (说明, 输入, 规范化后期望)
CASES = [
    # --- 主流厂商原始格式：path/query 必须原样保留 ---
    ('海康主码流', 'rtsp://admin:pass123@192.168.1.64:554/Streaming/Channels/101',
     'rtsp://admin:pass123@192.168.1.64:554/Streaming/Channels/101'),
    ('大华带查询串', 'rtsp://admin:pass123@192.168.1.64:554/cam/realmonitor?channel=1&subtype=0',
     'rtsp://admin:pass123@192.168.1.64:554/cam/realmonitor?channel=1&subtype=0'),
    ('TP-Link stream2', 'rtsp://admin:pass@192.168.5.234:554/stream2',
     'rtsp://admin:pass@192.168.5.234:554/stream2'),
    ('宇视 video1', 'rtsp://admin:pass@10.0.0.5:554/media/video1',
     'rtsp://admin:pass@10.0.0.5:554/media/video1'),
    ('Axis', 'rtsp://root:pass@10.0.0.6:554/axis-media/media.amp',
     'rtsp://root:pass@10.0.0.6:554/axis-media/media.amp'),
    ('华为', 'rtsp://admin:pass@10.0.0.7:554/Live/0/MAIN',
     'rtsp://admin:pass@10.0.0.7:554/Live/0/MAIN'),
    ('HTTP MJPEG', 'http://admin:pass@192.168.1.64:8080/videostream.cgi',
     'http://admin:pass@192.168.1.64:8080/videostream.cgi'),

    # --- 密码特殊字符：这是推广时最容易翻车的地方 ---
    ('密码含@', 'rtsp://admin:XNxyh@2025888@192.168.5.234:554/stream2',
     'rtsp://admin:XNxyh%402025888@192.168.5.234:554/stream2'),
    ('密码含已转义@（幂等）', 'rtsp://admin:XNxyh%402025888@192.168.5.234:554/stream2',
     'rtsp://admin:XNxyh%402025888@192.168.5.234:554/stream2'),
    ('密码含冒号', 'rtsp://admin:p:a:ss@192.168.1.1:554/stream1',
     'rtsp://admin:p%3Aa%3Ass@192.168.1.1:554/stream1'),
    ('密码含斜杠井号问号', 'rtsp://admin:p/as#s?x@192.168.1.1:554/stream1',
     'rtsp://admin:p%2Fas%23s%3Fx@192.168.1.1:554/stream1'),
    ('密码含方括号', 'rtsp://admin:p[1]s@192.168.1.1:554/stream1',
     'rtsp://admin:p%5B1%5Ds@192.168.1.1:554/stream1'),
    ('中文密码', 'rtsp://admin:密码123@192.168.1.1:554/stream1',
     'rtsp://admin:%E5%AF%86%E7%A0%81123@192.168.1.1:554/stream1'),
    ('已转义序列保留', 'rtsp://admin:ab%40cd@192.168.1.1:554/stream1',
     'rtsp://admin:ab%40cd@192.168.1.1:554/stream1'),
    ('字面%需写%25', 'rtsp://admin:ab%25cd@192.168.1.1:554/stream1',
     'rtsp://admin:ab%25cd@192.168.1.1:554/stream1'),

    # --- 用户名含特殊字符 ---
    ('用户名含@', 'rtsp://ad@min:pass@192.168.1.1:554/stream1',
     'rtsp://ad%40min:pass@192.168.1.1:554/stream1'),

    # --- scheme 缺失 / 匿名 / 非 554 端口 ---
    ('缺scheme', '192.168.1.64:554/stream2',
     'rtsp://192.168.1.64:554/stream2'),
    ('匿名流', 'rtsp://192.168.1.64:554/stream1',
     'rtsp://192.168.1.64:554/stream1'),
    ('非标准端口', 'rtsp://admin:pass@192.168.1.64:8554/live.sdp',
     'rtsp://admin:pass@192.168.1.64:8554/live.sdp'),
    ('IPv6', 'rtsp://admin:pass@[::1]:554/stream1',
     'rtsp://admin:pass@[::1]:554/stream1'),
]


def main():
    fails = 0
    for name, src, expect in CASES:
        got = normalize_stream_url(src)
        ok = (got == expect)
        # 额外验证幂等
        if ok and normalize_stream_url(got) != got:
            ok, got = False, got + '  [非幂等!]'
        print('%-22s %s' % (name, 'PASS' if ok else 'FAIL'))
        if not ok:
            fails += 1
            print('    输入: %s\n    期望: %s\n    实际: %s' % (src, expect, got))

    # 候选顺序：有转义时才产生两条，且规范化在前
    cands = url_candidates('rtsp://admin:XNxyh@2025888@1.2.3.4:554/stream2')
    ok = len(cands) == 2 and cands[0] == normalize_stream_url(cands[1])
    print('%-22s %s' % ('候选顺序(规范+原始)', 'PASS' if ok else 'FAIL'))
    if not ok:
        fails += 1
        print('    实际: %r' % (cands,))

    cands2 = url_candidates('rtsp://admin:pass@1.2.3.4:554/stream2')
    ok = len(cands2) == 1
    print('%-22s %s' % ('无转义时仅一条候选', 'PASS' if ok else 'FAIL'))
    if not ok:
        fails += 1
        print('    实际: %r' % (cands2,))

    print('-' * 60)
    print('总体：%s（%d 项）' % ('全部通过' if not fails else '%d 项失败' % fails,
                             len(CASES) + 2))
    return 1 if fails else 0


if __name__ == '__main__':
    sys.exit(main())
