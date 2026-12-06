@echo off
cd /d "%~dp0"
python "StreamPilot\StreamPilot.py"
if errorlevel 1 pause
