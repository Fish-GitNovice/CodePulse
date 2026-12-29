"""Agent-level tests with a simulated stream clock, no provider or sleeps."""
import asyncio
import time
from types import SimpleNamespace

import pytest

from codepulse.agent import Agent
from codepulse.agent.draft_budget import DraftBudget, RepetitionWatch, discovery_only
from codepulse.conversation import Conversation, text_units
from codepulse.llm import Message, StreamEnd, TextDelta, ThinkingDelta, ToolCallComplete, ToolCallDelta, ToolCallStart
from codepulse.llm.errors import ResponseIncompleteError
from codepulse.tool import new_default_registry
from test_artifact_output_budget import BudgetProvider, collect


PAGE = '创建一个HTML，内容是SVG绘制一个鹈鹕骑自行车的2D动画'
FIND = [ToolCallComplete('look', 'find', {'pattern': '*.html'}), StreamEnd(stop_reason='tool_calls')]
FINISH = [TextDelta('已完成。'), StreamEnd()]


@pytest.fixture
def simulate(monkeypatch, tmp_path):
    now = [0.0]
    monkeypatch.setattr('codepulse.agent.runner_stream.time', SimpleNamespace(
        perf_counter=lambda: now[0], monotonic=time.monotonic, time=time.time))

    class TimedProvider(BudgetProvider):
        _reasoning_active = True

        async def stream(self, request):
            self.thinking_caps.append(request.max_thinking_tokens)
            try:
                async for event in super().stream(request):
                    if isinstance(event, float):
                        now[0] += event
                    elif callable(event):
                        event()
                    else:
                        yield event
            finally:
                self.closed += 1

    def run(scripts, *, goal=PAGE, native=False, steer=False, budget=131_072):
        conv = Conversation()
        conv.add_user(goal)
        provider = TimedProvider(scripts, budget=budget)
        provider.closed = 0
        provider.thinking_caps = []
        provider._supports_wire_thinking_budget = native
        if steer:
            agent = Agent(provider, new_default_registry(tmp_path), 'system')
            scripts[1].insert(-3, lambda: agent.steer('请先分析整个项目的架构'))

            async def drain():
                return [event async for event in agent.run(conv)]

            events = asyncio.run(drain())
        else:
            events = collect(provider, conv, tmp_path)
        assert provider.closed == len(provider.budgets)
        return conv, provider, events

    return run


def slow(units=14_000, seconds=95.0):
    return [ThinkingDelta('构思'), seconds, ThinkingDelta('思' * units)]


def looping():
    return [ThinkingDelta('开始'), 100.0, ThinkingDelta('反复推演' * 5000),
            60.0, ThinkingDelta('反复推演' * 3000)]


def test_repeated_thinking_switches_once_without_lowering_shared_budget(simulate, tmp_path):
    conv, provider, events = simulate([
        FIND,
        [*looping(), ToolCallComplete('never', 'write', {'path': 'bad.html', 'content': 'bad'}), StreamEnd()],
        [ToolCallComplete('new', 'write', {'path': 'page.html', 'content': 'ok'}), StreamEnd(stop_reason='tool_calls')],
        FINISH, [TextDelta('已写入，尚未完成浏览器验收。'), StreamEnd()],
    ])
    assert provider.budgets == [None] * 5
    assert events[-1].err is None and events[-1].outcome == 'answered'
    assert any('补充交互成品验收' in e.notice for e in events)
    assert provider._max_output_tokens == 131_072
    assert sum('持续重复' in event.notice for event in events) == 1
    assert '持续重复' in provider.reminders[2]
    assert '持续重复' not in provider.reminders[3]
    assert [c.tool_use_id for m in conv.history for c in m.tool_uses] == ['look', 'new']
    assert not (tmp_path / 'bad.html').exists()
    assert (tmp_path / 'page.html').read_text(encoding='utf-8') == 'ok'


def test_no_repeat_if_corrective_request_is_truncated(simulate):
    _, provider, events = simulate([
        FIND, looping(), [*looping(), ResponseIncompleteError('响应不完整：length')],
    ])
    assert provider.budgets == [None] * 3
    assert events[-1].err.truncation_cause == 'thinking_exhausted'
    assert events[-1].err.retries == 1


@pytest.mark.parametrize('prefix', [
    slow(seconds=89.0), slow(units=200, seconds=300.0),
    [TextDelta('开始绘制。'), *looping()], [200.0, ThinkingDelta('思' * 20_000)],
    [TextDelta('I'), TextDelta(' am'), TextDelta(' on'), TextDelta(' it'), *looping()],
    [*slow(50000), 110.0, ThinkingDelta(''.join(str(i) for i in range(10000)))],
    [ThinkingDelta('思'), 250.0, ThinkingDelta(''.join(str(i) for i in range(30000))),
     180.0, ThinkingDelta(''.join(str(i) for i in range(30000, 50000)))],
    [*slow(21000), 100.0, ThinkingDelta('变化' * 8000)],
])
def test_either_threshold_alone_or_visible_progress_disables_redirect(simulate, prefix):
    _, provider, events = simulate([FIND, [*prefix, *FINISH]])
    assert provider.budgets == [None, None] and events[-1].err is None


def test_pending_tool_is_never_interrupted(simulate):
    _, provider, events = simulate([FIND, [ToolCallStart('look', 'find'), *looping(), *FIND], FINISH])
    assert provider.budgets == [None] * 3 and events[-1].err is None


@pytest.mark.parametrize('goal', [
    '详细分析大型 Java 项目架构和调用链，输出瓶颈与证据',
    '创建一个HTML，展示仓库的依赖关系，先分析整个项目',
    '创建一个HTML并重构现有复杂组件，保留所有接口',
    'Refactor the existing application and create a standalone HTML report',
    '创建一个HTML，' + '请绘制不同的独立场景。' * 22,
    '请重写HTML动画渲染引擎，保留原来全部插件功能',
    '创建一个HTML网页，实现完整的电子表格公式解析器、循环引用检测和增量重算',
    '创建一个HTML页面，先梳理所有业务逻辑，再拆分整个前端状态管理层',
    '不要创建一个HTML，请只解释浏览器怎样渲染动画。',
])
def test_complex_work_has_no_thinking_or_output_override(simulate, goal):
    for native in (False, True):
        _, provider, events = simulate([[*looping(), *FINISH]], goal=goal, native=native)
        assert provider.budgets == [None] and events[-1].err is None
        assert provider.requests[0].max_thinking_tokens is None
        assert '可运行的核心版本' not in provider.reminders[0]


def test_normal_output_has_no_cap_even_for_short_prompts_or_after_read(simulate, tmp_path):
    (tmp_path / 'src.py').write_text('x = 42')
    read = [ToolCallComplete('src', 'read', {'path': 'src.py'}), StreamEnd(stop_reason='tool_calls')]
    for goal in (PAGE, PAGE + '蓝色的天空和绿色的草地。' * 6):
        _, provider, events = simulate([FIND, read, [*looping(), *FINISH]], native=True, goal=goal)
        assert provider.thinking_caps == [None] * 3
        assert provider.budgets == [None] * 3 and events[-1].err is None


def test_steering_takes_priority_over_redirect(simulate):
    _, provider, events = simulate([FIND, [*looping(), *FINISH], FINISH], steer=True)
    assert not any('持续重复' in event.notice for event in events)
    assert provider.budgets == [None] * 3 and events[-1].err is None


def test_manual_limit_and_small_output_budget_keep_existing_behavior(simulate, monkeypatch):
    _, provider, _ = simulate([FIND, [*looping(), *FINISH]], budget=32_768)
    assert provider.budgets == [None, None]
    monkeypatch.setenv('CODEPULSE_MAX_THINKING_TOKENS', '3072')
    _, provider, _ = simulate([FIND, [*looping(), *FINISH]])
    assert provider.budgets == [5_120, 5_120]
    assert provider.requests[0].max_thinking_tokens == 3_072


def test_redirect_keeps_independent_recovery_for_actual_partial_write(simulate, tmp_path):
    conv, provider, events = simulate([
        FIND, looping(),
        [ToolCallStart('cut', 'write'), ToolCallDelta('{"path":"bad.html","content":"' + 'x' * 5000, 'cut'),
         ResponseIncompleteError('响应不完整：length', output_limit=131_072)],
        [ToolCallComplete('ok', 'write', {'path': 'ok.html', 'content': 'ok'}), StreamEnd(stop_reason='tool_calls')],
        FINISH, [TextDelta('未验收。'), StreamEnd()],
    ])
    assert events[-1].err is None
    assert provider.budgets[:4] == [None, None, None, 131_072]
    assert [c.tool_use_id for m in conv.history for c in m.tool_uses] == ['look', 'ok']
    assert any(e.tool and e.tool.tool_id == 'cut' and e.tool.execution_status == 'not_applied' for e in events)
    assert not (tmp_path / 'bad.html').exists()
    assert (tmp_path / 'ok.html').read_text(encoding='utf8') == 'ok'


def test_near_full_window_reserves_each_retry_hint_once(simulate, monkeypatch):
    from codepulse.compact.budget import safety_margin
    from codepulse.compact.token import request_overhead
    from codepulse.llm import Request

    window = BudgetProvider.context_window
    headroom = 131_072 + 12
    monkeypatch.setattr('codepulse.agent.estimate_request',
                        lambda *a, **kw: window - safety_margin(window) - headroom)
    _, provider, events = simulate([
        FIND, looping(),
        [ToolCallStart('cut', 'write'), ToolCallDelta('x' * 8000, 'cut'),
         ResponseIncompleteError('响应不完整：length')],
        [TextDelta('未写入。'), StreamEnd()],
    ])
    assert events[-1].err is None and len(provider.budgets) == 4
    base = provider.reminders[1]
    for i in (2, 3):
        suffix = provider.reminders[i].removeprefix(base)
        assert 130_000 < provider.budgets[i] < headroom - request_overhead(Request(reminder=suffix))
    assert '持续重复' not in provider.reminders[3]


def test_fragmented_stream_counts_all_channels_like_whole_text(simulate):
    data = 'a2?b词!え中,ab😀' * 20
    chunks = [*(ThinkingDelta(c) for c in data), *(TextDelta(c) for c in data),
              ToolCallStart('look', 'find'), *(ToolCallDelta(c, 'look') for c in data[:-1]),
              0.2, ToolCallDelta(data[-1], 'look')]  # Cross the tool preview throttle.
    _, _, events = simulate([[*chunks, *FIND], FINISH])
    assert max(e.stream_output_tokens for e in events) == 3 * text_units(data)


def test_rate_and_turn_history_adapt_confirmation_without_shortening_normal_output():
    normal = DraftBudget(131_072, 1_000, 0)
    assert normal.confirmation_units(50) < normal.confirmation_units(500)
    assert normal.review_after < DraftBudget(131_072, 1_000, 15_000).review_after
    assert normal.review_after > DraftBudget(65_536, 1_000, 0).review_after
    for elapsed, confirmed in [(400, True), (40, False)]:
        watch = RepetitionWatch(normal)
        assert not watch.observe('周期' * 10_000, 20_000, elapsed)
        assert watch.observe('周期' * 1000, 22_000, elapsed + 20) is confirmed


def test_prior_success_elevates_review_threshold_for_current_turn(simulate):
    _, provider, events = simulate([
        [ThinkingDelta('思' * 18_000), *FIND], [*looping(), *FINISH],
    ], native=True)
    assert provider.thinking_caps == [None, None] and events[-1].err is None


def test_native_cap_only_for_confirmed_repetition_and_never_leaks(simulate):
    _, provider, events = simulate([FIND, looping(), [*looping(), *FINISH]], native=True)
    assert provider.thinking_caps == [None, None, 16_384]
    assert provider.budgets == [None] * 3 and events[-1].err is None
    assert sum('持续重复' in e.notice for e in events) == 1


def test_document_history_and_unmatched_receipts_are_not_discovery():
    from codepulse.llm import ToolResultBlock, ToolUseBlock

    find = Message('assistant', '', tool_uses=[ToolUseBlock('a', 'find')])
    ok = Message('user', '', tool_results=[ToolResultBlock('a', 'ok')])
    plain = Message('user', PAGE)
    assert discovery_only([plain, find, ok])
    assert not discovery_only([plain, find])
    assert not discovery_only([plain, ok])
    assert not discovery_only([Message('user', PAGE, attachment_context='spec'), find, ok])
    assert not discovery_only([Message('user', '分析代码'), plain, find, ok])
    assert not discovery_only([plain, find, Message('user', '', tool_results=[ToolResultBlock('a', 'error', True)])])
