@echo off
rem Desktop launcher -- double-click to run. Windows must allocate a console
rem window for a .bat, so a black window flashes briefly. To avoid it, use the
rem desktop shortcut (which calls pythonw.exe directly, no cmd), or run:
rem     .venv\Scripts\pythonw.exe scripts\launch_desktop.py
rem
rem Keep this file ASCII-only: cmd.exe re-reads a batch file while the code
rem page is changing and mis-splits multi-byte lines -- with Chinese comments
rem here a chopped-off fragment got executed as a command on every launch.
chcp 65001 >nul
cd /d "%~dp0"
if not exist "%~dp0.venv\Scripts\pythonw.exe" (
    echo [CodePulse] Missing .venv\Scripts\pythonw.exe. Run: uv sync
    pause
    exit /b 1
)
if not exist "%~dp0.venv\Lib\site-packages\PySide6\QtWidgets.pyd" (
    echo [CodePulse] Missing desktop dependencies. Run: uv sync --locked
    pause
    exit /b 1
)
start "CodePulse" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0scripts\launch_desktop.py"
