# -*- coding: utf-8 -*-
"""视频回放采集：用录好的 mp4 做离线调参与回归测试。

三个用途（技术方案 8.2）：
1. 正常视频回放 -> 统计 ratio 分布，标定 R_move；
2. 注入冻结（重复上一帧）-> 得到冻结真值时刻；
3. 批量跑参数网格 -> 输出检出延迟 / 漏报 / 误报。

V6 起支持"可控回放"：可按秒跳转、按秒读帧，供界面上的进度条拖动与暂停。
原来的 frames() 迭代器保留给离线脚本用，行为不变。
"""

import cv2


class ReplaySource(object):
    def __init__(self, path, fps=None, loop=False):
        self.path = path
        self.cap = cv2.VideoCapture(path)
        try:
            self._read_metadata(fps, loop)
        except Exception:
            self.close()
            raise

    def close(self):
        if self.cap is not None:
            self.cap.release()
            self.cap = None

    def _read_metadata(self, fps, loop):
        if not self.cap.isOpened():
            raise IOError('无法打开视频文件，请检查文件格式和读取权限')
        src_fps = self.cap.get(cv2.CAP_PROP_FPS) or 25.0
        self.fps = float(fps or src_fps)
        self.dt = 1.0 / self.fps
        self.loop = loop
        self.frame_count = int(self.cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        # 视频实际像素尺寸：界面要按它算"这块区域在源视频里有多少像素"，
        # 不能拿配置里的 canvas 糊弄——两者不一致时（如 960×544 的视频配
        # 1920×1080 的 canvas）会让用户误以为框选精度很高。
        self.width = int(self.cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        self.height = int(self.cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)

    # ------------------------------------------------------------------
    @property
    def duration(self):
        """总时长（秒）。帧数拿不到时回退到 0，界面据此禁用进度条。"""
        if self.frame_count and self.fps:
            return float(self.frame_count) / self.fps
        return 0.0

    def seek(self, seconds):
        """跳到指定秒。返回是否定位成功（越界会被夹到合法范围）。"""
        if self.frame_count <= 0:
            return False
        t = max(0.0, min(float(seconds), max(0.0, self.duration - self.dt)))
        idx = int(round(t * self.fps))
        idx = max(0, min(idx, self.frame_count - 1))
        return bool(self.cap.set(cv2.CAP_PROP_POS_FRAMES, idx))

    def read_at(self, seconds):
        """读取指定秒的帧。返回 (frame, 实际秒)；读不到返回 (None, seconds)。"""
        if not self.seek(seconds):
            return None, float(seconds)
        ok, frame = self.cap.read()
        return (frame if ok else None), float(seconds)

    def read_next(self):
        """顺序读下一帧，返回 (frame, 该帧的虚拟秒)。读完返回 (None, duration)。

        界面回放按"顺序读 + 按倍速节流"推进，比每帧都 seek 快得多：
        h264 每次定位都要找关键帧再解码，逐帧 seek 会卡成幻灯片。
        """
        ok, frame = self.cap.read()
        if not ok:
            return None, self.duration
        idx = int(self.cap.get(cv2.CAP_PROP_POS_FRAMES) or 0)
        t = max(0.0, (idx - 1) / self.fps) if idx else 0.0
        return frame, t

    # ------------------------------------------------------------------
    def frames(self, step_s=5.0):
        """按 step_s 秒的间隔产帧，0 表示连续解码。返回从 0 开始的 (虚拟时刻, frame)。"""
        try:
            idx = 0
            step = max(1, int(round(step_s * self.fps)))
            while True:
                if step_s or idx == 0:
                    self.cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
                ok, frame = self.cap.read()
                if not ok:
                    if self.loop:
                        idx = 0
                        continue
                    break
                yield idx * self.dt, frame
                idx += step
        finally:
            self.close()



def inject_freeze(frames, start_s, end_s):
    """把 [start_s, end_s) 区间的帧替换为区间首帧，制造"真冻结"。

    frames: 可迭代的 (t, frame)
    """
    held = None
    for t, frame in frames:
        if start_s <= t < end_s:
            if held is None:
                held = frame.copy()
            yield t, held
        else:
            held = None
            yield t, frame
