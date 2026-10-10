@echo off
rem CodePulse 启动器：双击即可运行（其实放在哪个终端跑都一样）
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
".venv\Scripts\python.exe" -m codepulse
