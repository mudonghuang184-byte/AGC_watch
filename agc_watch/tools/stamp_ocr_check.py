# -*- coding: utf-8 -*-
"""指令时间判据的真实 OCR 校验工具（现场标定用）。

为什么需要它
------------
第四类判据（指令时间）整条链路都建立在"OCR 能把画面上的时间读对"这个前提上。
离线自测用的是假 OCR 注入，验证的是**比对与判定**逻辑；
但"抽值"这一环的真实可靠性只有拿系统识别引擎跑才算数。

这个工具做两件事：
  1. 没有给图片时，渲染一个"调度指令下发时间"面板，跑一遍完整链路
     （抽值 → 值在变 → 值停住 → 单点抖动），给出未读到率与误报数；
  2. 给了图片时，直接对现场截的那张图做抽值，告诉你
     "这个区域到底能不能被认出来、认成了什么"——现场标定 ROI 时用。

现场用法（标定指令时间判据的 ROI）：
    python -m agc_watch.tools.stamp_ocr_check --image 现场截图.png
    看到"抽到的值 = 15:03:22"，说明这块区域能认；
    若显示"未读到"，多半是框选偏了、字太小，或者对比度不够——
    对照"识别原文"那一行判断到底是没框住还是认不出。

依赖：本机需有 Windows 系统 OCR（winocr）。没有也能跑，会给出明确提示。
"""

import argparse
import os
import sys

# 便于直接以脚本方式运行
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from agc_watch.vision import ocr as ocr_mod          # noqa: E402
from agc_watch.vision.stamp import StampJudge, extract_values, pick_value  # noqa: E402


# ----------------------------------------------------------------------
def _read_image(path):
    """读图片为 BGR numpy；优先用 OpenCV，失败再试 PySide6。"""
    import cv2
    import numpy as np

    raw = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)
    if raw is not None:
        return raw
    # 有些后缀 OpenCV 认不出，走 Qt 解一遍
    from PySide6.QtGui import QImage
    img = QImage(path)
    if img.isNull():
        raise SystemExit('无法读取图片：%s' % path)
    img = img.convertToFormat(QImage.Format_RGB32)
    ptr = img.bits()
    ptr.setsize(img.sizeInBytes() if hasattr(ptr, 'setsize') else img.byteCount())
    arr = np.frombuffer(ptr, dtype=np.uint8).reshape(img.height(), img.width(), 4)
    return cv2.cvtColor(arr[:, :, :3], cv2.COLOR_RGB2BGR)


def check_image(path, field='time'):
    """对一张图做抽值，返回 (值, 原文)。"""
    bgr = _read_image(path)
    texts = ocr_mod.recognize_variants(bgr)
    best = ''
    for text in texts:
        vals = extract_values(text, field, repair=True)
        if vals:
            v = pick_value(vals, field)
            if v:
                best = v
                break
    return best, (texts[0] if texts else '')


# ----------------------------------------------------------------------
def _render_panel(stamp_text, w=380, h=100):
    """渲染一个"调度指令下发时间"面板（原生 Qt，离屏渲染中文会变方块）。"""
    from PySide6.QtGui import QColor, QFont, QImage, QPainter

    img = QImage(w, h, QImage.Format_RGB32)
    img.fill(QColor('#1E2430'))
    p = QPainter(img)
    p.setFont(QFont('Microsoft YaHei UI', 11))
    p.setPen(QColor('#9AA6B2'))
    p.drawText(14, 30, '调度指令下发时间')
    p.setFont(QFont('Consolas', 26, QFont.Bold))
    p.setPen(QColor('#FFC46B'))
    p.drawText(14, 74, stamp_text)
    p.end()
    return img


def _to_bgr(qimg):
    """QImage -> numpy（走 PNG 编解码，避开各版本 PySide6 的 bits() 差异）。"""
    import cv2
    import numpy as np
    from PySide6.QtCore import QBuffer

    buf = QBuffer()
    buf.open(QBuffer.WriteOnly)
    qimg.save(buf, 'PNG')
    return cv2.imdecode(np.frombuffer(buf.data(), dtype=np.uint8),
                        cv2.IMREAD_COLOR)


def _run_selfcheck():
    """渲染面板，跑一遍完整链路的四种行为。"""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication(sys.argv)
    print('OCR 后端：', ocr_mod.status())
    if not ocr_mod.available():
        print('!! 没有可用的 OCR 后端，无法做真实识别校验。')
        return 1

    print('\n=== 1. 抽值 ===')
    bgr = _to_bgr(_render_panel('15:03:22'))
    j = StampJudge(name='t', field='time', D=120, samples=2)
    j.update(bgr, 0.0)
    print('  识别原文 =', repr(j.raw_text))
    print('  抽到的值 =', repr(j.value), ' 状态 =', j.state)

    print('\n=== 2. 值一直在变（应 0 条误报、未读到 0 拍）===')
    j2 = StampJudge(name='t', field='time', D=120, samples=2)
    now = 0.0
    unread = 0
    for k in range(12):
        now += 5.0
        j2.update(_to_bgr(_render_panel('15:03:%02d' % (10 + k))), now)
        if j2.state == '未读到':
            unread += 1
        print('  t=%3.0f  值=%-10s 状态=%-6s 静默=%.0f'
              % (now, j2.value, j2.state, j2.silence))
    ok_live = (j2.state != '未更新') and unread == 0
    print('  -> %s（未读到 %d/12 拍）' % ('通过' if ok_live else '不通过', unread))

    print('\n=== 3. 值停住（应按 D=120 判定，且首报回溯到 120）===')
    j3 = StampJudge(name='t', field='time', D=120, samples=2)
    now = 0.0
    j3.update(_to_bgr(_render_panel('15:03:22')), now)
    trig = None
    for _ in range(1, 40):
        now += 5.0
        j3.update(_to_bgr(_render_panel('15:03:22')), now)
        if j3.state == '未更新':
            trig = j3._last_change + j3.D
            print('  t=%3.0f 判定"未更新"，静默=%.0fs，trigger_t=%.1f'
                  % (now, j3.silence, trig))
            break

    print('\n=== 4. 卡死期间单点抖动（应仍判定"未更新"）===')
    j4 = StampJudge(name='t', field='time', D=120, samples=2)
    now = 0.0
    j4.update(_to_bgr(_render_panel('15:03:22')), now)
    jit_ok = False
    for k in range(1, 40):
        now += 5.0
        s = '15:03:27' if (k % 4 == 0) else '15:03:22'
        j4.update(_to_bgr(_render_panel(s)), now)
        if j4.state == '未更新':
            jit_ok = True
            print('  t=%3.0f 抖动未掩盖卡死，静默=%.0fs' % (now, j4.silence))
            break
    print('  -> %s' % ('通过' if jit_ok else '不通过'))

    ok = ok_live and trig is not None and jit_ok
    print('\n真实 OCR 校验：%s' % ('通过' if ok else '存在问题'))
    app.quit()
    return 0 if ok else 1


# ----------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(
        description='指令时间判据的真实 OCR 校验（无参则跑内置自检）')
    ap.add_argument('--image', help='现场截图路径，用于验证该区域能否抽到值')
    ap.add_argument('--field', default='time',
                    choices=('time', 'number', 'text', 'custom'),
                    help='抽什么值，默认 time')
    args = ap.parse_args(argv)

    if not ocr_mod.available():
        print('!! 没有可用的 OCR 后端：%s' % ocr_mod.status().get('note', ''))
        return 1

    if args.image:
        if not os.path.exists(args.image):
            print('文件不存在：%s' % args.image)
            return 1
        value, raw = check_image(args.image, args.field)
        print('识别原文 =', repr(raw))
        print('抽到的值 =', repr(value))
        if value:
            print('-> 这块区域能被认出来，可以用作指令时间判据的 ROI。')
            return 0
        print('-> 没抽到值。请对照上面的原文判断：是框选偏了（原文里没有目标字段），'
              '还是字太小/对比度不够（原文里有但没抽成值）。')
        return 1

    return _run_selfcheck()


if __name__ == '__main__':
    sys.exit(main())
