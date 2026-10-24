"""Fire-and-forget 后台进程的启动与回收。

notify 与 ensure_service 都是 Popen 之后即不管：没有人 wait，POSIX 上已退出的
子进程会一直占着进程表（僵尸），直到下一次 Popen 触发 CPython 的兜底回收。
这里显式登记最近的 Popen，并在每次启动前轮询回收，不再依赖那个隐式行为。
"""
from __future__ import annotations

import subprocess

_RECENT: list[subprocess.Popen] = []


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
