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

# CREATE_BREAKAWAY_FROM_JOB：让子进程脱离父进程所在的 Job Object。
# 桌面端把主进程绑进了一个 KILL_ON_JOB_CLOSE 的 job（主进程一死，整棵树被内核
# 回收）；但自动化后台服务是**常驻服务**——它要活过窗口关闭，定时任务才能在
# 应用关着的时候继续跑。所以它的启动必须显式申请脱离。
CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def windowless_python() -> str:
    """Prefer pythonw.exe on Windows so background tasks never allocate a console."""
    executable = Path(sys.executable)
    if os.name == 'nt' and executable.name.lower() != 'pythonw.exe':
        candidate = executable.with_name('pythonw.exe')
        if candidate.exists():
            return str(candidate)
    return str(executable)


def windows_hidden_process_kwargs(*, detached: bool = False) -> dict:
    """Return Popen/run kwargs that suppress console windows on Windows.

    ``detached`` 的语义是"这个进程要独立于调用者存活"，因此除了新进程组，
    还要申请脱离父进程的 Job Object——否则窗口一关，常驻服务会被内核连带收掉。
    """
    if os.name != 'nt':
        return {'start_new_session': True} if detached else {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    # Never combine CREATE_NO_WINDOW with DETACHED_PROCESS (mutually exclusive in Win32).
    flags = subprocess.CREATE_NO_WINDOW
    if detached:
        flags |= subprocess.CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB
    return {'creationflags': flags, 'startupinfo': startupinfo}


def _reap() -> None:
    for process in _RECENT:
        process.poll()
    _RECENT[:] = [process for process in _RECENT if process.returncode is None]


def detach(command: list[str], *, stdout=subprocess.DEVNULL,
           stderr=subprocess.DEVNULL, cwd: str | None = None, **kwargs) -> subprocess.Popen:
    """启动一个不等待的后台进程；启动前顺带回收更早的已退出进程。

    ``CREATE_BREAKAWAY_FROM_JOB`` 只有宿主 job 允许时才生效（我们自己的 job
    带 BREAKAWAY_OK）。如果进程没在 job 里、或被外层宿主限制，``CreateProcess``
    会直接失败——这时退回不带该标志的启动方式，服务照样能起来，只是无法脱离
    外层的 job。
    """
    _reap()
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=stdout,
                                   stderr=stderr, cwd=cwd, close_fds=True, **kwargs)
    except OSError:
        flags = kwargs.get('creationflags', 0)
        if not flags & CREATE_BREAKAWAY_FROM_JOB:
            raise
        kwargs['creationflags'] = flags & ~CREATE_BREAKAWAY_FROM_JOB
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=stdout,
                                   stderr=stderr, cwd=cwd, close_fds=True, **kwargs)
    _RECENT.append(process)
    del _RECENT[:-32]
    return process
