@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"

rem Stop the web service and the local speech service it started.
rem If the PID file is missing, look up the service by run\server.json, port and project process.
rem Usage: stop.bat [--port 8123]
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop.ps1" %*
exit /b %ERRORLEVEL%
