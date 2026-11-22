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

    def resolve(self, value: str | Path) -> Path:
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            candidate = self.root / candidate
        # Resolve links before collapsing '..', including non-existent children.
        return candidate.resolve(strict=False)

    def contains(self, value: str | Path) -> bool:
        try:
            candidate = self.resolve(value)
        except (OSError, ValueError, RuntimeError):
            return False
        for root in (self.root, *self.extra_roots):
            try:
                if os.path.normcase(os.path.commonpath((str(root), str(candidate)))) == os.path.normcase(str(root)):
                    return True
            except (OSError, ValueError, RuntimeError):
                continue
        return os.path.normcase(str(candidate)) in _call_grants.get()

    def check(self, value: str | Path) -> str | None:
        if self.contains(value):
            return None
        return f"路径超出工作目录与受信任目录（additionalDirectories），已拒绝：{value}"
