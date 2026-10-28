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
