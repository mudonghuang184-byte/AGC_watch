# -*- coding: utf-8 -*-
"""AGC 盯屏守护 P0 核心包（无 GUI，可独立运行与自测）。

模块划分：
    config        配置读写与校验（含采样混叠校验）
    vision.roi    ROI 裁剪与坐标归一化
    vision.freeze 帧差状态机（核心判据）
    source.usb    USB 摄像头采集（独立线程）
    source.replay 视频回放采集（离线调参）
    tools.selftest 合成画面自测（含混叠反例）
"""

__version__ = '1.0.0'      # 初版（2026-12-15）：首个对外分发基线，见 CHANGELOG.md
