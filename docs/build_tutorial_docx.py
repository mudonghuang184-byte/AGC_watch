# -*- coding: utf-8 -*-
"""把 docs/手机告警通知配置教程.md 转成可直接发给场站的 Word 文档。

用法：  ./.venv/Scripts/python.exe docs/build_tutorial_docx.py
源文件是 md（唯一可维护版本），本脚本只负责排版，改文字请改 md。
"""
import os
import re
import sys

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, 'docs', '手机告警通知配置教程.md')
DST = os.path.join(ROOT, 'docs', 'AGC盯屏守护_手机告警通知配置教程.docx')

FONT_CN = '微软雅黑'
FONT_MONO = 'Consolas'
GRAY = RGBColor(0x6B, 0x72, 0x80)
DARK = RGBColor(0x1F, 0x24, 0x30)
ACCENT = RGBColor(0x1D, 0x4E, 0xD8)


# ---------------------------------------------------------------- 基础排版
def set_cn_font(run, name=FONT_CN):
    run.font.name = name
    run._element.rPr.rFonts.set(qn('w:eastAsia'), name)


def style_font(style, name=FONT_CN, size=None, bold=None, color=None):
    style.font.name = name
    if size:
        style.font.size = Pt(size)
    if bold is not None:
        style.font.bold = bold
    if color is not None:
        style.font.color.rgb = color
    rpr = style.element.get_or_add_rPr()
    rfonts = rpr.find(qn('w:rFonts'))
    if rfonts is None:
        rfonts = OxmlElement('w:rFonts')
        rpr.append(rfonts)
    rfonts.set(qn('w:eastAsia'), name)
    rfonts.set(qn('w:ascii'), name)
    rfonts.set(qn('w:hAnsi'), name)


def shade(paragraph, hex_color):
    pPr = paragraph._p.get_or_add_pPr()
    shd = OxmlElement('w:shd')
    shd.set(qn('w:val'), 'clear')
    shd.set(qn('w:color'), 'auto')
    shd.set(qn('w:fill'), hex_color)
    pPr.append(shd)


def cell_shade(cell, hex_color):
    tcPr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement('w:shd')
    shd.set(qn('w:val'), 'clear')
    shd.set(qn('w:color'), 'auto')
    shd.set(qn('w:fill'), hex_color)
    tcPr.append(shd)


def repeat_header(row):
    trPr = row._tr.get_or_add_trPr()
    el = OxmlElement('w:tblHeader')
    el.set(qn('w:val'), 'true')
    trPr.append(el)


CONTENT_W = 16.6  # cm，A4 减去左右页边距


def layout_table(table, cols):
    """固定列宽：两列按 32/68 分，三列按 22/34/44 分，其余均分。"""
    if cols == 2:
        ratio = [0.32, 0.68]
    elif cols == 3:
        ratio = [0.24, 0.32, 0.44]
    else:
        ratio = [1.0 / cols] * cols
    table.autofit = False
    tblPr = table._tbl.tblPr
    tblW = OxmlElement('w:tblW')
    tblW.set(qn('w:w'), '5000')
    tblW.set(qn('w:type'), 'pct')
    tblPr.append(tblW)
    layout = OxmlElement('w:tblLayout')
    layout.set(qn('w:type'), 'fixed')
    tblPr.append(layout)
    rows = table.rows
    for ri, row in enumerate(rows):
        for ci in range(cols):
            row.cells[ci].width = Cm(CONTENT_W * ratio[ci])
        # 行内不允许被分页劈开
        trPr = row._tr.get_or_add_trPr()
        cant = OxmlElement('w:cantSplit')
        trPr.append(cant)
        # 除最后一行外与下一行同页，整张表尽量不跨页
        if ri < len(rows) - 1:
            for cell in row.cells:
                for para in cell.paragraphs:
                    para.paragraph_format.keep_with_next = True


def add_footer_page_number(section):
    """页脚居中：第 N 页。"""
    p = section.footer.paragraphs[0]
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER

    def _txt(s):
        run = p.add_run(s)
        set_cn_font(run)
        run.font.size = Pt(8.5)
        run.font.color.rgb = GRAY

    def _field(code):
        run = p.add_run()
        begin = OxmlElement('w:fldChar')
        begin.set(qn('w:fldCharType'), 'begin')
        instr = OxmlElement('w:instrText')
        instr.set(qn('xml:space'), 'preserve')
        instr.text = ' %s ' % code
        end = OxmlElement('w:fldChar')
        end.set(qn('w:fldCharType'), 'end')
        run._r.append(begin)
        run._r.append(instr)
        run._r.append(end)
        run.font.size = Pt(8.5)
        run.font.color.rgb = GRAY

    _txt('第 ')
    _field('PAGE')
    _txt(' 页')


TOKEN_RE = re.compile(r'(\*\*.+?\*\*|`[^`]+?`)')



def add_rich(paragraph, text, size=None, color=None, bold_all=False):
    """处理 **加粗** 与 `行内代码` 两种标记，允许粗体里套行内代码。"""
    for part in TOKEN_RE.split(text):
        if not part:
            continue
        if part.startswith('**') and part.endswith('**'):
            inner = part[2:-2]
            run = paragraph.add_run(inner)
            run.bold = True
            if inner.startswith('`') and inner.endswith('`') and len(inner) > 1:
                # **`code`**：粗体 + 等宽，去掉反引号本身
                run.text = inner[1:-1]
                run.font.name = FONT_MONO
                run._element.rPr.rFonts.set(qn('w:eastAsia'), FONT_MONO)
                run.font.color.rgb = RGBColor(0xB4, 0x2C, 0x2C)
            else:
                set_cn_font(run)
        elif part.startswith('`') and part.endswith('`'):
            run = paragraph.add_run(part[1:-1])
            run.font.name = FONT_MONO
            run._element.rPr.rFonts.set(qn('w:eastAsia'), FONT_MONO)
            run.font.color.rgb = RGBColor(0xB4, 0x2C, 0x2C)
        else:
            run = paragraph.add_run(part)
            set_cn_font(run)
            if bold_all:
                run.bold = True
        if size:
            run.font.size = Pt(size)
        if color is not None and not (part.startswith('`') and part.endswith('`')):
            run.font.color.rgb = color


# ---------------------------------------------------------------- 解析与渲染
def build():
    if not os.path.exists(SRC):
        sys.exit('源文件不存在：%s' % SRC)
    with open(SRC, encoding='utf-8') as fp:
        lines = fp.read().splitlines()

    doc = Document()
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Cm(21.0), Cm(29.7)
    sec.left_margin = sec.right_margin = Cm(2.2)
    sec.top_margin = Cm(2.2)
    sec.bottom_margin = Cm(2.0)
    add_footer_page_number(sec)

    style_font(doc.styles['Normal'], size=10.5, color=DARK)
    doc.styles['Normal'].paragraph_format.line_spacing = 1.35
    doc.styles['Normal'].paragraph_format.space_after = Pt(6)
    style_font(doc.styles['Heading 1'], size=17, bold=True, color=DARK)
    style_font(doc.styles['Heading 2'], size=14, bold=True, color=ACCENT)
    style_font(doc.styles['Heading 3'], size=12, bold=True, color=DARK)
    doc.styles['Heading 1'].paragraph_format.space_before = Pt(0)
    doc.styles['Heading 2'].paragraph_format.space_before = Pt(16)
    doc.styles['Heading 3'].paragraph_format.space_before = Pt(10)

    i, n = 0, len(lines)
    first_h1 = True
    while i < n:
        raw = lines[i]
        line = raw.rstrip()

        # 分隔线
        if line.strip() in ('---', '***'):
            i += 1
            continue

        # 代码块
        if line.startswith('```'):
            i += 1
            buf = []
            while i < n and not lines[i].startswith('```'):
                buf.append(lines[i])
                i += 1
            i += 1
            for code in buf:
                p = doc.add_paragraph()
                p.paragraph_format.left_indent = Cm(0.6)
                p.paragraph_format.right_indent = Cm(0.3)
                p.paragraph_format.space_after = Pt(0)
                p.paragraph_format.line_spacing = 1.1
                run = p.add_run(code if code else ' ')
                run.font.name = FONT_MONO
                run._element.rPr.rFonts.set(qn('w:eastAsia'), FONT_MONO)
                run.font.size = Pt(9)
                run.font.color.rgb = RGBColor(0x2B, 0x31, 0x3C)
                shade(p, 'F4F5F7')
            if buf:
                # 代码块与下文之间留一点白，不再插入空段落
                p.paragraph_format.space_after = Pt(10)
            continue

        # 表格
        if line.startswith('|'):
            block = []
            while i < n and lines[i].startswith('|'):
                block.append(lines[i])
                i += 1
            rows = []
            for r in block:
                cells = [c.strip() for c in r.strip().strip('|').split('|')]
                if all(re.fullmatch(r':?-{2,}:?', c or '-') for c in cells):
                    continue
                rows.append(cells)
            if not rows:
                continue
            # 让表格前的那句引导语跟着表格走，避免标题孤立在页底
            if doc.paragraphs:
                doc.paragraphs[-1].paragraph_format.keep_with_next = True
            cols = max(len(r) for r in rows)
            table = doc.add_table(rows=0, cols=cols)
            table.style = 'Table Grid'
            table.alignment = WD_TABLE_ALIGNMENT.CENTER
            for ri, cells in enumerate(rows):
                cells = cells + [''] * (cols - len(cells))
                row = table.add_row()
                for ci, txt in enumerate(cells):
                    cell = row.cells[ci]
                    cell.paragraphs[0].paragraph_format.space_after = Pt(2)
                    cell.paragraphs[0].paragraph_format.line_spacing = 1.15
                    add_rich(cell.paragraphs[0], txt, size=9.5,
                             color=DARK, bold_all=(ri == 0))
                    if ri == 0:
                        cell_shade(cell, 'EDF1F7')
                if ri == 0:
                    repeat_header(row)
            layout_table(table, cols)
            gap = doc.add_paragraph()
            gap.paragraph_format.space_after = Pt(0)
            gap.paragraph_format.line_spacing = Pt(6)
            continue

        # 引用 / 警示：连续多行合并成一段，避免逐行撑出大空隙
        if line.startswith('> '):
            buf = []
            while i < n and lines[i].startswith('>'):
                buf.append(lines[i].lstrip('>').strip())
                i += 1
            buf = [seg for seg in buf if seg]
            if not buf:
                continue
            p = doc.add_paragraph()
            p.paragraph_format.left_indent = Cm(0.5)
            p.paragraph_format.right_indent = Cm(0.3)
            p.paragraph_format.space_before = Pt(8)
            p.paragraph_format.space_after = Pt(8)
            p.paragraph_format.line_spacing = 1.3
            for k, seg in enumerate(buf):
                if k:
                    p.add_run().add_break()
                add_rich(p, seg, size=9.5, color=RGBColor(0x7A, 0x4A, 0x10))
            shade(p, 'FDF4E3')
            continue

        # 标题
        m = re.match(r'^(#{1,4})\s+(.*)$', line)
        if m:
            level, text = len(m.group(1)), m.group(2).strip()
            if level == 1:
                h = doc.add_heading(level=1)
                h.alignment = WD_ALIGN_PARAGRAPH.CENTER
                run = h.add_run(text)
                set_cn_font(run)
                if first_h1:
                    first_h1 = False
                    p = doc.add_paragraph()
                    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                    p.paragraph_format.space_after = Pt(14)
                    r2 = p.add_run('AGC 画面卡死视觉监测软件 · 场站分发文档')
                    set_cn_font(r2)
                    r2.font.size = Pt(9)
                    r2.font.color.rgb = GRAY
            else:
                h = doc.add_heading(level=min(level, 3))
                h.paragraph_format.keep_with_next = True
                run = h.add_run(text)
                set_cn_font(run)
            i += 1
            continue

        # 列表
        m = re.match(r'^(\s*)[-*]\s+(.*)$', line)
        if m:
            p = doc.add_paragraph(style='List Bullet')
            p.paragraph_format.space_after = Pt(2)
            p.paragraph_format.line_spacing = 1.3
            add_rich(p, m.group(2), size=10.5, color=DARK)
            i += 1
            continue

        m = re.match(r'^(\s*)(\d+)\.\s+(.*)$', line)
        if m:
            p = doc.add_paragraph()
            p.paragraph_format.left_indent = Cm(0.75)
            p.paragraph_format.first_line_indent = Cm(-0.75)
            p.paragraph_format.space_after = Pt(2)
            p.paragraph_format.line_spacing = 1.3
            num = p.add_run('%s. ' % m.group(2))
            set_cn_font(num)
            num.bold = True
            num.font.size = Pt(10.5)
            num.font.color.rgb = ACCENT
            add_rich(p, m.group(3), size=10.5, color=DARK)
            i += 1
            continue

        # 空行
        if not line.strip():
            i += 1
            continue

        # 正文
        p = doc.add_paragraph()
        add_rich(p, line.strip(), size=10.5, color=DARK)
        i += 1

    doc.save(DST)
    print('生成成功：%s' % DST)
    print('大小：%.1f KB' % (os.path.getsize(DST) / 1024.0))
    try:
        d = Document(DST)
        print('段落数 %d，表格数 %d' % (len(d.paragraphs), len(d.tables)))
    except Exception as exc:  # noqa: BLE001
        print('回读校验失败：%s' % exc)


if __name__ == '__main__':
    build()
