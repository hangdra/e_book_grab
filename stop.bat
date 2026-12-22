@echo off
rem 停止云台书屋电子书采集台。
rem 停止书屋服务，以及它启动的本机合成服务（novel_tts serve）。
rem 找不到 PID 文件时，仍会按 run\server.json、端口和本项目进程查找服务。
rem
rem 用法：stop.bat
rem       stop.bat --port 8123

setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop.ps1" %*
exit /b %ERRORLEVEL%
