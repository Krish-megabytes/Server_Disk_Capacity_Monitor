@echo off
cd /d "%~dp0"
set SERVER_DISK_MONITOR_IN_NEW_CONSOLE=1
python alerts.py
echo.
pause
