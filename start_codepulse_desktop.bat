@echo off
rem 双击 .bat 时 Windows 必须先分配一个 cmd 控制台窗口，因此会有一次黑窗口闪过。
rem 想去掉它，请用桌面快捷方式（直调 pythonw.exe，不经 cmd），
rem 或自行运行：.venv\Scripts\pythonw.exe scripts\launch_desktop.py
chcp 65001 >nul
cd /d "%~dp0"
start "CodePulse" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0scripts\launch_desktop.py"
