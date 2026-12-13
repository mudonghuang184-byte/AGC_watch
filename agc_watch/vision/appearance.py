# -*- coding: utf-8 -*-
"""外观基线：不看"是绿还是红"，只看"这块压板跟正常时长一样不一样"。

为什么不能靠"绿=投入、红=退出"
------------------------------
现场的压板退出不止一种长相：有的绿变红，有的绿变灰、变黄、变蓝，
有的干脆灯灭（整块变暗），还有的主题一换，投入色就不再是绿的。
每多一种配色就要多一条判定规则，规则一多就互相打架——这注定走不通。

换个问法就通了
--------------
值班真正要知道的不是"它是红色的"，而是**"它跟刚才不一样了"**。
所以这里不枚举颜色，先**学一次正常外观**，之后每帧只回答一个问题：
"和那次比，变了没有？"

外观由四样东西描述，任何一样变了都算"变样"：

    · 色度      B/G/R 在总亮度里的占比（色相 + 饱和度，与明暗无关）
    · 明暗      目标的最大通道值（灯灭、变暗会掉下来）
    · 面积/形状 目标占 ROI 的比例、填充率、长宽比
    · 位置      目标中心相对 ROI 的位置（框没动，正常不会挪）

色度用"占比"而不是 RGB 原值，是因为占比天然抵消曝光漂移：同样一块绿，
整体变亮变暗时 B/G/R 都按比例涨，占比几乎不动；但绿变灰时占比立刻失真
（绿：(0,1,0) → 灰：(1/3,1/3,1/3)，色度距离 0.82）。灯灭检不出目标时，
`has` 从 True 变 False，直接判"变样"，不需要靠颜色。

和"与正确状态图比对"（vision/refcmp.py）的区别
-----------------------------------------------
refcmp 比的是**整块 ROI 的像素**，画面里任何一个角落变了都会拉高差异，
而且改分辨率/改窗口要重新上传。这里只盯**一个显著目标**（压板指示物），
对背景、无关文字、摩尔纹都不敏感，换分辨率也只要重学一次。

和 YOLO 的关系
--------------
YOLO 能回答"这是哪一类压板"，本模块只回答"变没变"。现场是固定机位、
固定位置、要看的就是"变没变"，所以不需要训练与模型文件；等真需要认
多类目标时再上（`fingerprint()` 里的目标列表就是接入点）。
"""

import cv2
import numpy as np

# 背景环带厚度（占 ROI 短边）。用环带估计底色，才能把"指示物"从背景里分出来。
RING = 0.18
# 目标最小绝对像素数：小于此的是压缩块与拍屏摩尔纹。
MIN_AREA_PX = 24
# 填充率下限：文字笔画 0.2~0.3，实心块/圆 ≥0.5；这里放宽到 0.30 兼容细灯条。
MIN_FILL = 0.30
MIN_ASPECT, MAX_ASPECT = 0.12, 8.0
# 占 ROI 这么大比例还"是目标"，说明整块同色，不是目标
MAX_AREA_RATIO = 0.90

# 判"变样"的各项权重。颜色最重：压板换色/变灰都落在这项上。
# 位置与形状只做辅助证据——AGC 界面滚动一行、框边缘压到别的字，目标位置就会
# 挪十几像素；位置权重给大了，这种"画面没变状态、只是排版挪了"会天天误报。
W_CHROMA, W_AREA, W_VALUE, W_POS, W_SHAPE = 0.50, 0.18, 0.14, 0.10, 0.08

# 各项归一化到 1.0 所需的"满载变化量"
# 面积/形状/位置这三项只是辅助：小 ROI（现场压板只有 60×70 像素、目标 50 来个
# 像素）经过 h264 压缩后边界抖一两个像素，面积就能差 10%、质心挪一格。
# 满载量给紧一点，"视频糊了一下"就会被当成变样（实测 h264 模糊一项就能顶到
# 0.32，离 0.35 只差一口气）。真正判"变没变"靠颜色与明暗，这三项只做旁证。
_C_CHROMA, _C_SAT, _C_AREA, _C_VALUE, _C_POS = 0.35, 0.45, 0.90, 0.35, 0.90
_C_SHAPE = 1.60


def _as_bgr(roi):
    if roi is None or getattr(roi, 'size', 0) == 0 or getattr(roi, 'ndim', 0) != 3:
        return None
    if roi.shape[2] == 4:
        return cv2.cvtColor(roi, cv2.COLOR_BGRA2BGR)
    if roi.shape[2] < 3:
        return None
    return roi


def _ring_mask(h, w):
    """四周环带。用来估底色与噪声水平，不参与目标。"""
    m = np.zeros((h, w), np.uint8)
    t = max(2, int(round(min(h, w) * RING)))
    if 2 * t >= min(h, w):          # 区域太小：环带退成两条边
        t = max(1, min(h, w) // 5)
    m[:t, :] = 255
    m[-t:, :] = 255
    m[:, :t] = 255
    m[:, -t:] = 255
    return m


def _chroma(mean_bgr):
    """B/G/R 归一化占比，和亮度无关。返回长度 3 的 ndarray（和 = 1）。"""
    v = np.asarray(mean_bgr, dtype=np.float32)
    s = float(v.sum())
    if s <= 1e-3:                    # 全黑：没有色度可言
        return np.array([1.0 / 3, 1.0 / 3, 1.0 / 3], dtype=np.float32)
    return v / s


def _sat(mean_bgr):
    """饱和度（HSV 的 S）：灰/白/黑的 S 接近 0，彩色的 S 明显大于 0。

    单靠色度距离，"绿 -> 灰"只有 0.3 左右（灰落在色度三角形中心，离谁都
    不太远），反而"绿 -> 红"有 0.57。但现场这两件事一样重要——压板变灰
    正是最典型的一种退出。所以饱和度单独拎出来算一项，"彩色性掉了"直接拉满。
    """
    v = np.asarray(mean_bgr, dtype=np.float32)
    mx, mn = float(v.max()), float(v.min())
    return 0.0 if mx <= 1e-3 else (mx - mn) / mx


def _empty_fp(h, w):
    return {'w': int(w), 'h': int(h), 'has': False,
            'area_ratio': 0.0, 'chroma': [1.0 / 3] * 3, 'sat': 0.0, 'value': 0.0,
            'center': [0.5, 0.5], 'fill': 0.0, 'aspect': 1.0,
            'contrast': 0.0, 'bbox': [0.0, 0.0, 0.0, 0.0]}


def fingerprint(roi_bgr):
    """把这块 ROI 压成"指示物外观指纹"。找不到目标时 has=False（不是报错）。"""
    img = _as_bgr(roi_bgr)
    if img is None:
        return None
    h, w = img.shape[:2]
    if h < 4 or w < 4:
        return None
    # 拍屏摩尔纹/压缩块先糊掉一点，否则整幅都是"显著点"
    blur = cv2.GaussianBlur(img, (3, 3), 0)
    ring = _ring_mask(h, w)
    pix = blur[ring > 0]
    if pix.size == 0:
        return _empty_fp(h, w)
    bg = np.median(pix, axis=0).astype(np.float32)

    d = np.abs(blur.astype(np.int16) - bg.astype(np.int16)).max(axis=2)
    # 噪声门槛用**中位数 + 4×MAD**，不能用 95 分位：
    # 现场框得紧的时候，环带里就压着"未闭锁"这类文字，95 分位直接等于文字的
    # 高度差，门槛被抬到看不见任何东西——实测真实 ROI（70×60）里一个目标都
    # 检不出来。中位数只反映底色噪声，文字占环带再大也只是少数票。
    ring_d = d[ring > 0]
    if ring_d.size:
        med = float(np.median(ring_d))
        mad = float(np.median(np.abs(ring_d.astype(np.float32) - med)))
        thr = max(14.0, med + 4.0 * max(mad, 1.0))
    else:
        thr = 16.0
    mask = ((d > thr).astype(np.uint8)) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))

    n, labels, stats, cents = cv2.connectedComponentsWithStats(mask, 8, cv2.CV_32S)
    total = float(h * w)
    best_i, best_key = -1, None
    for i in range(1, n):
        x, y, bw, bh, area = (int(stats[i, cv2.CC_STAT_LEFT]),
                              int(stats[i, cv2.CC_STAT_TOP]),
                              int(stats[i, cv2.CC_STAT_WIDTH]),
                              int(stats[i, cv2.CC_STAT_HEIGHT]),
                              int(stats[i, cv2.CC_STAT_AREA]))
        if area < MIN_AREA_PX or area / total > MAX_AREA_RATIO:
            continue
        if bw <= 0 or bh <= 0:
            continue
        fill = area / float(bw * bh)
        if fill < MIN_FILL:
            continue
        aspect = bw / float(bh)
        if aspect < MIN_ASPECT or aspect > MAX_ASPECT:
            continue
        # 优先"实心"(压板灯/色块)，实心块之间再比面积。
        # 只按面积最大挑，会把连成一团的"未闭锁"三个字挑成目标——
        # 文字也能反映状态，但笔画随分辨率断连，远不如整块灯稳。
        key = (1 if fill >= 0.55 else 0, area)
        if best_key is None or key > best_key:
            best_i, best_key = i, key
    if best_i < 0:
        return _empty_fp(h, w)

    x, y, bw, bh, area = (int(stats[best_i, cv2.CC_STAT_LEFT]),
                          int(stats[best_i, cv2.CC_STAT_TOP]),
                          int(stats[best_i, cv2.CC_STAT_WIDTH]),
                          int(stats[best_i, cv2.CC_STAT_HEIGHT]),
                          int(stats[best_i, cv2.CC_STAT_AREA]))
    sel = (labels == best_i)
    mean_bgr = blur[sel].mean(axis=0)
    ch = _chroma(mean_bgr)
    return {
        'w': int(w), 'h': int(h), 'has': True,
        'area_ratio': round(area / total, 5),
        'chroma': [round(float(c), 5) for c in ch],
        'sat': round(float(_sat(mean_bgr)), 4),
        'value': round(float(np.max(mean_bgr)) / 255.0, 4),
        'center': [round(float(cents[best_i][0]) / w, 4),
                   round(float(cents[best_i][1]) / h, 4)],
        'fill': round(area / float(bw * bh), 4),
        'aspect': round(bw / float(bh), 4),
        'contrast': round(float(d[sel].mean()) if area else 0.0, 2),
        'bbox': [round(x / w, 4), round(y / h, 4),
                 round(bw / w, 4), round(bh / h, 4)],
    }


def _clip01(v):
    return 0.0 if v < 0 else (1.0 if v > 1 else float(v))


def diff(base, now):
    """比较两份指纹，返回 {'score':0~1, 'changed':bool, 'parts':{...}, 'note':''}。

    score 是各项变化的加权和，不是"相似度"，1 表示完全变了样。
    """
    if not base or not now:
        return {'score': 0.0, 'changed': False, 'parts': {}, 'note': '缺少基线'}
    if not base.get('has') or not now.get('has'):
        # 基线有目标、当前没有（或反过来）：灯灭了/干扰物盖住了，同样算变样
        gone = bool(base.get('has')) != bool(now.get('has'))
        return {'score': 1.0 if gone else 0.0, 'changed': gone,
                'parts': {'has': 1.0 if gone else 0.0},
                'note': '目标消失（灯灭或被遮挡）' if gone else '区域内没有可辨目标'}

    dc = float(np.linalg.norm(
        np.asarray(base.get('chroma') or [1 / 3.0] * 3, dtype=np.float32)
        - np.asarray(now.get('chroma') or [1 / 3.0] * 3, dtype=np.float32)))
    dsat = abs(float(base.get('sat') or 0.0) - float(now.get('sat') or 0.0))
    ra, rb = float(base.get('area_ratio') or 0), float(now.get('area_ratio') or 0)
    da = abs(ra - rb) / max(ra, rb, 1e-6)
    dv = abs(float(base.get('value') or 0) - float(now.get('value') or 0))
    ca, cb = base.get('center') or [0.5, 0.5], now.get('center') or [0.5, 0.5]
    dp = float(np.hypot(ca[0] - cb[0], ca[1] - cb[1]))
    fa = (float(base.get('fill') or 0), float(base.get('aspect') or 1))
    fb = (float(now.get('fill') or 0), float(now.get('aspect') or 1))
    ds = abs(fa[0] - fb[0]) + abs(np.log(max(fa[1], 1e-3) / max(fb[1], 1e-3)))

    parts = {
        # 颜色这一项取"色度距离"与"饱和度差"里更大的那个：
        # 换色靠色度抓，变灰/变白(去彩)靠饱和度抓，两者互补。
        'chroma': max(_clip01(dc / _C_CHROMA), _clip01(dsat / _C_SAT)),
        'area': _clip01(da / _C_AREA),
        'value': _clip01(dv / _C_VALUE),
        'pos': _clip01(dp / _C_POS),
        'shape': _clip01(ds / _C_SHAPE),
    }
    score = (W_CHROMA * parts['chroma'] + W_AREA * parts['area']
             + W_VALUE * parts['value'] + W_POS * parts['pos']
             + W_SHAPE * parts['shape'])
    return {'score': round(min(1.0, score), 4), 'changed': False,
            'parts': dict((k, round(v, 3)) for k, v in parts.items()),
            'note': _why(parts)}


def _why(parts):
    """用一句人话说明"哪一项变了"，避免只甩一个数字给值班看。"""
    if not parts:
        return ''
    name = {'chroma': '颜色', 'area': '面积', 'value': '明暗',
            'pos': '位置', 'shape': '形状'}
    big = [(parts[k], name[k]) for k in ('chroma', 'value', 'area', 'shape', 'pos')
           if parts.get(k, 0) >= 0.5]
    if not big:
        return '外观无明显变化'
    return '、'.join(n for _, n in big) + '变化'


def judge(base, now, threshold=0.35):
    """带阈值的结论。changed 由阈值决定，score 保留给人看。"""
    r = diff(base, now)
    r['changed'] = bool(r['score'] >= float(threshold)) if r.get('parts') \
        else bool(r.get('changed'))
    if r['changed'] and not r.get('note'):
        r['note'] = '外观变化 %.0f%%（阈值 %.0f%%）' % (r['score'] * 100,
                                                        float(threshold) * 100)
    return r


def describe(fp):
    """界面/日志用的摘要。"""
    if not fp:
        return '未学习'
    if not fp.get('has'):
        return '区域内没有可辨目标'
    c = fp.get('chroma') or [1 / 3.0] * 3
    # 色度占比 -> 大致什么颜色（只用于界面提示，判定不依赖它）
    b, g, r = c[0], c[1], c[2]
    mx = max(b, g, r)
    if mx - min(b, g, r) < 0.08:
        tone = '灰/白'
    elif g >= mx:
        tone = '偏绿'
    elif r >= mx:
        tone = '偏红'
    elif b >= mx:
        tone = '偏蓝'
    else:
        tone = '彩色'
    return '%s　面积 %.1f%%　明暗 %.2f　饱和 %.2f　色度 %.2f/%.2f/%.2f' % (
        tone, float(fp.get('area_ratio') or 0) * 100,
        float(fp.get('value') or 0), float(fp.get('sat') or 0), b, g, r)
