"""Opt-in per-user Windows login startup via the native Startup folder."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

from ..child_env import runtime_environment


def set_startup(enabled, home):
    if os.name != 'nt':
        raise ValueError('此入口适用于 Windows；其他系统请通过系统服务启动 codepulse-automation serve')
    folder = Path(os.environ['APPDATA']) / 'Microsoft/Windows/Start Menu/Programs/Startup'
    target = folder / 'CodePulseAutomation.lnk'
    if enabled:
        executable = Path(sys.executable).with_name('pythonw.exe')
        arguments = subprocess.list2cmdline(['-m', 'codepulse.automation', 'serve', '--home', str(Path(home).resolve())])
        folder.mkdir(parents=True, exist_ok=True)
        def literal(value):
            return "'" + str(value).replace("'", "''") + "'"
        script = ("$shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut(" + literal(target) + ");"
                  "$shortcut.TargetPath = " + literal(executable) + ";"
                  "$shortcut.Arguments = " + literal(arguments) + ";"
                  "$shortcut.WindowStyle = 7; $shortcut.Save()")
        subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script], check=True,
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=15,
                       creationflags=subprocess.CREATE_NO_WINDOW,
                       env=runtime_environment())
        return '已启用登录启动：' + str(target)
    target.unlink(missing_ok=True)
    return '已关闭自动化服务的登录启动（现有后台服务继续运行）'
