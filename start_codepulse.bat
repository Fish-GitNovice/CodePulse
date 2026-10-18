@echo off
rem CodePulse launcher -- double-click to run (also fine from any terminal).
rem
rem Two quirks below are intentional; do not "fix" them:
rem 1) This file must stay ASCII-only. cmd.exe re-reads a batch file while the
rem    code page is changing and mis-splits multi-byte lines (Chinese echoes
rem    came out chopped in half and got executed as commands). So the Chinese
rem    hints are UTF-8 text stored as base64 and printed by :hint through
rem    PowerShell -- correct under any console code page.
rem 2) chcp 65001 + PYTHONIOENCODING keep the TUI itself in UTF-8.
rem
rem Hardening: a missing venv or a startup failure keeps this window open and
rem shows the reason; a double-clicked window that vanishes shows nothing.
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" goto :no_venv

".venv\Scripts\python.exe" -m codepulse
if errorlevel 1 goto :failed
exit /b 0

:no_venv
call :hint "W0NvZGVQdWxzZV0g5rKh5om+5YiwIC52ZW52XFNjcmlwdHNccHl0aG9uLmV4Ze+8jOWFiOW7uuWlveiZmuaLn+eOr+Wig+W5tuijheS+nei1lu+8mg0KICAgIHV2IHZlbnYgLnZlbnYNCiAgICB1diBwaXAgaW5zdGFsbCAtZSAuIC0tcHl0aG9uIC52ZW52XFNjcmlwdHNccHl0aG9uLmV4ZQ=="
set "CODE=9009"
goto :hold

:failed
set "CODE=%errorlevel%"
call :hint "W0NvZGVQdWxzZV0g5ZCv5Yqo5aSx6LSl77yM6ZSZ6K+v5L+h5oGv6KeB5LiK5pa56L6T5Ye644CC"
goto :hold

:hold
call :hint "5oyJ5Lu75oSP6ZSu5YWz6Zet56qX5Y+j44CC"
pause >nul
exit /b %CODE%

:hint
powershell -NoProfile -Command "[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('%~1')) | Write-Host"
exit /b 0
