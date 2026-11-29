"""Automatic stream retries: the wording must match what actually happens.

Three things used to be wrong and were reported from a screenshot:

* the counter was per *request*, so one turn could print ``第 3/3 次`` and then
  ``第 1/3 次`` again —— 看起来像"说好 3 次其实无限重试"；
* 上游 5xx 被写成"请求遇到网络错误"，把用户引去查代理/DNS；
* 重试耗尽后的最终错误仍然是 provider 那句"将自动重试"，与事实相反。
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from codepulse.agent import Agent, STREAM_MAX_RETRIES, STREAM_TURN_MAX_RETRIES
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete, ToolCallStart
from codepulse.llm.errors import NetworkError, RateLimitError, UpstreamError
from codepulse.tool import new_default_registry


class ScriptedProvider:
    """第 n 次 stream() 回放 scripts[n]；脚本里的异常直接抛出。"""

    name = model = "fake"
    context_window = 100_000

    def __init__(self, scripts: list[list]) -> None:
        self.scripts = scripts
        self.calls = 0

    async def stream(self, request):
        index = self.calls
        self.calls += 1
        for event in self.scripts[index]:
            if isinstance(event, Exception):
                raise event
            yield event


def run(tmp_path: Path, scripts: list[list], *, max_iterations: int = 25):
    conv = Conversation()
    conv.add_user("task")
    provider = ScriptedProvider(scripts)

    async def collect():
        async def approve(request):
            return "allow_once"

        agent = Agent(provider, new_default_registry(tmp_path), "system",
                      permission_prompt=approve, cwd=str(tmp_path),
                      max_iterations=max_iterations)
        return [event async for event in agent.run(conv)]

    return asyncio.run(collect()), provider


def notices(events) -> list[str]:
    return [event.notice for event in events if event.notice]


@pytest.fixture(autouse=True)
def backoff_delays(monkeypatch):
    """退避只验证"等了多少秒"，不真的等。

    5 次退避合计 60 秒，真睡会把整个套件拖成分钟级；需要断言实际等待的用例
    自己再 monkeypatch 一次 `asyncio.sleep`，后设的覆盖这里。
    """
    waited: list[float] = []

    async def record(delay):
        waited.append(delay)

    monkeypatch.setattr(asyncio, 'sleep', record)
    return waited


def error_of(events):
    for event in events:
        if event.err:
            return event.err
    return None


TOOL_ROUND = [TextDelta("准备读取"),
              ToolCallStart("a", "read"),
              ToolCallComplete("a", "read", {"path": "a.txt"}),
              StreamEnd(stop_reason="tool_calls")]


def test_scattered_transient_errors_across_iterations_recover_independently(tmp_path):
    """长任务分散在多轮里的偶发抖动互不连累：单步恢复后连续计数清零。"""
    blip = NetworkError("OpenAI 连接失败：Connection error.")
    scripts = []
    for index in range(STREAM_MAX_RETRIES + 2):
        target = tmp_path / f"f{index}.txt"
        target.write_text(f"ok-{index}", encoding="utf-8")
        scripts.append([blip])
        scripts.append([
            TextDelta("准备读取"),
            ToolCallStart(f"t{index}", "read"),
            ToolCallComplete(f"t{index}", "read", {"path": target.name}),
            StreamEnd(stop_reason="tool_calls"),
        ])
    scripts.append([TextDelta("全部完成。"), StreamEnd()])
    events, provider = run(tmp_path, scripts)

    assert error_of(events) is None
    assert provider.calls == (STREAM_MAX_RETRIES + 2) * 2 + 1
    assert notices(events) == [
        f"网络连接失败，2 秒后自动重试（第 1/{STREAM_MAX_RETRIES} 次）…"
        for _ in range(STREAM_MAX_RETRIES + 2)
    ]


def test_turn_total_retry_cap_bounds_flapping_connections(tmp_path, monkeypatch):
    """连续成功但链路持续频繁震荡时，仍受整轮累计重试上限约束。"""
    monkeypatch.setattr("codepulse.agent.STREAM_TURN_MAX_RETRIES", 7)
    upstream = UpstreamError("上游返回 503：服务暂时不可用。")
    # 第 1 轮消耗 5 次后成功，第 2 轮消耗 2 次后成功（累计 7 次），第 3 轮第 1 次失败即触顶收场
    scripts = (
        [[upstream] for _ in range(STREAM_MAX_RETRIES)]
        + [TOOL_ROUND]
        + [[upstream], [upstream], TOOL_ROUND]
        + [[upstream]]
    )
    events, provider = run(tmp_path, scripts)

    assert provider.calls == 5 + 1 + 2 + 1 + 1
    err = error_of(events)
    assert err is not None
    assert "不再重试" in str(err)
    assert "本轮累计已自动重试 7 次" in str(err)


def test_empty_premature_stream_cut_recovers_via_retry(tmp_path):
    """未吐出任何事件前的异常断流归入 UpstreamError，允许自动重试恢复。"""
    import json
    import httpx
    import openai
    from codepulse.config import ProviderConfig
    from codepulse.llm.openai_compat_provider import OpenAICompatProvider
    import codepulse.llm.openai_compat_provider as compat_mod

    attempts = 0

    def handler(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            # 空 SSE 流（无 finish_reason）
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"data: [DONE]\n\n")
        payload = {"id": "1", "choices": [{"index": 0, "delta": {"content": "恢复成功"}, "finish_reason": "stop"}]}
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=f"data: {json.dumps(payload)}\n\ndata: [DONE]\n\n".encode("utf-8"),
        )

    transport = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    orig = compat_mod.AsyncOpenAI
    monkeypatch_client = lambda **kwargs: openai.AsyncOpenAI(http_client=transport, **kwargs)
    compat_mod.AsyncOpenAI = monkeypatch_client
    try:
        provider = OpenAICompatProvider(ProviderConfig("test", "openai-compat", "k", "m", base_url="https://example.test/v1"))
        conv = Conversation()
        conv.add_user("hi")

        async def collect():
            agent = Agent(provider, new_default_registry(tmp_path), "system", cwd=str(tmp_path))
            return [event async for event in agent.run(conv)]

        events = asyncio.run(collect())
        assert attempts == 2
        assert error_of(events) is None
        assert conv.history[-1].content == "恢复成功"
    finally:
        compat_mod.AsyncOpenAI = orig


def test_provider_ending_without_stream_end_before_output_is_retried(tmp_path):
    """第三方或自定义 Provider 未发 StreamEnd 且未吐出任何事件时自动重试。"""
    class SilentDropProvider:
        name = model = "custom"
        context_window = 100_000
        calls = 0

        async def stream(self, request):
            self.calls += 1
            if self.calls == 1:
                return
            yield TextDelta("第二次成功。")
            yield StreamEnd()

    conv = Conversation()
    conv.add_user("hi")
    provider = SilentDropProvider()

    async def collect():
        agent = Agent(provider, new_default_registry(tmp_path), "system", cwd=str(tmp_path))
        return [event async for event in agent.run(conv)]

    events = asyncio.run(collect())
    assert provider.calls == 2
    assert error_of(events) is None
    assert conv.history[-1].content == "第二次成功。"


def test_reason_line_separates_upstream_from_local_network(tmp_path):
    events, _ = run(tmp_path, [[UpstreamError("上游返回 529：服务暂时不可用。")]])
    assert notices(events)[0].startswith("上游服务暂时不可用")

    events, _ = run(tmp_path, [[NetworkError("OpenAI 连接失败：代理拒绝连接")]])
    assert notices(events)[0].startswith("网络连接失败")

    events, _ = run(tmp_path, [[RateLimitError("Anthropic 限流：429", retry_after=7.0)]])
    assert notices(events)[0] == f"请求被限流，7 秒后自动重试（第 1/{STREAM_MAX_RETRIES} 次）…"


def test_exhausted_retries_stop_promising_a_retry(tmp_path):
    upstream = UpstreamError("上游返回 503：服务暂时不可用。")
    events, provider = run(tmp_path, [[upstream] for _ in range(8)])

    assert provider.calls == STREAM_MAX_RETRIES + 1     # 首发 + 5 次重试
    assert len(notices(events)) == STREAM_MAX_RETRIES
    err = error_of(events)
    assert isinstance(err, UpstreamError)               # 类型保留，措辞不保留
    assert "不再重试" in str(err)
    assert f"已自动重试 {STREAM_MAX_RETRIES} 次" in str(err)


def test_a_failed_stream_that_already_emitted_is_not_replayed(tmp_path):
    """已经吐过内容的流不能重放，否则用户会看到两份半截回答。"""
    events, provider = run(tmp_path, [[TextDelta("半截"), NetworkError("boom")]])
    assert provider.calls == 1
    assert not notices(events)
    assert error_of(events) is not None


def test_retry_after_header_wins_over_backoff(tmp_path):
    events, _ = run(tmp_path, [[RateLimitError("限流", retry_after=12.0)]])
    assert "12 秒后自动重试" in notices(events)[0]


def test_retry_events_distinguish_backoff_from_reconnecting(tmp_path, monkeypatch):
    async def no_wait(delay):
        assert delay == 2

    monkeypatch.setattr(asyncio, 'sleep', no_wait)
    events, provider = run(tmp_path, [[NetworkError('offline')], [TextDelta('恢复'), StreamEnd()]])
    waiting, connecting = [event.retry for event in events if event.retry is not None]
    assert provider.calls == 2
    assert waiting.reason == '网络连接失败'
    assert waiting.attempt == connecting.attempt == 1
    assert waiting.limit == connecting.limit == STREAM_MAX_RETRIES
    assert waiting.retry_at is not None and connecting.retry_at is None
    assert error_of(events) is None


def test_stopping_during_backoff_never_starts_another_request(tmp_path, monkeypatch):
    async def check():
        entered = asyncio.Event()
        blocker = asyncio.Event()

        async def wait_for_cancel(delay):
            entered.set()
            await blocker.wait()

        monkeypatch.setattr(asyncio, 'sleep', wait_for_cancel)
        provider = ScriptedProvider([[NetworkError('offline')], [TextDelta('不得发送'), StreamEnd()]])
        conversation = Conversation()
        conversation.add_user('task')
        agent = Agent(provider, new_default_registry(tmp_path), 'system', cwd=str(tmp_path))

        async def collect():
            return [event async for event in agent.run(conversation)]

        task = asyncio.create_task(collect())
        await asyncio.wait_for(entered.wait(), timeout=2)
        task.cancel()
        events = await task
        assert provider.calls == 1
        assert any(event.stop_reason == 'cancelled' for event in events)
        assert all(event.retry.retry_at is not None for event in events if event.retry)

    asyncio.run(check())


def test_post_tool_stall_recovers_without_re_running_the_tool(tmp_path):
    """工具成功后的跟流断掉（桌面空闲看门狗的场景）必须自动重试接上。

    图像生成这类长任务的结果已经在对话里：重试只是重放模型请求，绝不能
    判死整轮，更不能让工具重跑一遍。"""
    stall = UpstreamError(
        "模型接口连续 120 秒没有收到可显示事件。本轮已完成的工具结果仍保留在对话中，"
        "发送新消息即可接着进行；也可以稍后重试或切换可用模型。")
    events, provider = run(tmp_path, [TOOL_ROUND, [stall],
                                      [TextDelta("图片已生成并保存。"), StreamEnd()]])

    assert provider.calls == 3                     # 工具轮 + 断掉的跟流 + 重试成功
    assert f"上游服务暂时不可用，2 秒后自动重试（第 1/{STREAM_MAX_RETRIES} 次）…" in notices(events)
    assert error_of(events) is None
    assert any(event.text == "图片已生成并保存。" for event in events)


def test_long_retry_after_fails_fast_instead_of_waiting_minutes(tmp_path, monkeypatch):
    """429 要求等 10 分钟时不照单全收：超过退避上限就收场，把决定权交回用户。

    照单全收会让倒计时走十分钟、这一轮一直被占着；提前重试又只会再吃一个 429。
    """
    waited = []

    async def record(delay):
        waited.append(delay)

    monkeypatch.setattr(asyncio, 'sleep', record)
    events, provider = run(tmp_path, [[RateLimitError("限流", retry_after=600.0)],
                                      [TextDelta("不该发送")]])

    assert provider.calls == 1
    assert waited == []                                 # 一次都没等
    assert notices(events) == []
    err = error_of(events)
    assert isinstance(err, RateLimitError)
    assert "600 秒" in str(err) and "已停止本轮自动重试" in str(err)
