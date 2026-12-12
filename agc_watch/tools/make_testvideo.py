# -*- coding: utf-8 -*-
"""生成自测用合成视频 + 配套配置，用于跑通"回放 -> 判据 -> 报警"整条链路。

    python -m agc_watch.tools.make_testvideo

产出：
    test_freeze.mp4   5fps / 1280x720 / 300 秒，第 60~300 秒为人为冻结
    test_config.json  与合成画面匹配的 ROI 配置
"""

import json
import sys

import cv2

from .selftest import FakeScreen, ROI_SEC


def main(duration=300, fps=5, freeze_from=60, freeze_to=300):
    screen = FakeScreen()
    name = 'test_freeze.mp4'
    fourcc = cv2.VideoWriter_fourcc(*'mp4v')
    vw = cv2.VideoWriter(name, fourcc, fps, (screen.w, screen.h))
    if not vw.isOpened():
        print('无法创建视频文件，检查 OpenCV 的 mp4v 编码支持')
        return 2
    total = duration * fps
    held = None
    for i in range(total):
        t = i / float(fps)
        frame = screen.frame(t)
        if freeze_from <= t < freeze_to:
            if held is None:
                held = frame.copy()
            frame = held
        else:
            held = None
        vw.write(frame)
    vw.release()

    cfg = {
        'canvas': {'w': screen.w, 'h': screen.h},
        'timing': {'T_s': 5, 'D_default': 120},
        'judge': {'T_pix': 12, 'R_move': 0.015, 'T_luma': 18, 'T_std': 3},
        'rois': [
            {'id': 'roi-1', 'name': 'clock_sec', 'label': '时钟秒位',
             'kind': 'freeze', 'weight': 1.0, 'rect': ROI_SEC,
             'params': {'D': 120}},
        ],
    }
    with open('test_config.json', 'w') as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    print('已生成 %s（%d 帧，%ds，冻结区间 %ds~%ds）与 test_config.json'
          % (name, total, duration, freeze_from, freeze_to))
    return 0


if __name__ == '__main__':
    sys.exit(main())
