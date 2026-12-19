"""Opt-in per-user Windows login startup via the native Startup folder."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess

from ..child_env import runtime_environment
from .spawn import windowless_python


def set_startup(enabled, home):
    if os.name != 'nt':
        raise ValueError('此入口适用于 Windows；其他系统请通过系统服务启动 codepulse-automation serve')
    appdata = os.environ.get('APPDATA', '').strip()
    if not appdata:
        raise ValueError('未检测到 APPDATA 环境变量，无法配置 Windows 登录启动')
    folder = Path(appdata) / 'Microsoft/Windows/Start Menu/Programs/Startup'
    target = folder / 'CodePulseAutomation.lnk'
    if enabled:
        executable = Path(windowless_python())
        arguments = subprocess.list2cmdline(['-m', 'codepulse.automation', 'serve', '--home', str(Path(home).resolve())])
        folder.mkdir(parents=True, exist_ok=True)
        env = runtime_environment()
        env['CP_LNK_TARGET'] = str(target)
        env['CP_LNK_EXE'] = str(executable)
        env['CP_LNK_ARGS'] = str(arguments)
        script = (
            "$shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($env:CP_LNK_TARGET);"
            "$shortcut.TargetPath = $env:CP_LNK_EXE;"
            "$shortcut.Arguments = $env:CP_LNK_ARGS;"
            "$shortcut.WindowStyle = 7; $shortcut.Save()"
        )
        subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script], check=True,
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=15,
                       creationflags=subprocess.CREATE_NO_WINDOW,
                       env=env)
        return '已启用登录启动：' + str(target)
    target.unlink(missing_ok=True)
    return '已关闭自动化服务的登录启动（现有后台服务继续运行）'
