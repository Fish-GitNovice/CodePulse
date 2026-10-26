"""把 Worktree 管理器适配成命令层认识的窄接口。

命令层只看到 `WorktreeAccessor`（create / list / enter / exit / remove），不依赖
worktree 包的内部类型。这一层还负责一件事：进入或退出 Worktree 时同步界面的
`active_cwd`——主 Agent 下一次 Run 就是按它注入 ctx cwd 的。

放在包的顶层而不是 `tui/` 下：终端版和桌面版都需要它，桌面版不该为了一个适配器
去 import `codepulse.tui`（那会把 Textual 拖进来）。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Callable

from .command import WorktreeSummary
from .worktree import ExitAction, ExitOptions, Manager


class WorktreeAdapter:
    def __init__(self, manager: Manager, set_active_cwd: Callable[[str], None]) -> None:
        self.manager = manager
        self.set_active_cwd = set_active_cwd

    async def create(self, name: str) -> tuple[str, str]:
        worktree = await self.manager.create(name, "HEAD", manual=True)
        return worktree.path, worktree.branch

    def list(self) -> list[WorktreeSummary]:
        session = self.manager.current_session()
        active_path = session.worktree_path if session is not None else ""
        return [
            WorktreeSummary(
                name=worktree.name,
                path=worktree.path,
                branch=worktree.branch,
                active=worktree.path == active_path,
                manual=worktree.manual,
            )
            for worktree in self.manager.list()
        ]

    async def enter(self, name: str) -> None:
        session = await self.manager.enter(name)
        self.set_active_cwd(session.worktree_path)

    async def exit(self, action: str, discard: bool) -> bool:
        session = self.manager.current_session()
        if session is None:
            raise ValueError("当前没有进入任何 Worktree")
        report = await self.manager.exit(
            session.worktree_name,
            ExitAction.REMOVE if action == "remove" else ExitAction.KEEP,
            ExitOptions(discard_changes=discard),
        )
        self.set_active_cwd("")
        return report.removed

    async def remove(self, name: str, discard: bool) -> None:
        await self.manager.remove(name, ExitOptions(discard_changes=discard))
        session = self.manager.current_session()
        if session is None:
            self.set_active_cwd("")


def open_manager(project) -> Manager | None:
    """非 git 仓库根目录时返回 None——调用方据此判断 Worktree 是否可用。"""
    # Manager only accepts repository roots, so a plain folder (including a
    # subdirectory inside a repository) needs no synchronous Git subprocess.
    # Keep Git's own resolution for explicitly configured external work trees.
    if not (os.environ.get('GIT_DIR') or os.environ.get('GIT_WORK_TREE')):
        try:
            if not (Path(project)/'.git').exists():
                return None
        except OSError:
            return None
    try:
        return Manager(project)
    except (ValueError, OSError):
        return None


__all__ = ["WorktreeAdapter", "open_manager"]
