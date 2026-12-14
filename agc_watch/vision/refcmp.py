# -*- coding: utf-8 -*-
"""参考图比对：判断"这块区域现在还是不是用户上传的那张正确状态图"。

为什么需要它（而不是继续用颜色判色）
    颜色判色（vision/state.py）默认"绿=投入、红=退出"，这在标准 AGC 界面上成立。
    但现场常有别的开关量：灰底白字的"远方/就地"、蓝灰的高亮按钮、只有亮度变化的
    指示灯，甚至同一块屏换个主题色就变。让用户上传一张"正确状态"的截图来比对，
    比让他去猜"哪个颜色代表投入"直观得多，也不用我们预先枚举配色。

和文字判据的模板比对有什么不同
    模板比对只问"这块地方像不像模板"，语义是"出现了 → 报警"；
    参考图比对问的是"还像不像正常时的样子"，语义是"不像了 → 报警"。
    因此它必须在自动曝光、摩尔纹抖动下仍然判"像"，这决定了算法不能只用像素差：

算法（三项独立差异 + 软组合，任一项明显即可判"不像"）
    ① 色度残差 d_chroma
       各通道先减去自身的亮度均值（luma），再求平均绝对差。
       整体变亮/变暗会被这一减法抵消；红变绿这种"通道比例翻转"则完全保留。
       这解决了"摄像头自动曝光漂移导致误报"这个最常见的问题。
    ② 绿红占比 d_gr
       复用 state.color_ratios 的绿/红像素占比差。压板类目标颜色几乎只有这两类，
       占比变化对"色块整体换了颜色"极其灵敏，对局部噪声不敏感。
    ③ 结构相关 d_struct
       逐通道归一化相关（TM_CCOEFF_NORMED）。抓"形状/纹理变了"（例如压板灯
       从圆形变成方形、文字改版）。注意：整块纯色时方差接近 0，相关系数没有
       意义，此时该项自动弃用而不是给出错误结论。

三者按 ``1 - (1-a)(1-b)(1-c)`` 合成：都不像 → 趋近 1，只有一项差 → 就是那一项。
这样不需要为三类画面（色块、文字、图表）分别调权重。
"""

import math
import os

import cv2
import numpy as np

from .color import color_ratios

# 结构项在标准差低于这个值时没有意义（纯色块/纯黑）
MIN_STD = 3.0

# 对齐容差（像素）。摄像头夹在支架上会微震，AGC 窗口也可能被挪 1~2 像素；
# 实测 1184 宽的告警条平移 2px 就会让结构项从 0 跳到 0.42，若不容差，
# 稍一晃动就整片误报。这里在 ±PAD 内找最佳对齐位置后再比。
# 超过 PAD 的位移不再当作"同一画面"，属于移位问题，应由移位守卫单独报，
# 而不是混进"状态异常"里 —— 那样值班的人会去现场查压板，白跑一趟。
PAD = 3


def load_image(path):
    """读图，路径支持中文（cv2.imread 在 Windows 上读中文路径会失败）。"""
    if not path or not os.path.exists(path):
        return None
    try:
        img = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)
    except Exception:
        return None
    if img is None or img.size == 0:
        return None
    return img


def _as_bgr(img):
    if img is None or img.size == 0:
        return None
    if img.ndim == 2:
        return cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    if img.shape[2] == 4:
        return cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
    if img.shape[2] == 3:
        return img
    return None


def _pixel_stats(cur, ref):
    """原尺度分行统计。亮度是线性组合，先做通道差再减亮度差与逐图相减等价。"""
    chroma = 0.0
    ratios = np.zeros(4)
    rows = max(1, 65536 // cur.shape[1])
    for y in range(0, cur.shape[0], rows):
        a, b = cur[y:y + rows], ref[y:y + rows]
        d = cv2.subtract(a, b, dtype=cv2.CV_32F)
        d -= cv2.cvtColor(d, cv2.COLOR_BGR2GRAY)[:, :, None]
        np.abs(d, out=d)
        chroma += d.sum(dtype=np.float64)
        ratios += np.array(color_ratios(a) + color_ratios(b)) * len(a)
    return chroma / (cur.size * 255.0), ratios / len(cur)


def aligned_match(cur, ref):
    """同尺寸或仅相差对齐边界的图，返回最大 TM_CCOEFF_NORMED 及位置。"""
    h, w = ref.shape[:2]
    if h * w <= 512 * 512:
        scores = cv2.matchTemplate(cur, ref, cv2.TM_CCOEFF_NORMED)
        _, score, _, loc = cv2.minMaxLoc(scores)
        return score, loc

    # 大图只需比较 1 或至多 7x7 个位置，无需整图积分表和 FFT 缓冲。
    # 对逐通道去均值后的向量，用 2<a,b> = |a|² + |b|² - |a-b|²。
    ref_mean, ref_std = cv2.meanStdDev(ref)
    ref_var = float((ref_std ** 2).sum())
    if not ref_var:              # 与 OpenCV 对常量模板的定义一致
        return 1.0, (0, 0)
    best, loc = -1.0, (0, 0)
    for y in range(cur.shape[0] - h + 1):
        for x in range(cur.shape[1] - w + 1):
            patch = cur[y:y + h, x:x + w]
            mean, std = cv2.meanStdDev(patch)
            var = float((std ** 2).sum())
            score = 0.0
            if var:
                dist = cv2.norm(patch, ref, cv2.NORM_L2SQR) / (h * w)
                dist -= float(((mean - ref_mean) ** 2).sum())
                score = (var + ref_var - dist) / (2 * math.sqrt(var * ref_var))
            if score > best:
                best, loc = min(1.0, score), (x, y)
    return best, loc


def _std(img):
    # 与原先 img.std() 一样，包含通道间的差异，不额外展开整幅浮点图。
    return cv2.meanStdDev(img.reshape(len(img), -1))[1][0, 0]


def _struct_diff(cur_u8, ref_u8):
    """结构相关差异 0~1；返回 (值, 是否有效)。"""
    if _std(cur_u8) < MIN_STD or _std(ref_u8) < MIN_STD:
        return 0.0, False
    ncc, _ = aligned_match(cur_u8, ref_u8)
    # 正相关才有"像"的含义；负相关说明结构反了，按完全不同算
    return 1.0 - max(0.0, min(1.0, ncc)), True


def _align(cur, ref, pad=PAD):
    """在 ±pad 像素内把当前画面平移回与参考图对齐。

    做法：把参考图四周各裁掉 pad 像素当作"核心模板"（这样模板必然小于当前图），
    在当前图上滑一遍取最佳响应位置，位置差就是位移量，再反向平移回来。
    低纹理区域（纯色块）的响应位置不可靠，直接返回原图不折腾。

    返回 (aligned, dx, dy)；dx/dy 为检测到的位移（像素）。
    """
    h, w = ref.shape[:2]
    if pad <= 0 or h <= 2 * pad + 4 or w <= 2 * pad + 4:
        return cur, 0, 0
    core = ref[pad:h - pad, pad:w - pad]
    if _std(core) < MIN_STD:              # 纯色块找对不准，别乱平移
        return cur, 0, 0
    mx, loc = aligned_match(cur, core)
    if mx < 0.3:                           # 响应太差，说明本来就不像，别硬对
        return cur, 0, 0
    dx, dy = loc[0] - pad, loc[1] - pad
    if dx == 0 and dy == 0:
        return cur, 0, 0
    m = np.float32([[1, 0, -dx], [0, 1, -dy]])
    return cv2.warpAffine(cur, m, (w, h), borderMode=cv2.BORDER_REPLICATE), dx, dy


def compare(cur_bgr, ref_bgr, weights=None):
    """比较当前 ROI 与参考图，返回各项差异与综合差异。

    返回 dict：
        diff      0~1   综合差异（0 完全相同，1 完全不同）
        chroma    0~1   色度残差差异
        gr        0~1   绿红占比差异
        struct    0~1   结构相关差异
        struct_ok bool  结构项是否参与（纯色区为 False）
        shift     (dx,dy) 检测到的位移（像素）
        size      (w,h) 当前 ROI 原始尺寸
    """
    cur = _as_bgr(cur_bgr)
    ref = _as_bgr(ref_bgr)
    if cur is None or ref is None:
        return None

    h, w = cur.shape[:2]
    if min(h, w, *ref.shape[:2]) < 4:
        return None
    if ref.shape[:2] != (h, w):
        ref = cv2.resize(ref, (w, h), interpolation=cv2.INTER_AREA)

    cur, dx, dy = _align(cur, ref)

    d_chroma, (g_cur, r_cur, g_ref, r_ref) = _pixel_stats(cur, ref)
    d_gr_raw = abs(g_cur - g_ref) + abs(r_cur - r_ref)
    # 占比差常态在 0~2，实测同一画面抖动 <0.02、绿变红约 1.6~1.9。
    # 乘 1.5 让"绿变红"稳稳超过阈值，同时同一画面的噪声仍在 0.03 以内。
    d_gr = min(1.0, d_gr_raw * 1.5)

    d_struct, struct_ok = _struct_diff(cur, ref)
    if not struct_ok:
        d_struct = 0.0

    # 三项软组合：任意一项"不像"就整体不像，避免为不同画面类型调权重
    diff = 1.0 - (1.0 - d_chroma) * (1.0 - d_gr) * (1.0 - d_struct)
    if weights:                      # 预留：现场需要压/抬某一项时用
        wc, wg, ws = weights
        tot = wc + wg + ws or 1.0
        diff = (d_chroma * wc + d_gr * wg + d_struct * ws) / tot

    return {
        'diff': float(max(0.0, min(1.0, diff))),
        'chroma': float(d_chroma),
        'gr': float(d_gr),
        'struct': float(d_struct),
        'struct_ok': bool(struct_ok),
        'shift': (int(dx), int(dy)),
        'size': (w, h),
        'ratio_g': float(g_cur),
        'ratio_r': float(r_cur),
    }


def save_ref(img_bgr, path):
    """把 ROI 存成参考图（png 无损，避免 jpg 压缩噪声抬高基线差异）。"""
    if img_bgr is None or img_bgr.size == 0:
        return False
    d = os.path.dirname(os.path.abspath(path))
    if d and not os.path.isdir(d):
        os.makedirs(d)
    ext = os.path.splitext(path)[1].lower() or '.png'
    ok, buf = cv2.imencode(ext, img_bgr)
    if not ok:
        return False
    buf.tofile(path)
    return True
