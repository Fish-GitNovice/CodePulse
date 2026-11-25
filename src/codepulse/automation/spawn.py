"""Fire-and-forget 后台进程的启动与回收。

notify 与 ensure_service 都是 Popen 之后即不管：没有人 wait，POSIX 上已退出的
子进程会一直占着进程表（僵尸），直到下一次 Popen 触发 CPython 的兜底回收。
这里显式登记最近的 Popen，并在每次启动前轮询回收，不再依赖那个隐式行为。
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

_RECENT: list[subprocess.Popen] = []


def windowless_python() -> str:
    """Prefer pythonw.exe on Windows so background tasks never allocate a console."""
    executable = Path(sys.executable)
    if os.name == 'nt' and executable.name.lower() != 'pythonw.exe':
        candidate = executable.with_name('pythonw.exe')
        if candidate.exists():
            return str(candidate)
    return str(executable)


def windows_hidden_process_kwargs(*, detached: bool = False) -> dict:
    """Return Popen/run kwargs that suppress console windows on Windows."""
    if os.name != 'nt':
        return {'start_new_session': True} if detached else {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    # Never combine CREATE_NO_WINDOW with DETACHED_PROCESS (mutually exclusive in Win32).
    flags = subprocess.CREATE_NO_WINDOW
    if detached:
        flags |= subprocess.CREATE_NEW_PROCESS_GROUP
    return {'creationflags': flags, 'startupinfo': startupinfo}


def _reap() -> None:
    for process in _RECENT:
        process.poll()
    _RECENT[:] = [process for process in _RECENT if process.returncode is None]


def detach(command: list[str], *, stdout=subprocess.DEVNULL,
           stderr=subprocess.DEVNULL, cwd: str | None = None, **kwargs) -> subprocess.Popen:
    """启动一个不等待的后台进程；启动前顺带回收更早的已退出进程。"""
    _reap()
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=stdout,
                               stderr=stderr, cwd=cwd, close_fds=True, **kwargs)
    _RECENT.append(process)
    del _RECENT[:-32]
    return process
