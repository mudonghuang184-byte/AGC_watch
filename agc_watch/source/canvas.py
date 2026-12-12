# -*- coding: utf-8 -*-
"""桌面区域采集的坐标工具：区域规整 + 按比例裁块。

口径（V9 定稿，改之前先把这段读完）
------------------------------------
桌面上框出来的每一块区域，**就是一个监测任务**。所以：

* 采集帧就是**整屏原帧**，不拼、不缩、不裁。几块区域只是"要看哪几块"的说明，
  不是一张新图。这样每块区域的判定都在整屏原帧上按它自己的坐标裁，
  拿到的像素和"单独裁这一块"完全一致（crop_rect 是纯切片），OCR 与帧差
  吃的仍是原始分辨率；
* 任务框的 rect 就是这块区域**在整屏上的 0~1 坐标**，和区域 rect 同值。
  界面上按区域分屏显示，每块小窗自己裁自己那块——软件里只出现框选的画面，
  别的软件不进画面；
* 坐标系只有一套（整屏比例）。换分辨率、换显示器都不失效，这是老版本就
  定下来的；好处是"整屏 ↔ 多块区域"互切时任务框依然指着同一块屏幕像素，
  不会像拼画布那样整体重排、把旧任务框指到别处去。

历史包袱：V8 及以前是"几块区域自上而下拼成一张画布"（compose），
任务框是画布坐标。拼画布有三个毛病：① 窄块右侧要补底色，那圈底色是
永远不变的死像素；② 改区域数量会整体重排，旧任务框全部失效；③ 软件里
显示的是一张拼接图，用户在画面上还得再框一次，和"桌面框选即任务"的
直觉相反。V9 把 compose 去掉了，只留迁移用的 region_boxes()。
"""

BG = (18, 18, 20)          # 占位色（界面深色底），仅迁移/占位时用


def clean_rect(rect):
    """把一块区域规整成 [x, y, w, h]（0~1），非法输入返回 None。"""
    try:
        x, y, w, h = [float(v) for v in (rect or [])]
    except (TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None
    x = min(max(x, 0.0), 1.0)
    y = min(max(y, 0.0), 1.0)
    w = min(w, 1.0 - x)
    h = min(h, 1.0 - y)
    if w <= 1e-4 or h <= 1e-4:
        return None
    return [round(x, 4), round(y, 4), round(w, 4), round(h, 4)]


def clean_regions(regions):
    """区域列表可以是 [dict(id/rect)] 也可以是 [[x,y,w,h]]，统一成 rect 列表。"""
    out = []
    for r in (regions or []):
        rect = (r or {}).get('rect') if isinstance(r, dict) else r
        c = clean_rect(rect)
        if c:
            out.append(c)
    return out


def crop_rect(frame, rect):
    """按 0~1 比例裁一块（越界自动收边），返回副本。"""
    h, w = frame.shape[:2]
    x = int(round(rect[0] * w))
    y = int(round(rect[1] * h))
    cw = max(1, int(round(rect[2] * w)))
    ch = max(1, int(round(rect[3] * h)))
    x = max(0, min(x, w - 1))
    y = max(0, min(y, h - 1))
    return frame[y:y + min(ch, h - y), x:x + min(cw, w - x)].copy()


def region_boxes(regions):
    """**仅供配置迁移使用**：算出旧版"拼接画布"上每块区域的 0~1 位置。

    V5~V8 的任务框是画布坐标（画布宽取最宽那块、高取各块之和、逐块自上贴），
    升到 V9 要把它们换回整屏坐标，就得先按老口径把画布重算一遍。
    运行期不再调用它——运行期用的是每块区域自己的整屏 rect。
    """
    rects = clean_regions(regions)
    if not rects:
        return []
    wsum = max(r[2] for r in rects)
    hsum = sum(r[3] for r in rects)
    if wsum <= 0 or hsum <= 0:
        return []
    boxes, y = [], 0.0
    for r in rects:
        boxes.append([0.0, round(y / hsum, 4), round(r[2] / wsum, 4),
                      round(r[3] / hsum, 4)])
        y += r[3]
    return boxes


def box_to_screen(rect, box, region):
    """把"画布坐标的框"换算成"整屏坐标的框"（迁移专用）。

    box 是这块区域的画布位置，region 是它在整屏上的位置。框若跨到相邻块，
    就按它中心点所在的那块算，并收在这块内部——跨块的框在旧版里本来就
    只能看到上半截，按中心点归属是最不容易看错的解释。
    """
    rx, ry, rw, rh = region
    bx, by, bw, bh = box
    if bw <= 0 or bh <= 0:
        return list(region)
    cx = rect[0] + rect[2] / 2.0
    cy = rect[1] + rect[3] / 2.0
    lx = (rect[0] - bx) / bw
    ly = (rect[1] - by) / bh
    lw = rect[2] / bw
    lh = rect[3] / bh
    lx = min(max(lx, 0.0), 1.0)
    ly = min(max(ly, 0.0), 1.0)
    lw = min(lw, 1.0 - lx)
    lh = min(lh, 1.0 - ly)
    out = [rx + lx * rw, ry + ly * rh, lw * rw, lh * rh]
    return clean_rect(out) or list(region)
