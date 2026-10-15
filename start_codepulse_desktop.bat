@echo off
chcp 65001 >nul
cd /d "%~dp0"
start "CodePulse" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0scripts\launch_desktop.py"
