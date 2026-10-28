"""Project built-in tool guidance onto the actual registry, keeping core rules."""
from dataclasses import replace
from functools import lru_cache

from .modules import fixed_modules


@lru_cache(maxsize=1)
def _core():
    from . import assemble_system
    return assemble_system(fixed_modules())


@lru_cache(maxsize=64)
def _projected(names: frozenset[str]) -> str:
    from . import assemble_system
    network = bool(names & {'web_search', 'web_fetch', 'get_weather', 'browser'}) or any(
        name.startswith(('mcp__', 'browser_')) for name in names)
    modules = []
    for module in fixed_modules():
        if module.name == 'external_tools' and not any(name.startswith('mcp__') for name in names):
            continue
        if module.name == 'editing' and not names & {'edit', 'write', 'run'}:
            continue
        if module.name == 'tools':
            if not names:
                continue
            lines = []
            for line in module.content.splitlines():
                first = line.split(' ', 1)[0]
                if first in {'read', 'read_image', 'read_document_image', 'validate_file',
                             'generate_image', 'generate_video', 'edit', 'write', 'deliver', 'run'} and first not in names:
                    continue
                if line.startswith('读取项目时先用') and not names & {'read', 'find', 'search'}:
                    continue
                if line.startswith(('优先使用项目现有虚拟环境', '命令失败后')) and 'run' not in names:
                    continue
                lines.append(line)
            module = replace(module, content='\n'.join(lines))
        if module.name == 'research' and not network:
            module = replace(module, content='【资料与事实核对】\n'
                '以用户提供的材料和本轮实际取得的证据为准；时效事实不能凭旧知识断言。'
                '没有联网工具或可靠材料时说明无法核实，不虚构来源、链接或查询结果。'
                '精确保留用户给定的名称、路径、型号和限定条件，不擅自用相近对象代替。'
                '区分事实、推断和未知信息，证据冲突时说明差异。')
        modules.append(module)
    return assemble_system(modules)


def project_system_prompt(system: str, tool_names) -> str:
    """Custom policies and all instruction/memory/role suffixes stay untouched."""
    core = _core()
    if not system.startswith(core):
        return system
    return _projected(frozenset(tool_names)) + system[len(core):]
