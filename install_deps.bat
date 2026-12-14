@echo off
setlocal
rem ============================================================
rem  AGC 盯屏守护 · 仅供交付前离线组装和检查，不在被监测主机上运行。
rem  install_deps.bat --check 只验证本地 wheel 闭包，不创建环境、不安装。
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
cd /d "%~dp0" || exit /b 1
set "PIP_CONFIG_FILE=NUL"
set "PIP_FLAGS=--isolated --disable-pip-version-check --no-input --no-cache-dir"
set "LOCAL_WHEELS=--no-index --find-links=vendor --only-binary=:all: -r requirements.txt"
set "PYTHON=python"
if exist ".venv\Scripts\python.exe" set "PYTHON=.venv\Scripts\python.exe"
if not exist "vendor\*.whl" goto failed

rem 忽略现有环境和缓存，确保本地轮子能独立解析出所有间接依赖。
echo [1/3] Checking offline wheels ...
"%PYTHON%" -m pip %PIP_FLAGS% install --dry-run --ignore-installed %LOCAL_WHEELS%
if errorlevel 1 goto failed
if /i "%~1"=="--check" exit /b 0

echo [2/3] Building local environment ...
if not exist ".venv\Scripts\python.exe" (
  "%PYTHON%" -m venv .venv
  if errorlevel 1 goto failed
)
".venv\Scripts\python.exe" -m pip %PIP_FLAGS% install %LOCAL_WHEELS%
if errorlevel 1 goto failed

echo [3/3] Checking runtime dependencies ...
".venv\Scripts\python.exe" -m pip %PIP_FLAGS% check
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -c "import cv2, numpy, PySide6.QtWidgets, rapidocr, onnxruntime, winrt.windows.media.ocr"
if errorlevel 1 goto failed
echo 依赖检查完成。交付前请在断网净机验证便携运行环境及 start_gui.bat。
pause
exit /b 0

:failed
echo [ERROR] 离线检查或组装失败。请核对 Python 版本，在备料机运行 prepare_vendor.bat 补齐 vendor 后重试。
if /i not "%~1"=="--check" pause
exit /b 1
