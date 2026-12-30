"""交付物输出预算：档位控制篇幅，但不该决定「一个成品能不能写完」。

三条必须守住的边界：
1. 3D/可视化/交互页面拿到交付物下限，普通任务仍按档位预算；
2. 下限只抬不降——模型本身允许 65536 时不能被"优化"回 8192；
3. 输出被 cap 截断时，把这一轮的上限抬上去重试，而不是原样重跑；
   抬不上去时给出「分次写入」的行动指引，而不是裸的"响应不完整"。

（与 ``test_output_budget.py`` 分工：那个管「provider 该给多少」，这个管
「这一轮请求临时要多少」。）
"""

import asyncio


from codepulse.agent import Agent, ToolPhase
from codepulse.capability import ARTIFACT_OUTPUT_FLOOR, OUTPUT_BUDGET_CEILING
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta, ThinkingDelta, ToolCallComplete, ToolCallDelta, ToolCallStart
from codepulse.llm.errors import ResponseIncompleteError
from codepulse.tool import new_default_registry

SCENE_TASK = '做一个低多边形 3D 林间小屋场景，可以拖拽旋转缩放，带白天黄昏夜晚切换'
PLAIN_TASK = '把这段说明文字里的错别字改一下'


class BudgetProvider:
    """新签名 provider：测试要读的是 Request.max_output_tokens，不是消息列表。"""

    name = 'test'
    model = 'test'
    context_window = 200_000

    def __init__(self, scripts, budget=1024):
        self.scripts = scripts
        self.requests = []
        # 预算与 reminder 必须在调用当刻取值：重试会就地更新同一个 Request 对象。
        self.budgets = []
        self.reminders = []
        self._max_output_tokens = budget

    async def stream(self, request):
        self.requests.append(request)
        self.budgets.append(request.max_output_tokens)
        self.reminders.append(request.reminder)
        for event in self.scripts[len(self.requests) - 1]:
            if isinstance(event, Exception):
                raise event
            yield event


def collect(provider, conv, tmp_path):
    async def drain():
        async def approve(_request):
            return 'allow_once'

        return [event async for event in Agent(
            provider, new_default_registry(tmp_path), 'system',
            permission_prompt=approve).run(conv)]

    return asyncio.run(drain())


def run(tmp_path, scripts, text, *, budget=1024):
    conv = Conversation()
    conv.add_user(text)
    provider = BudgetProvider(scripts, budget=budget)
    return conv, provider, collect(provider, conv, tmp_path)


def test_artifact_task_raises_the_budget_above_the_fast_tier(tmp_path):
    _conv, provider, events = run(tmp_path, [[TextDelta('写好了'), StreamEnd()]], SCENE_TASK, budget=1024)
    assert provider.requests[0].max_output_tokens == ARTIFACT_OUTPUT_FLOOR
    assert events[-1].done


def test_plain_task_keeps_the_tier_budget_untouched(tmp_path):
    _conv, provider, _events = run(tmp_path, [[TextDelta('改好了'), StreamEnd()]], PLAIN_TASK, budget=1024)
    # 不写 max_output_tokens 就是沿用 provider：改错别字不该占 8192 的上下文预留。
    assert provider.requests[0].max_output_tokens is None


def test_budget_is_never_lowered_for_a_model_that_already_allows_more(tmp_path):
    _conv, provider, _events = run(tmp_path, [[TextDelta('ok'), StreamEnd()]], SCENE_TASK, budget=65536)
    assert provider.requests[0].max_output_tokens is None   # 65536 > 8192，不必覆盖


def test_truncation_retries_with_a_larger_budget_instead_of_repeating(tmp_path):
    conv, provider, events = run(tmp_path, [
        [TextDelta('开始搭场景'), ResponseIncompleteError('响应不完整：max_tokens')],
        [TextDelta('场景完成'), StreamEnd()],
    ], SCENE_TASK, budget=1024)

    assert provider.budgets == [8192, 16384]
    # 半截正文必须作废，否则界面会显示两份开场白。
    assert any(event.reset_text for event in events)
    assert any('提到 16,384' in event.notice for event in events)
    assert events[-1].done and conv.history[-1].content == '场景完成'


def test_truncation_stops_at_the_ceiling_instead_of_looping(tmp_path):
    conv = Conversation()
    conv.add_user(SCENE_TASK)
    provider = BudgetProvider([[TextDelta('...'), ResponseIncompleteError('截断')]] * 8, budget=1024)

    events = collect(provider, conv, tmp_path)
    # 顶层把异常收成 Event.err（桌面端据此渲染错误卡），不是抛出。
    assert isinstance(events[-1].err, ResponseIncompleteError)
    assert '分次完成' in str(events[-1].err)
    # 初始 + 两次放大；第三次仍在截断就交给用户，不再烧钱。
    assert provider.budgets == [8192, 16384, OUTPUT_BUDGET_CEILING]


def test_truncated_tool_call_is_closed_as_not_applied_before_the_retry(tmp_path):
    _conv, provider, events = run(tmp_path, [
        [ToolCallStart('t1', 'write'), ToolCallDelta('{"path":"scene.html"', 't1'),
         ResponseIncompleteError('响应不完整：max_tokens')],
        [ToolCallComplete('t2', 'write', {'path': 'scene.html', 'content': 'done'}),
         StreamEnd(stop_reason='tool_calls')],
        [TextDelta('写完了'), StreamEnd()],
    ], SCENE_TASK, budget=1024)

    closed = [event.tool for event in events
              if event.tool is not None and event.tool.phase == ToolPhase.END]
    assert closed and closed[0].execution_status == 'not_applied'
    assert closed[0].tool_id == 't1'
    # 半截调用绝不能落盘：只有重试后的完整调用会执行。
    assert (tmp_path / 'scene.html').read_text(encoding='utf-8') == 'done'
    # 首轮被截断 → 抬到 16384 重试；之后照常进入工具轮与收尾轮。
    assert provider.budgets[:2] == [8192, 16384]
    assert 'write' in provider.reminders[1]
    assert 'edit' in provider.reminders[1]
    assert len(provider.requests) >= 3


def test_repeated_thinking_truncation_adapts_strategy_and_breaks_early(tmp_path):
    """思考阶段连续耗尽单轮上限时：首轮重试必须注入精简思考策略，二轮仍无产出立即熔断，不再盲跑第 3 轮。"""
    thinking_chunk = '反复推演方案。' * 40
    conv, provider, events = run(tmp_path, [
        [ThinkingDelta(thinking_chunk), ResponseIncompleteError('Chat Completions 响应不完整：length')],
        [ThinkingDelta(thinking_chunk), ResponseIncompleteError('Chat Completions 响应不完整：length')],
        [ThinkingDelta(thinking_chunk), ResponseIncompleteError('Chat Completions 响应不完整：length')],
    ], SCENE_TASK, budget=1024)

    assert provider.budgets == [8192, 65_536]
    assert provider._max_output_tokens == 1024  # Only the retry owns the increased budget.
    assert '主要额度消耗在思考阶段' in provider.reminders[1]
    assert any('思考过程耗尽单轮上限' in event.notice and '提到 65,536' in event.notice for event in events)
    err = events[-1].err
    assert isinstance(err, ResponseIncompleteError)
    assert getattr(err, 'truncation_cause', '') == 'thinking_exhausted'
    assert getattr(err, 'retries', 0) == 1
    assert '思考过程耗尽了单轮输出上限' in str(err)


def test_explicit_output_budget_is_not_overridden_by_thinking_discovery(tmp_path):
    thinking_chunk = '反复推演方案。' * 40
    conv = Conversation()
    conv.add_user(SCENE_TASK)
    provider = BudgetProvider([
        [ThinkingDelta(thinking_chunk), ResponseIncompleteError('Chat Completions 响应不完整：length')],
        [ThinkingDelta(thinking_chunk), ResponseIncompleteError('Chat Completions 响应不完整：length')],
    ], budget=1024)
    provider._explicit_output_budget = True

    collect(provider, conv, tmp_path)
    assert [budget or provider._max_output_tokens for budget in provider.budgets] == [1024, 1024]
    assert provider._max_output_tokens == 1024


def test_truncation_retry_reminder_is_not_duplicated_across_retries(tmp_path):
    conv = Conversation()
    conv.add_user(SCENE_TASK)
    provider = BudgetProvider([[TextDelta('...'), ResponseIncompleteError('截断')]] * 4, budget=1024)

    collect(provider, conv, tmp_path)
    assert len(provider.requests) == 3
    # 每次重试都从原始 base_reminder 重建，不能越叠越多。
    assert provider.reminders[1].count('上一轮因单次输出达到 token 上限被截断') == 1
    assert provider.reminders[2].count('上一轮因单次输出达到 token 上限被截断') == 1


def test_classify_truncation_keeps_thinking_exhausted_with_tiny_tool_fragment():
    from codepulse.agent.types import classify_truncation

    assert classify_truncation(
        thinking_units=16_000,
        text_units=0,
        tool_arg_units=30,
        has_pending_tools=True,
    ) == 'thinking_exhausted'
    assert classify_truncation(
        thinking_units=100,
        text_units=0,
        tool_arg_units=12_000,
        has_pending_tools=True,
    ) == 'tool_args_truncated'
    assert classify_truncation(
        thinking_units=86_028, text_units=113, tool_arg_units=13_859, has_pending_tools=True,
    ) == 'tool_args_truncated'


def _interrupted_artifact(key, *, buffered=False):
    usage = StreamEnd(stop_reason='length', output_tokens=100_000, reasoning_tokens=86_028,
                      usage_available=True, reasoning_tokens_available=True)
    return [
        ThinkingDelta('思' * 18_000), TextDelta('已确定页面结构。'),
        ToolCallStart(key, 'write'), ToolCallDelta('{"path":"unfinished.html","content":"' + ('x' * (0 if buffered else 8000)), key),
        ResponseIncompleteError('响应不完整：length', output_limit=131_072, usage=usage),
    ]


def test_partial_artifact_after_long_reasoning_retries_one_small_step(tmp_path):
    conv, provider, events = run(tmp_path, [
        [ToolCallComplete('look', 'find', {'pattern': '*.html'}), StreamEnd(stop_reason='tool_calls')],
        _interrupted_artifact('cut'),
        [ToolCallComplete('new', 'write', {'path': 'page.html', 'content': 'complete'}),
         StreamEnd(stop_reason='tool_calls')],
        [TextDelta('已写入页面。'), StreamEnd()],
        [TextDelta('已写入，尚未完成浏览器验收。'), StreamEnd()],
    ], '创建一个HTML，内容是SVG绘制一个鹈鹕骑自行车的2D动画', budget=131_072)
    assert events[-1].err is None
    assert provider.budgets[:4] == [None, None, 131_072, None]  # Preserve room for a complete write.
    assert provider.requests[2].max_thinking_tokens is None
    assert '只提交一个完整的小步骤' in provider.reminders[2]
    assert '只提交一个完整的小步骤' not in provider.reminders[3]
    assert provider.requests[3].max_thinking_tokens is None
    assert provider._max_output_tokens == 131_072
    assert not (tmp_path / 'unfinished.html').exists()
    assert (tmp_path / 'page.html').read_text(encoding='utf-8') == 'complete'
    assert [c.tool_use_id for msg in conv.history for c in msg.tool_uses] == ['look', 'new']
    assert any(e.tool and e.tool.tool_id == 'cut' and e.tool.execution_status == 'not_applied' for e in events)


def test_buffered_tool_truncation_is_bounded_and_not_reported_as_empty_thinking(tmp_path):
    _, provider, events = run(tmp_path, [
        _interrupted_artifact('cut', buffered=True),
        _interrupted_artifact('retry', buffered=True),
    ], SCENE_TASK, budget=131_072)
    assert provider.budgets == [None, 131_072]
    assert events[-1].err.truncation_cause == 'tool_args_truncated'
    assert events[-1].err.retries == 1
    assert not (tmp_path / 'unfinished.html').exists()


def test_slow_thinking_with_no_tool_does_not_trigger_artifact_replay(tmp_path, monkeypatch):
    monkeypatch.setattr('codepulse.agent.runner_stream.TRUNCATION_SLOW_RETRY_SECONDS', 0)
    _, provider, events = run(tmp_path, [
        [ThinkingDelta('思' * 18_000), ResponseIncompleteError('响应不完整：length')],
    ], SCENE_TASK, budget=131_072)
    assert provider.budgets == [None]
    assert events[-1].err.truncation_cause == 'thinking_exhausted'


def test_slow_partial_tool_without_billing_details_uses_small_retry(tmp_path, monkeypatch):
    monkeypatch.setattr('codepulse.agent.runner_stream.TRUNCATION_SLOW_RETRY_SECONDS', 0)
    _, provider, events = run(tmp_path, [
        [*_interrupted_artifact('cut')[:-1], ResponseIncompleteError('响应不完整：length')],
        [TextDelta('需要进一步确认。'), StreamEnd()],
    ], SCENE_TASK, budget=131_072)
    assert provider.budgets == [None, 131_072]
    assert events[-1].done
    assert not (tmp_path / 'unfinished.html').exists()


def test_budget_above_ceiling_gets_one_same_budget_strategy_retry(tmp_path):
    """默认预算已达 65,536（高于 32,768 天花板）时，首轮截断仍应做 1 次同预算策略纠偏重试。"""
    conv, provider, events = run(tmp_path, [
        [ToolCallStart('t1', 'write'), ToolCallDelta('{"path":"app.html"', 't1'),
         ResponseIncompleteError('响应不完整：length')],
        [ToolCallComplete('t2', 'write', {'path': 'app.html', 'content': 'ok'}),
         StreamEnd(stop_reason='tool_calls')],
        [TextDelta('完成'), StreamEnd()],
        [TextDelta('已说明未验收项'), StreamEnd()],
    ], SCENE_TASK, budget=65_536)

    assert provider.budgets[:2] == [None, 65_536]
    assert 'edit' in provider.reminders[1]
    assert any('保持上限 65,536' in event.notice for event in events)
    assert (tmp_path / 'app.html').read_text(encoding='utf-8') == 'ok'
    assert events[-1].done


def test_elevated_output_floor_persists_within_turn_without_mutating_provider(tmp_path):
    """同轮第 1 次迭代从 8,192 放大到 16,384 后，后续迭代不再退回 8,192 反复截断。"""
    _conv, provider, events = run(tmp_path, [
        [ToolCallStart('t1', 'write'), ToolCallDelta('{"path":"a.html"', 't1'),
         ResponseIncompleteError('响应不完整：max_tokens')],
        [ToolCallComplete('t2', 'write', {'path': 'a.html', 'content': '<div>a</div>'}),
         StreamEnd(stop_reason='tool_calls')],
        [TextDelta('收尾完成'), StreamEnd()],
        [TextDelta('已说明未验收项'), StreamEnd()],
    ], SCENE_TASK, budget=1024)

    assert provider.budgets[:3] == [8192, 16384, 16384]
    assert all(budget == 16384 for budget in provider.budgets[1:])
    assert provider._max_output_tokens == 1024
    assert events[-1].done


def test_near_window_limit_clamps_output_budget_instead_of_failing(tmp_path):
    """长对话输入贴近窗口上限但仍留有足够输出空间时，临时收窄输出上限而不是中断整轮。"""
    conv = Conversation()
    conv.add_user('x' * 150_000)
    provider = BudgetProvider([[TextDelta('正常完成'), StreamEnd()]], budget=65_536)
    provider.context_window = 100_000

    events = collect(provider, conv, tmp_path)
    assert events[-1].done
    assert not any(event.err for event in events)
    sent = provider.requests[0].max_output_tokens
    assert sent is not None and 2048 <= sent < 65_536
    assert any(event.notice_kind == 'context' for event in events)


def test_compaction_accepts_smaller_history_when_headroom_still_allows_output(tmp_path):
    """默认输出预留达 64,000（如 128K 默认窗口）时，压缩后只要仍留有 ≥2,048 输出空间就应提交而不是放弃。"""
    from codepulse.compact import ContextManager, SessionRuntime
    from codepulse.llm import Request, System

    class _SummaryProvider:
        model = 'summary'
        context_window = 128_000
        _max_output_tokens = 64_000

        async def stream(self, request):
            yield TextDelta('<summary>精简后的历史摘要</summary>')
            yield StreamEnd(stop_reason='end_turn')

    conv = Conversation()
    conv.add_user('x' * 120_000)
    conv.add_assistant('a' * 120_000)
    for idx in range(6):
        conv.add_user(f'follow up {idx} ' + ('y' * 1000))
        conv.add_assistant(f'reply {idx} ' + ('z' * 1000))
    runtime = SessionRuntime(tmp_path, 's-compact-clamp')
    mgr = ContextManager(_SummaryProvider(), runtime, context_window=128_000)
    # 约 60K 系统开销 + ~5K 压缩后历史 + 64K 输出预留 + 3K 安全余量 > 128K，
    # 但仍剩 ~60K 输出空间，修复前会被误拒并计入自动压缩熔断。
    req = Request(
        messages=conv.messages(),
        system=System(stable='s' * 180_000),
        max_output_tokens=64_000,
    )
    changed = asyncio.run(mgr.acompact(conv, [], reason='auto', request=req))
    assert changed is True
    assert conv.compactions == 1
