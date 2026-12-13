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
    'warmup': ('初始化', '#8A8F98'),
    'moving': ('正常', '#2E9E5B'),
    'frozen': ('卡死', '#D24B4A'),
    'blocked': ('遮挡', '#D24B4A'),
    'luma_suspend': ('亮度突变', '#C99A2E'),
    '投入': ('投入', '#2E9E5B'),
    '退出': ('退出', '#D24B4A'),
    '不确定': ('不确定', '#C99A2E'),
    # 参考图比对模式下的结论
    '一致': ('一致', '#2E9E5B'),
    '偏离': ('偏离', '#D24B4A'),
    '未出现': ('未出现', '#2E9E5B'),
    '已出现': ('已出现', '#D24B4A'),
    # "文字抽不出来"这类中间态（卡死判据的文字证据会用）
    '未读到': ('未读到', '#C99A2E'),
    '未配置': ('未配置', '#8A8F98'),
    'unconfigured': ('未配置', '#8A8F98'),
    'disabled': ('已停用', '#8A8F98'),
    '正常': ('正常', '#2E9E5B'),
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
    text, color = STATE_STYLE.get(state, (state or '—', '#8A8F98'))
    if healthy is False and state not in ('disabled', 'unconfigured', 'warmup'):
        color = '#D24B4A'
    return text, color


QSS = """
/* 字体与字号都不要写在 QSS 里：
   - QWidget + font-family 列表会让 Qt 选到无中文字形的族；
   - font-size 用 px 时，窗口被 DPI 缩放后中文会渲染成方块。
   两者统一由 QApplication.setFont() 设置。

   V6 视觉重构（简约 / 高级 / 流畅）：只动中性色系统与交互态，
   判据三色（卡死橙/状态蓝/文字紫）与语义色（正常绿/异常红/
   注意黄/未配置灰）保持原样 —— 它们是功能信号，换色会造成误读。
   所有 hex 都对应 DESIGN-SPEC.md 的 token，改动请同步那份文档。 */
QMainWindow, QDialog { background: #F5F6F8; }
QToolBar { background: #FFFFFF; border: 0; border-bottom: 1px solid #E5E7EB; padding: 7px 10px; spacing: 5px; }
/* 工具栏里的按钮实体是 QPushButton（见 main_window._build_ui），不是 QToolButton。
   早前只写了 QToolBar QToolButton 规则，等于整组 hover/checked 态从未生效。
   两种控件一起覆盖；状态色走 token：hover=bg，pressed/checked=brand-soft。 */
QToolBar QPushButton, QToolBar QToolButton { border-radius: 6px; color: #1F2430; cursor: pointer; }
QToolBar QToolButton { padding: 7px 12px; }
QToolBar QPushButton:hover, QToolBar QToolButton:hover { background: #F5F6F8; border-color: #C9CED6; }
QToolBar QPushButton:pressed, QToolBar QToolButton:pressed { background: #E8F0FA; color: #1B5FA8; }
QToolBar QPushButton:checked, QToolBar QToolButton:checked { background: #E8F0FA; color: #1B5FA8; border-color: #C4D9EF; }
QStatusBar { background: #FFFFFF; border-top: 1px solid #E5E7EB; color: #6B7280; }
QGroupBox { background: #FFFFFF; border: 1px solid #E5E7EB; border-radius: 10px; margin-top: 10px;
            padding: 10px 10px 8px 10px; font-weight: 500; color: #1F2430; }
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; color: #6B7280; }
QScrollArea { border: 0; background: transparent; }
QTableWidget { background: #FFFFFF; border: 1px solid #E5E7EB; border-radius: 10px;
               gridline-color: #F0F1F3; selection-background-color: #E8F0FA;
               selection-color: #1F2430; }
QHeaderView::section { background: #FAFBFC; border: 0; border-bottom: 1px solid #E5E7EB;
                       padding: 6px 6px; color: #6B7280; font-weight: 500; }
QLineEdit, QComboBox {
    background: #FFFFFF; border: 1px solid #E5E7EB; border-radius: 6px;
    padding: 4px 7px; min-height: 22px; color: #1F2430;
    selection-background-color: #D6E6F7; selection-color: #1F2430; }
QLineEdit:focus, QComboBox:focus { border-color: #1B5FA8; }
QLineEdit[readOnly="true"] { background: #FAFBFC; color: #6B7280; }

/* 可编辑下拉框（任务行的多选判据）内嵌文本框：必须透明，
   否则会出现"框里套一个框"，而且行高被撑高。右侧留出箭头宽度。 */
QComboBox QLineEdit {
    background: transparent; border: 0; padding: 0; margin: 0;
    color: #1F2430; selection-background-color: #D6E6F7; }
QComboBox { padding: 3px 20px 3px 7px; }

/* 数字框只设最小高度，不要重设 border / border-radius。
   一旦用 QSS 改边框，Qt 会按"样式路径"重新计算子控件区域，
   Fusion 自绘的上下箭头就被边框裁掉，实测只剩两个折角，很难看。 */
QSpinBox, QDoubleSpinBox { min-height: 22px; }

/* 下拉框：弹出列表必须单独配色，否则白字白底看不清。
   注意不要给 ::drop-down 设 border:0 + width —— 那会把 Fusion 自绘的
   下拉箭头抹掉，控件看起来就像一行普通文字，用户根本不知道能点。 */
QComboBox QAbstractItemView {
    background-color: #FFFFFF; color: #1F2430;
    border: 1px solid #C9CED6; border-radius: 8px;
    padding: 4px; outline: 0;
    selection-background-color: #E8F0FA; selection-color: #1B5FA8; }
QComboBox QAbstractItemView::item { min-height: 26px; padding: 3px 8px; }
QComboBox QAbstractItemView::item:hover { background-color: #F0F5FC; color: #1B5FA8; }

QPushButton { background: #FFFFFF; border: 1px solid #E5E7EB; border-radius: 6px; padding: 6px 13px; color: #1F2430; }
QPushButton:hover { border-color: #C9CED6; background: #FAFBFC; }
/* 按下态比 hover 再沉一级，给出明确的"点到了"反馈；只动颜色，不动尺寸 */
QPushButton:pressed { background: #E8F0FA; border-color: #1B5FA8; color: #1B5FA8; }
QPushButton:disabled { color: #9CA3AF; border-color: #F0F1F3; background: #FAFBFC; }
QPushButton#primary { background: #1B5FA8; border-color: #1B5FA8; color: #FFFFFF; }
QPushButton#primary:hover { background: #17508C; border-color: #17508C; }
QPushButton#primary:pressed { background: #134473; border-color: #134473; color: #FFFFFF; }
QPushButton#danger { background: #FFFFFF; border-color: #E0A9A9; color: #B33A3A; }
QPushButton#danger:hover { background: #FDECEA; border-color: #DC2626; color: #B3261E; }
QPushButton#danger:pressed { background: #F9DAD7; border-color: #B3261E; }
QPushButton#ok { background: #2E9E5B; border-color: #2E9E5B; color: #FFFFFF; }
QPushButton#ok:hover { background: #288A4F; border-color: #288A4F; }
QPushButton#ok:pressed { background: #1F7040; border-color: #1F7040; }
QPushButton#warn { background: #FFFFFF; border-color: #E3C88A; color: #8A5A00; }
QPushButton#warn:hover { background: #FDF4E3; border-color: #D97706; }
QPushButton#warn:pressed { background: #FBEBC9; border-color: #B45309; }
QPushButton#flat { border: 0; background: transparent; color: #1B5FA8; padding: 4px 7px; }
QPushButton#flat:hover { background: #F0F5FC; }
QPushButton#flat:pressed { background: #E8F0FA; color: #17508C; }
/* 带下拉菜单的紧凑按钮（日志… / 确认…）：文字色按链接处理，去掉边框，
   但**保留** menu-indicator —— 抹掉它就看不出这里能展开了。 */
QToolButton#flat { border: 0; background: transparent; color: #1B5FA8; padding: 3px 4px; }
QToolButton#flat:hover { background: #F0F5FC; border-radius: 6px; }
QToolButton#flat:pressed { background: #E8F0FA; }
/* 可切换按钮（"隐藏任务"这类）：按下态要能看出来，否则用户不知道现在是开还是关 */
QPushButton:checked { background: #E8F0FA; border-color: #C4D9EF; color: #1B5FA8; }
QPushButton:checked:hover { background: #DCEAF9; border-color: #1B5FA8; }
QPushButton#flat:checked { background: #E8F0FA; color: #1B5FA8; }
QPushButton#flat:checked:hover { background: #DCEAF9; }
/* ID 选择器比 :disabled 更具体，不单独写一条的话，禁用的红色按钮看起来还能点 */
QPushButton#primary:disabled, QPushButton#danger:disabled,
QPushButton#ok:disabled, QPushButton#warn:disabled, QPushButton#flat:disabled {
    color: #9CA3AF; background: #FAFBFC; border-color: #F0F1F3; }

QCheckBox { spacing: 6px; color: #1F2430; }
QFrame#taskRow { background: #FFFFFF; border: 1px solid #E5E7EB; border-radius: 10px; }
QFrame#taskRow:hover { border-color: #C9CED6; background: #FAFBFC; }
QFrame#taskRow[selected="true"] { border: 1px solid #1B5FA8; background: #F0F5FC; }
QLabel#hint { color: #9CA3AF; }
QLabel#sectionTitle { color: #1F2430; font-weight: 500; }
QTabWidget::pane { border: 1px solid #E5E7EB; border-radius: 10px; background: #FFFFFF; top: 0px; }
QTabBar::tab { background: transparent; border: 1px solid transparent; border-bottom: 0;
               padding: 7px 14px; margin-right: 2px; color: #6B7280;
               border-top-left-radius: 6px; border-top-right-radius: 6px; }
QTabBar::tab:selected { color: #1B5FA8; background: #FFFFFF;
                        border-color: #E5E7EB; border-bottom-color: #FFFFFF;
                        font-weight: 600; }
QTabBar::tab:hover { color: #1B5FA8; }
QSlider::groove:horizontal { height: 4px; background: #E5E7EB; border-radius: 2px; }
QSlider::handle:horizontal { background: #1B5FA8; width: 12px; margin: -5px 0; border-radius: 6px; }

/* 判据勾选小开关（任务行上的"卡死/状态/文字"）：
   具体颜色由 Python 按勾选状态与健康度逐个设置（QSS 拿不到动态色）。 */
QToolButton#chip {
    border-radius: 9px; padding: 1px 10px; min-height: 17px;
    border: 1px dashed #C9CED6; background: #FFFFFF; color: #6B7280; cursor: pointer; }
QToolButton#chip:hover { border-color: #1B5FA8; color: #1F2430; }
QToolButton#chip:pressed { background: #E8F0FA; }
QToolButton#chip:checked { border: 1px solid transparent; }
QToolButton#chip:disabled { color: #9CA3AF; border-color: #E5E7EB; cursor: default; }

/* 配置弹窗里可勾选的分组：标题左侧带勾选框 */
QGroupBox#checkBox { margin-top: 12px; padding-top: 12px; }
QGroupBox#checkBox::title { left: 8px; padding: 0 2px; }

/* 任务行上的"文字：事故总"这类配置摘要标签。
   与运行态徽标区分开：徽标是实心色块，这个用淡紫底 —— 一眼能看出
   "这是配置"而不是"现在报了异常"。 */
QLabel#scopeTag {
    color: #5B48C8; background: #F2EEFE; border: 1px solid #E0D8FB;
    border-radius: 9px; padding: 0 7px; }

/* 右侧"选中任务"里的配置摘要块：淡紫底，跟下面灰色的实时指标区分开 */
QLabel#scopeSummary {
    color: #5B48C8; background: #F7F4FE; border: 1px solid #EDE7FD;
    border-radius: 6px; padding: 4px 8px; }

/* 右侧"设置"侧栏：白底卡片，和分组框同色系；滚动区透明，
   否则 QScrollArea 会自己刷一层灰底，看起来像嵌套了两层容器。 */
QWidget#sidePanel { background: #FFFFFF; border: 1px solid #E5E7EB; border-radius: 10px; }
QWidget#sidePanel QScrollArea, QWidget#sidePanel QScrollArea > QWidget {
    background: transparent; }
QSplitter::handle { background: transparent; }
QSplitter::handle:hover { background: #E5E7EB; }
QSplitter::handle:pressed { background: #C9CED6; }
QSplitter::handle:horizontal { width: 6px; }
QSplitter::handle:vertical { height: 6px; }
"""
