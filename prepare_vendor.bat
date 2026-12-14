@echo off
setlocal
rem ============================================================
rem  AGC 盯屏守护 · 全部运行依赖离线备料
rem
rem  仅在可联网的备料机上运行。按 requirements.txt 下载全部 wheel 并离线预检。
rem  在交付前组装、验证完整便携运行环境，不把开发机的 .venv 当成便携包。
rem
rem  注意：vendor\ 里的机型要与目标机一致（都是 Windows 64 位 + 同一个
rem  Python 大版本，例如都用 3.13）。onnxruntime 的 wheel 是按版本分的，
rem  下错版本到现场会报 "no matching distribution"。
rem ============================================================
cd /d "%~dp0" || exit /b 1
set PIP_INDEX=-i https://pypi.tuna.tsinghua.edu.cn/simple
set "PYTHON=python"
if exist ".venv\Scripts\python.exe" set "PYTHON=.venv\Scripts\python.exe"
if not exist "vendor" mkdir vendor

echo 正在下载运行依赖到 vendor\ ...
"%PYTHON%" -m pip download %PIP_INDEX% ^
  --only-binary=:all: ^
  -d vendor ^
  -r requirements.txt

if errorlevel 1 (
  echo.
  echo [ERROR] 下载失败。检查网络，或换一个镜像：
  echo         set PIP_INDEX=-i https://mirrors.aliyun.com/pypi/simple/
  pause
  exit /b 1
)

call install_deps.bat --check
if errorlevel 1 (
  pause
  exit /b 1
)

echo.
echo 完成。vendor\ 现在有：
dir /b vendor
echo.
echo 下一步：在交付前的组装环境中运行 install_deps.bat 并验证断网运行。
pause
exit /b 0
