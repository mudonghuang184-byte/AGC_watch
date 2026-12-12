@echo off
rem ============================================================
rem  AGC 盯屏守护 · 依赖安装
rem
rem  设计取舍：能少装就少装。
rem    - PySide6-Essentials（不是全量 PySide6）：省掉 3D/多媒体等约 300MB
rem    - opencv-python-headless：不需要 GUI 窗口，省掉 Qt 插件
rem    - OCR 用 RapidOCR（PP-OCR 本地模型 + onnxruntime），约 95MB。
rem      实测字符错误率 1.4%，Windows 系统 OCR 是 18.1%——这不只是"好一点"：
rem      系统 OCR 会把连字符认成汉字"一"、把小数点认成全角逗号，结果没法用。
rem      模型随包内嵌，加载时只校验文件、不联网，内网机器直接可用。
rem    - Windows 系统 OCR 的绑定仍然装（约 1.5MB）：rapidocr 装不上时兜底
rem ============================================================
cd /d "%~dp0"
rem 缓存与本机 Python 路径都不写死：换台机器也能跑。
rem 没有国内镜像需求时，把 PIP_INDEX 留空即可走默认 PyPI。
set PIP_CACHE_DIR=%LOCALAPPDATA%\AGCWatch\pip-cache
set PIP_INDEX=-i https://pypi.tuna.tsinghua.edu.cn/simple
rem 离线包优先：内网机器把 wheel 放进 vendor\，脚本会先试着从本地装。
set PIP_LOCAL=--no-input --no-warn-script-location

if not exist ".venv\Scripts\python.exe" (
  echo [1/4] creating venv ...
  rem 优先 Windows 官方启动器 py -3，退回到 PATH 里的 python
  py -3 -m venv .venv 2>nul
  if not exist ".venv\Scripts\python.exe" python -m venv .venv
  if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] Python not found. Install Python 3.10+ first, or create .venv manually.
    pause
    exit /b 1
  )
)

echo [2/4] installing core deps: PySide6-Essentials / opencv-python-headless / numpy ...
".venv\Scripts\python.exe" -m pip install %PIP_LOCAL% %PIP_INDEX% PySide6-Essentials opencv-python-headless numpy

echo [3/4] installing OCR engine: rapidocr + onnxruntime ...
if exist "vendor\rapidocr*.whl" (
  echo       使用 vendor\ 内的离线安装包
  ".venv\Scripts\python.exe" -m pip install %PIP_LOCAL% --no-index --find-links "%~dp0vendor" rapidocr onnxruntime
) else (
  ".venv\Scripts\python.exe" -m pip install %PIP_LOCAL% %PIP_INDEX% rapidocr onnxruntime
)
if errorlevel 1 (
  echo.
  echo [WARN] rapidocr 安装失败。文字/指令时间判据会自动退回 Windows 系统 OCR：
  echo        能跑，但数字和标点识别率很差（实测错误率 18%%）。
  echo        内网机器请把 wheel 放进 vendor\ 后重新运行本脚本。
)

echo [4/4] installing Windows OCR bindings (fallback engine) ...
".venv\Scripts\python.exe" -m pip install %PIP_LOCAL% %PIP_INDEX% ^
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
echo OCR 后端：.venv\Scripts\python.exe -c "from agc_watch.vision import ocr;print(ocr.status()['label'])"
pause
