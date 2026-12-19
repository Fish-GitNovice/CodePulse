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
    assert provider._max_output_tokens == 65_536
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
    assert provider.budgets == [8192, 16_384]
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
