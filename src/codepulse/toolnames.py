"""内置工具改名前后的对应关系：唯一来源。

原来的名字是 `read_file` / `write_file` / `edit_file` / `bash` / `glob` / `grep`，
现在统一成短英文：`read` / `write` / `edit` / `run` / `find` / `search`。

为什么注册名不用中文：模型接口的函数名契约是 `^[a-zA-Z0-9_-]{1,64}$`
（OpenAI 与 Anthropic 都是），中文名会被服务端直接拒掉。界面上的中文展示名
在 `desktop_tools.TOOL_VOCABULARY`，跟这里分开。

旧名一律保留成别名——用户配置里的工具开关、角色定义的 `tools` 白名单、
历史会话里的工具记录、用户自己写的权限规则，都不能因为改名而失效。
"""

from __future__ import annotations
from .git_specs import GIT_TOOL_NAMES

# 旧注册名 → 现注册名。
LEGACY_TOOL_NAMES: dict[str, str] = {
    "read_file": "read",
    "write_file": "write",
    "edit_file": "edit",
    "bash": "run",
    "glob": "find",
    "grep": "search",
}

# 权限语义分组与元工具名单：全局唯一来源，permission.engine / agent.types 共用。
PATH_READ_TOOLS = frozenset({"read", "read_image", "review_ui", "read_document_image", "validate_file"})
READ_TOOLS = PATH_READ_TOOLS | frozenset({"find", "search", "load_skill"})
WRITE_TOOLS = frozenset({"write", "edit", "apply_patch", "generate_image", "generate_video"})
COMMAND_TOOLS = frozenset({"run", "read_process", "kill_process", "terminal_screenshot", *GIT_TOOL_NAMES})
NETWORK_TOOLS = frozenset({"web_search", "web_fetch", "get_weather"})
AUTOMATION_TOOLS = frozenset({"browser", "browser_snapshot", "open_preview", "start_preview", "schedule", "schedule_list"})
SKILL_TOOLS = frozenset({"load_skill", "install_skill"})
FILE_TOOLS = READ_TOOLS | WRITE_TOOLS

# 元工具：注册进 registry 后要自动被权限引擎认识，否则会掉进「未知工具」被硬拒。
META_TOOL_NAMES = (
    "Agent", "TaskList", "TaskGet", "TaskStop", "SendMessage",
    "TeamCreate", "TeamDelete", "SpawnTeammate", "ListTeams",
    "TaskCreate", "TaskUpdate", "ask_user", "verify_task",
    "task_executions", "continue_task", "update_plan",
)

# 系统自带工具与元工具的注册名。由上述分类集合与元工具名单派生，避免多处维护后悄悄漂移。
BUILTIN_TOOL_NAMES = frozenset(
    FILE_TOOLS
    | COMMAND_TOOLS
    | SKILL_TOOLS
    | NETWORK_TOOLS
    | AUTOMATION_TOOLS
    | frozenset(META_TOOL_NAMES)
    | frozenset({"deliver"})
)

# Skill 不得占用的名字：内置/元工具、旧注册名，以及权限层的命令与文件别名。
# 注册表本身会拒绝同名覆盖，但桌面端先在不含内置工具的临时注册表里登记
# Skill 工具，顺序差异会让 `Agent` 这类名字挤掉真正的元工具、并复用它的
# 授权规则；在解析阶段拒绝最稳妥。大小写不敏感：权限层会归一化工具名。
RESERVED_SKILL_TOOL_NAMES = frozenset(
    {name.lower() for name in BUILTIN_TOOL_NAMES}
    | {name.lower() for name in LEGACY_TOOL_NAMES}
    | {"shell", "command", "readfile"}
)


def canonical_tool_name(name: str) -> str:
    """把旧名映射成现名；已经是现名或非内置工具的原样返回。"""
    return LEGACY_TOOL_NAMES.get(name, name)


__all__ = [
    "AUTOMATION_TOOLS",
    "BUILTIN_TOOL_NAMES",
    "COMMAND_TOOLS",
    "FILE_TOOLS",
    "LEGACY_TOOL_NAMES",
    "META_TOOL_NAMES",
    "NETWORK_TOOLS",
    "PATH_READ_TOOLS",
    "READ_TOOLS",
    "RESERVED_SKILL_TOOL_NAMES",
    "SKILL_TOOLS",
    "WRITE_TOOLS",
    "canonical_tool_name",
]
