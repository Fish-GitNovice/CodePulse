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

import pytest

from codepulse.agent import Agent, ToolPhase
from codepulse.capability import ARTIFACT_OUTPUT_FLOOR, OUTPUT_BUDGET_CEILING
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete, ToolCallDelta, ToolCallStart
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
        # 预算必须在调用当刻取值：重试会就地抬高同一个 Request 对象。
        self.budgets = []
        self._max_output_tokens = budget

    async def stream(self, request):
        self.requests.append(request)
        self.budgets.append(request.max_output_tokens)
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
    assert len(provider.requests) >= 3
