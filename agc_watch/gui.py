# -*- coding: utf-8 -*-
"""GUI 入口：

    python -m agc_watch.gui

首次运行会在项目根目录生成 agc_config.json，并带一套四区域示例布局。
把窗口关掉不会退出程序（常驻托盘），要退出请用托盘菜单。
"""

import sys

from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication

from .ui.icon import app_icon
from .ui.main_window import MainWindow

APP_ID = 'ZhongGuangHe.AGC.Watchdog'
SERVER_NAME = 'ZhongGuangHe.AGC.Watchdog.instance'


def _set_app_user_model_id():
    """让任务栏用我们自己的图标，而不是 python.exe 的图标。

    Windows 按 AppUserModelID 分组窗口；不设置的话，任务栏上显示的是
    解释器图标，双击图标启动的 exe 和源码运行的窗口也会并成两组。
    """
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except Exception:
        pass


def _notify_running_instance():
    """单实例守卫：已有实例在跑就把它唤到前台并返回 True。

    为什么用 QLocalSocket 而不是系统互斥量：常驻托盘的窗口往往被最小化、
    甚至藏在托盘里。只做"锁"的话用户双击图标只会看到"已在运行"，
    却找不到窗口在哪。这里顺手把已有窗口拉到前台，才是真正解决问题的提醒。

    探测失败（残留的命名管道、权限异常）一律按"没有实例"处理：
    宁可多开一次，也不能让用户彻底打不开软件。
    """
    from PySide6.QtCore import QCoreApplication
    from PySide6.QtNetwork import QLocalSocket
    sock = QLocalSocket()
    sock.connectToServer(SERVER_NAME)
    if not sock.waitForConnected(300):
        return False
    try:
        sock.write(b'raise')
        sock.flush()
        sock.waitForBytesWritten(300)
    except Exception:
        pass
    sock.disconnectFromServer()
    return True


def _serve_single_instance(win):
    """当前进程作为唯一实例：监听命名管道，收到 raise 就把窗口唤到前台。"""
    from PySide6.QtNetwork import QLocalServer
    srv = QLocalServer()
    # 上次进程崩溃常留下同名管道，先清掉，否则 listen 会一直失败
    QLocalServer.removeServer(SERVER_NAME)
    if not srv.listen(SERVER_NAME):
        return None

    def _on_new_connection():
        while srv.hasPendingConnections():
            conn = srv.nextPendingConnection()
            try:
                conn.readyRead.connect(lambda c=conn: c.readAll())
                conn.disconnected.connect(conn.deleteLater)
            except Exception:
                pass
        # 第二个实例发来请求：把主窗口从托盘/最小化里恢复出来
        win.showNormal()
        win.raise_()
        win.activateWindow()

    srv.newConnection.connect(_on_new_connection)
    return srv


def main(argv=None):
    """入口。包一层兜底：start_gui.bat 用 pythonw 启动，没有控制台，
    未捕获的异常只会让进程静默退出（用户看到的就是"点了没反应"）。
    这里把栈写进 logs/crash_*.log，并尽量弹个窗指个路。
    """
    try:
        return _run(argv)
    except Exception:
        import traceback
        path = _write_crash_log(traceback.format_exc())
        try:
            from PySide6.QtWidgets import QApplication, QMessageBox
            if QApplication.instance() is not None:
                box = QMessageBox()
                box.setWindowTitle('AGC 盯屏守护 启动失败')
                box.setIcon(QMessageBox.Critical)
                box.setText('程序启动时出错，没能打开窗口。')
                box.setInformativeText(
                    '详细信息已写入：\n%s\n\n把那个文件发给维护人员即可定位。' % path
                    if path else '详细信息写入日志失败，请从命令行运行查看报错：\n'
                    'python -m agc_watch.gui')
                box.setStandardButtons(QMessageBox.Ok)
                box.exec()
        except Exception:
            pass
        return 1


def _write_crash_log(text):
    import os
    import time
    try:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        folder = os.path.join(root, 'logs')
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, 'crash_%s.log' % time.strftime('%Y%m%d_%H%M%S'))
        with open(path, 'w', encoding='utf-8') as f:
            f.write(text)
        return path
    except Exception:
        return ''


def _run(argv=None):
    app = QApplication(argv if argv is not None else sys.argv)
    app.setApplicationName('AGC 盯屏守护')
    app.setOrganizationName('中广核新能源湖北公司')
    _set_app_user_model_id()
    app.setWindowIcon(app_icon())
    # Fusion 风格不受 Windows 主题影响，QSS 表现最稳定（原生风格下圆角/边框常失效）
    app.setStyle('Fusion')
    # 中文字体必须用 setFont 设置；写进 QSS 的 font-family 列表会导致中文变方块
    app.setFont(QFont('Microsoft YaHei UI', 9))
    app.setQuitOnLastWindowClosed(False)

    # 单实例：已有实例在跑就提醒并把它唤到前台，本进程直接退出
    if _notify_running_instance():
        from PySide6.QtWidgets import QMessageBox
        box = QMessageBox()
        box.setWindowTitle('AGC 盯屏守护已在运行')
        box.setIcon(QMessageBox.Information)
        box.setText('程序已经打开，请勿重复启动。')
        box.setInformativeText('已尝试把正在运行的窗口唤到前台。\n'
                              '如果没看到窗口，请检查任务栏或屏幕右下角的托盘图标。')
        box.setStandardButtons(QMessageBox.Ok)
        box.exec()
        return 0

    win = MainWindow()
    win.show()
    # server 必须持有引用，否则会被回收、管道随之关闭
    win._instance_server = _serve_single_instance(win)
    _warm_ocr_async(win)
    return app.exec()


def _warm_ocr_async(win):
    """后台把 OCR 模型预热好，别让第一轮判定去付那 4 秒的初始化钱。

    首次建 onnxruntime session + 一次推理实测要 4~5 秒（读模型、图优化、算子预热）。
    放在这里做的好处是不占用 UI 线程，也不影响用户点"开始监测"之后的感觉；
    预热失败不影响什么——真正调用时还有一次懒加载的机会。

    win 必须由调用方传进来：本函数会被 main() 里的局部变量调用，
    直接引用名字会 NameError（pythonw 无控制台，表现为"点了没反应"）。

    为什么用 threading.Thread 而不是 QThread：
        预热窗口有 4~5 秒，用户完全可能在这期间就关掉程序。QThread 对象
        被销毁时如果还在跑，Qt 会直接 abort 整个进程（0xC0000409），
        表现为"一启动就闪退"。这里跑的是纯 CPU 的 OCR 初始化，不碰任何
        Qt 对象，用 daemon 线程最合适：退出时不用等它，也不会崩。
    """
    import threading

    def _work():
        try:
            from .vision import ocr as ocr_mod
            ocr_mod.warm_up()
        except Exception:
            pass            # 预热是纯优化，任何异常都不该冒到界面上

    th = threading.Thread(target=_work, name='ocr-warm', daemon=True)
    th.start()
    win._ocr_warm_thread = th



if __name__ == '__main__':
    sys.exit(main())
