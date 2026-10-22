"""子 Agent 的工具过滤多层防线。

每层防不同的风险，组合起来覆盖所有场景：

1. 全局禁止 `ALL_AGENT_DISALLOWED_TOOLS` —— 子 Agent 永远拿不到 Agent 工具，
   从根源上断绝无限嵌套。Fork 路径是唯一的例外：它的工具列表刻意保留 Agent
   工具（为了与父对话的 prompt cache 前缀一致），改由调用入口的嵌套检测拦截。
2. 自定义角色额外禁止 `CUSTOM_AGENT_DISALLOWED_TOOLS` —— 默认空，接口预留。
3. 后台白名单 `ASYNC_AGENT_ALLOWED_TOOLS` —— 后台子 Agent 只能用基础读写与
   网络工具，拿不到任何元工具。
4. 角色定义层 `tools` 白名单 + `disallowedTools` 黑名单 —— 业务能力约束，
   白名单先确定范围，黑名单再从中排除。

过滤只发生在子 Agent 构造时，主 Agent 看到的工具列表始终不变。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..subagent.definition import Source

# 任何子 Agent 都不能用的工具名。
ALL_AGENT_DISALLOWED_TOOLS: list[str] = ["Agent"]

# 团队成员由独立 Runtime 注入协作工具，普通子 Agent 不拥有团队控制权。
TEAM_DISALLOWED_TOOLS = frozenset({"TeamCreate", "TeamDelete", "SpawnTeammate", "ListTeams", "TaskCreate", "TaskUpdate"})

# 用户 / 项目 / 插件来源的角色比内置角色多禁用的工具。默认空。
CUSTOM_AGENT_DISALLOWED_TOOLS: list[str] = []

# 后台子 Agent 的白名单：只有基础读写、搜索、命令与 Skill 工具。
ASYNC_AGENT_ALLOWED_TOOLS: list[str] = [
    "read_file", "read_image", "write_file", "edit_file", "generate_image",
    "glob", "grep",
    "web_search", "web_fetch", "get_weather",
    "bash",
    "load_skill", "install_skill",
]

# 任务管理类元工具：它们标了 is_system（默认豁免白名单），后台子 Agent 必须
# 显式剔除——后台任务不该再去管别的后台任务。
AGENT_META_TOOLS: list[str] = ["TaskList", "TaskGet", "TaskStop", "SendMessage"]


def is_mcp_or_skill(name: str) -> bool:
    """MCP 工具按命名约定识别；这类工具不受后台白名单限制。"""
    return name.startswith("mcp__")


@dataclass
class FilterParams:
    all: list[str]                       # registry 里全部工具名
    source: int | Source = Source.BUILTIN
    background: bool = False
    fork: bool = False                   # Fork 路径保留 Agent 工具
    allowed: list[str] = field(default_factory=list)      # 角色定义 tools
    disallowed: list[str] = field(default_factory=list)   # 角色定义 disallowedTools


def apply_agent_tool_filter(params: FilterParams) -> list[str]:
    """按顺序应用四层过滤，返回最终允许的工具名列表。"""
    names = list(dict.fromkeys(params.all))
    names = [name for name in names if name not in TEAM_DISALLOWED_TOOLS]
    if not params.fork:
        names = [name for name in names if name not in set(ALL_AGENT_DISALLOWED_TOOLS)]
    if int(params.source) >= int(Source.USER):
        names = [name for name in names if name not in set(CUSTOM_AGENT_DISALLOWED_TOOLS)]
    if params.background:
        allowed = set(ASYNC_AGENT_ALLOWED_TOOLS)
        # Fork 路径刻意保留 Agent 工具：它的工具列表要与父对话保持一致，
        # prompt cache 才能命中同一段前缀；嵌套改由 Agent 工具入口的
        # 上下文检测拦截（三道闸）。
        keep = set(ALL_AGENT_DISALLOWED_TOOLS) if params.fork else set()
        names = [name for name in names if name in allowed or is_mcp_or_skill(name) or name in keep]
    if params.disallowed:
        blocked = set(params.disallowed)
        names = [name for name in names if name not in blocked]
    if params.allowed:
        whitelist = set(params.allowed)
        names = [name for name in names if name in whitelist]
    return names


def background_denied_tools(background: bool) -> list[str]:
    """标了 is_system 的工具会绕过白名单，后台子 Agent 需要显式剔除的名单。

    注意不含 Agent：Agent 工具的可见性由白名单决定（定义式剔除、Fork 保留），
    放进这里会把 Fork 子 Agent 的工具列表也改掉，破坏 prompt cache 前缀一致性。
    """
    return list(AGENT_META_TOOLS) if background else []


__all__ = [
    "AGENT_META_TOOLS",
    "ALL_AGENT_DISALLOWED_TOOLS",
    "ASYNC_AGENT_ALLOWED_TOOLS",
    "CUSTOM_AGENT_DISALLOWED_TOOLS",
    "FilterParams",
    "apply_agent_tool_filter",
    "background_denied_tools",
    "is_mcp_or_skill",
]
