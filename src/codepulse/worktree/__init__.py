"""Git Worktree 隔离：让多个 Agent 在同一仓库的不同工作目录里并行工作。

SubAgent 隔离了消息、权限账本和文件缓存，但文件系统仍然共享——主 Agent 和后台子
Agent 同时改同一个文件就会互相覆盖。Git 分支解决不了这个问题（同一时刻只有一个
工作目录），Worktree 可以：同一仓库挂多个目录，各自一个分支，共享版本库。

* `Manager` —— 创建 / 快速恢复 / 进入 / 退出 / 删除 / 过期清理
* `validate_slug` —— 防路径遍历的第一道闸（名称会进路径和分支名）
* `WorktreeSession` —— 「进来之前在哪」，落盘供意外退出后恢复

本包不依赖 agent / tui，只依赖标准库与 git 命令。
"""

from .git import has_unpushed_commits, has_worktree_changes, resolve_head_sha_from_fs, run_git
from .manager import (
    AutoCleanupReport,
    DEFAULT_STALE_HOURS,
    ExitAction,
    ExitOptions,
    ExitReport,
    Manager,
    MergeReport,
    Worktree,
    WorktreeHasChangesError,
    random_agent_name,
)
from .session import WorktreeSession, clear_session, load_session, save_session
from .setup import DEFAULT_SYMLINK_DIRS, perform_post_creation_setup
from .slug import EPHEMERAL_PATTERN, flat_slug, is_ephemeral, unflat_slug, validate_slug

__all__ = [
    "AutoCleanupReport",
    "DEFAULT_STALE_HOURS",
    "DEFAULT_SYMLINK_DIRS",
    "EPHEMERAL_PATTERN",
    "ExitAction",
    "ExitOptions",
    "ExitReport",
    "Manager",
    "MergeReport",
    "Worktree",
    "WorktreeHasChangesError",
    "WorktreeSession",
    "clear_session",
    "flat_slug",
    "has_unpushed_commits",
    "has_worktree_changes",
    "is_ephemeral",
    "load_session",
    "perform_post_creation_setup",
    "random_agent_name",
    "resolve_head_sha_from_fs",
    "run_git",
    "save_session",
    "unflat_slug",
    "validate_slug",
]
