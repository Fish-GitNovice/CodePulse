"""Skill 技能包的核心数据结构：定义、元信息、专属工具与激活条目。"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, NamedTuple
from pathlib import Path
from ..plugin_approval import PluginApproval

if TYPE_CHECKING:
    from .trust import ProjectSkillApproval

# Skill 名同时是 Slash Command 命令名，因此只允许小写标识符。
NAME_PATTERN = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
VALID_MODES = {"inline", "fork"}
VALID_FORK_CONTEXTS = {"none", "recent", "full"}


class SkillSource(str, Enum):
    """扫描顺序为 builtin → plugin → user → project。内置名称保留，其余来源按顺序覆盖。"""

    BUILTIN = "builtin"
    PLUGIN = "plugin"
    USER = "user"
    PROJECT = "project"

    def __str__(self) -> str:
        return self.value


@dataclass
class SkillMeta:
    """SKILL.md frontmatter；字段缺省值即 spec 的解析规则。"""

    name: str = ""
    description: str = ""
    allowed_tools: list[str] = field(default_factory=list)
    mode: str = "inline"          # inline / fork；未知值按 inline 处理
    fork_context: str = "none"    # none / recent / full；仅 fork 模式生效
    model: str | None = None       # 指定 fork 执行用的模型；空沿用主对话

    def is_fork(self) -> bool:
        return self.mode == "fork"


@dataclass
class ToolSpec:
    """tool.json 里声明的一个专属工具；exec 脚本以 stdin 收 JSON 参数。"""

    name: str
    command: list[str]
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})
    base_dir: Path = Path(".")   # exec 的 cwd，固定为 Skill 目录
    plugin_approval: PluginApproval | None = field(default=None, repr=False, compare=False)
    project_approval: ProjectSkillApproval | None = field(default=None, repr=False, compare=False)


@dataclass
class Skill:
    """一个已解析的 Skill 目录；PromptBody 启动时缓存、执行时重读覆盖。"""

    meta: SkillMeta
    prompt_body: str
    source_dir: str
    source: SkillSource
    tool_specs: list[ToolSpec] = field(default_factory=list)
    plugin_approval: PluginApproval | None = field(default=None, repr=False, compare=False)
    is_remote_installed: bool = False


class ActiveEntry(NamedTuple):
    """已激活 Skill 的一条记录； NamedTuple 让它可直接按 (name, body) 解包。"""

    name: str
    body: str


def tool_spec_to_definition(spec: ToolSpec) -> dict[str, Any]:
    """转成标准 function calling 定义；input_schema 需是合法 JSON 对象。"""
    try:
        schema = json.loads(json.dumps(spec.input_schema)) if spec.input_schema else {"type": "object"}
    except (TypeError, ValueError):
        schema = {"type": "object"}
    return {"name": spec.name, "description": spec.description or spec.name, "input_schema": schema}
