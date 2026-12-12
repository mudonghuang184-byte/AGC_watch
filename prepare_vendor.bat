@echo off
rem ============================================================
rem  AGC 盯屏守护 · OCR 离线包备料
rem
rem  用在一台**能上网**的机器上：把 OCR 需要的 wheel 全部下到 vendor\，
rem  之后把整个项目（含 vendor\）拷到内网机器，双击 install_deps.bat 即可，
rem  安装过程不再联网。
rem
rem  注意：vendor\ 里的机型要与目标机一致（都是 Windows 64 位 + 同一个
rem  Python 大版本，例如都用 3.13）。onnxruntime 的 wheel 是按版本分的，
rem  下错版本到现场会报 "no matching distribution"。
rem ============================================================
cd /d "%~dp0"
set PIP_INDEX=-i https://pypi.tuna.tsinghua.edu.cn/simple
if not exist "vendor" mkdir vendor

echo 正在下载 OCR 依赖到 vendor\ ...
".venv\Scripts\python.exe" -m pip download %PIP_INDEX% ^
  --only-binary=:all: ^
  -d vendor ^
  rapidocr onnxruntime

if errorlevel 1 (
  echo.
  echo [ERROR] 下载失败。检查网络，或换一个镜像：
  echo         set PIP_INDEX=-i https://mirrors.aliyun.com/pypi/simple/
  pause
  exit /b 1
)

echo.
echo 完成。vendor\ 现在有：
dir /b vendor
echo.
echo 下一步：把整个项目目录（含 vendor\）拷到内网机器，
echo         在那边运行 install_deps.bat。
pause
