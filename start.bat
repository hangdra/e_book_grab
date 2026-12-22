@echo off
rem 启动云台书屋电子书采集台（Windows 唯一的启动脚本）。
rem 用法见 --help。默认同时启动本机合成，--no-tts 只运行书屋；--fast 启用 GPU 优化配置。
rem 默认监听所有网卡：局域网只能访问合成 API；加 --lan 后局域网可访问全部页面。
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0"
title 云台书屋 · 电子书采集台
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "ROOT=%~dp0"
if "!ROOT:~-1!"=="\" set "ROOT=!ROOT:~0,-1!"
set "SELF=%~f0"
set "VENV_PY=%ROOT%\.venv\Scripts\python.exe"

rem 默认值
set "WEB_HOST=0.0.0.0"
set "WEB_PORT=8111"
set "TTS_MODE=1"
set "FAST_MODE=0"
set "LAN_MODE=0"
set "CHECK_ONLY=0"
set "DETACH=0"
set "OPEN_BROWSER=1"
set "NEW_VENV=0"
set "BATCH_SIZE=32"
set "GRAPH_FRAMES=40000"
set "CHILD=0"
if defined EBOOK_START_DETACHED set "CHILD=1"
set "EBOOK_START_DETACHED="

:parse
if "%~1"=="" goto parsed
set "ARG=%~1"
if /i "!ARG!"=="--help" goto usage
if /i "!ARG!"=="-h" goto usage
if /i "!ARG!"=="/?" goto usage
if /i "!ARG!"=="--host" goto opt_host
if /i "!ARG!"=="--port" goto opt_port
if /i "!ARG!"=="--tts" goto opt_tts
if /i "!ARG!"=="--no-tts" goto opt_no_tts
if /i "!ARG!"=="--tts-port" goto removed_tts_port
if /i "!ARG!"=="--lan" goto opt_lan
if /i "!ARG!"=="--fast" goto opt_fast
if /i "!ARG!"=="--batch-size" goto opt_batch_size
if /i "!ARG!"=="--graph-frames" goto opt_graph_frames
if /i "!ARG!"=="--check" goto opt_check
if /i "!ARG!"=="--detach" goto opt_detach
if /i "!ARG!"=="--open" goto opt_open
if /i "!ARG!"=="--no-open" goto opt_no_open
if /i "!ARG:~0,7!"=="--host=" goto opt_host_eq
if /i "!ARG:~0,7!"=="--port=" goto opt_port_eq
if /i "!ARG:~0,11!"=="--tts-port=" goto removed_tts_port
if /i "!ARG:~0,13!"=="--batch-size=" goto opt_batch_size_eq
if /i "!ARG:~0,15!"=="--graph-frames=" goto opt_graph_frames_eq
echo 未知参数：!ARG!
echo 使用 --help 查看可用参数。
exit /b 2

:opt_host
if "%~2"=="" goto missing_host
set "WEB_HOST=%~2"
shift
shift
goto parse

:opt_host_eq
set "VAL=!ARG:~7!"
if "!VAL!"=="" goto missing_host
set "WEB_HOST=!VAL!"
shift
goto parse

:opt_port
if "%~2"=="" goto missing_port
call :parse_uint "%~2" 1 65535
if errorlevel 1 goto bad_port
set "WEB_PORT=!NUM!"
shift
shift
goto parse

:opt_port_eq
set "VAL=!ARG:~7!"
call :parse_uint "!VAL!" 1 65535
if errorlevel 1 goto bad_port
set "WEB_PORT=!NUM!"
shift
goto parse

:opt_tts
set "TTS_MODE=1"
shift
goto parse

:opt_no_tts
set "TTS_MODE=0"
set "FAST_MODE=0"
shift
goto parse

:opt_lan
set "LAN_MODE=1"
shift
goto parse

:opt_fast
set "FAST_MODE=1"
set "TTS_MODE=1"
shift
goto parse

:opt_batch_size
if "%~2"=="" goto missing_batch_size
call :parse_uint "%~2" 1 32
if errorlevel 1 goto bad_batch_size
set "BATCH_SIZE=!NUM!"
set "FAST_MODE=1"
set "TTS_MODE=1"
shift
shift
goto parse

:opt_batch_size_eq
set "VAL=!ARG:~13!"
call :parse_uint "!VAL!" 1 32
if errorlevel 1 goto bad_batch_size
set "BATCH_SIZE=!NUM!"
set "FAST_MODE=1"
set "TTS_MODE=1"
shift
goto parse

:opt_graph_frames
if "%~2"=="" goto missing_graph_frames
call :parse_uint "%~2" 1 200000
if errorlevel 1 goto bad_graph_frames
set "GRAPH_FRAMES=!NUM!"
set "FAST_MODE=1"
set "TTS_MODE=1"
shift
shift
goto parse

:opt_graph_frames_eq
set "VAL=!ARG:~15!"
call :parse_uint "!VAL!" 1 200000
if errorlevel 1 goto bad_graph_frames
set "GRAPH_FRAMES=!NUM!"
set "FAST_MODE=1"
set "TTS_MODE=1"
shift
goto parse

:opt_check
set "CHECK_ONLY=1"
set "FAST_MODE=1"
set "TTS_MODE=1"
shift
goto parse

:opt_detach
if "!CHILD!"=="0" set "DETACH=1"
shift
goto parse

:opt_open
set "OPEN_BROWSER=1"
shift
goto parse

:opt_no_open
set "OPEN_BROWSER=0"
shift
goto parse

:parsed
if !CHECK_ONLY!==1 (
    set "FAST_MODE=1"
    set "TTS_MODE=1"
)
rem 需要在新窗口启动时，把原始参数交给子窗口；子窗口通过标记忽略 --detach，避免递归。
if !CHECK_ONLY!==0 if !DETACH!==1 (
    set "EBOOK_START_DETACHED=1"
    echo 正在新窗口启动…
    start "云台书屋" cmd /d /c call "!SELF!" %*
    exit /b 0
)

set "APP_ARGS=--host !WEB_HOST! --port !WEB_PORT!"
if !TTS_MODE!==1 set "APP_ARGS=!APP_ARGS! --tts"
if !LAN_MODE!==1 set "APP_ARGS=!APP_ARGS! --lan"
if !OPEN_BROWSER!==1 set "APP_ARGS=!APP_ARGS! --open"

rem 准备 Python 环境。--fast 和 --check 需要已经准备好的 .venv，不在检查时重新创建。
if exist "%VENV_PY%" goto python_ready
if exist "%ROOT%\.venv" goto bad_venv
if !FAST_MODE!==0 if !CHECK_ONLY!==0 goto create_venv
echo 未找到 %VENV_PY%。
echo 请先准备包含合成依赖的 .venv，或去掉 --fast / --check 后运行，让脚本创建基础环境。
exit /b 1

:create_venv
where py >nul 2>nul
if errorlevel 1 goto try_python
set "PY_BOOT=py -3"
goto have_base_python
:try_python
where python >nul 2>nul
if errorlevel 1 goto no_python
set "PY_BOOT=python"
:have_base_python
echo [1/3] 正在创建虚拟环境...
%PY_BOOT% -m venv "%ROOT%\.venv"
if errorlevel 1 (
    echo 创建虚拟环境失败，请检查 Python 安装。
    pause
    exit /b 1
)
set "NEW_VENV=1"
goto python_ready

:no_python
echo.
echo 未找到 Python。请先安装 Python 3.10 或更高版本，并勾选 "Add Python to PATH"。
echo.
pause
exit /b 1

:bad_venv
echo 现有 .venv 缺少 Scripts\python.exe，请检查复制的环境。已停止启动。
exit /b 1

:python_ready
"%VENV_PY%" -c "import sys; print(sys.executable)"
if errorlevel 1 (
    echo 项目 Python 无法运行，请检查 .venv\pyvenv.cfg 指向的基础 Python 是否存在。
    exit /b 1
)

if !CHECK_ONLY!==1 goto after_web_deps
echo [2/3] 检查运行依赖...
"%VENV_PY%" -c "import requests, bs4, httpx, h2, charset_normalizer" >nul 2>nul
if errorlevel 1 (
    echo 正在安装依赖，首次运行可能需要一两分钟...
    "%VENV_PY%" -m pip install --disable-pip-version-check --retries 5 --timeout 30 -r "%ROOT%\requirements.txt"
    if errorlevel 1 (
        echo.
        echo 依赖安装失败。请检查网络后重试，或手动执行：
        echo   .venv\Scripts\python.exe -m pip install -r requirements.txt
        echo.
        pause
        exit /b 1
    )
)
:after_web_deps

rem 合成环境：默认开启；--no-tts 关闭。
if !TTS_MODE!==0 if !CHECK_ONLY!==0 goto after_tts_env
call :setup_tts_env
:after_tts_env

if !TTS_MODE!==1 if !NEW_VENV!==1 echo [start] 提示：刚创建的基础 .venv 不含合成依赖，本机合成可能无法启动；请按 README 准备 .venv，或使用 --no-tts。
if !FAST_MODE!==0 goto run_check
echo [start] web+tts=!WEB_HOST!:!WEB_PORT! batch=!BATCH_SIZE! graph_frames=!GRAPH_FRAMES!

:run_check
if !CHECK_ONLY!==1 goto do_check
if !FAST_MODE!==0 goto after_check
:do_check
echo [start] 正在检查本机合成环境...
"%VENV_PY%" -B "%ROOT%\scripts\check_tts.py"
if errorlevel 1 (
    echo [start] 本机合成环境检查失败，请查看上面的错误信息。
    exit /b 1
)
if !CHECK_ONLY!==1 (
    echo [start] 环境检查通过。
    exit /b 0
)
:after_check

set "DISPLAY_HOST=!WEB_HOST!"
if "!DISPLAY_HOST!"=="0.0.0.0" set "DISPLAY_HOST=127.0.0.1"
if "!DISPLAY_HOST!"=="::" set "DISPLAY_HOST=127.0.0.1"
echo [3/3] 正在启动后台服务...
if !OPEN_BROWSER!==1 (
    echo 浏览器将自动打开；如果没有打开，请访问 http://!DISPLAY_HOST!:!WEB_PORT!/
) else (
    echo 后台地址：http://!DISPLAY_HOST!:!WEB_PORT!/
)
if "!WEB_HOST!"=="0.0.0.0" (
    if !LAN_MODE!==1 (
        echo 局域网可访问书屋全部页面；请只在可信局域网使用。
    ) else (
        echo 局域网默认仅可访问合成 API；如需访问书屋页面，请加 --lan。
    )
)
echo 停止服务：在本窗口按 Ctrl+C，或另开窗口运行 stop.bat。
"%VENV_PY%" -B "%ROOT%\app.py" !APP_ARGS!
set "EXIT_CODE=!ERRORLEVEL!"
if not "!EXIT_CODE!"=="0" pause
exit /b !EXIT_CODE!

:usage
echo 启动云台书屋电子书采集台。
echo.
echo 用法：start.bat [选项]
echo.
echo 书屋：
echo   --host ADDR          书屋监听地址，默认 0.0.0.0；用 127.0.0.1 可限制为仅本机
echo   --port PORT          书屋端口，默认 8111
echo   --open               启动后打开浏览器（默认）
echo   --no-open            不打开浏览器
echo.
echo 本机合成：
echo   --tts                同时启动本机合成（默认开启）
echo   --no-tts             启动时不自启本机合成，只启动书屋
echo   --lan                允许局域网访问书屋全部页面；不加时局域网只能访问合成 API
echo   --fast               使用 GPU 优化配置启动合成，隐含 --tts
echo   --batch-size N       快速模式批量上限 1-32，默认 32（隐含 --fast）
echo   --graph-frames N     快速模式 CUDA Graph 帧预算 1-200000，默认 40000（隐含 --fast）
echo   --check              用快速配置只检查本机合成环境，不启动服务
echo.
echo 其他：
echo   --detach             另开窗口启动，当前窗口立即返回
echo   --help               显示本帮助
echo.
echo 示例：
echo   start.bat
echo   start.bat --no-tts
echo   start.bat --tts
echo   start.bat --fast --lan --batch-size 32
echo   start.bat --fast --batch-size 16 --graph-frames 24000 --detach
echo   start.bat --check
exit /b 0

:missing_host
echo --host 需要参数。
exit /b 2
:missing_port
echo --port 需要参数。
exit /b 2
rem --tts-port 已不再单独占用端口。
:removed_tts_port
echo 合成服务已与书屋共用 --port 端口，不再支持 --tts-port。
exit /b 2
:missing_batch_size
echo --batch-size 需要参数。
exit /b 2
:missing_graph_frames
echo --graph-frames 需要参数。
exit /b 2
:bad_port
echo --port 必须是 1-65535 的整数。
exit /b 2
:bad_batch_size
echo --batch-size 必须是 1-32 的整数。
exit /b 2
:bad_graph_frames
echo --graph-frames 必须是 1-200000 的整数。
exit /b 2

rem 设置与 scripts\env.ps1 一致的合成环境路径。
:setup_tts_env
set "NOVEL_TTS_HOME=%ROOT%\synthesis"
if not defined EBOOK_TTS_DATA_DIR (
    if defined EBOOK_DATA_DIR (
        set "EBOOK_TTS_DATA_DIR=%EBOOK_DATA_DIR%\synthesis"
    ) else (
        set "EBOOK_TTS_DATA_DIR=%ROOT%\data\synthesis"
    )
)
for %%I in ("!EBOOK_TTS_DATA_DIR!") do set "EBOOK_TTS_DATA_DIR=%%~fI"
set "NOVEL_TTS_DATA_DIR=!EBOOK_TTS_DATA_DIR!"
set "NOVEL_TTS_CACHE_DIR=!EBOOK_TTS_DATA_DIR!\cache_dir"
set "NOVEL_TTS_TMP=!EBOOK_TTS_DATA_DIR!\tmp"
set "NOVEL_TTS_EXPORTS=!EBOOK_TTS_DATA_DIR!\exports"
set "NOVEL_TTS_BACKUPS=!EBOOK_TTS_DATA_DIR!\backups"
if not defined NOVEL_TTS_FFMPEG (
    for /f "delims=" %%F in ('where ffmpeg.exe 2^>nul') do (
        if not defined NOVEL_TTS_FFMPEG set "NOVEL_TTS_FFMPEG=%%F"
    )
)
set "EBOOK_TTS_PYTHON=%VENV_PY%"
set "NOVEL_TTS_PYTHON=%VENV_PY%"
set "EBOOK_TTS_LOCAL_HOST=127.0.0.1"
set "EBOOK_TTS_LOCAL_PORT=!WEB_PORT!"
set "NOVEL_TTS_HOST=127.0.0.1"
set "NOVEL_TTS_PORT=!WEB_PORT!"
if !FAST_MODE!==0 exit /b 0

rem 快速模式：缓存、TMP 和 GPU 配置与 scripts\env.ps1 保持一致。
mkdir "!NOVEL_TTS_TMP!" >nul 2>nul
set "TMP=!NOVEL_TTS_TMP!"
set "TEMP=!NOVEL_TTS_TMP!"
set "TMPDIR=!NOVEL_TTS_TMP!"
set "PIP_CACHE_DIR=!NOVEL_TTS_CACHE_DIR!\pip"
set "UV_CACHE_DIR=!NOVEL_TTS_CACHE_DIR!\uv"
set "HF_HOME=!NOVEL_TTS_CACHE_DIR!\hf"
set "HUGGINGFACE_HUB_CACHE=!NOVEL_TTS_CACHE_DIR!\hf\hub"
set "MODELSCOPE_CACHE=!NOVEL_TTS_CACHE_DIR!\modelscope"
set "TORCH_HOME=!NOVEL_TTS_CACHE_DIR!\torch"
set "MPLCONFIGDIR=!NOVEL_TTS_CACHE_DIR!\matplotlib"
set "npm_config_cache=!NOVEL_TTS_CACHE_DIR!\npm"
set "PNPM_HOME=!NOVEL_TTS_CACHE_DIR!\pnpm"

set "CREATED_ROOT="
set "GPU_ROOT="
call :probe_gpu_cache "!EBOOK_TTS_GPU_CACHE!"
if not errorlevel 1 goto gpu_cache_done
call :probe_gpu_cache "!NOVEL_TTS_CACHE_DIR!"
if not errorlevel 1 goto gpu_cache_done
if defined LOCALAPPDATA call :probe_gpu_cache "!LOCALAPPDATA!\EBookTTS\GPUCache"
if not errorlevel 1 goto gpu_cache_done
echo [start] 警告：缓存目录探测失败，继续使用实际 PyTorch 导入结果。
if defined CREATED_ROOT set "GPU_ROOT=!CREATED_ROOT!"
:gpu_cache_done
if defined GPU_ROOT (
    set "TORCHINDUCTOR_CACHE_DIR=!GPU_ROOT!\torchinductor"
    set "TRITON_CACHE_DIR=!GPU_ROOT!\triton"
    set "TORCH_EXTENSIONS_DIR=!GPU_ROOT!\torch_ext"
    set "CUDA_CACHE_PATH=!GPU_ROOT!\cuda"
    echo [start] Torch cache = !GPU_ROOT!
)
set "NOVEL_TTS_ENGINE=qwen3tts"
set "NOVEL_TTS_GPU_GRAPH=1"
set "NOVEL_TTS_GRAPH_MAX_FRAMES=!GRAPH_FRAMES!"
set "NOVEL_TTS_BATCH_SIZE=!BATCH_SIZE!"
set "NOVEL_TTS_WARMUP_SYNTH=1"
set "NOVEL_TTS_NO_GC=1"
set "NOVEL_TTS_READER_USE_CACHE=0"
exit /b 0

:probe_gpu_cache
if "%~1"=="" exit /b 1
for %%I in ("%~1") do set "CANDIDATE=%%~fI"
set "COMPILER=!CANDIDATE!\torchinductor"
if not exist "!COMPILER!\dynamo" mkdir "!COMPILER!\dynamo" >nul 2>nul
if not exist "!COMPILER!\dynamo" (
    echo [start] 警告：无法创建缓存目录 !COMPILER!
    exit /b 1
)
if not defined CREATED_ROOT set "CREATED_ROOT=!CANDIDATE!"
set "PROBE="
for /f "usebackq delims=" %%P in (`^""%VENV_PY%" -B "%ROOT%\scripts\tts_cache_path.py" "!COMPILER!" 2^>nul^"`) do set "PROBE=%%P"
if /i "!PROBE!"=="OK" (
    set "GPU_ROOT=!CANDIDATE!"
    exit /b 0
)
if "!PROBE!"=="" set "PROBE=无输出"
echo [start] 警告：Python 无法写入缓存目录 !COMPILER!：!PROBE!
exit /b 1

:parse_uint
set "UINT_RAW=%~1"
set "UINT_MIN=%~2"
set "UINT_MAX=%~3"
if not defined UINT_RAW exit /b 1
set "UINT_VALUE=!UINT_RAW!"
:parse_uint_strip
if not "!UINT_VALUE!"=="" if "!UINT_VALUE:~0,1!"=="0" if not "!UINT_VALUE!"=="0" (
    set "UINT_VALUE=!UINT_VALUE:~1!"
    goto parse_uint_strip
)
if "!UINT_VALUE!"=="" exit /b 1
for /f "delims=0123456789" %%D in ("!UINT_VALUE!") do exit /b 1
set /a "UINT_NUM=!UINT_VALUE!" 2>nul
if errorlevel 1 exit /b 1
if !UINT_NUM! LSS !UINT_MIN! exit /b 1
if !UINT_NUM! GTR !UINT_MAX! exit /b 1
set "NUM=!UINT_NUM!"
exit /b 0
