# -*- coding: utf-8 -*-
"""异常弹窗：出现严重异常时置顶显示，带现场截图。

设计要点：
1. **不挂父窗口**。挂 parent 的子窗口会跟着主窗口一起最小化，而值班时主窗口通常
   缩在托盘里，那样弹窗根本弹不出来。这里做成独立顶层窗口，任务栏可见。
2. **非模态、可复用**。模态对话框会卡住界面线程，连续来几条异常就会堆一堆窗口。
   新异常直接替换内容并置顶。
3. **确认即移除**。点「确认并关闭」、按 Esc、点标题栏关闭按钮，三者等价：
   发 confirmed 信号 -> 关闭窗口。主窗口据此记一条"值班确认"，并把该条异常
   标记为已阅——已确认的同一条异常在恢复前不再弹第二次。
   未确认的则按"下一次报警间隔"再弹一次：窗口复用，新内容覆盖旧的，
   并在里面写明"当前共几条未确认"。
"""

import os

from PySide6.QtCore import QRect, Qt, Signal
from PySide6.QtGui import QGuiApplication, QPixmap
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QLabel, QPushButton,
                               QVBoxLayout)

from . import KIND_LABELS
from ..evidence import EvidenceError, checked_shot


class AlarmDialog(QDialog):
    # 确认后把当时展示的事件回传给主窗口（用于记日志、标记已阅）
    confirmed = Signal(dict)
    # 想去主界面看"还有哪些告警没确认"
    showHistory = Signal()

    def __init__(self, parent=None):
        super(AlarmDialog, self).__init__(None)   # 故意不挂 parent，见文件头第 1 条
        self.setWindowTitle('AGC 盯屏守护 · 异常提醒')
        self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        self.setWindowFlag(Qt.WindowCloseButtonHint, True)
        self.setModal(False)
        self.setMinimumWidth(460)
        self.setStyleSheet('QDialog{background:#FFFFFF;}')
        self._shot = ''
        self._snap_dir = None
        self._ev = {}          # 当前展示的事件
        self._placed = False
        self._avoid = []       # 不能被弹窗压住的屏幕矩形（桌面采集区域）

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 12)
        lay.setSpacing(8)

        self.lbl_title = QLabel('异常')
        self.lbl_title.setStyleSheet('color:#B3261E;font-size:16px;font-weight:600;')
        lay.addWidget(self.lbl_title)

        self.lbl_meta = QLabel()
        self.lbl_meta.setStyleSheet('color:#6B7280;')
        lay.addWidget(self.lbl_meta)

        self.lbl_text = QLabel()
        self.lbl_text.setWordWrap(True)
        self.lbl_text.setStyleSheet('color:#1F2430;')
        lay.addWidget(self.lbl_text)

        # 卡死报警时，把当时画面上认到的文字摆出来：
        # 值班不用去翻截图就知道是哪个值停住了，也能当场判断是不是框错了区域。
        self.lbl_evidence = QLabel()
        self.lbl_evidence.setWordWrap(True)
        self.lbl_evidence.setVisible(False)
        self.lbl_evidence.setStyleSheet(
            'background:#F5F6F8;border:1px solid #E5E7EB;border-radius:6px;'
            'padding:6px 8px;color:#1F2430;')
        lay.addWidget(self.lbl_evidence)

        # 未确认的其它告警：弹窗没点"确认"时，历史不能就这么消失
        self.lbl_pending = QLabel()
        self.lbl_pending.setWordWrap(True)
        self.lbl_pending.setVisible(False)
        self.lbl_pending.setStyleSheet('color:#8A5A00;')
        lay.addWidget(self.lbl_pending)

        self.lbl_shot = QLabel()
        self.lbl_shot.setAlignment(Qt.AlignCenter)
        self.lbl_shot.setMinimumHeight(64)
        self.lbl_shot.setStyleSheet('background:#14161A;border-radius:6px;color:#8A8F98;')
        self.lbl_shot.setText('无截图')
        lay.addWidget(self.lbl_shot)

        self.lbl_hint = QLabel()
        self.lbl_hint.setWordWrap(True)
        self.lbl_hint.setStyleSheet('color:#8A8F98;font-size:11px;')
        self.lbl_hint.setText('点「确认并关闭」（或按 Esc）即移除本弹窗。'
                              '异常还在持续时，按「设置 → 通知 → 下一次报警间隔」'
                              '到点再弹一次（新内容直接覆盖本窗口，不叠窗）；'
                              '恢复后再次异常会重新弹出。')
        lay.addWidget(self.lbl_hint)

        row = QHBoxLayout()
        self.btn_history = QPushButton('查看未确认告警')
        self.btn_history.setToolTip('回到主界面，只看还没确认的告警（也可以在那里逐条确认）')
        self.btn_history.clicked.connect(self.showHistory.emit)
        self.btn_history.setVisible(False)
        row.addWidget(self.btn_history)
        row.addStretch(1)
        self.btn_shot = QPushButton('打开截图')
        self.btn_shot.clicked.connect(self._open_shot)
        row.addWidget(self.btn_shot)
        self.btn_ack = QPushButton('确认并关闭')
        self.btn_ack.setObjectName('primary')
        self.btn_ack.setDefault(True)
        self.btn_ack.setAutoDefault(True)
        self.btn_ack.setToolTip('关闭本弹窗；这条异常在恢复前不再弹出')
        self.btn_ack.clicked.connect(self.ack)
        row.addWidget(self.btn_ack)
        lay.addLayout(row)

    # ------------------------------------------------------------------
    def set_pending(self, items, total=None):
        """告诉弹窗"还有哪些告警没确认"，让用户当场就能看到历史。

        items：除本条之外的其它未确认告警；total：留存的未确认总条数（含本条）。
        """
        items = list(items or [])
        total = len(items) if total is None else int(total)
        self.btn_history.setVisible(bool(total))
        if not total:
            self.lbl_pending.setVisible(False)
            self.lbl_pending.setText('')
            return
        head = '当前共 %d 条未确认告警%s：' % (
            total, '（含本条）' if total > len(items) else '')
        lines = [head]
        for it in items[:3]:
            txt = ' '.join(str(it.get('text') or '').split())
            if len(txt) > 40:
                txt = txt[:39] + '…'
            lines.append('· %s　%s：%s'
                         % (it.get('time', ''), it.get('task', ''), txt))
        if len(items) > 3:
            lines.append('…其余 %d 条见主界面日志' % (len(items) - 3))
        self.lbl_pending.setText('\n'.join(lines))
        self.lbl_pending.setVisible(True)

    def show_alarm(self, event, pixmap=None, snap_dir=None):
        self._ev = dict(event or {})
        title = '【%s】%s' % (event.get('level', '报警'),
                             event.get('task') or '监测任务')
        if event.get('repeat'):
            title += '（持续中）'
        self.lbl_title.setText(title)
        self.lbl_meta.setText('%s　监测方式：%s'
                              % (event.get('time', ''),
                                 KIND_LABELS.get(event.get('kind'), event.get('kind', ''))))
        self.lbl_text.setText(event.get('text', ''))
        ev_text = ' '.join(str(event.get('evidence') or '').splitlines()[0:3])
        if ev_text.strip():
            self.lbl_evidence.setText('画面文字：' + ev_text.strip())
            self.lbl_evidence.setVisible(True)
        else:
            self.lbl_evidence.setVisible(False)
            self.lbl_evidence.setText('')
        self._shot = ''
        self._snap_dir = snap_dir
        message = '无截图'
        if event.get('shot'):
            try:
                self._shot = checked_shot(event['shot'], snap_dir, managed_only=True)
            except (EvidenceError, OSError) as exc:
                pixmap = None
                message = str(exc) if isinstance(exc, EvidenceError) else '请检查截图目录权限'
        self.btn_shot.setEnabled(bool(self._shot))

        if pixmap is not None and not pixmap.isNull():
            self.lbl_shot.setPixmap(pixmap.scaledToWidth(420, Qt.SmoothTransformation))
        else:
            self.lbl_shot.setPixmap(QPixmap())
            self.lbl_shot.setText(message)

        self.show()
        self._place_once()
        self.raise_()
        self.activateWindow()
        self.btn_ack.setFocus()

    def _place_once(self):
        """首次出现放在主屏一角，**优先选不压住采集区域的那一角**。

        弹窗不再设"截屏隐身"（见 selfhide._must_show），所以它会真的出现在
        抓屏画面里。若正压在桌面采集区域上，帧差会以为"画面在动/不动"，
        文字判据也会读到弹窗上的字——一次报警会连带出一串假告警。
        所以先问主窗口要"采集区域在屏幕上的实际矩形"，再挑一个不重叠的角。

        只在第一次定位：之后用户自己拖到哪就留在哪。
        """
        if self._placed:
            return
        self._placed = True
        scr = QGuiApplication.primaryScreen()
        if scr is None:
            return
        g = scr.availableGeometry()
        self.adjustSize()
        w, h = self.size().width(), self.size().height()
        gap = 24
        spots = [QRect(g.right() - w - gap, g.top() + gap, w, h),
                 QRect(g.right() - w - gap, g.bottom() - h - gap, w, h),
                 QRect(g.left() + gap, g.top() + gap, w, h),
                 QRect(g.left() + gap, g.bottom() - h - gap, w, h)]
        pick = spots[0]
        for r in spots:
            if not any(r.intersects(a) for a in self._avoid):
                pick = r
                break
        self.move(pick.left(), pick.top())

    def set_avoid_rects(self, rects):
        """告诉弹窗哪些屏幕矩形不能被压住（桌面采集区域，全局坐标）。

        传进来的既可能是 QRect，也可能是 (x, y, w, h) 元组——**不能直接
        QRect(元组)**（PySide6 会当非法构造抛异常，被 except 吞掉后避让就
        悄悄失效了，实测过）。这里按长度自己拼。
        """
        out = []
        for r in (rects or []):
            try:
                if isinstance(r, QRect):
                    q = QRect(r)
                elif len(r) >= 4:
                    q = QRect(int(r[0]), int(r[1]), int(r[2]), int(r[3]))
                else:
                    continue
            except Exception:
                continue
            if q.width() > 0 and q.height() > 0:
                out.append(q)
        self._avoid = out

    # ------------------------------------------------------------------
    def dismiss(self):
        """查看清单或退出程序时只收起弹窗，不触发人工确认。"""
        self._ev = {}
        self.hide()

    def ack(self):
        """确认：先藏窗口，再（仅在还有内容时）发信号。

        顺序不能反，也不能依赖 _ev 是否为空来决定要不要 hide()：
        窗口一旦不可隐藏，用户就在屏幕上再也点不掉它（下面 closeEvent 的注释）。
        所以 hide() 无条件执行，_ev 为空只表示"没有需要回传的事件"。
        """
        ev = self._ev
        self.dismiss()
        if ev:
            self.confirmed.emit(ev)

    # QDialog 默认的 Esc 走 reject()，不会触发 closeEvent，这里改成同一套语义
    def reject(self):
        self.ack()

    def closeEvent(self, ev):
        """点标题栏的 X 也算确认，避免"关掉了但主窗口还以为是未阅"。

        **不要调 super().closeEvent()** —— QDialog 的实现里它会在窗口可见时
        调 reject()，而 reject() 又回头看 _ev：早前这里先清空 _ev 再交给父类，
        父类的 reject() 落到 ack() 上发现 _ev 是空就直接返回、没 hide()，
        于是 Qt 认为"窗口没关掉"把事件 ignore 了。表现是点一次 X 之后
        弹窗赖在屏幕上，而且因为 _ev 已经被清空，之后「确认并关闭」和 Esc
        也一起失效 —— 只有等下一条新告警才可能恢复。实测复现：
        `tests_data/repro_alarm.py` 的"点X后可见"一项。
        现在统一走 ack()（无条件 hide），然后自己 accept 事件。
        """
        self.ack()
        ev.accept()

    def clear_shot(self, message):
        self._shot = ''
        self.btn_shot.setEnabled(False)
        self.lbl_shot.setText(message)

    def _open_shot(self):
        if not self._shot:
            return
        try:
            os.startfile(checked_shot(self._shot, self._snap_dir, managed_only=True))
        except EvidenceError as exc:
            self.clear_shot(str(exc))
        except OSError:
            self.lbl_shot.setText('无法打开截图，请检查目录权限和本机看图程序')
