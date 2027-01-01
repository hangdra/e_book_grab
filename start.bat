@echo off
chcp 65001 >nul
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"

set "ROOT=%~dp0"
if "!ROOT:~-1!"=="\" set "ROOT=!ROOT:~0,-1!"
set "SELF=%~f0"
set "VENV_PY=!ROOT!\.venv\Scripts\python.exe"

rem Keep this .bat file ASCII-only. cmd.exe can misparse UTF-8 batch files that
rem contain non-ASCII text; Chinese messages live in scripts\start_messages.txt.
set "MSG_FILE=!ROOT!\scripts\start_messages.txt"
if not exist "!MSG_FILE!" (
    echo Missing scripts\start_messages.txt
    exit /b 1
)
for /f "usebackq tokens=1,* delims==" %%A in ("!MSG_FILE!") do set "%%A=%%B"
title !MSG_TITLE!
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

rem Defaults
set "WEB_HOST=0.0.0.0"
set "WEB_PORT=8111"
set "TTS_MODE=1"
set "FAST_MODE=1"
set "LAN_MODE=0"
set "CHECK_ONLY=0"
set "DETACH=0"
set "OPEN_BROWSER=1"
set "NEW_VENV=0"
set "BATCH_SIZE=32"
if not defined NOVEL_TTS_TUNING_DIR set "NOVEL_TTS_TUNING_DIR=!TEMP!"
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
if /i "!ARG!"=="--no-fast" goto opt_no_fast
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
echo !MSG_UNKNOWN_ARG_PREFIX!!ARG!
echo !MSG_USE_HELP!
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

:opt_no_fast
set "FAST_MODE=0"
shift
goto parse

:opt_batch_size
if "%~2"=="" goto missing_batch_size
set "VAL=%~2"
shift
goto parse_batch_size

:opt_batch_size_eq
set "VAL=!ARG:~13!"

:parse_batch_size
if /i "!VAL!"=="auto" (
    set "BATCH_SIZE=auto"
) else (
    call :parse_uint "!VAL!" 1 48
    if errorlevel 1 goto bad_batch_size
    set "BATCH_SIZE=!NUM!"
)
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
rem Pass the original arguments to the new window; the marker stops --detach recursion.
if !CHECK_ONLY!==0 if !DETACH!==1 (
    set "EBOOK_START_DETACHED=1"
    echo !MSG_DETACH_START!
    start "!MSG_TITLE_SHORT!" cmd /d /c call "!SELF!" %*
    exit /b 0
)

set "APP_ARGS=--host !WEB_HOST! --port !WEB_PORT!"
if !TTS_MODE!==1 set "APP_ARGS=!APP_ARGS! --tts"
if !LAN_MODE!==1 set "APP_ARGS=!APP_ARGS! --lan"
if !OPEN_BROWSER!==1 set "APP_ARGS=!APP_ARGS! --open"

rem Fast mode (default) and --check require an existing .venv; do not recreate it.
if exist "%VENV_PY%" goto python_ready
if exist "%ROOT%\.venv" goto bad_venv
if !FAST_MODE!==0 if !CHECK_ONLY!==0 goto create_venv
echo !MSG_VENV_MISSING_PREFIX! !VENV_PY!!MSG_PERIOD!
echo !MSG_VENV_ACTION!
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
echo !MSG_CREATE_VENV!
%PY_BOOT% -m venv "%ROOT%\.venv"
if errorlevel 1 (
    echo !MSG_CREATE_VENV_FAIL!
    pause
    exit /b 1
)
set "NEW_VENV=1"
goto python_ready

:no_python
echo.
echo !MSG_NO_PYTHON!
echo.
pause
exit /b 1

:bad_venv
echo !MSG_BAD_VENV!
exit /b 1

:python_ready
"%VENV_PY%" -c "import sys; print(sys.executable)"
if errorlevel 1 (
    echo !MSG_PYTHON_BROKEN!
    exit /b 1
)

if !CHECK_ONLY!==1 goto after_web_deps
echo !MSG_CHECK_DEPS!
"%VENV_PY%" -c "import requests, bs4, httpx, h2, charset_normalizer, regex" >nul 2>nul
if errorlevel 1 (
    echo !MSG_INSTALL_DEPS!
    "%VENV_PY%" -m pip install --disable-pip-version-check --retries 5 --timeout 30 -r "%ROOT%\requirements.txt"
    if errorlevel 1 (
        echo.
        echo !MSG_INSTALL_DEPS_FAIL!
        echo   .venv\Scripts\python.exe -m pip install -r requirements.txt
        echo.
        pause
        exit /b 1
    )
)
:after_web_deps

rem Local speech: on by default; --no-tts turns it off.
if !TTS_MODE!==0 if !CHECK_ONLY!==0 goto after_tts_env
call :setup_tts_env
:after_tts_env

if !TTS_MODE!==1 if !NEW_VENV!==1 echo !MSG_NEW_VENV_TTS_HINT!
if !FAST_MODE!==0 goto run_check
echo [start] web+tts=!WEB_HOST!:!WEB_PORT! batch=!BATCH_SIZE! graph_frames=!GRAPH_FRAMES!

:run_check
if !CHECK_ONLY!==1 goto do_check
if !FAST_MODE!==0 goto after_check
:do_check
echo !MSG_CHECK_TTS!
"%VENV_PY%" -B "%ROOT%\scripts\check_tts.py"
if errorlevel 1 (
    echo !MSG_CHECK_TTS_FAIL!
    exit /b 1
)
if !CHECK_ONLY!==1 (
    echo !MSG_CHECK_TTS_OK!
    exit /b 0
)
:after_check

set "DISPLAY_HOST=!WEB_HOST!"
if "!DISPLAY_HOST!"=="0.0.0.0" set "DISPLAY_HOST=127.0.0.1"
if "!DISPLAY_HOST!"=="::" set "DISPLAY_HOST=127.0.0.1"
echo !MSG_START_SERVICE!
if !OPEN_BROWSER!==1 (
    echo !MSG_OPEN_BROWSER_PREFIX! http://!DISPLAY_HOST!:!WEB_PORT!/
) else (
    echo !MSG_BACKEND_ADDR_PREFIX!http://!DISPLAY_HOST!:!WEB_PORT!/
)
if "!WEB_HOST!"=="0.0.0.0" (
    if !LAN_MODE!==1 (
        echo !MSG_LAN_ALL!
    ) else (
        echo !MSG_LAN_DEFAULT!
    )
)
echo !MSG_STOP_HINT!
"%VENV_PY%" -B "%ROOT%\app.py" !APP_ARGS!
set "EXIT_CODE=!ERRORLEVEL!"
if not "!EXIT_CODE!"=="0" pause
exit /b !EXIT_CODE!

:usage
type "!ROOT!\scripts\start_help.txt"
exit /b 0

:missing_host
echo !MSG_MISSING_HOST!
exit /b 2
:missing_port
echo !MSG_MISSING_PORT!
exit /b 2
rem --tts-port is no longer supported; speech shares --port.
:removed_tts_port
echo !MSG_TTS_PORT_REMOVED!
exit /b 2
:missing_batch_size
echo !MSG_MISSING_BATCH_SIZE!
exit /b 2
:missing_graph_frames
echo !MSG_MISSING_GRAPH_FRAMES!
exit /b 2
:bad_port
echo !MSG_BAD_PORT!
exit /b 2
:bad_batch_size
echo !MSG_BAD_BATCH_SIZE!
exit /b 2
:bad_graph_frames
echo !MSG_BAD_GRAPH_FRAMES!
exit /b 2

rem Match the speech environment paths set by scripts\env.ps1.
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

rem Fast mode: cache, TMP and GPU settings matching scripts\env.ps1.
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
call :probe_gpu_cache "%ROOT%\.cache\tts-gpu"
if not errorlevel 1 goto gpu_cache_done
echo !MSG_GPU_PROBE_WARN!
if defined CREATED_ROOT set "GPU_ROOT=!CREATED_ROOT!"
:gpu_cache_done
if defined GPU_ROOT (
    set "EBOOK_TTS_GPU_CACHE=!GPU_ROOT!"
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
if not defined NOVEL_TTS_VRAM_FLOOR_MB set "NOVEL_TTS_VRAM_FLOOR_MB=1536"
if not defined NOVEL_TTS_VRAM_RESERVE_PERCENT set "NOVEL_TTS_VRAM_RESERVE_PERCENT=15"
if not defined NOVEL_TTS_PRELOAD set "NOVEL_TTS_PRELOAD=none"
if not defined NOVEL_TTS_WARMUP_SYNTH set "NOVEL_TTS_WARMUP_SYNTH=0"
if not defined NOVEL_TTS_CONTINUOUS set "NOVEL_TTS_CONTINUOUS=1"
if not defined NOVEL_TTS_REAL_EOS set "NOVEL_TTS_REAL_EOS=1"
if not defined NOVEL_TTS_SENTENCE_VARIANTS set "NOVEL_TTS_SENTENCE_VARIANTS=4"
if not defined NOVEL_TTS_SHARED_POOL set "NOVEL_TTS_SHARED_POOL=1"
set "NOVEL_TTS_NO_GC=1"
set "NOVEL_TTS_READER_USE_CACHE=0"
exit /b 0

:probe_gpu_cache
if "%~1"=="" exit /b 1
for %%I in ("%~1") do set "CANDIDATE=%%~fI"
if /i "!CANDIDATE:~0,2!"=="C:" exit /b 1
set "COMPILER=!CANDIDATE!\torchinductor"
if not exist "!COMPILER!\dynamo" mkdir "!COMPILER!\dynamo" >nul 2>nul
if not exist "!COMPILER!\dynamo" (
    echo !MSG_GPU_CREATE_WARN_PREFIX! !COMPILER!
    exit /b 1
)
if not defined CREATED_ROOT set "CREATED_ROOT=!CANDIDATE!"
set "PROBE="
for /f "usebackq delims=" %%P in (`^""%VENV_PY%" -B "%ROOT%\scripts\tts_cache_path.py" "!COMPILER!" 2^>nul^"`) do set "PROBE=%%P"
if /i "!PROBE!"=="OK" (
    set "GPU_ROOT=!CANDIDATE!"
    exit /b 0
)
if "!PROBE!"=="" set "PROBE=!MSG_NO_OUTPUT!"
echo !MSG_GPU_WRITE_WARN_PREFIX! !COMPILER!!MSG_COLON!!PROBE!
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
