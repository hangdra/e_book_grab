@echo off
rem 停止云台书屋电子书采集台。
rem 找不到 PID 文件时，仍会按 run\server.json、端口和本项目 app.py 进程查找服务。
rem
rem 用法：stop.bat
rem       stop.bat --port 8123

setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop.ps1" %*
exit /b %ERRORLEVEL%
