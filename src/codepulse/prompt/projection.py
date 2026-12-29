"""Project built-in tool guidance onto the actual registry, keeping core rules.

工具边界说明随本轮工具集变化。为避免切换工具集时打断历史缓存，
这里把系统提示词拆成两半：

* ``project_system_prompt`` 只产出与会话级恒定、与工具集无关的稳定前缀——四个随工具
  集增减的模块（``external_tools`` / ``tools`` / ``editing`` / ``research``）从中剔除；
* ``render_tool_guidance`` 按本轮注册表投影这四个模块。默认放入动态尾部。
  对经过实测的 guided 请求，Agent 可将内置说明和能力边界附在稳定前缀后。
  外部工具描述、工作区环境和附件仍在动态尾部。
"""
from collections.abc import Iterable
from dataclasses import replace
from functools import lru_cache
from typing import Any

from .modules import fixed_modules, render_tool_notes

# 会随本轮工具集增减、必须移出稳定前缀的模块。其余模块与会话级指令/记忆/角色后缀
# 一起构成逐轮不变的缓存前缀。
TOOL_SCOPED_MODULES = frozenset({"external_tools", "tools", "editing", "document_scope", "research"})


def _project_modules(names: frozenset[str]) -> list[Any]:
    """投影随工具集变化的四个模块；按结构条目过滤，不靠行首猜。"""
    network = bool(names & {"web_search", "web_fetch", "get_weather", "browser"}) or any(
        name.startswith(("mcp__", "browser_")) for name in names)
    modules = []
    for module in fixed_modules():
        if module.name not in TOOL_SCOPED_MODULES:
            continue
        if module.name == "external_tools" and not any(name.startswith("mcp__") for name in names):
            continue
        if module.name == "editing" and not names & {"edit", "write", "run"}:
            continue
        if module.name == "document_scope" and not names & {"write", "edit", "apply_patch", "deliver", "validate_file", "read_document_image"}:
            continue
        if module.name == "tools":
            content = render_tool_notes(names)
            if not content:
                continue
            module = replace(module, content=content)
        if module.name == "research" and not network:
            module = replace(module, content="【资料与事实核对】\n"
                "以用户提供的材料和本轮实际取得的证据为准；时效事实不能凭旧知识断言。"
                "没有联网工具或可靠材料时说明无法核实，不虚构来源、链接或查询结果。"
                "精确保留用户给定的名称、路径、型号和限定条件，不擅自用相近对象代替。"
                "区分事实、推断和未知信息，证据冲突时说明差异。")
        modules.append(module)
    return modules


@lru_cache(maxsize=4)
def _core(profile: str) -> str:
    from . import assemble_system
    return str(assemble_system(fixed_modules()))


@lru_cache(maxsize=4)
def _stable_core(profile: str) -> str:
    """工具集无关的稳定前缀：固定模块剔除全部随工具集变化的部分。"""
    from . import assemble_system
    return str(assemble_system([m for m in fixed_modules() if m.name not in TOOL_SCOPED_MODULES]))


@lru_cache(maxsize=64)
def _tool_guidance(profile: str, names: frozenset[str]) -> str:
    from . import assemble_system
    return str(assemble_system(_project_modules(names)))


def _active_profile() -> str:
    from ..harness_profile import harness_profile
    return harness_profile()


def is_builtin_system_prompt(system: str) -> bool:
    """会话系统是否以内置固定模块开头；只有内置提示词才需要拆出工具边界。"""
    return system.startswith(_core(_active_profile()))


def project_system_prompt(system: str) -> str:
    """工具集恒定的稳定前缀；自定义策略与指令/记忆/角色后缀原样保留。

    不再接受工具名：逐轮变化的工具边界已移到 ``render_tool_guidance``，留在稳定
    前缀里会让每次工具集变化都打断整段缓存。"""
    profile = _active_profile()
    core = _core(profile)
    if not system.startswith(core):
        return system
    return _stable_core(profile) + system[len(core):]


def render_tool_guidance(tool_names: Iterable[str]) -> str:
    """仅按当前工具集选择本地内置说明，不插入外部工具描述。"""
    return _tool_guidance(_active_profile(), frozenset(tool_names))
