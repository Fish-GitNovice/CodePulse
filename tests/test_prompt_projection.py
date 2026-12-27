"""P1-8：系统提示词拆成工具集恒定的稳定前缀与随本轮工具集变化的动态工具边界。"""
import pytest

from codepulse.prompt import build_system_prompt
from codepulse.prompt.projection import project_system_prompt, render_tool_guidance

# 随本轮工具集增减、必须待在缓存断点之后动态尾部的内容标记。
_TOOL_SCOPED_MARKERS = ('read 的 offset/limit', '【外部 MCP 工具】', '【检索与研究】', '【资料与事实核对】')


def test_stable_prompt_is_tool_independent():
    system = build_system_prompt(instructions='必须保留客户合同金额。', memory='交付目录为deliverables。')
    stable = project_system_prompt(system)
    # 稳定前缀剔除全部工具相关模块，长度严格小于完整系统提示。
    assert len(stable) < len(system)
    # 会话级核心规则、指令与记忆仍留在稳定前缀，享受缓存。
    for text in ('【权限与操作边界】', '【指令来源与内容可信度】', '【内容边界】',
                 '必须保留客户合同金额。', '交付目录为deliverables。', '【验证与失败处理】'):
        assert text in stable
    # 工具边界说明已全部移出稳定前缀——它不再随工具集变化，也就不会打断缓存。
    for marker in _TOOL_SCOPED_MARKERS:
        assert marker not in stable


def test_tool_guidance_matches_the_registry():
    guidance = render_tool_guidance(['read', 'write', 'verify_task'])
    assert 'read 的 offset/limit' in guidance and 'write 用于' in guidance
    assert '不要把 Bash 的 heredoc' not in guidance
    assert '不把静态图片' not in guidance


def test_network_and_mcp_guidance_appear_when_those_tools_exist():
    guidance = render_tool_guidance(['web_search', 'mcp__calendar__read'])
    assert '【检索与研究】' in guidance
    assert '【外部 MCP 工具】' in guidance


@pytest.mark.parametrize('name', ['browser_snapshot', 'browser_navigate', 'browser_read', 'browser_screenshot'])
def test_browser_only_tools_count_as_research_capable(name):
    guidance = render_tool_guidance([name])
    assert '【检索与研究】' in guidance          # 浏览器具备联网检索能力
    assert '【外部 MCP 工具】' not in guidance    # 没有 mcp__ 工具时不声明外部工具边界


def test_no_tool_guidance_keeps_fact_check_without_research_promise():
    guidance = render_tool_guidance([])
    assert '【资料与事实核对】' in guidance        # 无联网工具仍要求以证据为准、不虚构来源
    assert '【检索与研究】' not in guidance
    assert '【外部 MCP 工具】' not in guidance
    assert 'read 的 offset/limit' not in guidance


def test_custom_system_is_opaque_and_suffix_survives():
    assert project_system_prompt('Custom policy and role') == 'Custom policy and role'
    system = build_system_prompt() + '\n\n角色职责：只核对账单。'
    stable = project_system_prompt(system)
    assert stable.endswith('角色职责：只核对账单。')
    for marker in _TOOL_SCOPED_MARKERS:
        assert marker not in stable


def test_every_run_note_is_dropped_without_the_run_tool():
    """工具说明按条目声明归属；没有 run 时动态尾部不能残留任何 run 用法约定。"""
    guidance = render_tool_guidance(['read'])
    assert '不要把 Bash 的 heredoc' not in guidance
    assert '命令失败后根据具体错误' not in guidance
    assert '优先使用项目现有虚拟环境' not in guidance


def test_tool_notes_declare_their_tool_membership():
    from codepulse.prompt.modules import tool_notes

    notes = tool_notes()
    assert all(note.text.strip() for note in notes)
    assert frozenset({'run'}) in {note.tools for note in notes}
    # 标题行与通用约束不属于任何工具，任何工具集下都保留
    assert any(not note.tools for note in notes)


def test_fixed_modules_load_from_text_files_in_priority_order():
    from codepulse.prompt.modules import fixed_modules

    modules = fixed_modules()
    assert [module.priority for module in modules] == sorted(module.priority for module in modules)
    assert all(module.content.strip() for module in modules)
    assert {module.name for module in modules} >= {'identity', 'tools', 'output'}


def test_deliverable_and_multi_problem_safeguards_present():
    from pathlib import Path

    from codepulse.prompt.capabilities import render_capabilities
    from codepulse.prompt.modules import fixed_modules
    from codepulse.tool.deliver import Deliver

    by_name = {module.name: module.content for module in fixed_modules()}
    assert '按题拆分成各自文件' in by_name['general_work']
    assert '正文与文件一致' in by_name['output'] or '不得正文拆开、落盘却合并成另一个版本' in by_name['output']

    caps = render_capabilities(['deliver'])
    assert '只 deliver 这些目标文件' in caps
    assert '不内联渲染本地 Markdown 图片' in caps
    assert '中间 *.html' in Deliver.description

    homework_skill = (
        Path(__file__).resolve().parents[1]
        / 'src' / 'codepulse' / 'skills' / 'builtin' / 'homework' / 'SKILL.md'
    ).read_text(encoding='utf-8')
    assert '每题单独一个文件' in homework_skill
    assert '与实际交付文件保持一致' in homework_skill
