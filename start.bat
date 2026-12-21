@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
title 云台书屋 · 电子书采集台
set "PYTHONUTF8=1"

if exist ".venv\Scripts\python.exe" goto check_deps
if exist ".venv" (
    echo 现有 .venv 缺少 Scripts\python.exe，请检查复制的环境。已停止启动。
    exit /b 1
)

where py >nul 2>nul
if errorlevel 1 (
    where python >nul 2>nul
    if errorlevel 1 (
        echo.
        echo 未找到 Python。请先安装 Python 3.10 或更高版本，并勾选 "Add Python to PATH"。
        echo.
        pause
        exit /b 1
    )
    set "PY_BOOT=python"
) else (
    set "PY_BOOT=py -3"
)

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] 正在创建虚拟环境...
    %PY_BOOT% -m venv .venv
    if errorlevel 1 (
        echo 创建虚拟环境失败，请检查 Python 安装。
        pause
        exit /b 1
    )
)

:check_deps
".venv\Scripts\python.exe" -c "import sys; print(sys.executable)"
if errorlevel 1 (
    echo 项目 Python 无法运行，请检查 .venv\pyvenv.cfg 指向的基础 Python 是否存在。
    exit /b 1
)
echo [2/3] 检查运行依赖...
".venv\Scripts\python.exe" -c "import requests, bs4, httpx, h2, charset_normalizer" >nul 2>nul
if errorlevel 1 (
    echo 正在安装依赖，首次运行可能需要一两分钟...
    ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --retries 5 --timeout 30 -r requirements.txt
    if errorlevel 1 (
        echo.
        echo 依赖安装失败。请检查网络后重试，或手动执行：
        echo   .venv\Scripts\python.exe -m pip install -r requirements.txt
        echo.
        pause
        exit /b 1
    )
)

echo [3/3] 正在启动后台服务...
echo 浏览器将自动打开；如果没有打开，请访问 http://127.0.0.1:8111/
echo 停止服务：在本窗口按 Ctrl+C，或另开窗口运行 stop.bat。
".venv\Scripts\python.exe" app.py --open %*
if errorlevel 1 pause
endlocal
