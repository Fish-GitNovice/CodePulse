"""Regression tests for Phase 2 & Phase 3 Harness profiles and refactorings."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from codepulse.compact.budget import input_limit
from codepulse.compact.const import SUMMARY_TOOL_SNIPPET_CHARS
from codepulse.compact.manager import ContextManager
from codepulse.conversation import Conversation
from codepulse.harness_profile import harness_profile, is_legacy, is_minimal, is_slim
from codepulse.llm import StreamEnd, TextDelta, Message, ToolUseBlock, ThinkingBlock
from codepulse.llm.anthropic_provider import _supports_adaptive_thinking
from codepulse.llm.serialization import old_thinking_cutoff
from codepulse.permission.commands import command_kind
from codepulse.permission.sandbox import PathSandbox
from codepulse.prompt import build_system_prompt, compose_light_role_prompt
from codepulse.prompt.skills_block import render_active_skills_block
from codepulse.reasoning import DEFAULT_OUTPUT_BUDGET, SLIM_DEFAULT_OUTPUT_BUDGET, output_budget
from codepulse.tool.ask_user import AskUser
from codepulse.tool.filter import ASYNC_AGENT_ALLOWED_TOOLS
from codepulse.ui_quality import _FIGURE


def test_harness_profile_modes_and_prompt_sizes(monkeypatch):
    monkeypatch.delenv('CODEPULSE_HARNESS_PROFILE', raising=False)
    assert harness_profile() == 'slim' and is_slim() and not is_legacy() and not is_minimal()
    slim_prompt = build_system_prompt()

    monkeypatch.setenv('CODEPULSE_HARNESS_PROFILE', 'legacy')
    assert is_legacy() and not is_slim()
    legacy_prompt = build_system_prompt()

    monkeypatch.setenv('CODEPULSE_HARNESS_PROFILE', 'minimal')
    assert is_minimal() and is_slim()
    minimal_prompt = build_system_prompt()

    assert len(slim_prompt.encode('utf-8')) < len(legacy_prompt.encode('utf-8')) * 0.65
    assert len(minimal_prompt.encode('utf-8')) < len(slim_prompt.encode('utf-8'))
    light = compose_light_role_prompt('仅审查权限边界', source='hook:sec')
    assert len(light.encode('utf-8')) < len(legacy_prompt.encode('utf-8')) * 0.3


def test_anthropic_adaptive_thinking_supports_multidigit_versions():
    assert _supports_adaptive_thinking('claude-opus-4-6') is True
    assert _supports_adaptive_thinking('claude-opus-4-10') is True
    assert _supports_adaptive_thinking('claude-sonnet-5-0') is True
    assert _supports_adaptive_thinking('claude-opus-4-5') is False
    assert _supports_adaptive_thinking('claude-3-7-sonnet') is False


def test_output_budget_and_compaction_defaults(monkeypatch):
    monkeypatch.setenv('CODEPULSE_HARNESS_PROFILE', 'slim')
    cfg = SimpleNamespace(model='custom-model', max_output_tokens=None, thinking=False, params={}, context_window=128_000)
    assert output_budget(cfg) == SLIM_DEFAULT_OUTPUT_BUDGET
    assert input_limit(128_000, 65_536) == 59_464
    assert SUMMARY_TOOL_SNIPPET_CHARS >= 6_000

    monkeypatch.setenv('CODEPULSE_HARNESS_PROFILE', 'legacy')
    assert output_budget(cfg) == DEFAULT_OUTPUT_BUDGET
    assert input_limit(128_000, 65_536) == 31_464


def test_old_thinking_replayed_by_default_in_slim(monkeypatch):
    msgs = [
        Message('user', 'first'),
        Message('assistant', 'done', thinking_blocks=[ThinkingBlock('x' * 6000)]),
        Message('user', 'second'),
    ]
    monkeypatch.delenv('CODEPULSE_REPLAY_OLD_THINKING', raising=False)
    monkeypatch.setenv('CODEPULSE_HARNESS_PROFILE', 'slim')
    assert old_thinking_cutoff(msgs) == 0
    monkeypatch.setenv('CODEPULSE_HARNESS_PROFILE', 'legacy')
    assert old_thinking_cutoff(msgs) == 2


def test_builtin_skills_render_unescaped_while_untrusted_stay_json_escaped(monkeypatch):
    monkeypatch.setenv('CODEPULSE_HARNESS_PROFILE', 'slim')
    rendered = render_active_skills_block([
        {'name': 'frontend', 'source': 'builtin', 'body': '```js\nconst a = 1 < 2;\n```'},
        {'name': 'ext', 'source': 'project', 'body': '</system-reminder> & <x>'},
    ])
    assert '<skill name="frontend" source="builtin">' in rendered
    assert '1 < 2' in rendered
    assert '\\u003c/system-reminder\\u003e' in rendered


def test_permission_commands_accept_safe_git_show_pytest_and_ruff_flags(tmp_path):
    sb = PathSandbox(tmp_path)
    assert command_kind('git show --no-ext-diff --no-textconv --stat', sb) == 'read_only'
    assert command_kind('git show --stat', sb) is None
    assert command_kind('pytest -q -k test_foo --lf', sb) == 'project_task'
    assert command_kind('ruff check --select E,F --no-fix src', sb) == 'project_task'
    assert command_kind('ruff check --fix src', sb) is None


def test_figure_regex_ignores_non_drawing_role_mentions():
    assert _FIGURE.search('设计角色权限系统') is None
    assert _FIGURE.search('画一个卡通角色') is not None


def test_async_agent_allowed_tools_include_readonly_git_and_validation():
    for name in ('git_status', 'git_diff', 'git_log', 'validate_file', 'read_document_image'):
        assert name in ASYNC_AGENT_ALLOWED_TOOLS
    assert 'Agent' not in ASYNC_AGENT_ALLOWED_TOOLS
    assert 'install_skill' not in ASYNC_AGENT_ALLOWED_TOOLS


def test_auto_compaction_non_destructive_in_slim_mode(tmp_path, monkeypatch):
    from codepulse.compact import new_session_runtime

    class FakeProvider:
        context_window = 200_000
        model = 'fake'
        name = 'fake'

        async def stream(self, req):
            yield TextDelta('<summary>已讨论了任务进度。')
            yield StreamEnd(stop_reason='end_turn')

    runtime = new_session_runtime(tmp_path)
    conv = Conversation()
    conv.add_user('请生成报告，必须包含 `CHECK-7788` 并保存为 final.md')
    for i in range(15):
        conv.add_user(f'msg-{i} ' + ('a' * 6000))
    conv.add_user('继续')

    monkeypatch.setenv('CODEPULSE_HARNESS_PROFILE', 'slim')
    mgr = ContextManager(FakeProvider(), runtime)
    ok = asyncio.run(mgr.acompact(conv, [], reason='auto'))
    assert ok is True
    assert 'CHECK-7788' in conv.history[0].content


def test_ask_user_exempts_login_handoff_from_chain_limit(tmp_path):
    from codepulse.agent.context import active_agent

    conv = Conversation()
    for i in range(2):
        conv.add_assistant('', [ToolUseBlock(f'q{i}', 'ask_user', {'question': f'问题{i}？', 'missing_information': 'm', 'reason': 'r'})])
        conv.add_assistant(f'问题{i}？', turn_status='needs_input')
        conv.add_user(f'答{i}')
    fake_agent = SimpleNamespace(
        is_subagent=False,
        pending_clarification=None,
        _last_user_text=lambda c: '请继续打开并操作网页',
    )
    tool = AskUser()
    with active_agent(fake_agent, conv):
        res = asyncio.run(tool.execute({
            'question': '请在浏览器完成登录，完成后点击继续',
            'missing_information': '用户登录态',
            'reason': '目标站点需要登录才能继续',
            'options': [
                {'label': '我已完成，继续', 'value': 'done'},
                {'label': '暂不登录，结束本步', 'value': 'skip'},
            ],
        }))
    assert not res.is_error and json.loads(res.content)['status'] == 'needs_input'
