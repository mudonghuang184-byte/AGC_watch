@echo off
rem ============================================================
rem  AGC 盯屏守护 · 依赖安装
rem
rem  设计取舍：能少装就少装。
rem    - PySide6-Essentials（不是全量 PySide6）：省掉 3D/多媒体等约 300MB
rem    - opencv-python-headless：不需要 GUI 窗口，省掉 Qt 插件
rem    - OCR 用 Windows 系统自带的 Windows.Media.Ocr，
rem      只装几个 pywinrt 绑定（合计约 1.5MB，不落模型文件），
rem      不装 rapidocr/onnxruntime 那套两三百兆的东西。
rem ============================================================
cd /d "%~dp0"
rem 缓存与本机 Python 路径都不写死：换台机器也能跑。
rem 没有国内镜像需求时，把 PIP_INDEX 留空即可走默认 PyPI。
set PIP_CACHE_DIR=%LOCALAPPDATA%\AGCWatch\pip-cache
set PIP_INDEX=-i https://pypi.tuna.tsinghua.edu.cn/simple

if not exist ".venv\Scripts\python.exe" (
  echo [1/3] creating venv ...
  rem 优先 Windows 官方启动器 py -3，退回到 PATH 里的 python
  py -3 -m venv .venv 2>nul
  if not exist ".venv\Scripts\python.exe" python -m venv .venv
  if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] Python not found. Install Python 3.10+ first, or create .venv manually.
    pause
    exit /b 1
  )
)

echo [2/3] installing core deps: PySide6-Essentials / opencv-python-headless / numpy ...
".venv\Scripts\python.exe" -m pip install --no-input %PIP_INDEX% PySide6-Essentials opencv-python-headless numpy

echo [3/3] installing OCR bindings for Windows built-in OCR ...
".venv\Scripts\python.exe" -m pip install --no-input %PIP_INDEX% ^
  winrt-runtime ^
  winrt-Windows.Media.Ocr ^
  winrt-Windows.Globalization ^
  winrt-Windows.Graphics.Imaging ^
  winrt-Windows.Storage.Streams ^
  winrt-Windows.Foundation ^
  winrt-Windows.Foundation.Collections

echo.
echo 依赖安装完成。启动：start_gui.bat
echo 自检：.venv\Scripts\python.exe -m agc_watch.tools.selftest
pause
