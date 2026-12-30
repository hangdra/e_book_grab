@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0" || exit /b 1
if not exist ".\start.bat" exit /b 1

if not "%~1"=="" (
    echo Usage: restart.bat
    exit /b 2
)

call .\stop.bat
if not "%errorlevel%"=="0" exit /b %errorlevel%

call .\start.bat --lan --detach
exit /b %errorlevel%
