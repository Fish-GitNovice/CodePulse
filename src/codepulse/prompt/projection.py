"""Project built-in tool guidance onto the actual registry, keeping core rules.

P1-8：工具边界说明随本轮工具集变化。把它留在 ``stable`` 里，切 plan 模式或进入
收尾轮都会改动整段 ``tools → system → 历史`` 缓存前缀，让已缓存的历史全部作废。
这里把系统提示词拆成两半：

* ``project_system_prompt`` 只产出与会话级恒定、与工具集无关的稳定前缀——四个随工具
  集增减的模块（``external_tools`` / ``tools`` / ``editing`` / ``research``）从中剔除；
* ``render_tool_guidance`` 按本轮注册表投影这四个模块，交调用方放进缓存断点之后的
  动态尾部（``request.system.environment``）。工具集变化只重付这几百 token 的全价，
  稳定前缀与历史继续按 0.1x 命中。
"""
from dataclasses import replace
from functools import lru_cache

from .modules import fixed_modules, render_tool_notes

# 会随本轮工具集增减、必须移出稳定前缀的模块。其余模块与会话级指令/记忆/角色后缀
# 一起构成逐轮不变的缓存前缀。
TOOL_SCOPED_MODULES = frozenset({"external_tools", "tools", "editing", "research"})


def _project_modules(names: frozenset[str]) -> list:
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


@lru_cache(maxsize=1)
def _core():
    from . import assemble_system
    return assemble_system(fixed_modules())


@lru_cache(maxsize=1)
def _stable_core():
    """工具集无关的稳定前缀：固定模块剔除全部随工具集变化的部分。"""
    from . import assemble_system
    return assemble_system([m for m in fixed_modules() if m.name not in TOOL_SCOPED_MODULES])


@lru_cache(maxsize=64)
def _tool_guidance(names: frozenset[str]) -> str:
    from . import assemble_system
    return assemble_system(_project_modules(names))


def is_builtin_system_prompt(system: str) -> bool:
    """会话系统是否以内置固定模块开头；只有内置提示词才需要拆出工具边界。"""
    return system.startswith(_core())


def project_system_prompt(system: str) -> str:
    """工具集恒定的稳定前缀；自定义策略与指令/记忆/角色后缀原样保留。

    不再接受工具名：逐轮变化的工具边界已移到 ``render_tool_guidance``，留在稳定
    前缀里会让每次工具集变化都打断整段缓存。"""
    core = _core()
    if not system.startswith(core):
        return system
    return _stable_core() + system[len(core):]


def render_tool_guidance(tool_names) -> str:
    """按本轮注册表投影工具边界说明，供调用方放进缓存断点之后的动态尾部。"""
    return _tool_guidance(frozenset(tool_names))
