"""Agent 角色的完整定义，从 Markdown + YAML frontmatter 解析而来。"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum
from typing import Literal
from ..plugin_approval import PluginApproval

from ..permission.models import PermissionMode

# Fork 路径用的临时角色名：没有 subagent_type 时走这条分支。
FORK_NAME = "__fork__"

AgentModel = Literal["haiku", "sonnet", "opus", "inherit"]
VALID_MODELS: tuple[str, ...] = ("haiku", "sonnet", "opus", "inherit")
# isolation 的合法取值："" 表示不做文件系统隔离，worktree 表示在独立 Git Worktree 里跑。
VALID_ISOLATION: tuple[str, ...] = ("", "worktree")


class Source(IntEnum):
    """定义来源；数值越大优先级越高，同名时高优先级覆盖低优先级。"""

    BUILTIN = 0
    USER = 1
    PROJECT = 2
    PLUGIN = 3  # 占位：不实现真插件加载，加载顺序里这一层恒为空

    def __str__(self) -> str:
        return {0: "builtin", 1: "user", 2: "project", 3: "plugin"}.get(int(self), "unknown")


@dataclass
class Definition:
    """一个 Agent 角色的完整定义。

    frontmatter 的 `name` / `description` 映射成 name / description，
    `system_prompt` 是 Markdown 正文——子 Agent 的身份与行为规范，
    注入一次后伴随它整个生命周期（与 Skill 每轮注入的活跃指令不同）。
    """

    name: str
    description: str
    tools: list[str] = field(default_factory=list)             # 白名单；空表示不收窄
    disallowed_tools: list[str] = field(default_factory=list)  # 黑名单
    model: str = "inherit"
    max_turns: int = 0                     # 0 表示沿用全局 MAX_ITERATIONS
    permission_mode: PermissionMode = "default"
    dont_ask: bool = False                 # permissionMode: dontAsk 的等价开关
    background: bool = False               # true 时强制后台
    isolation: str = ""                    # "" 或 "worktree"：在独立 Git Worktree 里工作
    system_prompt: str = ""
    file_path: str = ""
    source: Source = Source.BUILTIN
    plugin_approval: PluginApproval | None = field(default=None, repr=False, compare=False)

    def is_fork(self) -> bool:
        return self.name == FORK_NAME

    def label(self) -> str:
        return f"{self.name}（{self.source}）"


__all__ = ["Definition", "FORK_NAME", "AgentModel", "Source", "VALID_ISOLATION", "VALID_MODELS"]
