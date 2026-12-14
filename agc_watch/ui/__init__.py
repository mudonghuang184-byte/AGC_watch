# -*- coding: utf-8 -*-
"""界面层：配色表与全局样式。

关于下拉框"看不清内容"：Qt 的弹出列表是一个独立的 QAbstractItemView，
QSS 里只写 QComboBox 不会作用到它，弹出层会用系统默认调色板，
在自定义白底样式下就出现"白字白底"。所以下面必须单独给
QComboBox QAbstractItemView 指定背景色、文字色和选中色。
"""

KIND_COLORS = {
    'freeze': '#E8912D',
    'state': '#3B82C4',
    'text': '#7A5AF8',
}

KIND_LABELS = {
    'freeze': '数据卡死',
    'state': '状态变化',
    'text': '特定文字',
}

KIND_HINTS = {
    'freeze': '画面长时间不变即报警（适合时钟秒位、刷新计数）',
    'state': '压板等开关量的投入/退出变化即报警（按颜色判别）',
    'text': '区域内出现指定文字即报警（模板比对，可换 OCR）',
}

# 勾选式判据：任务行上的小开关用简称，配置弹窗里用全称
CHECK_SHORT = {
    'freeze': '卡死',
    'state': '状态',
    'text': '文字',
}

CHECK_HINTS = {
    'freeze': '这块区域多久不变就报警',
    'state': '这块区域的压板/开关量是否保持在期望状态',
    'text': '这块区域是否出现指定文字（模板或 OCR）',
}

# 判据状态 -> (中文, 颜色)
STATE_STYLE = {
    'warmup': ('初始化', '#52677A'),
    'moving': ('正常', '#126B4A'),
    'frozen': ('卡死', '#B32B34'),
    'blocked': ('遮挡', '#B32B34'),
    'luma_suspend': ('亮度突变', '#895700'),
    '投入': ('投入', '#126B4A'),
    '退出': ('退出', '#B32B34'),
    '不确定': ('不确定', '#895700'),
    # 参考图比对模式下的结论
    '一致': ('一致', '#126B4A'),
    '偏离': ('偏离', '#B32B34'),
    '未出现': ('未出现', '#126B4A'),
    '已出现': ('已出现', '#B32B34'),
    # "文字抽不出来"这类中间态（卡死判据的文字证据会用）
    '未读到': ('未读到', '#895700'),
    '未配置': ('未配置', '#52677A'),
    'unconfigured': ('未配置', '#52677A'),
    'disabled': ('已停用', '#52677A'),
    '正常': ('正常', '#126B4A'),
}

# 日志级别配色：(文字色, 背景色)
LEVEL_STYLE = {
    '严重': ('#B3261E', '#FDECEA'),
    '警告': ('#8A5A00', '#FDF4E3'),
    '信息': ('#4A5361', '#FFFFFF'),
    '恢复': ('#1B6E3C', '#EAF6EF'),
}

STATE_COLORS = dict((k, v[1]) for k, v in STATE_STYLE.items())
STATE_TEXT = dict((k, v[0]) for k, v in STATE_STYLE.items())


def state_style(state, healthy=None):
    """取状态的显示文字与颜色；healthy 为 False 时强制红色（如期望投入实际退出）。"""
    text, color = STATE_STYLE.get(state, (state or '—', '#52677A'))
    if healthy is False and state not in ('disabled', 'unconfigured', 'warmup'):
        color = '#B32B34'
    return text, color


def verdict_style(verdict, enabled=True):
    """单判据的 label 可能是 warmup 等内部状态码，多判据保留汇总结论。"""
    if not enabled:
        return STATE_STYLE['disabled']
    state = verdict.get('state') or '未采样'
    text, color = state_style(state, verdict.get('healthy'))
    label = verdict.get('label')
    return (label if label and label != state else text), color


def badge_style(color='#52677A'):
    return 'color:#FFFFFF;background:%s;border-radius:4px;padding:0 5px;' % color


QSS = """
/* 字体和字号由 QApplication.setFont 统一处理，避免中文回退和 DPI 异常。 */
QMainWindow, QDialog { background: #EDF1F5; color: #172B3C; }
QToolBar { background: #FFFFFF; border: 0; border-bottom: 1px solid #CBD6DF;
    padding: 9px 10px; spacing: 4px; }
QToolBar::separator { background: #D5DFE8; width: 1px; margin: 5px 6px; }
QStatusBar { background: #FFFFFF; border-top: 1px solid #D5DFE8;
    color: #455A6D; padding: 2px 8px; }
QStatusBar::item { border: 0; }
QGroupBox { background: #FFFFFF; border: 1px solid #D1DAE3; border-radius: 5px;
    margin-top: 10px; padding: 10px 10px 8px; font-weight: 600; color: #20384B; }
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; }
QGroupBox#section { margin-top: 0; padding: 27px 1px 1px; }
QGroupBox#section::title { subcontrol-position: top left; top: 6px; padding: 0; }
QGroupBox#checkBox { margin-top: 12px; padding-top: 12px; }
QGroupBox#checkBox::title { left: 8px; padding: 0 2px; }
QScrollArea { border: 0; background: transparent; }
QWidget#monitorStage { background: #14161A; }
QTableWidget { background: #FFFFFF; color: #21384B; border: 1px solid #DCE4EB;
    border-radius: 3px; gridline-color: #E6ECF1;
    selection-background-color: #DCEBFB; selection-color: #132F48; }
QHeaderView::section { background: #F2F5F8; border: 0;
    border-bottom: 1px solid #DCE4EB; padding: 4px; color: #495F72; font-weight: 600; }
QLineEdit, QComboBox { background: #FFFFFF; border: 1px solid #BCCBD8;
    border-radius: 4px; padding: 4px 7px; min-height: 22px; color: #172B3C;
    selection-background-color: #CDE5FF; selection-color: #172B3C; }
QLineEdit[readOnly="true"] { background: #F4F7F9; color: #506476; }
QLineEdit:hover, QComboBox:hover { border-color: #849DB2; }
QLineEdit:focus, QComboBox:focus { border-color: #135EA8; }
QComboBox { padding: 3px 20px 3px 7px; }
/* 多选框内嵌的只读输入框不能有第二条边框。保留 Fusion 的下拉和数字箭头。 */
QComboBox QLineEdit { background: transparent; border: 0; padding: 0; margin: 0;
    color: #172B3C; selection-background-color: #CDE5FF; }
QSpinBox, QDoubleSpinBox { min-height: 22px; }
QComboBox QAbstractItemView { background-color: #FFFFFF; color: #172B3C;
    border: 1px solid #BCCBD8; padding: 4px;
    selection-background-color: #E3EFFD; selection-color: #134E8D; }
QComboBox QAbstractItemView::item { min-height: 26px; padding: 3px 8px; }
QComboBox QAbstractItemView::item:hover { background-color: #EBF3FC; color: #134E8D; }

QPushButton { background: #FFFFFF; border: 1px solid #C1CFDC; border-radius: 4px;
    padding: 6px 12px; color: #20384B; }
QToolBar QPushButton { background: transparent; border-color: transparent;
    padding: 7px 9px; min-height: 18px; }
QPushButton:hover { border-color: #96AEC4; background: #F1F6FB; }
QPushButton:checked { background: #E5F0FF; border-color: #A6C7EC; color: #104F91; }
QPushButton:checked:hover, QPushButton:pressed { background: #D8E9FD;
    border-color: #548AC1; color: #104F91; }
QPushButton#primary { background: #135EA8; border-color: #135EA8; color: #FFFFFF;
    font-weight: 600; padding-left: 13px; padding-right: 13px; }
QPushButton#primary:hover { background: #104F91; border-color: #104F91; }
QPushButton#primary:pressed { background: #0B3E74; border-color: #0B3E74; }
QPushButton#danger { background: #FFFFFF; border-color: #E4B5B8; color: #AC2530; }
QPushButton#danger:hover { background: #FDECEE; border-color: #BF3843; }
QPushButton#danger:pressed { background: #FBDADC; }
QPushButton#ok { background: #EBF7F1; border-color: #ACD9C4; color: #126945; }
QPushButton#ok:hover { background: #DAF0E6; border-color: #4B9273; }
QPushButton#ok:pressed { background: #C1E6D4; }
QPushButton#warn { background: #FFFAED; border-color: #E2CA94; color: #815409; }
QPushButton#warn:hover { background: #FFF0CE; border-color: #A76B02; }
QPushButton#warn:pressed { background: #FBE7B8; }
QPushButton#flat, QToolButton#flat { background: transparent; color: #135EA8;
    border: 1px solid transparent; border-radius: 4px; padding: 4px 6px; }
QToolButton#flat { padding: 3px 5px; }
QPushButton#flat:hover, QToolButton#flat:hover { background: #ECF4FD; }
QPushButton#flat:pressed, QToolButton#flat:pressed, QPushButton#flat:checked {
    background: #DCEBFD; color: #124B85; }
QToolBar QPushButton#flat { padding: 7px; }
QPushButton:focus, QPushButton#flat:focus, QToolButton#flat:focus,
QPushButton#danger:focus, QPushButton#ok:focus, QPushButton#warn:focus {
    border-color: #135EA8; }
QPushButton#primary:focus { border-color: #082F54; }
QPushButton:disabled, QPushButton#primary:disabled, QPushButton#danger:disabled,
QPushButton#ok:disabled, QPushButton#warn:disabled, QPushButton#flat:disabled,
QComboBox:disabled, QLineEdit:disabled { color: #7A8997; border-color: #E0E6EB;
    background: #F2F5F8; }
QCheckBox { spacing: 6px; color: #20384B; }
QCheckBox:disabled { color: #7A8997; }

QFrame#taskRow { background: white; border-left: 3px solid transparent;
    border-bottom: 1px solid #E4EBF0; }
QFrame#taskRow:hover { background: #F4F8FC; }
QFrame#taskRow[selected="true"] { background: #E9F3FF; border-left-color: #1768BA; }
QFrame#taskRow QLineEdit, QFrame#taskRow QComboBox { padding-top: 2px; padding-bottom: 2px; }
QFrame#taskRow QPushButton { padding: 4px 5px; }
QFrame#taskRow QPushButton#danger { background: transparent; border-color: transparent; }
QFrame#taskRow QPushButton#danger:hover { background: #FDECEE; border-color: #E4B5B8; }
QFrame#taskRow QPushButton#danger:focus { border-color: #135EA8; }
QLabel#hint, QLabel#scopeSummary { color: #516779; }
QLabel#sectionTitle { color: #172B3C; font-weight: 600; }
QLabel#scopeTag { color: #354F68; padding: 0 6px; border-right: 1px solid #CCD9E3; }
QLabel#runState { border-radius: 4px; padding: 7px 10px; font-weight: 600; }
QWidget#sidePanel { background: #FFFFFF; border: 1px solid #D1DAE3; border-radius: 5px; }
QWidget#sidePanel QLabel#sectionTitle { padding-bottom: 2px; }
QPushButton#addTask { color: #115DA5; border-color: #8EB8E0; padding: 7px; }
QPushButton#addTask:focus { border-color: #135EA8; }
QPushButton#addTask:disabled { background: #F2F5F8; border-color: #E0E6EB; color: #7A8997; }
QTabWidget::pane { border: 1px solid #D1DAE3; background: #FFFFFF; top: 0; }
QTabBar::tab { background: transparent; padding: 8px 14px; margin-right: 2px;
    border-bottom: 2px solid transparent; color: #516779; }
QTabBar::tab:selected { color: #135EA8; background: #FFFFFF; border-bottom-color: #135EA8; }
QTabBar::tab:hover { color: #135EA8; }
QSlider::groove:horizontal { height: 4px; background: #D7E1EA; border-radius: 2px; }
QSlider::handle:horizontal { background: #135EA8; width: 14px; margin: -5px 0; border-radius: 7px; }
QSplitter::handle { background: transparent; }
QSplitter::handle:hover { background: #CBDCEB; }
QSplitter::handle:pressed { background: #97BDE3; }
QSplitter::handle:horizontal { width: 6px; }
QSplitter::handle:vertical { height: 6px; }
"""
