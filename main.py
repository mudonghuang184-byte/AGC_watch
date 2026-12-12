# -*- coding: utf-8 -*-
"""PyCharm 直接运行入口，等价于 python -m agc_watch.gui。

依赖（PySide6 + OpenCV）装在项目内的 .venv 里：
- PyCharm 里把解释器设为 .venv\\Scripts\\python.exe，然后直接运行本文件；
- 或双击 start_gui.bat（用 pythonw 启动，无控制台窗口）。
"""

import sys


def main():
    try:
        from agc_watch.gui import main as gui_main
    except ImportError as exc:
        sys.stderr.write(
            '缺少依赖：%s\n'
            '请把 PyCharm 解释器指向 .venv\\Scripts\\python.exe，'
            '或双击 start_gui.bat 启动；\n'
            '首次使用可双击 install_deps.bat 自动安装。\n' % exc)
        return 2
    return gui_main()


if __name__ == '__main__':
    sys.exit(main())
