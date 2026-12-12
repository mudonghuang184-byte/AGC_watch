# -*- coding: utf-8 -*-
"""功能测试台：不接摄像头也能当场验证三类判据到底有没有在工作。

为什么单独开一个窗口：
主界面的判据依赖真实采集来源（USB 摄像头 / 桌面截屏 / RTSP）。现场没有 AGC
画面、或者还没装好摄像头时，想验证"卡死会不会报、压板退出会不会报、告警文字
会不会弹窗"，就只能干等。这个窗口自带一块程序生成的模拟 AGC 画面——时钟每秒
跳、两个压板可切投入/退出、告警条可弹出文字——于是三类判据都能被人为造出故障，
并且当场看到状态、说明文字与报警链路。

三种画面来源：
    内置模拟画面   程序生成，配三个故障开关，随手就能造出卡死/退出/告警
    桌面画面       截当前桌面，把真的 AGC 客户端截进来测
    主窗口画面     直接复用主界面正在采集的帧（主界面需在运行）

它不会写正式日志、不占用正式采集通道：自带独立的 Monitor 实例与独立采样定时器，
窗口一关就全部停掉，不影响主界面正在跑的监测。
"""

import copy
import os
import threading
import time

import cv2
import numpy as np
from PySide6.QtCore import QRectF, Qt, QTimer, QThread, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox,
                               QComboBox, QDialog, QGroupBox, QGridLayout,
                               QHBoxLayout, QHeaderView, QLabel, QMessageBox,
                               QPushButton, QSplitter, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from ..config import KIND_FREEZE, KIND_STAMP, KIND_STATE, KIND_TEXT, make_task
from ..runner import Monitor
from ..vision import ocr as ocr_mod
from ..vision import refcmp
from . import KIND_COLORS, KIND_LABELS, LEVEL_STYLE, QSS, state_style
from .preview import PreviewWidget

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TPLDIR = os.path.join(ROOT, 'templates')

# ----------------------------------------------------------------------
# 模拟画布：坐标写死成 1280×720 的逻辑分辨率，再归一化给判据用。
# 区域位置和画面元素一一对齐，所以"内置演示任务"开箱就能出结果。
# ----------------------------------------------------------------------
PW, PH = 1280, 720

RECT_CLOCK = (48, 96, 382, 100)
RECT_COUNT = (470, 96, 350, 100)
RECT_AGC = (870, 96, 170, 110)
RECT_REMOTE = (1056, 96, 170, 110)
RECT_ALARM = (48, 600, 1184, 90)
# 调度指令下发时间：指令时间判据的靶子。
# 它和时钟一样每秒变，但含义不同——时钟是"界面在动"，它是"业务指令在发"，
# 后者才是现场真正关心的"指令进没进来"。
RECT_STAMP = (48, 226, 382, 96)

_STATE_BG = {False: '#D24B4A', None: '#C99A2E', True: '#2E9E5B'}


def _norm(px):
    x, y, w, h = px
    return [round(x / float(PW), 4), round(y / float(PH), 4),
            round(w / float(PW), 4), round(h / float(PH), 4)]


def qimage_to_bgr(img):
    """QImage -> OpenCV BGR。PySide6 的 bits() 是 memoryview，直接 frombuffer。"""
    if img is None or img.isNull():
        return None
    img = img.convertToFormat(QImage.Format_RGB888)
    w, h = img.width(), img.height()
    stride = img.bytesPerLine()
    arr = np.frombuffer(img.bits(), dtype=np.uint8)
    if arr.size < stride * h:
        return None
    arr = arr.reshape(h, stride)[:, :w * 3].reshape(h, w, 3)
    return cv2.cvtColor(arr, cv2.COLOR_RGB2BGR).copy()


def bgr_to_qimage(bgr):
    """OpenCV BGR -> QImage（复制一份，避免 numpy 缓冲被回收后变成花屏）。"""
    if bgr is None or getattr(bgr, 'size', 0) == 0:
        return QImage()
    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
    h, w, ch = rgb.shape
    return QImage(rgb.data, w, h, ch * w, QImage.Format_RGB888).copy()


class JudgeWorker(QThread):
    """测试台的判据工作线程——把最耗时的 monitor.step() 挪出 UI 线程。

    为什么必须挪走：测试台默认采样 2 秒，但一旦勾了文字 / 指令时间判据，
    单帧 OCR 实测可达 0.5~6.4 秒。旧版在 QTimer 回调里同步跑判据，
    这段时间 Qt 主线程完全被占住：画面不刷新、按钮点不动、窗口拖不动，
    看着就像"软件卡死、画面卡住"——其实是判据在算，不是采集降了分辨率。

    线程模型与主界面 MonitorWorker 一致：
        UI 线程只取帧、绘制、投递任务；本线程跑判据，完成发信号回 UI 线程填表。
    任务队列只保留最新一帧：判据慢时宁可少判几次，也不堆积积压。
    """

    done = Signal(dict, float, float)      # res, cost_ms, 采样时刻

    def __init__(self, parent=None, lock=None):
        super(JudgeWorker, self).__init__(parent)
        self._running = False
        self._lock = threading.Lock()
        self._monitor = None
        self._job = None                   # (frame, now)
        # 正在算的那一帧：_job 已被取走但还没算完。少了这个标记，
        # busy() 会在"取走任务"的瞬间就骗人说空闲了。
        self._active = False
        # 手动"检测一次"在 UI 线程同步跑同一个 Monitor，两边必须串行，
        # 否则冻结状态机 / 去抖计数会被两个线程同时改。
        self._step_lock = lock or threading.Lock()

    def set_monitor(self, monitor):
        with self._lock:
            self._monitor = monitor

    def submit(self, frame, now):
        """投递一帧；上一帧还没判完就替换它，避免慢判据把队列堆爆。"""
        with self._lock:
            if not self._running:
                return False
            self._job = (frame, float(now))
            return True

    def busy(self):
        with self._lock:
            return self._job is not None or self._active

    def idle(self):
        """手上彻底没活：既没有待判的帧，也没有正在判的那一帧。

        自动化测试要用它来"等这一帧判完再断言"。只判 _job 是不够的——
        线程取走任务的瞬间 _job 就变 None 了，但判据还在跑。
        """
        with self._lock:
            return self._job is None and not self._active

    def stop(self):
        self._running = False
        with self._lock:
            self._job = None

    def run(self):
        self._running = True
        while self._running:
            with self._lock:
                job = self._job
                self._job = None
                monitor = self._monitor
            if job is None or monitor is None:
                self.msleep(20)
                continue
            frame, now = job
            with self._lock:
                self._active = True
            t0 = time.perf_counter()
            try:
                with self._step_lock:
                    res = monitor.step(frame, now)
            except Exception as exc:
                # 线程内异常必须带回来，否则界面只会"没反应"，无从排查
                res = {'tasks': {}, 'events': [{
                    'time': time.strftime('%H:%M:%S'), 'ts': now,
                    'level': '警告', 'task': '判据线程', 'text': '判据执行异常：%s' % exc,
                    'shot': '', 'kind': 'device'}]}
            cost = (time.perf_counter() - t0) * 1000.0
            with self._lock:
                self._active = False
            self.done.emit(res, cost, now)


class OcrProbeDialog(QDialog):
    """文字判据自检：把这块区域实际认出的字摊开看。

    "文字判据没反应"只有两种可能——区域没框到字，或者认出来的字对不上关键字。
    这个窗口把裁剪图、OCR 原文、每个关键字的相似度一次列出来，当场能分清是哪一种。
    V4.7 起再把"多路增强"的每一路结果也列出来：如果某一路认出来了而整体没认出来，
    说明是预处理路线的问题，可以直接看出来该往哪个方向调（框大一点/避开反光）。
    """

    def __init__(self, crop, text, matches, keyword, fuzzy, status, where,
                 mode='ocr', parent=None, report=None, stamp_info=''):
        super(OcrProbeDialog, self).__init__(parent)
        self.setWindowTitle('文字识别自检 · %s' % where)
        self.setStyleSheet(QSS)
        self.setMinimumWidth(560)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 10)
        lay.setSpacing(8)

        h, w = crop.shape[:2]
        lbl_img = QLabel()
        lbl_img.setAlignment(Qt.AlignCenter)
        lbl_img.setStyleSheet('background:#14161A;border-radius:6px;')
        qimg = bgr_to_qimage(crop)
        if not qimg.isNull():
            if qimg.width() > 510:
                qimg = qimg.scaledToWidth(510, Qt.SmoothTransformation)
            if qimg.height() > 240:
                qimg = qimg.scaledToHeight(240, Qt.SmoothTransformation)
            lbl_img.setPixmap(QPixmap.fromImage(qimg))
        lay.addWidget(lbl_img)

        rep = report or {}
        cost = ('　耗时 %.0f ms' % rep['cost_ms']) if rep.get('cost_ms') else ''
        meta = QLabel('区域：%s　%d × %d 像素　｜　引擎：%s%s'
                      % (where, w, h, status.get('label') or '不可用', cost))
        meta.setObjectName('hint')
        meta.setWordWrap(True)
        lay.addWidget(meta)

        head = QLabel('识别原文')
        head.setStyleSheet('font-weight:600;color:#1F2430;')
        lay.addWidget(head)
        body = QLabel(text.strip() if text.strip() else '（这一块没有识别出任何文字）')
        body.setWordWrap(True)
        body.setTextInteractionFlags(Qt.TextSelectableByMouse)
        body.setStyleSheet('background:#F7F8FA;border:1px solid #E6E8EC;'
                           'border-radius:6px;padding:8px;color:#1F2430;')
        lay.addWidget(body)

        # 指令时间判据：把"抽到的值"摊开。判据不工作时，
        # 绝大多数情况是这一栏没抽到值（区域没框到时间、字太小、画面太糊）。
        if stamp_info:
            head_s = QLabel('抽出的业务值')
            head_s.setStyleSheet('font-weight:600;color:#1F2430;')
            lay.addWidget(head_s)
            body_s = QLabel(stamp_info)
            body_s.setWordWrap(True)
            body_s.setTextInteractionFlags(Qt.TextSelectableByMouse)
            body_s.setStyleSheet('background:#F7F8FA;border:1px solid #E6E8EC;'
                                 'border-radius:6px;padding:8px;color:#1F2430;')
            lay.addWidget(body_s)

        # 多路增强：哪一路认出了什么，一眼看到"换个预处理就认得出来"
        rows = list(rep.get('variants') or [])
        if rows:
            used = rep.get('variant') or ''
            head0 = QLabel('多路增强（共 %d 路，采用「%s」）' % (len(rows), used or '—'))
            head0.setStyleSheet('font-weight:600;color:#1F2430;')
            lay.addWidget(head0)
            tbl = QTableWidget(len(rows), 3)
            tbl.setHorizontalHeaderLabels(['增强路', '字数', '识别到的内容'])
            tbl.verticalHeader().setVisible(False)
            tbl.setEditTriggers(QAbstractItemView.NoEditTriggers)
            tbl.setSelectionMode(QAbstractItemView.NoSelection)
            tbl.setWordWrap(False)
            tbl.setAlternatingRowColors(False)
            hh = tbl.horizontalHeader()
            hh.setSectionResizeMode(0, QHeaderView.ResizeToContents)
            hh.setSectionResizeMode(1, QHeaderView.ResizeToContents)
            hh.setSectionResizeMode(2, QHeaderView.Stretch)
            tbl.setFixedHeight(min(300, 30 + 26 * len(rows)))
            for i, item in enumerate(rows):
                c0 = QTableWidgetItem(item.get('name') or '')
                txt = (item.get('text') or '').replace('\n', ' / ').strip()
                c1 = QTableWidgetItem(str(item.get('chars') or 0))
                c2 = QTableWidgetItem(txt or '（无）')
                c2.setToolTip(item.get('text') or '')
                if (item.get('name') or '') == used:
                    for c in (c0, c1, c2):
                        c.setBackground(QColor('#EAF6EF'))
                tbl.setItem(i, 0, c0)
                tbl.setItem(i, 1, c1)
                tbl.setItem(i, 2, c2)
            lay.addWidget(tbl)

        head2 = QLabel('关键字比对（阈值 %.2f）' % fuzzy)
        head2.setStyleSheet('font-weight:600;color:#1F2430;')
        lay.addWidget(head2)
        if matches:
            for kw, hit, score, seg in matches:
                line = QLabel('「%s」　相似度 %.2f　%s%s'
                              % (kw, score, '命中' if hit else '未命中',
                                 ('　证据：%s' % seg[:30]) if seg else ''))
                line.setStyleSheet('color:%s;' % ('#1B6E3C' if hit else '#8A5A00'))
                line.setWordWrap(True)
                lay.addWidget(line)
        else:
            empty = QLabel('这个任务没有填关键字，所以文字判据不会报。'
                           '到任务配置里填上要盯的字（多个用 | 分隔）。')
            empty.setWordWrap(True)
            empty.setStyleSheet('color:#A32D2D;')
            lay.addWidget(empty)

        tips = []
        if mode == 'template':
            tips.append('注意：这个任务现在是"模板比对"模式，正式判定走的是图像比对，'
                        '不跑 OCR；上面这次是临时对同一块区域跑一次 OCR，仅供对照。')
        if not (text or '').strip():
            tips.append('每一路都没认出字，通常是三个原因：框太小或没框到字、'
                        '拍屏严重反光/过曝、字体是手写或艺术字。先把框放宽到能包住整行再看。')
        if rows and rep.get('chars'):
            best_row = max(rows, key=lambda x: x.get('chars') or 0)
            if best_row.get('chars') and not rows[0].get('chars'):
                tips.append('第一路（原图灰度）一个字都没认出来，靠「%s」才认出内容——'
                            '说明这块画面本身偏暗/发灰/反光，正式判定会自动用多路增强，'
                            '不必改配置。' % (best_row.get('name') or ''))
        tips.append('Windows 自带 OCR 是印刷体引擎：黑体/宋体/楷体很稳；'
                    '手写、连笔、艺术字仍会明显掉准确率，这类区域请改用"模板比对"。')
        if tips:
            tip = QLabel('\n'.join(tips))
            tip.setObjectName('hint')
            tip.setWordWrap(True)
            lay.addWidget(tip)

        row = QHBoxLayout()
        btn_copy = QPushButton('复制原文')
        btn_copy.setObjectName('flat')
        btn_copy.clicked.connect(
            lambda: QApplication.clipboard().setText(text or ''))
        row.addWidget(btn_copy)
        row.addStretch(1)
        btn = QPushButton('知道了')
        btn.setObjectName('primary')
        btn.clicked.connect(self.accept)
        row.addWidget(btn)
        lay.addLayout(row)

        # 多路表格一行一档，窗口得跟着长，不然提示语被挤到框外面看不见
        rows_n = len(rows) if rows else 0
        self.resize(600, min(780, 420 + 26 * rows_n))



class DemoPattern(object):
    """程序生成的"仿 AGC 界面"。

    三个开关就是三种故障：冻结画面、压板退出、弹出告警文字。冻结时整帧直接
    复用上一次的画面——这是卡死最真实的样子（连告警条都停在同一帧）。
    """

    def __init__(self):
        self.frozen = False
        self.tripped = False
        self.alarm = False
        # 状态测试：none / trip（闭合开关断开）/ unknown（认不出状态）/ absent（没图）
        self.state_fault = 'none'
        self._cache = None

    def reset(self):
        self.frozen = False
        self.tripped = False
        self.alarm = False
        self.state_fault = 'none'
        self._cache = None

    # ------------------------------------------------------------------
    def render(self):
        if self.frozen and self._cache is not None:
            return self._cache
        img = self._draw()
        self._cache = img
        return img

    def _panel(self, p, rect):
        p.setPen(Qt.NoPen)
        p.setBrush(QColor('#101B2E'))
        p.drawRoundedRect(QRectF(rect[0], rect[1], rect[2], rect[3]), 8, 8)

    def _draw(self):
        img = QImage(PW, PH, QImage.Format_RGB888)
        img.fill(QColor('#0B1220'))
        p = QPainter(img)
        p.setRenderHint(QPainter.Antialiasing, True)
        fam = 'Microsoft YaHei UI'

        # 顶栏
        p.fillRect(QRectF(0, 0, PW, 64), QColor('#12233E'))
        p.setPen(QColor('#E8EEF8'))
        p.setFont(QFont(fam, 16, QFont.Bold))
        p.drawText(QRectF(24, 0, 760, 64), Qt.AlignVCenter | Qt.AlignLeft,
                   'AGC 自动发电控制 · 模拟测试画面')
        p.setPen(QColor('#8FA6C8'))
        p.setFont(QFont(fam, 9))
        p.drawText(QRectF(PW - 430, 0, 406, 64),
                   Qt.AlignVCenter | Qt.AlignRight, '程序生成，与现场设备无关')

        # 时钟：秒位每秒变化，是"卡死判据"的天然靶子
        self._panel(p, RECT_CLOCK)
        p.setPen(QColor('#7F93AF'))
        p.setFont(QFont(fam, 9))
        p.drawText(QRectF(62, 104, 300, 20), Qt.AlignLeft | Qt.AlignVCenter, '系统时间')
        p.setPen(QColor('#5FE38B'))
        p.setFont(QFont('Consolas', 34, QFont.Bold))
        p.drawText(QRectF(60, 124, 360, 62), Qt.AlignLeft | Qt.AlignVCenter,
                   time.strftime('%H:%M:%S'))

        # 刷新计数：与时钟冗余，一个区就够了，留着当第二个可框的目标
        cnt = int(time.time()) % 1000000
        self._panel(p, RECT_COUNT)
        p.setPen(QColor('#7F93AF'))
        p.setFont(QFont(fam, 9))
        p.drawText(QRectF(484, 104, 300, 20), Qt.AlignLeft | Qt.AlignVCenter, '刷新计数')
        p.setPen(QColor('#8FC7FF'))
        p.setFont(QFont('Consolas', 30, QFont.Bold))
        p.drawText(QRectF(482, 124, 330, 60), Qt.AlignLeft | Qt.AlignVCenter,
                   '#%06d' % cnt)

        # 调度指令下发时间：每秒前进，是"指令时间判据"的靶子。
        # 现场真正关心的不是"界面动没动"，而是"指令还有没有下发"——
        # 这一列停住不动，就是指令进不来的直接证据。
        self._panel(p, RECT_STAMP)
        p.setPen(QColor('#7F93AF'))
        p.setFont(QFont(fam, 9))
        p.drawText(QRectF(RECT_STAMP[0] + 14, RECT_STAMP[1] + 4, 300, 20),
                   Qt.AlignLeft | Qt.AlignVCenter, '调度指令下发时间')
        p.setPen(QColor('#FFC46B'))
        p.setFont(QFont('Consolas', 26, QFont.Bold))
        p.drawText(QRectF(RECT_STAMP[0] + 14, RECT_STAMP[1] + 28,
                           RECT_STAMP[2] - 28, 56),
                   Qt.AlignLeft | Qt.AlignVCenter, time.strftime('%H:%M:%S'))

        # 两个压板：绿=投入，红=退出。远方压板可单独造三种状态故障：
        # 闭合开关断开（红）、认不出状态（灰）、未上传参考图（画面正常，配置里抽掉图）。
        for idx, (rect, label) in enumerate(((RECT_AGC, 'AGC压板'),
                                             (RECT_REMOTE, '远方压板'))):
            on = not self.tripped
            word = '投入' if on else '退出'
            color = '#2E9E5B' if on else '#D24B4A'
            if idx == 1 and self.state_fault in ('trip', 'unknown'):
                if self.state_fault == 'trip':
                    on, word, color = False, '退出', '#D24B4A'
                else:
                    # 灰底没有绿/红通道优势 —— 颜色判据会输出"不确定"，
                    # 参考图比对会输出"偏离"，两条路径都能当场验证告警。
                    on, word, color = False, '??', '#5A6270'
            p.setPen(QColor('#7F93AF'))
            p.setFont(QFont(fam, 9))
            p.drawText(QRectF(rect[0] + 4, rect[1], rect[2], 22),
                       Qt.AlignCenter, label)
            block = QRectF(rect[0] + 8, 122, rect[2] - 16, rect[3] - 34)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(color))
            p.drawRoundedRect(block, 6, 6)
            p.setPen(QColor('#FFFFFF'))
            p.setFont(QFont(fam, 15, QFont.Bold))
            p.drawText(block, Qt.AlignCenter, word)

        # 告警条
        r = RECT_ALARM
        p.setPen(Qt.NoPen)
        p.setBrush(QColor('#D24B4A' if self.alarm else '#1A2435'))
        p.drawRoundedRect(QRectF(r[0], r[1], r[2], r[3]), 8, 8)
        p.setPen(QColor('#FFFFFF'))
        p.setFont(QFont(fam, 24, QFont.Bold))
        p.drawText(QRectF(r[0], r[1], r[2], r[3]), Qt.AlignCenter,
                   '事故总 动作　AGC 退出运行，请立即检查'
                   if self.alarm else '无告警　系统运行正常')

        p.end()
        return img


def demo_ref_path():
    """给演示任务造一张"正确状态"参考图：直接从模拟画面裁"远方压板"那块。

    只是为了让测试台一打开就能演示"与正确状态图片比对"这条路径，
    省得用户还要自己截图上传。裁的是正常态（压板投入、无告警）。
    """
    p = os.path.join(TPLDIR, '_demo_state_ref.png')
    if os.path.exists(p):
        return p
    bgr = qimage_to_bgr(DemoPattern().render())
    x, y, w, h = RECT_REMOTE
    if not refcmp.save_ref(bgr[y:y + h, x:x + w], p):
        return ''
    return p


def demo_tasks(ref_path=''):
    """与模拟画面对齐的四条演示任务，D 压到 10 秒便于快速看到结果。

    第三条"远方压板"特意用**参考图比对**而不是颜色判别：压板一退出，
    它就会报"状态已偏离正确状态图"，这样两条路径都能当场验证。
    """
    d = int(time.time() * 1000) % 100000          # 让每次重建的 id 都不同
    remote = {'on': True, 'debounce': 1}
    if ref_path:
        remote.update({'mode': 'ref', 'ref': ref_path, 'ref_threshold': 0.25})
    else:
        remote.update({'mode': 'color', 'expect': '投入'})
    return [
        make_task('d%d-1' % d, '时钟秒位', _norm(RECT_CLOCK),
                  {KIND_FREEZE: {'on': True, 'D': 10}}, cooldown=0),
        make_task('d%d-2' % d, 'AGC压板', _norm(RECT_AGC),
                  {KIND_STATE: {'on': True, 'expect': '投入', 'debounce': 1}},
                  cooldown=0),
        make_task('d%d-3' % d, '远方压板', _norm(RECT_REMOTE),
                  {KIND_STATE: remote}, cooldown=0),
        make_task('d%d-4' % d, '告警条', _norm(RECT_ALARM),
                  {KIND_TEXT: {'on': True, 'mode': 'ocr', 'keyword': '事故总',
                               'fuzzy': 0.75}}, cooldown=0),
        # 指令时间判据：D 压到 10 秒，与时钟判据同一量级，便于当场看到报警。
        # samples=2 是默认的"连续两次读到同一新值才确认变化"，抗 OCR 抖动。
        make_task('d%d-5' % d, '指令下发时间', _norm(RECT_STAMP),
                  {KIND_STAMP: {'on': True, 'field': 'time', 'D': 10,
                                'samples': 2}}, cooldown=0),
    ]


# 一键演示时间线：(毫秒, 动作, 参数)
DEMO_SCRIPT = [
    (0, 'msg', '第 1 步：三类判据都在正常监测，前 14 秒应全部显示绿色'),
    (14000, 'freeze', True),
    (18000, 'msg', '第 2 步：画面已冻结，等 10 秒判定时长到点'),
    (27000, 'msg', '第 3 步：卡死判据应已报出"严重"（时钟区一栏变红）'),
    (33000, 'freeze', False),
    (36000, 'trip', True),
    (44000, 'msg', '第 4 步：两个压板已退出，状态判据应已报出"压板状态异常"'),
    (52000, 'trip', False),
    (55000, 'alarm', True),
    (63000, 'msg', '第 5 步：告警条出现"事故总"，文字判据应已报出'),
    (74000, 'alarm', False),
    (80000, 'msg', '演示结束：故障已全部撤销，判据应全部回到绿色'),
    (82000, 'end', None),
]


class TestDialog(QDialog):
    """独立测试窗口。打开即开始检测，关掉即全部释放。"""

    def __init__(self, main=None, parent=None):
        super(TestDialog, self).__init__(parent or main)
        self.main = main
        self.pattern = DemoPattern()
        self.monitor = None
        self._rows = {}
        self._samples = 0
        self._cost_ms = 0.0
        self._event_count = 0
        self._demo_timers = []
        # 刚拖动过框的一小段时间里不生成报警事件：区域换了，判据第一帧必然把
        # 亮度突变当成"遮挡"，不压住的话每挪一次框就多一条假警告。
        self._quiet_until = 0.0
        self._worker = None
        # 串行化"后台判据线程"与"手动检测一次"对同一个 Monitor 的调用。
        self._step_lock = threading.Lock()

        # 两个时钟彻底分开：
        #   _preview_timer 只取帧 + 绘制（100ms），保证画面流转流畅；
        #   _timer 按采样周期投递判据，耗时再长也不占 UI 线程。
        # 旧版只有 _timer，且判据在回调里同步跑，OCR 一慢画面就跟着冻住。
        self._preview_timer = QTimer(self)
        self._preview_timer.setInterval(100)
        self._preview_timer.timeout.connect(self._refresh_preview)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        # _worker 在 _start() 里随 Monitor 一起创建/重启（配置切换时会换 Monitor）

        self._build()
        self._refresh_ocr_label()
        self._start()          # 打开就立即开始，不用等用户点

    # ==================================================================
    # 界面
    # ==================================================================
    def _apply_geometry(self):
        # 窗口默认 1180×740，但下限只压到 720×480——之前下限设成 940×600，
        # 加上左侧故障模拟区把 minimumSizeHint 撑到 1100+，窗口一打开就比
        # 主屏可用区还宽、点一下下拉又被长文案顶大，之后怎么拖都缩不回来。
        # 下限压低 + 左右两块都允许收缩，才能做到"想缩就缩、右边不被挡住"。
        base_w, base_h = 1180, 740
        scr = QApplication.primaryScreen()
        if scr is None:
            self.resize(base_w, base_h)
        else:
            av = scr.availableGeometry()
            w = min(base_w, max(720, av.width() - 48))
            h = min(base_h, max(480, av.height() - 64))
            self.resize(w, h)
            self.move(av.left() + max(0, (av.width() - w) // 2),
                      av.top() + max(0, (av.height() - h) // 2))
        self.setMinimumSize(720, 480)

    def _build(self):
        self.setWindowTitle('功能测试台 · AGC 盯屏守护')
        self.setStyleSheet(QSS)
        self._apply_geometry()

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 8)
        root.setSpacing(8)

        root.addLayout(self._build_bar())

        split = QSplitter(Qt.Horizontal)
        split.setChildrenCollapsible(False)

        left = QWidget()
        left.setMinimumWidth(0)          # 关键：允许被 QSplitter 压缩，否则右栏被顶没
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(4)
        self.lbl_src = QLabel('测试画面　——　拖动框可移动、拖四角可缩放（只在本窗口生效，'
                              '不改主界面的任务配置）')
        self.lbl_src.setObjectName('hint')
        self.lbl_src.setWordWrap(True)
        ll.addWidget(self.lbl_src)
        self.preview = PreviewWidget()
        # V4.5：测试台里框也要能挪。只改本窗口的临时任务，不写主配置——
        # 目的是把框对到模拟画面/桌面画面的准确位置上，看判据在哪块区域上判。
        self.preview.set_editable(True)
        self.preview.roiChanged.connect(self._on_roi_changed)
        ll.addWidget(self.preview, 1)
        ll.addWidget(self._build_demo_box())
        split.addWidget(left)

        right = QWidget()
        # 右栏保留最小可读宽度；空间不够时压缩左边画面，而不是把结果表挤没
        right.setMinimumWidth(300)
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(6)

        box_res = QGroupBox('判据实时结果')
        r1 = QVBoxLayout(box_res)
        r1.setContentsMargins(8, 6, 8, 8)
        self.res_tbl = QTableWidget(0, 4)
        self.res_tbl.setHorizontalHeaderLabels(['区域', '判据', '状态', '实时说明'])
        self._tune_table(self.res_tbl)
        hh = self.res_tbl.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.Stretch)
        r1.addWidget(self.res_tbl)
        rl.addWidget(box_res, 0)

        box_ev = QGroupBox('报警事件')
        r2 = QVBoxLayout(box_ev)
        r2.setContentsMargins(8, 6, 8, 8)
        self.event_tbl = QTableWidget(0, 4)
        self.event_tbl.setHorizontalHeaderLabels(['时间', '级别', '区域', '说明'])
        self._tune_table(self.event_tbl)
        eh = self.event_tbl.horizontalHeader()
        eh.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        eh.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        eh.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        eh.setSectionResizeMode(3, QHeaderView.Stretch)
        r2.addWidget(self.event_tbl)
        self.event_tbl.cellDoubleClicked.connect(self._open_event_shot)
        rl.addWidget(box_ev, 1)

        split.addWidget(right)
        split.setSizes([540, 600])
        root.addWidget(split, 1)

        self.lbl_state = QLabel('准备中…')
        self.lbl_state.setObjectName('hint')
        root.addWidget(self.lbl_state)

    def _tune_table(self, tbl):
        tbl.verticalHeader().setVisible(False)
        tbl.setEditTriggers(QAbstractItemView.NoEditTriggers)
        tbl.setSelectionMode(QAbstractItemView.NoSelection)
        tbl.setAlternatingRowColors(False)
        tbl.setWordWrap(False)

    def _build_bar(self):
        # 拆成两行：之前 11 个控件挤在一行，minimumSizeHint 接近 1000px，
        # 窗口被这条工具栏顶着没法缩小。分两行后单行最小宽度减半。
        wrap = QVBoxLayout()
        wrap.setSpacing(5)
        row = QHBoxLayout()
        row.setSpacing(6)

        row.addWidget(QLabel('画面来源'))
        self.cmb_src = QComboBox()
        self.cmb_src.addItem('内置模拟画面', 'demo')
        self.cmb_src.addItem('桌面画面（截当前桌面）', 'screen')
        self.cmb_src.addItem('主窗口画面（须在监测）', 'main')
        self.cmb_src.setFixedWidth(200)
        self.cmb_src.currentIndexChanged.connect(self._on_src_changed)
        row.addWidget(self.cmb_src)

        row.addWidget(QLabel('任务'))
        self.cmb_tasks = QComboBox()
        self.cmb_tasks.addItem('内置演示任务', 'demo')
        self.cmb_tasks.addItem('我的任务配置', 'mine')
        self.cmb_tasks.setFixedWidth(140)
        self.cmb_tasks.currentIndexChanged.connect(self._on_tasks_changed)
        row.addWidget(self.cmb_tasks)

        self.btn_run = QPushButton('开始检测')
        self.btn_run.setObjectName('primary')
        self.btn_run.clicked.connect(self._start)
        row.addWidget(self.btn_run)

        self.btn_stop = QPushButton('停止')
        self.btn_stop.clicked.connect(self._stop)
        row.addWidget(self.btn_stop)

        self.btn_once = QPushButton('立即检测一次')
        self.btn_once.setToolTip('立刻抓一帧跑一遍全部判据，不等下一个采样周期')
        self.btn_once.clicked.connect(lambda: self._tick(manual=True))
        row.addWidget(self.btn_once)

        row.addStretch(1)
        wrap.addLayout(row)

        row2 = QHBoxLayout()
        row2.setSpacing(6)
        self.btn_probe = QPushButton('看这块认出了什么')
        self.btn_probe.setToolTip('对选中的框（或第一个文字任务）跑一次 OCR，'
                                  '把识别到的原文字和相似度摊开给你看——'
                                  '"文字判据没反应"时先点这里')
        self.btn_probe.clicked.connect(self._probe_ocr)
        row2.addWidget(self.btn_probe)

        self.lbl_ocr = QLabel()
        self.lbl_ocr.setObjectName('hint')
        row2.addWidget(self.lbl_ocr)

        self.btn_link = QPushButton('测试报警链路')
        self.btn_link.setToolTip('按正式报警走一遍：横幅 + 托盘气泡 + 提示音 + 弹窗 + Webhook')
        self.btn_link.clicked.connect(self._test_alarm_link)
        row2.addWidget(self.btn_link)
        row2.addStretch(1)
        wrap.addLayout(row2)
        return wrap

    def _build_demo_box(self):
        # 标题保持短。长说明移到 tooltip —— QGroupBox 的标题会参与
        # minimumSizeHint 计算，一行塞不下时直接把整个对话框的宽度撑爆。
        box = QGroupBox('故障模拟（只对内置画面有效）')
        box.setToolTip('勾上就当场造出一个故障。只对"内置模拟画面"有效；'
                       '切到桌面/主窗口画面时这些开关不影响真实画面。')
        lay = QGridLayout(box)
        lay.setContentsMargins(10, 6, 10, 8)
        lay.setHorizontalSpacing(14)
        lay.setVerticalSpacing(5)

        # 第一行：三个故障开关。每个都 setMinimumWidth(0)，允许被压缩。
        self.ck_freeze = QCheckBox('冻结画面（测卡死）')
        self.ck_trip = QCheckBox('AGC压板退出（测状态）')
        self.ck_alarm = QCheckBox('弹出告警文字（测文字）')
        for col, ck in enumerate((self.ck_freeze, self.ck_trip, self.ck_alarm)):
            ck.setMinimumWidth(0)
            ck.toggled.connect(self._apply_demo_flags)
            lay.addWidget(ck, 0, col)

        # 第二行：远方压板状态测试。这是用户现场最关心的一块，单独占一行，
        # 下拉框给固定宽度，避免切换长文案时把窗口顶大。
        # "闭合开关断开"就是压板从投入变退出；另两种验证"认不出"和"没图"。
        lay.addWidget(QLabel('远方压板状态测试'), 1, 0)
        self.cmb_state = QComboBox()
        self.cmb_state.addItem('不模拟', 'none')
        self.cmb_state.addItem('闭合开关断开（投入→退出）', 'trip')
        self.cmb_state.addItem('状态无法确认（画面认不出）', 'unknown')
        self.cmb_state.addItem('未上传正确状态图', 'absent')
        self.cmb_state.setFixedWidth(190)
        self.cmb_state.setSizeAdjustPolicy(QComboBox.AdjustToContentsOnFirstShow)
        self.cmb_state.setToolTip(
            '这三组都会触发严重告警：状态不对、认不出状态、没上传对应状态图。'
            '切到"未上传正确状态图"会重建测试会话，让配置立即生效。')
        self.cmb_state.currentIndexChanged.connect(self._on_state_fault_changed)
        lay.addWidget(self.cmb_state, 1, 1)

        self.btn_demo = QPushButton('一键演示（约 80 秒）')
        self.btn_demo.setToolTip('自动依次触发卡死、压板退出、告警文字，'
                                 '每一步都会在下面写一句话说明该看什么')
        self.btn_demo.clicked.connect(self._run_demo)
        lay.addWidget(self.btn_demo, 1, 2)
        lay.setColumnStretch(3, 1)
        return box

    # ==================================================================
    # 会话
    # ==================================================================
    def _pick_cfg(self):
        """测试用配置：采样压到 2 秒、冷却清零，其余（判据参数）沿用主配置。"""
        base = copy.deepcopy((self.main.cfg if self.main else {}) or {})
        timing = base.setdefault('timing', {})
        timing['T_s'] = 2.0                       # 5 秒一采看不见东西，测试要快
        # 正式运行可能把压板放到 30 秒看一次。间隔填 0 的含义是"跟随采样周期"，
        # 所以这里把 T_s 压到 2 秒，测试台就变成 2 秒判一次——点完"压板退出"
        # 最多等 2 秒出结果，够用了。再往下压到逐帧没有意义：OCR 一次 200~330ms，
        # 每帧都跑只会让测试台自己卡住（实测 1837ms/帧）。
        timing['state_every'] = 0
        timing['text_every'] = 0
        timing.setdefault('D_default', 120)
        base.setdefault('judge', {'T_pix': 12, 'R_move': 0.015,
                                  'T_luma': 18, 'T_std': 3})
        base.setdefault('notify', {})['cooldown'] = 0   # 测试里不要压掉重复报警
        base.setdefault('store', {})

        # 测试台要能当场看到结果：正式配置 D=120 秒时没人会干等两分钟。
        # 只改会话副本，主配置不动（和上面把 T_s 压到 2 秒是同一个道理）。
        for tk in (base.get('tasks') or []):
            c = (tk.get('checks') or {}).get(KIND_FREEZE) or {}
            if c.get('on') and float(c.get('D', 0) or 0) > 15:
                c['D'] = 15

        mine = (base.get('tasks') or [])
        if self.cmb_tasks.currentData() == 'mine' and mine:
            base['tasks'] = mine
        else:
            ref = demo_ref_path()
            tasks = demo_tasks(ref)
            if self.cmb_state.currentData() in ('absent', 'unknown'):
                for t in tasks:
                    c = (t.get('checks') or {}).get(KIND_STATE) or {}
                    if self.cmb_state.currentData() == 'absent':
                        # 保留"参考图比对"模式，只把图路径换成不存在的文件 ——
                        # 这样才能造出 ST_ABSENT（未配置）而不是退回颜色判据。
                        if c.get('mode') == 'ref':
                            c['ref'] = os.path.join(TPLDIR, '__未上传的参考图__.png')
                    else:
                        # "画面认不出状态"要在颜色模式下才输出"不确定"；
                        # 参考图模式下灰块只会报"偏离"，测不到这条路径。
                        c['mode'] = 'color'
                        c['expect'] = '投入'
                        c.pop('ref', None)
            base['tasks'] = tasks
        return base

    def _start(self):
        self._timer.stop()
        # 配置要重建 Monitor；先让后台线程把手上那帧做完并丢弃结果，
        # 否则旧 monitor 的告警会混进新会话，看着像"切换后乱报"。
        if self._worker is not None:
            self._worker.stop()
            self._worker.wait(3000)
        try:
            cfg = self._pick_cfg()
            self.monitor = Monitor(cfg)
        except Exception as exc:
            self.monitor = None
            QMessageBox.warning(self, '无法开始测试', str(exc))
            return
        self._rebuild_rows()
        self._samples = 0
        self._cost_ms = 0.0
        self._worker = JudgeWorker(self, lock=self._step_lock)
        self._worker.done.connect(self._on_judged)
        self._worker.set_monitor(self.monitor)
        self._worker.start()
        self.btn_run.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self._preview_timer.start()
        self._timer.start(int(float(cfg['timing']['T_s']) * 1000))
        self._tick()                    # 先立刻投递一帧，别让人干等 2 秒
        self._note_state('检测中 · 采样 2 秒 · 卡死判定最长 15 秒（正式配置不变）')

    def _stop(self):
        self._timer.stop()
        self._preview_timer.stop()
        self.btn_run.setEnabled(True)
        self.btn_stop.setEnabled(False)
        self._note_state('已停止')

    # ==================================================================
    # 采样
    # ==================================================================
    def _grab(self):
        kind = self.cmb_src.currentData()
        if kind == 'demo':
            return self.pattern.render()
        if kind == 'screen':
            scr = QApplication.primaryScreen()
            return None if scr is None else scr.grabWindow(0).toImage()
        if self.main is None:
            return None
        return self.main._last_qimage

    def _refresh_preview(self):
        """只取帧、只绘制，不跑任何判据。

        这是"画面卡不卡"的关键：取帧/绘制走 100ms 节拍留在 UI 线程，
        判据走采样周期在后台线程。两者互不等候——OCR 算 6 秒时，
        预览依旧每秒刷 10 次，窗口照样能拖能点。
        """
        img = self._grab()
        if img is None or img.isNull():
            return
        self.preview.set_frame(img)

    def _apply_result(self, res, bgr, now):
        """把后台线程算完的结果填回界面（必须在 UI 线程调用）。"""
        self._fill(res)
        quiet = now < self._quiet_until
        for ev in res.get('events') or []:
            if quiet:
                continue
            # 测试台也要留下"异常那一刻"的画面：否则用户只能看到表格里一行字，
            # 没法验证"报警是不是真的带着截图"。文件名带 TB_ 前缀，和正式报警分开。
            if ev.get('level') in ('严重', '警告') and not ev.get('repeat'):
                ev['shot'] = self._snapshot(bgr, ev.get('task') or ev.get('task_id')
                                            or 'event')
            self._push_event(ev)

    def _on_judged(self, res, cost_ms, now):
        """后台判据完成回调（Qt 信号自动切回 UI 线程）。"""
        self._cost_ms = cost_ms
        self._samples += 1
        img = self._grab()               # 取当前帧存证据，不阻塞
        bgr = qimage_to_bgr(img) if img is not None else None
        if bgr is None:
            bgr = np.zeros((1, 1, 3), np.uint8)
        self._apply_result(res, bgr, now)
        self._note_state()

    def _tick(self, manual=False):
        """采样节拍：UI 线程只取帧 + 投递，绝不在这里跑判据。"""
        if self.monitor is None:
            return
        img = self._grab()
        if img is None or img.isNull():
            self.lbl_src.setText('取不到画面：主窗口还没开始监测，或桌面截屏不可用')
            return
        self.preview.set_frame(img)
        bgr = qimage_to_bgr(img)
        if bgr is None:
            return

        if manual:
            # 手动"检测一次"走同步：调用方（含自动化测试）点完要立刻拿到结果。
            # 这条路径没有定时器在后面追，卡一次也能接受。
            # force=True：点一下就得判一次，不能被"每 T_s 秒看一眼"的间隔挡掉。
            # 但要和后台上那一帧串行：同一个 Monitor 被两个线程同时 step，
            # 冻结状态机、去抖计数会被交错改写，结果既不可信也不可复现。
            t0 = time.perf_counter()
            with self._step_lock:
                res = self.monitor.step(bgr, time.time(), force=True)
            self._cost_ms = (time.perf_counter() - t0) * 1000.0
            self._samples += 1
            self._apply_result(res, bgr, time.time())
            self._note_state('手动检测了一次')
            return

        # 自动节拍：交给后台线程。上一帧还没算完就替换掉，
        # 慢判据按自己的节奏跑，队列里始终只有最新一帧。
        if self._worker is not None:
            self._worker.submit(bgr, time.time())

    def _snapshot(self, bgr, tag):
        """把当前帧存到报警截图目录（TB_ 前缀，图像墙里能看、能删）。"""
        if self.main is None:
            return ''
        try:
            d = self.main.event_store.snap_dir
        except Exception:
            return ''
        if not d:
            return ''
        try:
            if not os.path.isdir(d):
                os.makedirs(d)
            safe = ''.join(ch for ch in (tag or 'event') if ch not in '\\/:*?"<>|')
            name = 'TB_' + time.strftime('%Y%m%d_%H%M%S') + '_' + safe + '.jpg'
            path = os.path.join(d, name)
            ok, buf = cv2.imencode('.jpg', bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
            if ok:
                buf.tofile(path)
                return path
        except Exception:
            pass
        return ''

    def _fill(self, res):
        tasks = res.get('tasks') or {}
        rois = []
        for tid, v in tasks.items():
            healthy = v.get('healthy')
            color = (_STATE_BG.get(healthy) if healthy is not None
                     else (KIND_COLORS.get((v.get('kinds') or [KIND_FREEZE])[0])
                           if (v.get('kinds') or []) else '#8A8F98'))
            if v.get('enabled') is False:
                color = '#8A8F98'
            # kinds 传空：测试台的框色已经表达健康度，标签再挂"·卡死"会
            # 和相邻区域的标签互相压住（压板两块离得近时尤其明显）
            rois.append({'name': tid, 'label': v.get('name') or tid,
                         'rect': v.get('rect') or [0, 0, 0.1, 0.1],
                         'kinds': [], 'color': color})
            for kind, c in (v.get('checks') or {}).items():
                row = self._rows.get((tid, kind))
                if row is None:
                    continue
                text, col = state_style(c.get('state'), c.get('healthy'))
                q = self.res_tbl.item(row, 2)
                if q is not None:
                    q.setText(text)
                    q.setForeground(QColor(col))
                detail = c.get('detail') or ''
                if c.get('value'):
                    detail = '%s　｜　当前值：%s' % (detail, c['value'])
                elif c.get('text'):
                    detail = '%s　｜　识别到：%s' % (detail, c['text'][:40])
                q = self.res_tbl.item(row, 3)
                if q is not None:
                    q.setText(detail)
                    q.setToolTip(detail)
        if not self.preview.dragging():
            self.preview.set_rois(rois)
        # 不再强制清空选中：可编辑之后清掉选中会把缩放手柄一起藏了，
        # 用户刚拖完框想再微调一下就找不到抓手。
        if self.preview.selected() not in [r['name'] for r in rois]:
            self.preview.set_selected(rois[0]['name'] if rois else None)

    def _on_roi_changed(self, tid, rect):
        """拖动 / 缩放框：只改本窗口的临时任务，然后立刻按新区域判一次。"""
        if self.monitor is None:
            return
        for t in self.monitor.tasks:
            if t.id != tid:
                continue
            t.rect = [float(v) for v in rect]
            # 区域变了，旧区域的帧差/文字基准不能再沿用，否则会先报一次假异常
            for j in t.judges.values():
                if hasattr(j, 'reset'):
                    j.reset()
            self._quiet_until = time.time() + self._timer.interval() / 1000.0 * 1.5
            self._tick(manual=True)
            self._note_state('已调整「%s」的位置（仅本窗口，主界面配置不变）' % t.name)
            return

    def _rebuild_rows(self):
        self._rows = {}
        rows = []
        for t in (self.monitor.tasks if self.monitor else []):
            for kind in t.kinds_on():
                rows.append((t, kind))

        self.res_tbl.setRowCount(len(rows))
        for i, (t, kind) in enumerate(rows):
            name = QTableWidgetItem(t.name or str(t.id))
            basis = QTableWidgetItem(KIND_LABELS.get(kind, kind))
            basis.setForeground(QColor(KIND_COLORS.get(kind, '#8A8F98')))
            f = QFont(basis.font())
            f.setBold(True)
            basis.setFont(f)
            st = QTableWidgetItem('初始化')
            st.setForeground(QColor('#8A8F98'))
            det = QTableWidgetItem('等待采样…')
            for col, it in enumerate((name, basis, st, det)):
                self.res_tbl.setItem(i, col, it)
            self._rows[(t.id, kind)] = i

        if not rows:
            self.res_tbl.setRowCount(1)
            it = QTableWidgetItem('当前任务配置里没有任何已勾选的判据')
            self.res_tbl.setItem(0, 0, it)
            self.res_tbl.setSpan(0, 0, 1, 4)

        # 表格高度跟着行数走：4 行时紧凑，20 行时滚动，不留大片空白。
        # 表头高度和行高都从控件本身取，写死常量会在不同 DPI 下少算几个像素，
        # 结果就是最后一行的下半截被切掉、还多出一条竖向滚动条。
        head_h = self.res_tbl.horizontalHeader().sizeHint().height()
        row_h = self.res_tbl.verticalHeader().defaultSectionSize()
        need = head_h + max(1, len(rows)) * row_h + 2 * self.res_tbl.frameWidth() + 6
        self.res_tbl.setFixedHeight(min(320, max(96, need)))

    # ==================================================================
    # 事件 / 状态
    # ==================================================================
    def _push_event(self, ev):
        self._event_count += 1
        tbl = self.event_tbl
        tbl.insertRow(0)
        fg, bg = LEVEL_STYLE.get(ev.get('level'), ('#4A5361', '#FFFFFF'))
        text = ev.get('text', '')
        if ev.get('shot'):
            text += '　（截图已存，双击行查看）'
        vals = [ev.get('time', ''), ev.get('level', ''), ev.get('task', ''), text]
        for col, txt in enumerate(vals):
            it = QTableWidgetItem(txt)
            it.setForeground(QColor(fg))
            it.setBackground(QColor(bg))
            if col == 1:
                f = QFont(it.font())
                f.setBold(True)
                it.setFont(f)
            if col == 3:
                it.setData(Qt.UserRole, ev.get('shot') or '')
            tbl.setItem(0, col, it)
        while tbl.rowCount() > 300:
            tbl.removeRow(tbl.rowCount() - 1)
        tbl.scrollToTop()

    def _open_event_shot(self, row, _col):
        item = self.event_tbl.item(row, 3)
        path = item.data(Qt.UserRole) if item is not None else ''
        if path and os.path.exists(path):
            try:
                os.startfile(path)
            except Exception:
                pass
        else:
            self._note_state('这一条没有存图（恢复、重复提醒与提示类事件不存图）')

    def _note_state(self, msg=''):
        parts = []
        if msg:
            parts.append(msg)
        if self.monitor is not None:
            parts.append('区域 %d 个' % len(self.monitor.tasks))
            parts.append('已采样 %d 次' % self._samples)
            parts.append('单次判定 %.1f ms' % self._cost_ms)
            parts.append('采样周期 %.0f 秒' % (self._timer.interval() / 1000.0))
        parts.append('事件 %d 条' % self._event_count)
        self.lbl_state.setText('　｜　'.join(parts))

    def _refresh_ocr_label(self):
        st = ocr_mod.status()
        if st.get('available'):
            self.lbl_ocr.setText('OCR 可用')
            self.lbl_ocr.setToolTip('%s\n%s' % (st.get('label', ''), st.get('note', '')))
            self.lbl_ocr.setStyleSheet('color:#1B6E3C;')
        else:
            self.lbl_ocr.setText('OCR 不可用')
            self.lbl_ocr.setToolTip('文字判据请改用"模板比对"')
            self.lbl_ocr.setStyleSheet('color:#A32D2D;')

    # ==================================================================
    # 文字识别自检
    # ==================================================================
    def _probe_task(self):
        """优先用预览里选中的框，其次用第一个勾了文字判据的任务。"""
        if self.monitor is None:
            return None
        tid = self.preview.selected()
        for t in self.monitor.tasks:
            if t.id == tid:
                return t
        for t in self.monitor.tasks:
            if KIND_TEXT in t.judges:
                return t
        return self.monitor.tasks[0] if self.monitor.tasks else None

    def _probe_ocr(self):
        img = self._grab()
        if img is None or img.isNull():
            QMessageBox.information(self, '没有画面',
                                    '先在"画面来源"里选一个能取到画面的来源，再试。')
            return
        bgr = qimage_to_bgr(img)
        if bgr is None:
            return
        H, W = bgr.shape[:2]
        task = self._probe_task()
        if task is None:
            QMessageBox.information(self, '没有任务',
                                    '当前任务集是空的，先在主界面框一个区域，或切到"内置演示任务"。')
            return

        x, y, w, h = [task.rect[0] * W, task.rect[1] * H,
                      task.rect[2] * W, task.rect[3] * H]
        x, y = int(max(0, x)), int(max(0, y))
        w, h = max(1, int(w)), max(1, int(h))
        crop = bgr[y:min(H, y + h), x:min(W, x + w)]

        cfg = (task.checks.get(KIND_TEXT) or {})
        keyword = cfg.get('keyword', '')
        fuzzy = float(cfg.get('fuzzy', 0.82))
        status = ocr_mod.status()
        report = (ocr_mod.recognize_ex(crop, keyword=keyword, fuzzy=fuzzy)
                  if status.get('available') else {})
        text = (report or {}).get('text') or ''
        matches = []
        for kw in (ocr_mod.keywords(keyword) if keyword else []):
            hit, score, seg = ocr_mod.match(text, kw, fuzzy)
            matches.append((kw, hit, score, seg))

        # 指令时间判据：把"抽到的值"一并摊开。
        # 判据不工作绝大多数是这一栏没抽到值，一眼能看出是没框到字还是字太糊。
        stamp_info = ''
        scfg = (task.checks.get(KIND_STAMP) or {})
        if scfg.get('on'):
            from ..vision.stamp import FIELD_LABELS, extract_values
            field = scfg.get('field', 'time')
            vals = extract_values(text, field, scfg.get('pattern', ''))
            if vals:
                stamp_info = ('取值方式：%s\n抽到的值：%s\n判据用的是最后一个：%s'
                              % (FIELD_LABELS.get(field, field),
                                 '、'.join(vals[:8]), vals[-1]))
            else:
                stamp_info = ('取值方式：%s\n没抽到值——区域可能没框到该看的地方，'
                              '或字太小、画面太糊。' % FIELD_LABELS.get(field, field))

        dlg = OcrProbeDialog(crop, text, matches, keyword, fuzzy, status,
                             task.name or str(task.id),
                             cfg.get('mode', 'ocr'), self, report=report,
                             stamp_info=stamp_info)
        dlg.exec()

    # ==================================================================
    # 故障模拟
    # ==================================================================
    def _apply_demo_flags(self, *_args):
        self.pattern.frozen = self.ck_freeze.isChecked()
        self.pattern.tripped = self.ck_trip.isChecked()
        self.pattern.alarm = self.ck_alarm.isChecked()
        self.pattern.state_fault = self.cmb_state.currentData() or 'none'
        self.pattern._cache = None      # 换了故障就不能再吃冻结缓存
        bad_source = (self.cmb_src.currentData() != 'demo' and (
            self.ck_freeze.isChecked() or self.ck_trip.isChecked()
            or self.ck_alarm.isChecked()
            or self.pattern.state_fault != 'none'))
        if bad_source:
            self.lbl_src.setText('注意：当前来源不是"内置模拟画面"，'
                                 '这些故障开关只影响内置画面')
            return
        self._show_source_hint()

    def _on_state_fault_changed(self, *_args):
        self._apply_demo_flags()
        # 参考图路径只在建会话时读入，切故障必须重建才立刻生效
        if self.monitor is not None and self.cmb_src.currentData() == 'demo':
            self._start()

    def _cancel_demo(self):
        for t in self._demo_timers:
            t.stop()
        self._demo_timers = []
        self.btn_demo.setText('一键演示（约 80 秒）')

    def _run_demo(self):
        if self._demo_timers:
            self._cancel_demo()
            self._note_state('演示已中止')
            return
        self.pattern.reset()
        for ck in (self.ck_freeze, self.ck_trip, self.ck_alarm):
            ck.blockSignals(True)
            ck.setChecked(False)
            ck.blockSignals(False)
        self.cmb_state.blockSignals(True)
        self.cmb_state.setCurrentIndex(0)
        self.cmb_state.blockSignals(False)
        self._apply_demo_flags()
        self.cmb_src.setCurrentIndex(0)          # 演示必须用内置画面
        self.cmb_tasks.setCurrentIndex(0)        # 演示任务与画面对齐
        self._start()
        self.btn_demo.setText('停止演示')

        for delay, act, val in DEMO_SCRIPT:
            t = QTimer(self)
            t.setSingleShot(True)
            t.timeout.connect(lambda a=act, v=val: self._demo_step(a, v))
            t.start(delay)
            self._demo_timers.append(t)

    def _demo_step(self, act, val):
        if act == 'msg':
            self._note_state(val)
            return
        if act == 'end':
            self._demo_timers = []
            self.btn_demo.setText('一键演示（约 80 秒）')
            return
        if act == 'freeze':
            self.ck_freeze.setChecked(bool(val))
        elif act == 'trip':
            self.ck_trip.setChecked(bool(val))
        elif act == 'alarm':
            self.ck_alarm.setChecked(bool(val))

    # ==================================================================
    # 报警链路
    # ==================================================================
    def _test_alarm_link(self):
        ev = {'ts': time.time(), 'time': time.strftime('%H:%M:%S'),
              'level': '严重', 'kind': KIND_FREEZE, 'check': KIND_FREEZE,
              'task_id': 'selftest', 'task': '报警链路测试',
              'text': '这是一条测试报警。看到置顶弹窗、听到提示音、托盘图标变色，'
                      '就说明报警通路是通的。正式日志里不会记录这一条。',
              'shot': ''}
        self._push_event(ev)
        if self.main is None:
            QMessageBox.information(self, '测试报警', '未绑定主窗口，只写入了测试台的事件表。')
            return
        try:
            self.main._alarm(ev)
            self._note_state('报警链路已触发：横幅 + 托盘 + 提示音 + 弹窗 + Webhook')
        except Exception as exc:
            QMessageBox.warning(self, '报警链路出错', str(exc))

    # ==================================================================
    def _show_source_hint(self):
        if self.pattern.frozen and (self.pattern.tripped or self.pattern.alarm):
            self.lbl_src.setText('画面已冻结，压板/告警要等解冻后才会出现'
                                 '（卡死时画面本来就不该再变）')
            return
        kind = self.cmb_src.currentData()
        if kind == 'demo' and self.cmb_tasks.currentData() == 'mine':
            self.lbl_src.setText('提示：这里的区域是你按现场画面框的，叠到模拟画面上'
                                 '位置对不上，可能误报"遮挡"。要验证自己的配置，'
                                 '请把画面来源切成"桌面画面"')
            return
        tips = {
            'demo': '测试画面　——　拖动框可移动、拖四角可缩放（只在本窗口生效，'
                    '不改主界面的任务配置）',
            'screen': '当前桌面画面　—— 可把真的 AGC 客户端窗口截进来实测；'
                      '框对不上时直接拖框挪到文字上',
            'main': '主窗口正在采集的画面（主界面未开始监测时会提示取不到画面）',
        }
        self.lbl_src.setText(tips.get(kind, ''))

    def _on_tasks_changed(self, _i):
        self._start()
        self._show_source_hint()

    def _on_src_changed(self, _i):
        self._show_source_hint()
        if self.monitor is not None:
            self._tick()

    def closeEvent(self, ev):
        self._cancel_demo()
        self._timer.stop()
        self._preview_timer.stop()
        if self._worker is not None:
            self._worker.stop()
            self._worker.wait(3000)      # 等判据线程收尾，避免退出时崩在半途
        self.monitor = None
        super(TestDialog, self).closeEvent(ev)

    def showEvent(self, ev):
        # 窗口关过一次再打开时判据实例已释放，这里重新建一套并立刻采样，
        # 否则界面会停在上次的残留结果上，看着像"卡住了"。
        super(TestDialog, self).showEvent(ev)
        if self.monitor is None:
            self._refresh_ocr_label()
            self._start()
