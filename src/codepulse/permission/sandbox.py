"""Project-root path sandbox with symlink-aware resolution.

主根之外还可挂载若干受信任目录（additionalDirectories）；两者的判定方式一致，
symlink/junction 解析后落在任一受信任根之下都算通过。引擎批准的项目外调用
可通过 call_grants 把精确路径下发给工具层，仅覆盖单次执行。
"""
from __future__ import annotations

import contextvars
import os
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

class SandboxViolation(PermissionError):
    """沙箱/权限边界的哨兵异常。

    ``BaseTool.path`` 对项目外路径抛出它；权限策略类拒绝（verification、
    static_preview）与 Git 仓库越界检查也用它，以保持 ``path_outside_project``
    分类。必须与 ``PermissionError`` 区分开：Windows 上文件被占用（WinError
    32/5）抛的也是 ``PermissionError``，那是真实 IO 错误，标成"路径在项目外"
    会把模型引向换路径重试，而它其实应该等文件释放。
    """


_call_grants: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar("codepulse_call_grants", default=frozenset())


@contextmanager
def call_grants(paths: Iterable[str | os.PathLike[str]]) -> Iterator[None]:
    """把一次已批准的项目外路径下发给沙箱，仅在当前调用（或任务）内有效。"""
    grants: set[str] = set()
    for item in paths:
        try:
            grants.add(os.path.normcase(str(Path(item).resolve(strict=False))))
        except (OSError, ValueError, RuntimeError):
            continue
    token = _call_grants.set(frozenset(grants))
    try:
        yield
    finally:
        _call_grants.reset(token)


class PathSandbox:
    def __init__(self, root: str | Path, extra_roots: list[Path | str] | tuple[Path | str, ...] = ()) -> None:
        self.root = Path(root).expanduser().resolve()
        self.extra_roots: list[Path] = [Path(item).expanduser().resolve() for item in extra_roots]
        self.root_only = False
        self._root_norm = os.path.normcase(str(self.root))
        self._cached_extra_key: tuple[Path, ...] = ()
        self._cached_extra_norms: tuple[tuple[str, str], ...] = ()

    def worktree_execution_error(self, tool: str, *, extension: bool = False) -> str:
        if not self.root_only:
            return ""
        if extension or tool == "terminal_screenshot":
            return "隔离 Worktree 不允许启动无法限定文件访问范围的外部工具。"
        if tool.startswith("git_"):
            from ..git_specs import GIT_READ_TOOLS, GIT_TOOL_NAMES
            if tool in GIT_TOOL_NAMES and tool not in GIT_READ_TOOLS:
                return "隔离 Worktree 只允许查询 Git。提交、切换分支和同步等操作会影响共享仓库或启动外部程序，请交由主会话执行。"
        if tool == "run":
            from .os_sandbox import sandbox_enabled
            if os.name == "nt" or not sandbox_enabled():
                return "当前命令环境不能隔离 Worktree 文件访问，请使用受限文件工具，或由主会话核对后执行命令。"
        return ""

    def _norm_roots(self) -> tuple[tuple[str, str], ...]:
        extra = tuple(self.extra_roots)
        if extra != self._cached_extra_key or not self._cached_extra_norms:
            self._cached_extra_key = extra
            self._cached_extra_norms = (
                (str(self.root), self._root_norm),
                *((str(r), os.path.normcase(str(r))) for r in extra),
            )
        return self._cached_extra_norms

    def resolve(self, value: str | Path) -> Path:
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            candidate = self.root / candidate
        # Resolve links before collapsing '..', including non-existent children.
        return candidate.resolve(strict=False)

    def contains_resolved(self, candidate: Path) -> bool:
        if self.root_only:
            if not candidate.is_relative_to(self.root):
                return False
            # Linked worktrees use a .git file to point at shared metadata.
            # A child must not replace it or address repository-private files.
            return not any(part.split(":", 1)[0].rstrip(". ").casefold() == ".git"
                           for part in candidate.relative_to(self.root).parts)
        candidate_str = str(candidate)
        for root_str, root_norm in self._norm_roots():
            try:
                if os.path.normcase(os.path.commonpath((root_str, candidate_str))) == root_norm:
                    return True
            except (OSError, ValueError, RuntimeError):
                continue
        return os.path.normcase(candidate_str) in _call_grants.get()

    def contains(self, value: str | Path) -> bool:
        try:
            candidate = self.resolve(value)
        except (OSError, ValueError, RuntimeError):
            return False
        return self.contains_resolved(candidate)

    def check(self, value: str | Path) -> str | None:
        if self.contains(value):
            return None
        return f"路径超出工作目录与受信任目录（additionalDirectories），已拒绝：{value}"
