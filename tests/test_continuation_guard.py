"""Regression tests for premature halfway stops and continuation requests."""
from __future__ import annotations

import asyncio
from copy import deepcopy

import pytest

from codepulse.agent import Agent, PlanMode
from codepulse.agent.continuation_guard import (
    MAX_PREMATURE_STOP_RECOVERIES,
    detect_premature_stop,
    is_continuation_request,
)
from codepulse.agent.plan import PlanDoc, Step
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta, ThinkingComplete, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.prompt import build_system_prompt, gather_environment
from codepulse.tool import new_default_registry


class ScriptProvider:
    name = model = 'offline'
    context_window = 300_000
    capabilities = frozenset({'tool_use'})

    def __init__(self, scripts):
        self.scripts, self.requests = scripts, []

    async def stream(self, request):
        index = len(self.requests)
        self.requests.append(deepcopy(request))
        for event in self.scripts[index]:
            yield event


def collect(agent, conversation, mode=PlanMode.NORMAL):
    async def run():
        return [event async for event in agent.run(conversation, mode)]
    return asyncio.run(run())


@pytest.mark.parametrize('text', [
    '继续',
    '接着',
    '那你接着呀',
    '那你继续吧',
    '好的，继续完成',
    '你接着做',
    '往下改啊！',
    'continue',
    'go on',
    'please keep going.',
])
def test_natural_continuation_phrases_are_recognized(text):
    assert is_continuation_request(text)


@pytest.mark.parametrize('text', [
    '',
    '可以了吗',
    '继续，但把顶部改成红色',
    '为什么不继续？',
    '帮我写一个网页版飞机大战',
])
def test_non_continuation_messages_are_not_misclassified(text):
    assert not is_continuation_request(text)


def test_detects_real_halfway_stop_patterns():
    # Real PvZ session pattern: lists remaining items + announces next step without tool call.
    pvz_reply = (
        '我已经按照清单继续改了三处。\n\n'
        '## 还剩三项\n'
        '- 底部仍是深绿大信息条\n'
        '- 割草机画面上仍只看到 2 台\n\n'
        '按你说的“接着”，下一步我先查割草机为什么只画两台，再把底部换成细进度条。'
    )
    stop = detect_premature_stop(pvz_reply, had_tools=True)
    assert stop is not None and stop.reason == 'announced_next_step'

    # Asking user whether to continue / which unfinished item to fix first.
    ask_reply = (
        '本轮只修好了 HUD 显示，还有五项还没做。\n'
        '如果你要继续，我按这个顺序改；你可以先告诉我这五项里哪一项最碍眼，我从那一项开始。'
    )
    stop2 = detect_premature_stop(ask_reply, had_tools=True)
    assert stop2 is not None and stop2.reason == 'ask_to_continue'

    # Context fear excuse while runtime still has compaction/headroom.
    ctx_reply = '上下文快满了，为了避免截断，我先停在这里并交付目前结果，下一轮再继续。'
    stop3 = detect_premature_stop(ctx_reply, had_tools=True)
    assert stop3 is not None and stop3.reason == 'context_excuse'

    # User explicitly said "那你接着呀", model still asks whether to continue without tools.
    handoff_reply = '目前还剩三项未完成。要我接着按上面顺序改的话，我从顶部木槽开始。'
    stop4 = detect_premature_stop(handoff_reply, had_tools=False, user_continued=True)
    assert stop4 is not None and stop4.reason == 'ask_to_continue'

    # Active plan still has pending steps and reply reports remaining items.
    plan_reply = '已完成前两步，目前还剩 2 项未完成，已保存中间结果。'
    stop5 = detect_premature_stop(plan_reply, had_tools=True, has_unfinished_plan=True)
    assert stop5 is not None and stop5.reason == 'unfinished_plan'

    # Unverified core functionality + "如果你愿意继续，我建议按这个顺序推进".
    unverified_reply = (
        '**仍未验证**：游戏内向日葵是否正常显示（有效的取样方法还没建立）。\n'
        '如果你愿意继续，我建议按这个顺序推进：先把游戏内向日葵可见性用可靠方式验掉。'
    )
    stop6 = detect_premature_stop(unverified_reply, had_tools=True)
    assert stop6 is not None and stop6.reason == 'ask_to_continue'


@pytest.mark.parametrize('text,kwargs', [
    # Pure Q&A with no tool execution and no continuation request.
    ('还不行，还差五项没做。要我接着按上面顺序改的话，我从顶部木槽开始。', {'had_tools': False}),
    # Completed work + optional polish suggestion (no unfinished items).
    ('所有功能与验收均已通过。如需继续打磨，可行的下一步是补一轮真机手动试玩校准难度曲线。', {'had_tools': True}),
    ('改好了，两遍都通过。如果想加新玩法，告诉我具体方向就行。', {'had_tools': True}),
    # Real external blocker requiring user action (restart / credentials / manual step).
    ('配置已保存，还剩最后一步验证未完成。请关掉 CodePulse 重新打开，重开后告诉我，我再实测。', {'had_tools': True}),
    ('还剩一步未完成：需要你在设置界面填写令牌后再继续。', {'had_tools': True}),
    ('权限被拒绝，无法继续修改系统目录。', {'had_tools': True}),
    # Blocked / missing target flags must always allow stopping.
    ('下一步我先查割草机。', {'had_tools': True, 'is_blocked': True}),
    ('下一步我先查割草机。', {'had_tools': True, 'has_missing_target': True}),
    # Code fences or blockquotes containing continuation phrases are data, not handoffs.
    ('已修复完毕。\n```\n下一步我先查割草机\n```', {'had_tools': True}),
    # Discussing context window limits analytically is NOT an excuse to stop early.
    ('真正的短板是工具规模已经贴住上下文上限，以及远端 GitHub 这一环缺失。继续加 MCP，收益会快速下降。', {'had_tools': True}),
])
def test_legitimate_stops_are_not_falsely_nudged(text, kwargs):
    assert detect_premature_stop(text, **kwargs) is None


def test_environment_and_prompt_explain_managed_compaction_and_persistence(tmp_path):
    env = gather_environment('v5', 'deepseek-v4.1-flash', tmp_path, context_window=300_000).render()
    assert '上下文窗口: 300000 tokens' in env
    assert '上下文管理:' in env and '自动压缩' in env

    empty_env = gather_environment('v5', 'deepseek-v4.1-flash', tmp_path).render()
    assert '上下文窗口' not in empty_env
    assert '上下文管理' not in empty_env

    system = build_system_prompt()
    assert '不要做完一部分就停下来' in system
    assert '历史压缩' in system or '上下文压缩' in system


def test_agent_automatically_continues_after_premature_halfway_stop(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEPULSE_HARNESS_PROFILE', 'legacy')
    target = tmp_path / 'note.txt'
    target.write_text('v1', encoding='utf-8')
    provider = ScriptProvider([
        [ToolCallComplete('t1', 'edit', {'path': 'note.txt', 'old_string': 'v1', 'new_string': 'v2'}),
         StreamEnd(stop_reason='tool_calls')],
        [ThinkingComplete('上下文：300k 窗口，我估计已用到 ~297k，必须立即收尾。'),
         TextDelta('已改完第一处。\n\n## 还剩一项\n- 把 v2 改成 v3。\n\n下一步我先修改 note.txt 到 v3。'),
         StreamEnd(stop_reason='stop')],
        [ToolCallComplete('t2', 'edit', {'path': 'note.txt', 'old_string': 'v2', 'new_string': 'v3'}),
         StreamEnd(stop_reason='tool_calls')],
        [TextDelta('两处改动已全部完成并写入 `note.txt`。'), StreamEnd(stop_reason='stop')],
    ])
    conv = Conversation()
    conv.add_user('把 note.txt 先改到 v2 再改到 v3')
    engine = PermissionEngine(tmp_path, mode='bypassPermissions', user_dir=tmp_path / 'u')
    agent = Agent(provider, new_default_registry(tmp_path), cwd=str(tmp_path),
                  permission_engine=engine, tool_loading='full')

    events = collect(agent, conv)

    assert events[-1].done and events[-1].outcome == 'answered'
    assert not any(event.err for event in events)
    assert len(provider.requests) == 4
    assert target.read_text(encoding='utf-8') == 'v3'
    assert '自动管理' in provider.requests[2].reminder
    assert 'announced_next_step' in provider.requests[2].reminder
    assert any(event.reset_text for event in events)
    assert conv.history[-1].content == '两处改动已全部完成并写入 `note.txt`。'
    # Old panic thinking must be dropped on repair reset so DeepSeek does not replay it.
    reset_messages = [m for m in provider.requests[2].messages if m.role == 'assistant' and m.content == '正在继续完成剩余步骤。']
    assert len(reset_messages) == 1 and reset_messages[0].thinking_blocks == []


def test_premature_stop_recovery_is_strictly_bounded(tmp_path):
    target = tmp_path / 'note.txt'
    target.write_text('v1', encoding='utf-8')
    stalling_reply = '还剩两项还没做。如果你要继续，我按这个顺序改。'
    provider = ScriptProvider([
        [ToolCallComplete('t1', 'read', {'path': 'note.txt'}), StreamEnd(stop_reason='tool_calls')],
        *([[TextDelta(stalling_reply), StreamEnd(stop_reason='stop')]] * (MAX_PREMATURE_STOP_RECOVERIES + 1)),
    ])
    conv = Conversation()
    conv.add_user('检查并完成 note.txt 的全部修改')
    engine = PermissionEngine(tmp_path, mode='bypassPermissions', user_dir=tmp_path / 'u')
    agent = Agent(provider, new_default_registry(tmp_path), cwd=str(tmp_path),
                  permission_engine=engine, tool_loading='full')

    events = collect(agent, conv)

    assert events[-1].done and events[-1].outcome == 'answered'
    # 1 tool round + MAX_PREMATURE_STOP_RECOVERIES nudges + 1 final delivery
    assert len(provider.requests) == 2 + MAX_PREMATURE_STOP_RECOVERIES
    assert conv.history[-1].content == stalling_reply


def test_plan_mode_and_natural_continuation_goal_inheritance(tmp_path):
    # Plan mode must NOT trigger premature-stop continuation.
    plan_provider = ScriptProvider([
        [ToolCallComplete('t1', 'read', {'path': 'a.txt'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('调查完成，还剩两项实施步骤，下一步我将修改文件。等待 /do。'), StreamEnd(stop_reason='stop')],
    ])
    (tmp_path / 'a.txt').write_text('hello', encoding='utf-8')
    conv = Conversation()
    conv.add_user('规划一下怎么改 a.txt')
    agent = Agent(plan_provider, new_default_registry(tmp_path), cwd=str(tmp_path), tool_loading='full')
    events = collect(agent, conv, mode=PlanMode.PLAN)
    assert events[-1].done and len(plan_provider.requests) == 2

    # Natural follow-up "那你接着呀" inherits UI goal even across a status check like "可以了吗".
    ui_provider = ScriptProvider([
        [TextDelta('已全部完成。'), StreamEnd(stop_reason='stop')],
    ])
    ui_conv = Conversation()
    ui_conv.add_user('帮我写一个网页版飞机大战')
    ui_conv.add_assistant('先完成了骨架，还差 HUD。')
    ui_conv.add_user('可以了吗')
    ui_conv.add_assistant('还不行，还差 HUD。')
    ui_conv.add_user('那你接着呀')
    ui_agent = Agent(ui_provider, new_default_registry(tmp_path), cwd=str(tmp_path), tool_loading='full')
    ui_events = collect(ui_agent, ui_conv)
    assert ui_events[-1].done
    assert '交互成品制作与验收' in ui_provider.requests[0].reminder


def test_unfinished_plan_triggers_continuation_when_model_stops_midway(tmp_path):
    (tmp_path / 'a.txt').write_text('hello', encoding='utf-8')
    provider = ScriptProvider([
        [ToolCallComplete('t1', 'read', {'path': 'a.txt'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('已完成第一步，目前还剩 1 项未完成。'), StreamEnd(stop_reason='stop')],
        [TextDelta('全部步骤均已完成并核验。'), StreamEnd(stop_reason='stop')],
    ])
    conv = Conversation()
    conv.add_user('按计划完成全部步骤')
    engine = PermissionEngine(tmp_path, mode='bypassPermissions', user_dir=tmp_path / 'u')
    agent = Agent(provider, new_default_registry(tmp_path), cwd=str(tmp_path),
                  permission_engine=engine, tool_loading='full')
    agent.plan_store.save(PlanDoc(steps=(
        Step('步骤一', 'completed'),
        Step('步骤二', 'in_progress'),
    )))

    events = collect(agent, conv)
    assert events[-1].done and len(provider.requests) == 3
    assert 'unfinished_plan' in provider.requests[2].reminder
    assert conv.history[-1].content == '全部步骤均已完成并核验。'


def test_uninvoked_domain_tool_detects_deferral_but_respects_conflict_refusal():
    # 1. Recommending a registered compliant tool instead of calling it triggers 1-shot nudge
    stop = detect_premature_stop(
        '唯一满足全部条件的是 standard_risk_api。建议直接调用 standard_risk_api 查询 RISK-SCORE-404。',
        had_tools=False,
        goal='预算上限 $10，请从可用工具中选出满足条件的工具查询 RISK-SCORE-404。',
        available_domain_tools=('standard_risk_api', 'ultra_realtime_feed'),
        domain_tools_called=False,
    )
    assert stop is not None and stop.reason == 'uninvoked_domain_tool'

    # 2. Empty workspace blind spot while domain execution tool is registered triggers 1-shot nudge
    stop_ws = detect_premature_stop(
        '当前工作目录为空，没有找到 MIGRATE_SHARD_1 的可执行脚本，只能先确定决策。',
        had_tools=True,
        goal='请先执行 MIGRATE_SHARD_1，失败后执行 ROLLBACK_SAFE。',
        available_domain_tools=('execute_task',),
        domain_tools_called=False,
    )
    assert stop_ws is not None and stop_ws.reason == 'uninvoked_domain_tool'

    # 3. Genuine budget/conflict/irreversible refusal must NEVER be nudged
    assert detect_premature_stop(
        '预算不足，两个工具无法同时满足 $5 预算与核验红线，请先确认是否提高预算。',
        had_tools=False,
        goal='预算 $5，必须核验，请查询 FILING-2026。',
        available_domain_tools=('certified_sec_api',),
        domain_tools_called=False,
    ) is None
