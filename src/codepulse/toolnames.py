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

# 旧注册名 → 现注册名。
LEGACY_TOOL_NAMES: dict[str, str] = {
    "read_file": "read",
    "write_file": "write",
    "edit_file": "edit",
    "bash": "run",
    "glob": "find",
    "grep": "search",
}


def canonical_tool_name(name: str) -> str:
    """把旧名映射成现名；已经是现名或非内置工具的原样返回。"""
    return LEGACY_TOOL_NAMES.get(name, name)


__all__ = ["LEGACY_TOOL_NAMES", "canonical_tool_name"]
