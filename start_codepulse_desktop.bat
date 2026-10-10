@echo off
chcp 65001 >nul
cd /d "%~dp0"
start "CodePulse" "%~dp0.venv\Scripts\pythonw.exe" -c "from codepulse.desktop_glass import main; main()"
