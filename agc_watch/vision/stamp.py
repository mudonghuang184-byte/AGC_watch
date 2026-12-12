# -*- coding: utf-8 -*-
"""指令时间/状态对比判据：比对多次采样抽出的"值"有没有变。

为什么要有第四种判据
--------------------
前三种判据各管一段盲区，但都绕不开一件事：它们看的是"像素"或"颜色"，
不是"画面上写的那个业务值"。现场真正关心的问题恰恰是业务级的——
    "调度指令还有没有在下发？下发时间还变不变？"

现场前提是"调度指令一分钟一条"。那么画面上"指令下发时间"这一列就是一个
天然的活体探针：只要 AGC 还活着，这一列的时间戳就应该在变；一旦卡死，
时间戳就停在原地。这比看秒位更贴近现场关心的故障，也比纯帧差更抗干扰——
画面上任何别的像素变化（鼠标、弹窗、其它列刷新）都不会把结论带偏。

核心机制（"对比几次采样的状态"）
--------------------------
1. 每次采样做一次 OCR，从结果里按 field 抽出"值"：
       time    抽时刻（15:03:22），适合调度指令下发时间列
       number  抽数值，适合功率/电压这类遥测
       text    整块文本，适合状态栏/告警行
       custom  用户给正则，适合特殊格式
   抽到的值就是"这次采样的状态"。
2. 抽到的值先做**归一化**（形近字还原、全角转半角、去空白），再与上一次比。
3. 与上一次不同 -> 记为"疑似变化"，先不采信；连着 samples 次读到同一新值
   才确认"状态真的变了"，并把"最后一次变化时刻"回溯到第一次读到新值那一刻。
4. 从"最后一次确认的变化时刻"起算静默时长，超过 D 秒即判定为未更新。

为什么不用"相似度"判断两个值是否相同
--------------------------------
一个很容易踩的坑：用 difflib 的相似度当判据。8 个字符的时间戳差一个字符，
相似度就有 0.875——正好落进常用的 0.85 阈值里，于是"15:03:22 变成 15:03:23"
会被当成"同一个值"，画面明明在动却被判成指令停发。

所以这里改成两条更硬的办法：
    · 抽出的值先归一化：OCR 认成的形近字（O/0、l/1、S/5…）还原成数字，
      归一化后**精确比较**；
    · 真要容忍差异，用"允许错几个字符"（tolerance，默认 0）而不是相似度，
      它是"逐位对齐后最多允许错 N 个字符"，语义上不会把一格之差算成相同。
抖动因此交给"疑似变化 + 多数表决"处理，而不是交给模糊匹配。

静默时长与"疑似变化"的关系
--------------------------
只有**确认**了变化才重置静默起点，所以 OCR 单点抖动（把 :22 读成 :27，
下一拍又读回 :22）不会掩盖卡死：
    · 抖动：回到基线 -> 疑似变化撤销 -> 静默时长照旧从最后一次真变化累加
    · 真变化：连读 samples 次同一新值 -> 确认 -> 静默起点重置
反过来，若每个采样都读到不同的新值（时标一直在跳），会直接确认为"在变"，
绝不误报"指令未下发"——现场宁可晚一点报，也不能把活着的画面判成死的。

时间口径
--------
- D（判定时长）、采样周期 T_s、以及本判据自己的检测间隔都可调。
- 报警时刻回溯到"最后一次变化 + D"，与数据卡死判据同一口径：
  采样周期只决定多久发现一次，不再往报警时间上叠加。
- 判定一成立就立刻报警，不额外等待。

读不出值时怎么办
----------------
画面卡死时 OCR 照样能读出静止的时间戳（画面没变，识别结果自然相同），
所以"读不出"通常意味着画面本身有问题（模糊、遮挡、区域框错）。
这种情况不算卡死，判据给"未读到"状态并按提示级别报一次，
由数据卡死判据去报遮挡/设备异常——两件事不混为一谈。

依赖
----
OCR 后端沿用 vision/ocr.py（Windows 自带优先，RapidOCR 可选）。
本文件不自己调识别引擎，只负责"抽值"和"比对"。
"""

import re

from . import ocr as ocr_mod

# 状态常量
ST_WARMUP = 'warmup'      # 刚启动，还没有基准值
ST_OK = '已刷新'           # 值在变，正常
ST_SAME = '未变'           # 值暂时没变，但还没到判定时长
ST_STUCK = '未更新'        # 判定为"指令未更新/数据卡死"
ST_UNREAD = '未读到'       # OCR 没抽出值（画面问题，不算卡死）

FIELDS = ('time', 'number', 'text', 'custom')
FIELD_LABELS = {
    'time': '时刻（调度指令下发时间）',
    'number': '数值（遥测/功率）',
    'text': '整块文字（状态栏）',
    'custom': '自定义正则',
}

# 时刻：15:03:22 / 15:03 / 15：03：22（OCR 常把冒号认成全角）
_TIME_RE = re.compile(r'\d{1,2}\s*[:：]\s*\d{2}(?:\s*[:：]\s*\d{2})?')
# 冒号被吃掉时的退化形式：连续 6 位数字 HHMMSS
_COMPACT_RE = re.compile(r'(?<!\d)\d{6}(?!\d)')
_NUM_RE = re.compile(r'[-+]?\d+(?:\.\d+)?')

# OCR 形近字还原表。只收"在数字位置几乎不会认错"的字对，
# 不收 T->7、A->4 这类——它们在正常英文词里太常见，误还原会制造假值。
# ø/Ø 是实测遇到的：Windows OCR 把等宽字体的 "0" 认成带斜杠的 ø，
# 后果不只是"这一位错了"，而是整串时刻匹配不上时刻正则
# （"15：ø3：22" 里 ø 不是数字，正则只捞得到末尾 "3:22"），
# 值被截断就会让比对结论失真，所以必须还原。
_DIGIT_MAP = {
    'O': '0', 'o': '0', 'D': '0', 'Q': '0', 'ø': '0', 'Ø': '0',
    'I': '1', 'l': '1', 'i': '1', '|': '1',
    'Z': '2', 'z': '2',
    'S': '5', 's': '5',
    'G': '6', 'b': '6',
    'B': '8',
    'g': '9', 'q': '9',
}


def _map_digits(s):
    """把形近字还原成数字（仅用于时间/数值抽取）。"""
    return ''.join(_DIGIT_MAP.get(ch, ch) for ch in s)


def canonical_time(s):
    """时刻归一化：去空白、全角冒号转半角、形近字还原。

    "15：O3：22" -> "15:03:22"
    """
    s = _map_digits(re.sub(r'\s+', '', s or ''))
    return s.replace('：', ':')


def canonical_number(s):
    """数值归一化：去空白、形近字还原。"""
    return _map_digits(re.sub(r'\s+', '', s or ''))


def time_seconds(s):
    """把时刻换算成"当天第几秒"，用于比较先后与单调性。

    "15:03:22" -> 54022；"15:03" -> 54180；"150322" -> 54022。
    解析不出来返回 None（不参与单调性判断）。
    """
    if not s:
        return None
    t = str(s).strip().replace('：', ':')
    parts = t.split(':')
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 3:
        h, m, sec = nums
        return h * 3600 + m * 60 + sec
    if len(nums) == 2:
        h, m = nums
        return h * 3600 + m * 60
    if len(nums) == 1 and len(t) == 6:
        h, m, sec = nums[0] // 10000, (nums[0] // 100) % 100, nums[0] % 100
        return h * 3600 + m * 60 + sec
    return None


def valid_time(s):
    """时刻是否合法（时分秒都在量程内）。

    为什么要有这一层：Windows OCR 会把 "0" 认成 "9"，
    于是 "15:03:22" 读成 "15:93:22"——分钟 93 根本不是钟点。
    这种值如果放过去参与比对，会造成两种坏结果：
    要么被当成"值变了"从而不断重置静默起点（卡死反而报不出来），
    要么被当成噪声而掩盖真实变化。
    钟表值有明确的量程，用量程把它挡在门外最省事，也最不容易出错。
    """
    t = str(s or '').strip().replace('：', ':')
    parts = t.split(':')
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return False
    if len(nums) == 3:
        h, m, sec = nums
        return 0 <= h <= 23 and 0 <= m <= 59 and 0 <= sec <= 59
    if len(nums) == 2:
        h, m = nums
        return 0 <= h <= 23 and 0 <= m <= 59
    if len(nums) == 1 and len(t) == 6:
        h, m, sec = nums[0] // 10000, (nums[0] // 100) % 100, nums[0] % 100
        return 0 <= h <= 23 and 0 <= m <= 59 and 0 <= sec <= 59
    return False


# 量程修复用的形近字对，按"实测出现频率"排序（前面优先）。
# 只用这几对，因为要修的场合是"某个字段越界"，比如分钟读成 93——
# 9 还原成 0 就回到 03，这是带斜杠的 0 最典型的误认。
_REPAIR_PAIRS = (('9', '0'), ('0', '9'), ('8', '3'), ('3', '8'),
                 ('6', '5'), ('5', '6'), ('7', '1'), ('1', '7'))


def _repair_field(field, lo, hi):
    """把一个越界的字段修回量程内；修不回来返回 None。

    只在"确实越界"时才动它，量程内的字段一律原样保留。
    """
    if not field or not field.isdigit():
        return None
    n = int(field)
    if lo <= n <= hi:
        return field
    best = None
    best_pri = 999
    for i, ch in enumerate(field):
        for pri, (a, b) in enumerate(_REPAIR_PAIRS):
            if ch != a:
                continue
            cand = field[:i] + b + field[i + 1:]
            if not cand.isdigit():
                continue
            v = int(cand)
            if lo <= v <= hi and pri < best_pri:
                best, best_pri = cand, pri
    return best


def repair_time(s):
    """把越界的时刻修回来，修不回来返回 None。

    为什么需要这一步：Windows OCR 在等宽字体上常把带斜杠的 0 认成 9，
    于是 "15:03:22" 读成 "15:93:22"。五个增强路里往往有四路都错同一个字，
    投票也救不回来——这时候若直接丢掉，画面明明活着也会被判成"读不出值"，
    卡死判据因此永远沉默。

    修的时候**只动一个字段**，而且只认少数几个高频形近字。
    判据真正需要的不是"值绝对正确"，而是"值稳定"——
    同一个错读在每帧里错得一样，那就是稳定的，照样能判出卡死。

    为什么必须限制"只错一个字段"：
      · OCR 读错一个字是常态（0 <-> 9、3 <-> 8……），修一个字是合理的；
      · 若是**两个以上**字段同时越界（比如 "99:99:99"），那多半根本不是
        "时刻读错了"，而是压根没读到时刻（乱码、串到别的字段去了）。
        这时硬修等于凭空造一个值，比"读不出值"更危险。
    宁可老实报"读不出值"——反正读不出不影响卡死判定
    （读不出不推进"最后一次变化"，静默时长照旧累加）。
    """
    t = str(s or '').strip().replace('：', ':')
    parts = t.split(':')
    if len(parts) == 3:
        ranges = [(0, 23), (0, 59), (0, 59)]
    elif len(parts) == 2:
        ranges = [(0, 23), (0, 59)]
    else:
        return None

    bad = []
    for i, p in enumerate(parts):
        lo, hi = ranges[i]
        if not p.isdigit() or not (lo <= int(p) <= hi):
            bad.append(i)
    if len(bad) != 1:
        return None

    i = bad[0]
    lo, hi = ranges[i]
    fixed = _repair_field(parts[i], lo, hi)
    if fixed is None:
        return None
    out = list(parts)
    out[i] = fixed
    return ':'.join(out)


def extract_values(text, field='time', pattern='', repair=True):
    """从 OCR 文本里抽出候选值列表（按出现顺序）。

    返回 list[str]；抽不到返回空列表。

    repair=False 时不做量程修复，只保留本来就合法的值——
    投票时先跑这一遍（没被修过的读数更可信），
    全都抽不到才退回修复版。
    """
    if not text:
        return []
    if field == 'custom':
        if not pattern:
            return []
        try:
            rx = re.compile(pattern)
        except re.error:
            return []
        try:
            found = rx.findall(text)
        except Exception:
            return []
        out = []
        for f in found:
            if isinstance(f, tuple):
                f = next((x for x in f if x), '')
            if f:
                out.append(str(f).strip())
        return out
    if field == 'text':
        # 整块文本当作一个值：去掉空白与换行，避免排版微动被当成状态变化
        norm = ocr_mod.normalize(text)
        return [norm] if norm else []
    if field == 'number':
        return [canonical_number(x) for x in _NUM_RE.findall(text)]
    # field == 'time'
    # 先做形近字还原再抽：OCR 认成 "15:O3:22" 时，
    # 不还原就匹配不到时刻正则（O 不是数字），会误判成"读不出值"。
    src = _map_digits(text)
    out = [canonical_time(x) for x in _TIME_RE.findall(src)]
    if not out:
        out = list(_COMPACT_RE.findall(src))
    # 量程处理：OCR 把带斜杠的 0 认成 9 时会读出 "15:93:22" 这种假钟点。
    #   · 量程内的，原样保留；
    #   · 量程外的，试着修回来（只动越界的那一个字段）；
    #   · 修不回来的丢掉——它对判断"值有没有变"毫无价值，
    #     留着只会搅乱"在变"与"卡死"两个结论。
    fixed = []
    for x in out:
        if not x:
            continue
        if valid_time(x):
            fixed.append(x)
            continue
        if not repair:
            continue
        rep = repair_time(x)
        if rep:
            fixed.append(rep)
    return fixed


def pick_value(values, field='time'):
    """多个候选里取"当前值"。

    时刻（field='time'）取**最大**的那个，不是最后一个。
    原因是 AGC 界面上的指令列表有两种排法：新指令在下面（旧的在上）
    或新指令在上面（旧的在下）。取最后一个只在第一种排法下正确，
    第二种排法下会一直读到最老的那条——它长时间不变，
    于是判据会以为"指令停发了"，在活着的画面上误报。
    取最大值对两种排法都成立：新指令的时间一定比旧指令大。

    其它取值（数值 / 文字 / 自定义正则）仍取最后一个：
    数值与文字在同一格里就地刷新，只有最后一个才是当前显示的。
    """
    if not values:
        return ''
    if field == 'time':
        best = ''
        best_t = None
        for v in values:
            t = time_seconds(v)
            if t is None:
                continue
            if best_t is None or t > best_t:
                best, best_t = v, t
        if best:
            return best
        return values[-1]
    return values[-1]


def diff_count(a, b, tolerance=0):
    """逐位对齐后最多允许错 tolerance 个字符。

    比相似度可靠得多：8 位时间戳差 1 位，相似度有 0.875，
    会被"0.85 阈值"当成相同；这里差 1 位就是差 1 位。
    """
    if a == b:
        return 0
    if not a or not b:
        return 999
    n = min(len(a), len(b))
    same = sum(1 for i in range(n) if a[i] == b[i])
    return max(len(a), len(b)) - same


class StampJudge(object):
    """单块 ROI 的"值是否在变"判据。"""

    def __init__(self, name='stamp', D=120.0, samples=2, field='time',
                 pattern='', tolerance=0, warmup_samples=1, ocr=None):
        self.name = name
        self.D = float(D)
        # samples = 确认一次"状态变化"需要的连续相同新值个数。
        # 1 = 一读到不同就采信（最灵敏，也最容易被 OCR 抖动带偏）
        # 2 = 连续两次读到同一新值才采信（默认，折中）
        # 3+ = 更抗抖，但要求新值连续出现，对"只变一个采样周期"的短事件会漏
        self.samples = max(1, int(samples))
        self.field = field if field in FIELDS else 'time'
        self.pattern = pattern or ''
        # 允许错几个字符仍算"同一个值"。默认 0 = 归一化后精确比较。
        self.tolerance = max(0, int(tolerance))
        self.warmup_samples = int(warmup_samples)
        self._ocr = ocr
        self._interval = 5.0

        self._prev_value = None      # 上一次确认的基线值
        self._pending_value = None    # 待确认的新值
        self._pending_since = None    # 待确认新值第一次读到的时刻
        self._pending_n = 0           # 待确认新值已连续出现几次
        self._last_change = None      # 最后一次确认的状态变化时刻
        self._same_run = 0            # 当前值已连续相同的采样次数
        self._read_fail = 0           # 连续读不出值的次数
        self._n = 0
        self._alarmed = False

        self.state = ST_WARMUP
        self.value = ''               # 最近一次抽到的值（界面展示用）
        self.raw_text = ''            # 最近一次 OCR 原文
        self.silence = 0.0            # 距最后一次确认变化的时长

    # ------------------------------------------------------------------
    def reset(self, now=None):
        self._prev_value = None
        self._pending_value = None
        self._pending_since = None
        self._pending_n = 0
        self._last_change = now
        self._same_run = 0
        self._read_fail = 0
        self._n = 0
        self._alarmed = False
        self.state = ST_WARMUP
        self.value = ''
        self.raw_text = ''
        self.silence = 0.0

    def ready(self):
        if self.field == 'custom':
            return bool(self.pattern)
        return True

    def set_interval(self, seconds):
        """告知本判据实际的采样间隔（秒），用于把"变化时刻"回溯得更准。"""
        try:
            self._interval = max(0.1, float(seconds))
        except (TypeError, ValueError):
            self._interval = 5.0

    # ------------------------------------------------------------------
    def _read(self, roi):
        """OCR 一次并抽出值。返回 (值, 说明)。

        这里用"多路投票"而不是"只取一路的识别结果"：同一块画面在
        灰度 / 局部对比 / 二值化等几路增强下会读出略有差异的结果，
        典型是等宽字体里带斜杠的 0（Consolas 就是这样）——
        一路认成 "ø"、另一路认成 "9"。真画面只有一个，差别都是某一路的错字。
        让几路各投一票、少数服从多数，那个错字就被吃掉了。

        比在业务层堆形近字表更可靠：业务层不知道"这个字本来该长什么样"，
        而 OCR 层知道"这几路本该认出同一个东西"。
        """
        if self._ocr is not None:
            texts = [self._ocr(roi) or '']
        else:
            if not ocr_mod.available():
                return '', 'OCR 不可用（%s）' % ocr_mod.status().get('note', '')
            texts = ocr_mod.recognize_variants(roi)

        # 投票：同一帧的各路增强各自抽一个值，谁占多数谁说了算。
        # 票数相同时取第一个（靠前的路是核心三路，优先级更高）。
        #
        # 分两轮是有讲究的：第一轮只认"本来就合法"的读数，
        # 全都没抽到才用第二轮（把越界的值修回来）。
        # 理由是"没被修过"更可信——万一某个字段读错了、
        # 恰好修回来变成另一个真值，两个真值就会撞在一起。
        best, votes, order = self._vote(texts, repair=False)
        if not best:
            best, votes, order = self._vote(texts, repair=True)
        if not best:
            self.raw_text = texts[0] if texts else ''
            return '', '未从识别结果里抽出%s' % FIELD_LABELS.get(self.field, '值')

        # 留一份能说明"这一路认出来的原文"作为证据
        for text in texts:
            vals = extract_values(text, self.field, self.pattern, repair=True)
            if vals and pick_value(vals, self.field) == best:
                self.raw_text = text
                break
        else:
            self.raw_text = texts[0] if texts else ''

        note = '识别到：%s' % self.raw_text.strip()[:60]
        if len(order) > 1:
            note += '（%d 路一致）' % votes[best]
        return best, note

    def _vote(self, texts, repair=True):
        """在多路识别结果里投票选出值。返回 (值, 票数, 候选顺序)。"""
        votes = {}
        order = []
        for text in texts:
            vals = extract_values(text, self.field, self.pattern, repair=repair)
            if not vals:
                continue
            v = pick_value(vals, self.field)
            if not v:
                continue
            if v not in votes:
                votes[v] = 0
                order.append(v)
            votes[v] += 1
        if not votes:
            return '', {}, []
        best = max(order, key=lambda v: votes[v])
        return best, votes, order

    def _same(self, a, b):
        """两个值是否算"同一个"。

        时刻（field='time'）**不吃字符容错**，按解析出的时刻精确比较。
        原因很实在：钟表每秒钟都在走，"15:03:22 变成 15:03:23" 只差一个字符。
        若允许错 1 个字符，这一格之差就被当成"没变"，
        于是活着的画面反倒被判成"指令未下发"。
        实测：容错=1 时活画面误报 4 次、容错=2 时误报 1 次。

        OCR 认错字的问题不在这里解决，而是在**抽值层**解决：
        多路增强投票（几路里错字只有一票，少数服从多数）+
        时刻量程修复（"15:93:22" 修回 "15:03:22"）。
        抽出来的值本身已经干净了，比对层就该老老实实精确比。
        残余的单点抖动由"疑似变化 + 多数表决 + 第三值直判"处理。

        其它取值（数值 / 文字 / 自定义正则）没有"每秒钟都在走"这条性质，
        仍按用户配的容错计数逐位比较：
        逐位对齐后最多允许错 N 位，语义上不会把一格之差算成相同。
        """
        if a == b:
            return True
        if not a or not b:
            return False
        if self.field == 'time':
            ta, tb = time_seconds(a), time_seconds(b)
            if ta is not None and tb is not None:
                return ta == tb
            return False
        return diff_count(a, b, self.tolerance) <= self.tolerance

    def _confirm(self, value, now):
        """确认状态确实变了，并把"最后一次变化时刻"回溯到第一次看到新值那一刻。

        回溯的意义：采样周期只决定多久发现一次，变化本身发生的时刻
        不该因为"要连读两次才敢确认"而被推迟一个采样周期。
        """
        self._last_change = self._pending_since if self._pending_since is not None else now
        self._prev_value = value
        self._pending_value = None
        self._pending_since = None
        self._pending_n = 0
        self._same_run = 1

    # ------------------------------------------------------------------
    def update(self, roi_bgr, now=None):
        now = 0.0 if now is None else float(now)
        self._n += 1
        if self._last_change is None:
            self._last_change = now

        if roi_bgr is None or getattr(roi_bgr, 'size', 0) == 0:
            return self._verdict(now, ST_UNREAD, '区域无效')

        value, note = self._read(roi_bgr)
        if not value:
            self._read_fail += 1
            # 读不出值不推进"最后一次变化"：画面本身出问题时没有"值变了"这回事，
            # 交给遮挡/设备判据去报，两件事不混为一谈。
            self.state = ST_UNREAD
            return self._verdict(now, ST_UNREAD, note)

        self._read_fail = 0
        self.value = value

        if self._prev_value is None:
            # 第一次读到值：建立基准，此刻算作"最后一次变化"
            self._prev_value = value
            self._same_run = 1
            self.state = ST_WARMUP if self._n <= self.warmup_samples else ST_OK
            return self._verdict(now, self.state, '基准值：%s' % value)

        if self._same(value, self._prev_value):
            # 与基线相同：状态没变。撤销可能存在的疑似变化（回到基线 = 抖动）。
            self._same_run += 1
            self._pending_value = None
            self._pending_since = None
            self._pending_n = 0
        else:
            # 与基线不同：疑似变化。
            self._same_run = 1
            if self._pending_value is None:
                # 第一次看到偏离基线的值
                self._pending_value = value
                self._pending_since = now
                self._pending_n = 1
            elif self._same(value, self._pending_value):
                # 又读到同一个新值：疑似变化正在积累
                self._pending_n += 1
                if self._pending_n >= self.samples:
                    # 连续 samples 次读到同一新值 -> 确认状态真的变了
                    self._confirm(value, now)
            else:
                # 读到一个既不是基线、也不是待确认值的第三个值：
                # 说明这个值在持续变化（界面是活的），直接确认变化。
                # 这一条很重要：若每个采样都读到不同的新值（时标一直跳），
                # 旧逻辑会一直"待确认"、静默时长一直累加，最后误报"指令未下发"。
                # 现场宁可晚一点报，也不能把活着的画面判成死的。
                self._confirm(value, now)

        # 静默时长：从"最后一次确认的变化"起算。
        # 只有确认了变化才重置起点，所以 OCR 单点抖动不会掩盖卡死。
        self.silence = max(0.0, now - self._last_change)

        if self.silence >= self.D:
            self.state = ST_STUCK
        elif self._pending_value is None and self._same_run >= self.samples:
            self.state = ST_SAME
        else:
            self.state = ST_OK

        return self._verdict(now, self.state,
                             '%s｜连续 %d 次未变，距判定 %ds'
                             % (value, self._same_run,
                                int(max(0, self.D - self.silence))))

    # ------------------------------------------------------------------
    def _verdict(self, now, state, note):
        alarm = False
        if state == ST_STUCK and not self._alarmed:
            alarm = True
            self._alarmed = True
        elif state != ST_STUCK:
            self._alarmed = False
        self.state = state
        if self._last_change is not None:
            self.silence = max(0.0, now - self._last_change)
        # 报警时刻回溯到"最后一次变化 + D"：采样只决定多久发现一次。
        trigger_t = (self._last_change + self.D
                     if state == ST_STUCK and self._last_change is not None else now)
        return {
            'name': self.name,
            't': now,
            'trigger_t': trigger_t,
            'state': state,
            'alarm': alarm,
            'ratio': 0.0,
            'silence': self.silence,
            'countdown': max(0.0, self.D - self.silence),
            'value': self.value,
            'text': self.raw_text,
            'detail': note,
        }
