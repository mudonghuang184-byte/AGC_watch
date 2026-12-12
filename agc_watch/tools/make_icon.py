# -*- coding: utf-8 -*-
"""生成应用图标文件：assets/agc.ico（多尺寸）与 assets/agc_256.png。

用法：
    python -m agc_watch.tools.make_icon

改图形只需改 ui/icon.py 里的 draw()，再跑一次本脚本即可。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from PySide6.QtWidgets import QApplication           # noqa: E402

from agc_watch.ui.icon import ICO_PATH, PNG_PATH, SIZES, draw, write_ico  # noqa: E402


def main():
    app = QApplication.instance() or QApplication(sys.argv)
    pixmaps = [draw(s) for s in SIZES]
    write_ico(ICO_PATH, pixmaps)
    pixmaps[-1].save(PNG_PATH, 'PNG')
    print('已生成：')
    for p in (ICO_PATH, PNG_PATH):
        print('  %s  %d KB' % (p, os.path.getsize(p) // 1024))
    app.quit()
    return 0


if __name__ == '__main__':
    sys.exit(main())
