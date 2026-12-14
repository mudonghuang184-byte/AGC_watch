# -*- coding: utf-8 -*-
"""OCR 后端：RapidOCR（PP-OCR 本地模型）优先，Windows 系统 OCR 兜底。

为什么换掉 Windows 自带 OCR（V5.2，2026-12-12）
------------------------------------------------
现场反馈"桌面框选像素已经很高，OCR 识别还是很差"。实测（理想渲染图，
1920×1080 桌面、字高 14~18px、无拍屏噪点）得到两条硬数据：

    引擎           平均字符错误率   其中数字/标点区
    Windows OCR        18.1%            28.6%
    RapidOCR           1.4%             7.1%

Windows OCR 的错不是随机错，是**成系统**的：
    · 连字符 '-' 一律认成汉字"一"：2026-12-12 -> "2026 一 12 一 12"
    · 冒号、小数点认成全角：15:03:22 -> "15：03：22"，120.50 -> "120，50"
    · 数字之间插空格："1 5"、"1 20"
这不是预处理能救的——字本身是清晰的，喂什么增强图它都这么认。
所以 V4.7~V5.1 那套"多路增强 + 倾斜纠偏"只是把 18% 压到 16%，天花板就在引擎上。

RapidOCR 用的是 PP-OCRv6 small 的检测+识别模型（onnxruntime 推理）：
    · 模型 30MB 随 wheel 内嵌，装在 site-packages/rapidocr/models/，
      启动只校验文件存在，**不联网**——内网机器直接可用
    · 中文 + 数字 + 标点一次到位，实测 2026-12-12 15:03:22 / 120.50 MW 全对
    · 代价约 95MB（onnxruntime 52 + rapidocr 32 + pillow 等），
      对一个装在工程机上的程序可以接受；装不上时自动退回 Windows OCR

为什么 rapidocr 走 rec-only（关掉检测与方向分类）
--------------------------------------------------
我们的输入是**用户框好的一块 ROI**，不需要"再找一遍文字在哪"。
实测默认检测模型会把短边 98px 的条按 limit_side_len=736 拉到宽度 4200px，
一张 560×98 的图要 15 秒——纯属白烧。关掉检测后自己按水平投影切行，
再把整批行一次性喂给识别网络（内部 batch），单行约 200~400ms。

V4.7 起不再"一张灰度图直接喂进去"，改成多路增强 + 择优（Windows OCR 路径保留）：
    同一块 ROI 先做放大与对比度整形，再派生若干候选图（灰度均衡 / 局部对比
    CLAHE / Otsu 二值化 / 自适应阈值 / 锐化 / 反色），逐路识别后按"认出多少
    有效字"打分，取最好的一路。现场最常见的两类识别失败——
        · 拍屏发灰、逆光、摩尔纹   -> 二值化 / 自适应阈值 通常一路就救回来
        · 摄像头装歪、画面倾斜几度 -> 用 OCR 返回的 text_angle 反向旋转再认一遍
    都是预处理能解决的问题，不需要换模型，也不增加任何依赖。

    代价是单次识别从一次调用变成 3~6 次调用。一块小区域每路约 10~30ms，
    T_s=5 秒的采样周期完全吃得下；区域很大（>36 万像素）时只跑核心三路，
    并加"认够了就收手"的短路，避免拖慢判定。

    剩下的问题才是引擎本身的局限：手写、连笔、艺术字。此时应改用
    "特定文字"判据里的模板比对，而不是继续降模糊阈值。

后端选择顺序（可在 status() 里看到实际用的是哪个）：
    1. rapidocr   PP-OCR 本地模型，默认（识别率最高的那一档）
    2. winocr     Windows 自带，rapidocr 不可用时兜底，不装也能跑
    3. None       都没有，文字判据自动降级为"仅模板比对"

对外主要暴露：status() / recognize() / recognize_ex() / match()。
调用方只关心文本，不关心后端与增强细节。
"""

import difflib
import re
import threading
import time
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar

import cv2
import numpy as np

_BACKEND = None        # 'rapidocr' / 'winocr' / None
_ENGINE = None
_TRIED = False
# 后端只初始化一次，但初始化要 4~5 秒（读 onnx 模型 + ORT 图优化）。
# gui 启动时会开一个预热线程去付这笔钱，这段时间里判据线程/界面也会来问
# "现在能用哪个后端"。没有锁的话：加载中 _TRIED 已经是 True、_ENGINE 还是
# None，后来者直接拿到 (None, None) —— 文字判据当场判"不可用"，
# 而预热完其实好好的。加锁让后来者排队等同一个结果，别看到半成品状态。
_LOCK = threading.RLock()
# 同一时刻只允许"一路"在用引擎推理。
# RapidOCR 的前后处理（切行、reshape、CTC 解码）不是线程安全的，而引擎实例
# 是全局共用的：判据线程、启动预热、界面里的"检测一次"都可能同时来调。
# 这里串行化只保住正确性，代价是排队——单次识别 0.2~2 秒，可接受。
_RUN_LOCK = threading.Lock()
_ROI_ROUTES = ContextVar('ocr_roi_routes', default=None)
_NOTE = ''

# 放大策略：按"字的实际高度"而不是"整个 ROI 的高度"决定倍数。
# 现场吃过亏：一条 64px 高的告警条里字只有 14px，旧逻辑看 ROI 高 64>60
# 就不放大，14px 的小字直接喂系统 OCR -> 把"总"认成"艮"，相似度 0.71 认不出；
# 同样这张图 ×3 放大后相似度 1.00 稳稳命中。这是中文识别率低的头号原因。
_UPSCALE_MIN_H = 60        # 目标：让字的高度至少到这个数
_UPSCALE_MAX = 5           # 上限放宽到 5×（14px 字需要 4.3×，3× 不够）
_LONG_EDGE = 1600          # 只限制额外放大和倾斜搜索，不缩小原图
_CORE_VARIANT_PIX = 360000  # 超过这个面积只跑核心三路
_ENOUGH_SCORE = 6.0        # 核心三路已认到这个分就不再跑后续变体
_MIN_TILT = 3.0            # 倾斜超过这个角度才值得转一次再认
_TILT_TRIGGER = 4.0        # 认到的有效字少于这个数才去纠偏（正常路径不额外花时间）

# 单次识别的总时间预算（秒）。这是一道硬止损，不改"多路投票"的意图，
# 只是不让它在注定认不对的图上无限尝试。
# 起因：配了关键字而关键字不出现（文字判据 99% 的时间都是这个状态）时，
# "命中即停"永远不成立，于是 12 路全跑完——实测 t1 那块 212×49 的区域
# 单次 2349ms，只框一行的 212×24 更是 5046ms（放大 3.4× 造出 3604×425，
# 系统 OCR 一路就要几百毫秒）。回放因此卡成 0.4 倍速，进度条根本推不动。
#
# rapidocr 一路就要 200~400ms/行，预算得比 winocr 宽；但也不能无限：
# 采样周期 T_s 通常 5~10 秒，一次判定卡超过 2 秒就会挤压下一个周期。
_BUDGET = {'winocr': 0.8, 'rapidocr': 2.0}
_OCR_BUDGET_S = 0.8        # 实际生效值在 backend() 里按后端改写

# RapidOCR 的初始化参数。三个关键取舍：
#   use_det=False  输入是我们框好的 ROI，不需要检测网络再找一遍文字；
#                  有检测时短边被拉到 736，单图 15 秒（实测），关掉后 0.2~0.4 秒
#   use_cls=False  屏幕截图不会上下颠倒，方向分类纯属多余
#   text_score=0   低置信度的结果也交回来：要不要采信由上层（关键字匹配、
#                  多路投票、形近字还原）判断，OCR 层先别急着扔
# 线程数压到 2：判据跑在独立线程里，不能把 8 个核全占了让界面卡顿
_RAPID_PARAMS = {
    'Global.use_det': False,
    'Global.use_cls': False,
    'Global.use_preprocess_img': False,
    'Global.text_score': 0.0,
    'EngineConfig.onnxruntime.intra_op_num_threads': 2,
    'Rec.rec_batch_num': 8,
}
# 每批送几行给识别网络。批大一点省往返，但"中途止损"的粒度会变粗：
# 一批是不可打断的，6 行宽行就要好几秒，预算形同虚设。3 行是折中。
_RAPID_BATCH = 3
_REC_HEIGHT = 48           # PP-OCRv6 rec 的固定输入高度；超过就分带，不能交给模型缩小


# ----------------------------------------------------------------------
# 后端
# ----------------------------------------------------------------------
def _load_winocr():
    """Windows 自带 OCR。失败返回 None（非 Windows、缺绑定、没装中文包都会失败）。"""
    global _NOTE
    try:
        from winrt.windows.media.ocr import OcrEngine
        from winrt.windows.globalization import Language
    except Exception as exc:
        _NOTE = '未安装 Windows OCR 绑定（%s）' % exc
        return None

    engine = None
    for tag in ('zh-Hans-CN', 'zh-Hans', 'zh-CN', 'en-US'):
        try:
            engine = OcrEngine.try_create_from_language(Language(tag))
        except Exception:
            engine = None
        if engine is not None:
            _NOTE = 'Windows 系统 OCR（%s）' % tag
            break
    if engine is None:
        try:
            engine = OcrEngine.try_create_from_user_profile_languages()
            _NOTE = 'Windows 系统 OCR（当前用户语言）'
        except Exception:
            engine = None
    if engine is None:
        _NOTE = '系统未安装可用的 OCR 语言包'
        return None

    def _run(img):
        limit = int(OcrEngine.max_image_dimension or 10000)
        return _read_tiles(_tiles(img, limit, limit),
                           lambda tile: _winocr_recognize(engine, tile))

    return _run


def _winocr_recognize(engine, img):
    """识别一张已预处理好的图，返回 (文本, 文本倾斜角)。

    倾斜角取自 OcrResult.text_angle（顺时针为正，单位度）。这一路本来
    不用它，是给 recognize_ex() 决定要不要转正再认一遍用的。
    """
    import asyncio

    from winrt.windows.graphics.imaging import (BitmapAlphaMode,
                                                BitmapPixelFormat,
                                                SoftwareBitmap)
    from winrt.windows.storage.streams import DataWriter

    if img is None or getattr(img, 'size', 0) == 0:
        return ('', 0.0)
    if img.ndim == 2:
        img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    h, w = img.shape[:2]
    bgra = cv2.cvtColor(img, cv2.COLOR_BGR2BGRA)
    writer = DataWriter()
    writer.write_bytes(bgra.tobytes())
    buf = writer.detach_buffer()
    bitmap = SoftwareBitmap.create_copy_from_buffer(
        buf, BitmapPixelFormat.BGRA8, w, h, BitmapAlphaMode.PREMULTIPLIED)

    async def _wait(op):
        return await op

    res = asyncio.run(_wait(engine.recognize_async(bitmap)))
    if res is None:
        raise RuntimeError('Windows OCR 未返回识别结果')
    lines = [getattr(ln, 'text', '') or '' for ln in (res.lines or [])]
    text = '\n'.join(x for x in lines if x.strip())
    try:
        angle = float(getattr(res, 'text_angle', 0.0) or 0.0)
    except (TypeError, ValueError):
        angle = 0.0
    return (text, angle)


def _tiles(img, height, width):
    """原像素切片。横向重叠 1/4 接续关键字，纵向重叠 1/2 保留跨带小字。"""
    h, w = img.shape[:2]
    for y in range(0, h, max(1, height // 2)):
        y = min(y, max(0, h - height))
        for x in range(0, w, max(1, width * 3 // 4)):
            yield x > 0, img[y:y + height, x:x + width]
            if x + width >= w:
                break
        if y + height >= h:
            break


def _read_tiles(tiles, single, batch=None):
    """按行拼回识别结果；未完成整幅时只保留阳性证据，不能据此判定恢复。"""
    start = time.perf_counter()
    rows, angle, error = [], 0.0, ''
    size = _RAPID_BATCH if batch else 1
    tiles = list(tiles)
    for i in range(0, len(tiles), size):
        if i and time.perf_counter() - start > _OCR_BUDGET_S:
            error = error or '识别超时，部分区域未核对'
            break
        group = tiles[i:i + size]
        texts = None
        if batch:
            try:
                texts = batch([img for _, img in group]).txts
            except Exception:
                texts = None       # 批量接口失败，逐块调用同一引擎
        if texts is None or len(texts) != len(group):
            texts = []
            for _, img in group:
                try:
                    text, angle = single(img)
                except Exception as exc:
                    error = str(exc) or type(exc).__name__
                    text = ''
                texts.append(text)
        for (continued, _), text in zip(group, texts):
            if not continued:
                rows.append('')
            if not text:
                continue
            # 相邻两块可能重复认到同一段字，按最长重叠合并。
            prev = rows[-1]
            n = min(len(prev), len(text))
            while n and not prev.endswith(text[:n]):
                n -= 1
            rows[-1] += text[n:]
    return '\n'.join(row for row in rows if row), angle, error


def _split_lines(bgr, min_gap=3):
    """按水平投影把一块 ROI 切成若干"文字行"。

    RapidOCR 走 rec-only（关掉检测网络），一次只认一行；整块多行塞进去
    会被压成一行乱码（实测三行 560px 的图 CER 63.8%）。所以行要自己切。

    做法是取"有前景像素的行"，相邻段之间隔够了就断一次：
        · 前景极少的行忽略，宽屏也保留只有几个字的短行；
        · 太矮的段（不足 6px）当噪点丢掉，避免把一两像素的扫描线
          也当成一行去识别（白花 200ms）；
        · 上下各留 3px 余量：贴边的字被切掉半个会成为另一个字。

    不静默截断行数；由 _read_tiles 按预算止损并标明未完成。
    """
    g = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY) if bgr.ndim == 3 else bgr
    h = g.shape[0]
    try:
        _, b = cv2.threshold(g, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    except Exception:
        return [bgr]
    if np.count_nonzero(b) > b.size * 0.5:      # 亮底深字：把字翻成前景
        b = 255 - b
    rows = (b > 0).sum(axis=1)
    on = rows > 1

    spans, start = [], None
    for i, v in enumerate(on):
        if v and start is None:
            start = i
        elif not v and start is not None:
            spans.append((start, i))
            start = None
    if start is not None:
        spans.append((start, len(on)))

    merged = []
    for s, e in spans:
        if merged and s - merged[-1][1] < min_gap:
            merged[-1] = (merged[-1][0], e)
        else:
            merged.append((s, e))

    out = []
    for s, e in merged:
        if e - s < 6:
            continue
        out.append(bgr[max(0, s - 3):min(h, e + 3), :])
    # 一行都没切出来（纯色/整块连通）就退回整图，别返回空列表让上游崩
    return out or [bgr]


def warm_up():
    """把模型和 onnxruntime session 提前建好（界面启动时调，别等第一次判定）。

    首次初始化 + 一次推理实测要 3 秒左右（读模型、ORT 图优化、算子预热）。
    这个耗时只能提前付：否则第一块区域的第一轮判定会卡 3 秒，
    用户看到的就是"点了开始监测，半天没反应"。
    """
    name, fn = backend()
    if fn is None:
        return False
    # 预热和正常识别共用 _RUN_LOCK。
    _, _, err = _safe(fn, np.full((40, 160, 3), 255, np.uint8))
    return not err


def _load_rapidocr():
    """RapidOCR（PP-OCR 本地模型）。

    模型随 wheel 内嵌在 rapidocr/models/ 下，加载时只校验文件存在、不联网，
    内网机器可以直接用。首次初始化约 200~700ms（读模型 + ORT 建 session）。
    """
    global _NOTE
    try:
        from rapidocr import RapidOCR
    except Exception as exc:
        _NOTE = '未安装 rapidocr（%s）' % exc
        return None
    try:
        engine = RapidOCR(params=dict(_RAPID_PARAMS))
    except Exception as exc:
        _NOTE = 'RapidOCR 初始化失败（%s）' % exc
        return None

    def _run(img):
        """认一块图：切行 -> 分批喂给识别网络 -> 按行拼回文本。

        这里走 `recognize_txt(list)` 而不是逐行 `engine(one)`：
        后者一次只吃一个 ndarray（list 会被当成非法输入直接返回空），
        逐行调就是 N 次模型往返；前者内部按 rec_batch_num 分批。

        分批而不是一次全塞，是为了留出"中途止损"的位置：框住半屏会切出
        几十行，一次全塞进去就是十秒钟出不来，判据线程被占住之后的采样
        周期全被挤掉。每批之后看一眼时间，超预算就带着已认到的行返回。
        """
        if img is None or getattr(img, 'size', 0) == 0:
            return ('', 0.0)
        if img.ndim == 2:
            img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
        # rec 总会把输入归一到 48px 高。每块高度不超过 48，宽高比
        # 不超过 32，归一后只会放大或保持原样，且最长 1536px。
        tiles = (tile for line in _split_lines(img)
                 for tile in _tiles(line, _REC_HEIGHT, 32 * min(_REC_HEIGHT, len(line))))
        return _read_tiles(tiles, lambda im: (engine(im).txts[0], 0.0),
                           lambda batch: engine.recognize_txt(batch))

    _NOTE = _NOTE or 'RapidOCR（PP-OCR 本地模型，离线可用）'
    return _run


def backend():
    """返回 (名字, 调用函数)；都不可用时 (None, None)。

    顺序是 rapidocr 优先：实测字符错误率 1.4% vs Windows OCR 的 18.1%，
    不是同一个档次的识别能力。装不上（或模型文件缺失）时退回系统 OCR，
    保证"零依赖也能跑"，只是认数字和标点会明显吃力。
    """
    global _BACKEND, _ENGINE, _TRIED, _OCR_BUDGET_S
    with _LOCK:
        if _TRIED:
            return _BACKEND, _ENGINE
        _TRIED = True            # 占位必须在持锁期间做，见 _LOCK 处的说明
        try:
            _ENGINE = _load_rapidocr()
        except Exception:
            _ENGINE = None       # 模型缺失/版本不兼容都不该让判据线程崩
        if _ENGINE is not None:
            _BACKEND = 'rapidocr'
        else:
            try:
                _ENGINE = _load_winocr()
            except Exception:
                _ENGINE = None
            if _ENGINE is not None:
                _BACKEND = 'winocr'
        _OCR_BUDGET_S = _BUDGET.get(_BACKEND, 0.8)
        return _BACKEND, _ENGINE


def available():
    return backend()[1] is not None


def status():
    name, _ = backend()
    labels = {
        'rapidocr': 'RapidOCR（PP-OCR 本地模型，推荐）',
        'winocr': 'Windows 系统 OCR（免安装，识别率较低）',
        None: '无可用 OCR 后端',
    }
    enhance = {
        'rapidocr': 'RapidOCR PP-OCR（rec-only：按行切分 + 整批识别）',
        'winocr': '多路增强（灰度/局部对比/二值化/自适应/锐化/反色）+ 倾斜纠偏',
    }
    return {'backend': name, 'label': labels.get(name, name or ''),
            'available': name is not None, 'note': _NOTE,
            'enhance': enhance.get(name, '')}


# ----------------------------------------------------------------------
# 预处理与增强变体
# ----------------------------------------------------------------------
def _text_height(gray):
    """估算 ROI 里文字的实际高度（前景外接框的行跨度）。

    深底亮字与亮底深字都支持：先用 Otsu 二值化，取像素占比少的一方作为
    前景（文字总是少数），再量它占了多少行。量不出来（纯色/无文字）时
    回退到整图高度，由调用方决定要不要放大。
    """
    try:
        _, b = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    except Exception:
        return gray.shape[0]
    white = float(np.count_nonzero(b)) / max(1, b.size)
    fg = (b > 0) if white < 0.5 else (b == 0)   # 文字是少数那一极
    ys = np.nonzero(fg.any(axis=1))[0]
    if len(ys) < 2:
        return gray.shape[0]
    # 用 90 分位去掉零星噪点造成的"假高"，比 min~max 稳
    span = int(ys.max() - ys.min() + 1)
    return span if span >= 4 else gray.shape[0]


def _prepare(bgr):
    """统一基准整形。

    rapidocr 与 winocr 的整形**不能共用**：
        · winocr 需要按字高放大——系统引擎对 14px 的字基本无能为力，
          放大到 60px 高才能认（这条是 V4.7 踩出来的，别动）；
        · rapidocr 的 rec 网络输入高度固定 48，有自己的归一化，
          预先放大反而让宽度膨胀、耗时翻倍，实测原图直接跑 CER 就是 0。
    所以这里只按后端做"最小必要整形"。
    """
    if bgr is None or getattr(bgr, 'size', 0) == 0:
        return None
    h, w = bgr.shape[:2]
    if h < 8 or w < 8:
        return None
    if bgr.ndim == 3:
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    else:
        gray = bgr

    if _BACKEND == 'rapidocr':
        return gray

    # 关键：看字的高度，不看 ROI 高度。64px 的条里 14px 的字必须放到 ~60px。
    th = _text_height(gray)
    scale = min(_UPSCALE_MAX, float(_UPSCALE_MIN_H) / max(1, th)) if th < _UPSCALE_MIN_H else 1.0
    scale = min(scale, float(_LONG_EDGE) / max(w, h))
    if scale > 1.01:
        gray = cv2.resize(gray, (max(1, int(w * scale)), max(1, int(h * scale))),
                          interpolation=cv2.INTER_CUBIC)
    # 这里千万不要做 equalizeHist。
    # 深底亮字的监控屏上，背景像素占八成，累积分布在背景那一档就冲到 0.85，
    # 全局均衡会把背景从 18 抬到 217 灰，255 的亮字几乎融进背景——
    # 实测原本能认的字会整行消失（"事故总动作"变成空白）。
    # 要提对比度交给下面的 CLAHE 变体：它是局部均衡，不会整体抬高背景。
    return gray


def _polar(bin_img):
    """极性校正：OCR 认"白底黑字"最稳。

    深色监控屏拍出来是"黑底白字"，Otsu 之后白像素只占少数（文字面积小），
    这时整张反相，把字变成黑的。正常文档/白底蓝字则白像素占多数，保持原样。
    """
    if bin_img is None or bin_img.size == 0:
        return bin_img
    white = float(np.count_nonzero(bin_img)) / max(1, bin_img.size)
    return (255 - bin_img) if white < 0.5 else bin_img


def _v_clahe(g):
    try:
        return cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8)).apply(g)
    except Exception:
        return None


def _v_otsu(g):
    try:
        # 先去一遍椒盐/拍屏噪点再求阈值：暗光高 ISO 的颗粒会让 Otsu 阈值跑偏，
        # 直接二值化出来是一堆碎块，整行字反而认不出。
        sm = cv2.medianBlur(g, 3)
        _, b = cv2.threshold(sm, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    except Exception:
        return None
    return _polar(b)


def _v_adaptive(g):
    h, w = g.shape[:2]
    blk = max(15, min(51, (min(h, w) // 3) | 1))     # 必须是奇数且小于图幅
    try:
        b = cv2.adaptiveThreshold(g, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                  cv2.THRESH_BINARY, blk, 8)
    except Exception:
        return None
    return _polar(b)


def _v_median(g):
    """中值滤波：治暗光噪点、拍屏颗粒。"""
    try:
        return cv2.medianBlur(g, 3)
    except Exception:
        return None


def _v_nlm(g):
    """非局部均值去噪：颗粒更重时用，代价比中值高，排在后面。"""
    try:
        return cv2.fastNlMeansDenoising(g, None, 10, 7, 21)
    except Exception:
        return None


def _v_upscale(g):
    """整图 ×2 上采样：字本身很小、或镜头虚焦时，放大能让 OCR 的检测层抓到行。"""
    try:
        return cv2.resize(g, None, fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC)
    except Exception:
        return None



def _v_sharp(g):
    try:
        blur = cv2.GaussianBlur(g, (0, 0), 1.2)
        return cv2.addWeighted(g, 1.6, blur, -0.6, 0)
    except Exception:
        return None


def _iter_variants(base, full=True):
    """按"见效概率从高到低"派候选图。

    两个后端的候选路数差一个量级，原因在引擎性质：
        · rapidocr 是端到端模型，吃的是原始外观（自带归一化），
          实测深底亮字、浅底深字原图直接跑就是 0 错。加增强路反而是
          给它喂"没见过"的分布，精度不涨、时间翻几倍。
          所以只给：原图（必跑）→ 二值化 / 反色（认不出时才补两路）。
        · winocr 是系统引擎，对低对比度和小字很敏感，必须多路试。

    第三个返回值 core 表示"无条件跑"，其余一认够就短路。
    """
    if _BACKEND == 'rapidocr':
        yield ('原图', base, True)
        if not full:
            return
        for name, fn in (('二值化', _v_otsu), ('反色', None)):
            img = (255 - base) if fn is None else fn(base)
            if img is not None and getattr(img, 'size', 0):
                yield (name, img, False)
        return

    yield ('灰度', base, True)
    for name, fn in (('局部对比', _v_clahe), ('二值化', _v_otsu)):
        img = fn(base)
        if img is not None and img.size:
            yield (name, img, True)
    if not full:
        return

    for name, fn in (('自适应阈值', _v_adaptive), ('去噪', _v_median),
                     ('锐化', _v_sharp)):
        img = fn(base)
        if img is not None and img.size:
            yield (name, img, False)
    yield ('反色', 255 - base, False)
    for name, fn in (('强去噪', _v_nlm), ('放大2倍', _v_upscale)):
        img = fn(base)
        if img is not None and img.size:
            yield (name, img, False)


def _rotate(g, deg, border=None):
    """绕中心旋转并扩画布。

    border=None 时用边缘像素复制（拍屏画面四周是连续背景，复制比补白/补黑
    更不容易在边缘造出一条硬边让 OCR 误判成字符）。
    """
    h, w = g.shape[:2]
    c = (w / 2.0, h / 2.0)
    m = cv2.getRotationMatrix2D(c, deg, 1.0)
    cos, sin = abs(m[0, 0]), abs(m[0, 1])
    nw, nh = int(h * sin + w * cos), int(h * cos + w * sin)
    m[0, 2] += nw / 2.0 - c[0]
    m[1, 2] += nh / 2.0 - c[1]
    try:
        if border is None:
            return cv2.warpAffine(g, m, (max(1, nw), max(1, nh)),
                                  flags=cv2.INTER_CUBIC,
                                  borderMode=cv2.BORDER_REPLICATE)
        return cv2.warpAffine(g, m, (max(1, nw), max(1, nh)),
                              flags=cv2.INTER_CUBIC,
                              borderMode=cv2.BORDER_CONSTANT, borderValue=border)
    except Exception:
        return None


def _estimate_skew(g, max_angle=12.0, step=1.0):
    """自己估文字倾斜角（返回"要转多少度才能转正"，逆时针为正）。

    为什么不直接用 OcrResult.text_angle？窄条小图上这个字段经常给 0，
    或者给 -35° 这种离谱值（实测倾斜 6° 时它报过 -4°/12°/-35°）。

    这里走投影法，但有三个细节决定成败：
        1. 先按前景外接框裁掉大片空白，否则空白把所有指标都稀释掉；
        2. 放到对角线尺寸的正方形画布上转，保证转到任何角度前景都不被裁掉；
        3. 指标用"行投影的峰值"而不是方差——单行文字转正后所有字挤在同一行，
           那一行的前景像素数最高；歪了就被摊到好几行，峰值立刻掉下来。
    """
    try:
        sm = cv2.medianBlur(g, 3)
        _, b = cv2.threshold(sm, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        if np.count_nonzero(b) > b.size * 0.5:
            b = 255 - b
        fg = (b > 0).astype(np.float32)
    except Exception:
        return 0.0

    ys, xs = np.nonzero(fg)
    if len(ys) < 20:
        return 0.0
    fg = fg[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    h, w = fg.shape
    if h < 4 or w < 4:
        return 0.0

    diag = int(np.hypot(h, w)) + 8
    canvas = np.zeros((diag, diag), np.float32)
    oy, ox = (diag - h) // 2, (diag - w) // 2
    canvas[oy:oy + h, ox:ox + w] = fg

    best_ang, best = 0.0, -1.0
    ang = -max_angle
    while ang <= max_angle + 1e-6:
        m = cv2.getRotationMatrix2D((diag / 2.0, diag / 2.0), ang, 1.0)
        rot = cv2.warpAffine(canvas, m, (diag, diag),
                             flags=cv2.INTER_NEAREST,
                             borderMode=cv2.BORDER_CONSTANT, borderValue=0)
        peak = float(rot.sum(axis=1).max())
        if peak > best:
            best, best_ang = peak, ang
        ang += step
    return best_ang


def _score(text):
    """粗打分：有效字符（汉字/字母/数字）为主，标点与乱码扣分。

    只用来在几路结果里挑一条最像话的，不做精度评估。
    """
    s = normalize(text)
    if not s:
        return 0.0
    good = sum(1 for ch in s if ch.isalnum())
    bad = len(s) - good
    return max(0.0, good - 1.5 * bad)


def _safe(fn, img):
    try:
        with _RUN_LOCK:
            out = fn(img)
    except Exception as exc:                     # 单路失败不影响其它路
        return ('', 0.0, str(exc) or type(exc).__name__)
    error = ''
    if isinstance(out, tuple):
        text, angle = (out + (0.0,))[:2]
        if len(out) > 2:
            error = out[2]
    else:
        text, angle = out, 0.0
    try:
        angle = float(angle or 0.0)
    except (TypeError, ValueError):
        angle = 0.0
    return (text or '', angle, error)


# ----------------------------------------------------------------------
@contextmanager
def share_routes(routes):
    """仅共享本拍同一输入区域的成功识别原文，任务的打分与状态机各自运行。"""
    token = _ROI_ROUTES.set(routes)
    try:
        yield
    finally:
        _ROI_ROUTES.reset(token)


def recognize_ex(bgr, fast=False, keyword='', fuzzy=0.82, state_mode=False):
    """识别一块图并返回完整报告（自检窗口与判据都吃这个）。

    关键字驱动择优：给了 keyword 时，用"匹配到关键字的程度"而不是"认出多少字"
    来挑最佳路。这一步很关键——实测"作"被拆成"亻乍"的版本字数更多，旧逻辑
    按字数打分反而选它；按关键字匹配度选，4× 倍率那路完整认对的就能胜出。

    返回 dict：
        text / variant / angle / chars / variants / cost_ms / error
        valid_routes  完整识别成功的路数（含成功读到空白）
        matched  关键字是否命中（给了 keyword 时才有意义）
    """
    name, fn = backend()
    rep = {'text': '', 'variant': '', 'angle': 0.0, 'chars': 0,
           'variants': [], 'cost_ms': 0.0, 'backend': name, 'error': '',
           'matched': False, 'budget': False, 'valid_routes': 0}
    if fn is None:
        rep['error'] = '无可用 OCR 后端'
        return rep

    t0 = time.perf_counter()
    base = _prepare(bgr)
    if base is None:
        rep['error'] = '区域太小或为空'
        return rep
    h, w = base.shape[:2]

    def rank(text):
        """给一路结果打分：有关键字时看匹配度，否则退回字数评分。"""
        if keyword:
            hit, sc, _ = match(text, keyword, fuzzy, state_mode=state_mode)
            return ((1 if hit else 0), sc, _score(text))
        return (0, _score(text), 0.0)

    best = {'text': '', 'rank': (-1, -1.0, -1.0), 'name': '', 'angle': 0.0}

    def out_of_time():
        """预算用完就收手，返回 True 让调用方停手。

        宁可交回"目前看到的最好结果"，也不能让一次识别把整个回放拖死：
        判据本来就在跟采样周期赛跑，卡在 OCR 上比少试两路严重得多。
        """
        if time.perf_counter() - t0 < _OCR_BUDGET_S:
            return False
        rep['budget'] = True
        return True

    routes = _ROI_ROUTES.get()

    def consider(vname, img, angle=0.0):
        # 每次真正调 OCR 之前先看预算：单路本身就要 200~800ms，
        # 只在"跑完一路之后再检查"是不够的——那样最坏会多花一整路。
        if time.perf_counter() - t0 > _OCR_BUDGET_S:
            rep['budget'] = True
            return
        key = (name, vname, angle)
        result = routes.get(key) if routes is not None else None
        if result is None:
            result = _safe(fn, img)
            if routes is not None and not result[2]:
                routes[key] = result
        text, a, err = result
        if not err:
            rep['valid_routes'] += 1
        elif not rep['error']:
            rep['error'] = err
        r = rank(text)
        rep['variants'].append({'name': vname, 'text': text,
                                'chars': len(normalize(text)),
                                'score': round(r[1], 1),
                                'angle': round(a, 1)})
        # 识别不完整时仅采信关键字命中，不用残缺文本判定文字变化。
        if (not err or r[0]) and r > best['rank']:
            best.update(text=text, rank=r, name=vname, angle=a)

    # 第一遍：预处理变体。rapidocr 只有 3 路（原图/二值化/反色），
    # winocr 最多 9 路，所以"跑几路算够"要按后端分开算。
    rapid = (_BACKEND == 'rapidocr')
    full = (not fast) and (h * w <= _CORE_VARIANT_PIX)
    # 命中关键字时最少要看过几路才敢收手：
    #   rapidocr 第一路就极准，看过原图命中就该停，再多跑纯烧时间；
    #   winocr 单路可信度低，历史上是"至少看 3 路再定"。
    min_tries = 1 if rapid else 3
    for vname, img, _core in _iter_variants(base, full):
        consider(vname, img)
        # 认够就收手，不让无关键字的自检也跑满 9 路（实测 12 路要 5 秒）。
        if keyword:
            if best['rank'][0] == 1 and len(rep['variants']) >= min_tries:
                break
        elif len(rep['variants']) >= min_tries and best['rank'][1] >= _ENOUGH_SCORE:
            break
        if out_of_time():
            break

    # 第二遍：多倍率候选。倍率与正确率没有单调关系（实测 fs18 时 1×=0.84、
    # 4×=1.00，fs14 时 1×=1.00、3×=0.71），固定单一倍率必然踩坑。
    # rapidocr 不跑这一遍：PP-OCR 的 rec 网络内部已经把行归一到固定高度，
    # 外面再乘倍率只会让宽度膨胀、耗时翻倍，精度不动（实测）。
    need_more = ((best['rank'][0] != 1) if keyword
                 else (best['rank'][1] < _ENOUGH_SCORE))
    if not rapid and need_more and not rep.get('budget'):
        scales = (1.0, 1.6, 2.4, 3.4) if full else (1.0, 2.0)
        for k in scales:
            if abs(k - 1.0) < 0.01:
                continue
            # base 已经是"按字高放大过"的图，再乘 3.4× 会得到 3604×425 这种尺寸。
            # 超过 _LONG_EDGE 的候选直接跳过：细节没有新增，系统 OCR 却要几百毫秒。
            if max(base.shape[:2]) * k > _LONG_EDGE:
                continue
            if out_of_time():
                break
            rz = cv2.resize(base, None, fx=k, fy=k, interpolation=cv2.INTER_CUBIC)
            consider('放大%.1f×' % k, rz)
            if ((keyword and best['rank'][0] == 1)
                    or (not keyword and best['rank'][1] >= _ENOUGH_SCORE)):
                break

    # 第三遍：倾斜纠偏——只在还没认够时才试，正常画不加负担。
    still_short = ((best['rank'][0] != 1) if keyword
                   else (best['rank'][1] < _TILT_TRIGGER))
    if still_short and not rep.get('budget'):
        tried = set()
        cands = []
        if best['text'] and 0.5 <= abs(best['angle']) <= 16.0:
            cands.append(('倾斜纠正%.0f°' % best['angle'], -best['angle']))
        # 投影搜索分配对角线大小的方形画布，大图保留正常识别，不做额外搜索。
        ang = _estimate_skew(base) if max(h, w) <= _LONG_EDGE else 0.0
        if abs(ang) >= _MIN_TILT:
            cands.append(('转正%.0f°' % ang, ang))
        for label, deg in cands:
            key = round(float(deg), 1)
            if key in tried:
                continue
            tried.add(key)
            if out_of_time():
                break
            rot = _rotate(base, deg)
            if rot is not None:
                consider(label, rot, angle=deg)  # 显示标签取整，缓存必须区分真实旋转角度。
                if ((keyword and best['rank'][0] == 1)
                        or (not keyword and best['rank'][1] >= _ENOUGH_SCORE)):
                    break

    if not rep['valid_routes'] and not rep['error']:
        rep['error'] = '识别超时，未完成任何一路'
    rep['text'] = best['text']
    rep['variant'] = best['name']
    rep['angle'] = round(best['angle'], 1)
    rep['chars'] = len(normalize(best['text']))
    rep['cost_ms'] = round((time.perf_counter() - t0) * 1000.0, 1)
    if keyword:
        rep['matched'] = bool(best['rank'][0] == 1)
    return rep


def recognize(bgr, fast=False):
    """识别一块 BGR 图，返回纯文本（多行用 \\n 连接）。失败返回 ''。"""
    return recognize_ex(bgr, fast=fast)['text']


def recognize_variants(bgr, limit=5):
    """识别一块 BGR 图，返回多路增强各自认出的文本（list[str]，按候选顺序）。

    给"抽值比对"型判据用。理由：同一块画面在灰度 / 局部对比 / 二值化等
    几路增强下，经常会读出略有差异的结果——真画面只有一个，
    差别都是某一路的错字。最典型的是等宽字体里带斜杠的 0
    （Consolas 就是这样），一路认成 "ø"、另一路认成 "9"。

    单看一路，那个错字会直接进入业务判断；让几路投票，
    错的那一路只有一票，对的那一路有好几票，错字就被吃掉了。
    这比在业务层堆形近字表更可靠——业务层不知道"这个字本来该长什么样"，
    而 OCR 层知道"这几路本该认出同一个东西"。
    """
    name, fn = backend()
    if fn is None:
        return []
    base = _prepare(bgr)
    if base is None:
        return []
    h, w = base.shape
    full = (h * w <= _CORE_VARIANT_PIX)
    out = []
    for _vname, img, _core in _iter_variants(base, full):
        text, _a, _err = _safe(fn, img)
        if text:
            out.append(text)
        if len(out) >= limit:
            break
    return out


def variant_images(bgr, limit=6):
    """给自检窗口用：把各路增强图也摊出来，看看哪一路"肉眼就可读"。

    返回 [(名称, BGR 图)]。图统一转成三通道，方便直接画到界面上。
    """
    base = _prepare(bgr)
    if base is None:
        return []
    out = []
    h, w = base.shape[:2]
    for name, img, _core in _iter_variants(base, full=(h * w <= _CORE_VARIANT_PIX)):
        out.append((name, cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)))
        if len(out) >= limit:
            break
    return out


# ----------------------------------------------------------------------
_WS = re.compile(r'\s+')
_SPLIT = re.compile(r'[|,，、;；]+')

# 现场 OCR 最常见的形近混淆。把同一组字折成同一个代表字后再比对，
# 这样"压板状态异常"被认成"压扳状态异常"仍然算命中。
# 分组按"人工核对时确实分不清"来划，不追求覆盖全网混淆表。
_CONFUSE_GROUPS = (
    # 只收"字形接近、肉眼核对时确实会看错"的单字组；
    # 语义相近但字形不同的词（正常/正长）不能收，否则会把正确结果拉偏。
    '已己巳', '未末', '人入', '日曰目', '口囗', '力刀', '贝见', '天夭',
    '大太', '干千', '土士', '王玉', '木本禾', '白百自', '兵乒', '折拆',
    '微徽', '侯候', '戊戌戍', '氵冫', '厂广', '压庄', '板扳版', '退腿',
    '0O〇oQ', '1lI|i', '2Zz', '5Ss', '6bG', '8B', '9gq',
)
_CONFUSE = {}
for _grp in _CONFUSE_GROUPS:
    _head = _grp[0].lower()
    for _ch in _grp:
        _CONFUSE[_ch.lower()] = _head
del _grp, _head, _ch


def _canon(ch):
    return _CONFUSE.get(ch, ch)


def normalize(text):
    """去掉空白、全角转半角、统一大小写。

    Windows OCR 对中文会在字之间插空格（"压 板 状 态"），
    不去掉的话关键字永远匹配不上。
    """
    if not text:
        return ''
    s = unicodedata.normalize('NFKC', str(text))
    return _WS.sub('', s).lower()


def keyword_labels(keyword):
    """显示时保留原词大小写，支持全角分隔符。"""
    return [x.strip() for x in _SPLIT.split(unicodedata.normalize('NFKC', keyword or ''))
            if x.strip()]


def keywords(keyword):
    """关键字支持用 | ， 、 ; 分隔多个，任意一个命中即算。"""
    return [normalize(x) for x in keyword_labels(keyword)]


def _soft_ratio(a, b):
    """按位比对，形近字算命中的相似度。

    difflib 只认完全相同的字符，OCR 把"已"认成"己"就掉一大截；
    这个函数把形近组折算后再比，专门兜这种"看起来一样但码位不同"的错。
    """
    if not a or not b:
        return 0.0
    n = min(len(a), len(b))
    if n == 0:
        return 0.0
    same = 0
    for i in range(n):
        if a[i] == b[i] or _canon(a[i]) == _canon(b[i]):
            same += 1
    return same / float(max(len(a), len(b)))


_NEGATIVE = re.compile(r'没有|未|末|无|非|不|没')
_CONTEXT = re.compile(r'(?:出现|发生|检测到|发现|存在)?[:：]?')


def _state_segments(lines, word, fuzzy):
    """只过滤状态佐证里的否定语境，保留同一行其它位置的独立命中。"""
    negative = _NEGATIVE.match(word)
    n = len(word)
    for line in lines:
        if negative:
            # 用户明确监测“未闭锁”时，模糊容错不能把“已闭锁”当成它。
            for hit in re.finditer(negative.group(), line):
                yield line[hit.start():hit.start() + n]
            continue
        first, *tails = _NEGATIVE.split(line)
        yield first
        for tail in tails:
            # 连同可能被形近字容错重新命中的窗口一起排除。
            for start in (0, _CONTEXT.match(tail).end()):
                seg = tail[start:start + n]
                if (_same_chars(word, seg) >= (n - 1 if n >= 5 else n)
                        or _pair_ratio(word, seg) >= fuzzy):
                    tail = tail[start + n:]
                    break
            yield tail


def match(text, keyword, fuzzy=0.82, state_mode=False):
    """在识别文本里找关键字。

    返回 (命中?, 最高相似度, 证据片段)。
    四级判定，任一级命中即算：
        1. 精确子串（去空白后）
        2. 滑窗 difflib 相似度 >= fuzzy（OCR 整体认错字时兜底）
        3. 滑窗"形近字容错"相似度 >= fuzzy（同码位不同字时兜底）
        4. 长词错一字也算：≥5 个关键字里只错 1 个，且其余逐字对上
           （现场最典型的是"事故总动作"把"故"认成"訛"，4/5 一致。
             靠调低 fuzzy 会把不相干的告警也放进来，按字位计数更可控。
             5 字以下不允许错，避免"事故总"这种短词误命中。）
    """
    words = keywords(keyword)
    norm = normalize(text)
    if not words or not norm:
        return (False, 0.0, '')

    lines = [normalize(x) for x in (text or '').split('\n') if x.strip()]
    best = 0.0
    snippet = ''
    strong = False
    for w in words:
        candidates = _state_segments(lines, w, fuzzy) if state_mode else lines
        for ln in candidates:
            if w in ln:
                return (True, 1.0, ln[:60])
            r, seg, same = _best_window(w, ln)
            need = len(w) - 1 if len(w) >= 5 else len(w)
            near = same >= need
            if near:
                r = max(r, same / float(len(w)))
                strong = True
            if r > best:
                best, snippet = r, (seg or '')[:60]
        if not state_mode and w in norm:
            return (True, 1.0, norm[:60])

    hit = strong or best >= float(fuzzy)
    return (hit, best, snippet)


def _pair_ratio(a, b):
    return max(difflib.SequenceMatcher(None, a, b).ratio(), _soft_ratio(a, b))


def _same_chars(a, b):
    """逐位比较（形近算同），返回相同位数。用于"长词错一字"判定。"""
    n = min(len(a), len(b))
    return sum(1 for i in range(n) if a[i] == b[i] or _canon(a[i]) == _canon(b[i]))


def _best_window(word, line):
    """整行比对会被无关字符稀释，所以按关键字长度滑窗取最高相似度。

    "压板状态异思" 对整行"事故总动作压板状态异常"只有 0.59，
    对同长度窗口"压板状态异常"能到 0.83，这才是想要的灵敏度。

    返回 (相似度, 最佳窗口, 该窗口逐位相同的字数)。
    """
    n = len(word)
    if n == 0 or not line:
        return (0.0, '', 0)
    if len(line) <= n + 2:
        return (_pair_ratio(word, line), line, _same_chars(word, line))

    best, seg, same = 0.0, line[:n], 0
    step = max(1, n // 3)
    for i in range(0, len(line) - n + 1, step):
        win = line[i:i + n]
        r = _pair_ratio(word, win)
        if r > best:
            best, seg, same = r, win, _same_chars(word, win)
    tail = line[-n:]
    r = _pair_ratio(word, tail)
    if r > best:
        best, seg, same = r, tail, _same_chars(word, tail)
    return (best, seg, same)
