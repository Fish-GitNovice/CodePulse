"""内置 Agent 定义的读取。

内置文件随包发布，用 `importlib.resources` 读取，装成 wheel 后依然可读。
内置定义解析失败是代码 bug，直接抛错让启动期就暴露。
"""

from __future__ import annotations

from copy import deepcopy
from functools import lru_cache
from importlib.resources import files

from .definition import Definition, FORK_NAME, Source
from .parser import parse_definition

BUILTIN_PACKAGE = "codepulse.subagent.builtin"


@lru_cache(maxsize=1)
def _builtin_definitions() -> tuple[Definition, ...]:
    package = files(BUILTIN_PACKAGE)
    definitions: list[Definition] = []
    for entry in sorted(package.iterdir(), key=lambda item: item.name):
        if not entry.name.endswith(".md"):
            continue
        definitions.append(parse_definition(entry.read_bytes(), f"builtin:{entry.name}", Source.BUILTIN))
    return tuple(definitions)


def builtin_definitions() -> list[Definition]:
    # Packaged definitions cannot change during a run. User/project roles are
    # still read afresh by load_catalog; each catalogue owns mutable copies.
    return deepcopy(list(_builtin_definitions()))


def fork_definition() -> Definition:
    """Fork 路径用的临时定义。

    `system_prompt` 留空表示子 Agent 继承父 Agent 的系统提示（prompt cache
    因此可以命中同一段前缀）；`disallowed_tools` 刻意不含 Agent 工具——Fork
    子 Agent 的工具列表保留 Agent，靠调用入口的嵌套检测拦截。
    """
    return Definition(
        name=FORK_NAME,
        description="Fork 式子 Agent：继承父对话历史，在独立上下文里完成分配的任务",
        model="inherit",
        max_turns=0,
        permission_mode="default",
        source=Source.BUILTIN,
    )


__all__ = ["BUILTIN_PACKAGE", "builtin_definitions", "fork_definition"]
