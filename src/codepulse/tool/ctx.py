"""工具调用的显式工作目录（ctx cwd）。

Worktree 隔离要求「这次工具调用在哪个目录里跑」是一条可传递的显式状态，而不是
进程级 cwd。原因：进程 cwd 是全局可变状态——Bash 工具偶尔 `cd` 一下、后台子 Agent
又在另一个目录工作，谁的 chdir 先谁的后完全取决于时序，一旦把它当同步点，并发
逻辑就没法推理了。

用 ContextVar 实现：asyncio 在创建任务时会复制当前上下文，所以并发批次各自看到
自己那份 cwd，不会互相串；主 Agent 不开 Worktree 时 ctx 为空，行为与改造前一致。
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterator

_ctx_cwd: ContextVar[str | None] = ContextVar("codepulse_tool_cwd", default=None)


@contextmanager
def with_cwd(directory: str | None) -> Iterator[None]:
    """在 with 块内把工具调用的工作目录设为 directory；空值表示不改动。"""
    if not directory:
        yield
        return
    token = _ctx_cwd.set(str(directory))
    try:
        yield
    finally:
        _ctx_cwd.reset(token)


def cwd_from_ctx() -> str | None:
    return _ctx_cwd.get()


def resolve_path(value: str) -> str:
    """把工具参数里的路径解析成绝对路径。

    有 ctx cwd 时相对路径以它为基准；没有 ctx cwd 时**原样返回**，交给沙箱按项目
    根解析——这样不注入 ctx 的调用（主 Agent 的常态）与改造前行为完全一致。
    """
    base = _ctx_cwd.get()
    if not base:
        return value
    if not value:
        return base
    candidate = Path(value).expanduser()
    if candidate.is_absolute():
        return str(candidate)
    return str(Path(base) / candidate)


__all__ = ["cwd_from_ctx", "resolve_path", "with_cwd"]
