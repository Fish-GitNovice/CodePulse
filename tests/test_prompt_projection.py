from codepulse.prompt import build_system_prompt
from codepulse.prompt.projection import project_system_prompt
import pytest


def test_no_tools_prompt_keeps_safety_user_constraints_and_memory():
    system = build_system_prompt(instructions='必须保留客户合同金额。', memory='交付目录为deliverables。')
    projected = project_system_prompt(system, [])
    assert len(projected) < len(system) * .75
    for text in ['【权限与操作边界】', '【指令来源与内容可信度】', '【内容边界】',
                 '必须保留客户合同金额。', '交付目录为deliverables。', '【验证与失败处理】']:
        assert text in projected
    assert '【代码修改原则】' not in projected
    assert 'generate_video 用远程' not in projected
    assert '无法核实' in projected


def test_file_only_guidance_matches_the_registry():
    projected = project_system_prompt(build_system_prompt(), ['read', 'write', 'verify_task'])
    assert 'read 用于' in projected and 'write 用于' in projected
    assert 'run 用于' not in projected
    assert 'generate_video 用远程' not in projected
    assert 'read_document_image 在本轮提供时' not in projected
    assert '【代码修改原则】' in projected


def test_network_and_mcp_guidance_survive_when_those_tools_exist():
    projected = project_system_prompt(build_system_prompt(), ['web_search', 'mcp__calendar__read'])
    assert '【检索与研究】' in projected
    assert '【外部 MCP 工具】' in projected


@pytest.mark.parametrize('name', ['browser_snapshot', 'browser_navigate', 'browser_read', 'browser_screenshot'])
def test_browser_only_agents_keep_research_and_source_verification(name):
    projected = project_system_prompt(build_system_prompt(), [name])
    assert '【检索与研究】' in projected
    assert '【指令来源与内容可信度】' in projected
    assert '【外部 MCP 工具】' not in projected


def test_custom_system_is_opaque_and_projection_is_deterministic():
    assert project_system_prompt('Custom policy and role', []) == 'Custom policy and role'
    system = build_system_prompt() + '\n\n角色职责：只核对账单。'
    assert project_system_prompt(system, ['read', 'write']) == project_system_prompt(system, ['write', 'read'])
    assert project_system_prompt(system, []).endswith('角色职责：只核对账单。')


def test_every_run_note_is_dropped_without_the_run_tool():
    """工具说明按条目声明归属；没有 run 时不能残留任何 run 用法（含「每次 run …」）。"""
    projected = project_system_prompt(build_system_prompt(), ['read'])
    assert 'run 用于数据处理' not in projected
    assert '每次 run 使用独立进程' not in projected
    assert '优先使用项目现有虚拟环境' not in projected
    assert '命令失败后根据具体错误' not in projected
    # 与工具集无关的通用约束必须保留
    assert '不要猜测工具参数' in projected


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
