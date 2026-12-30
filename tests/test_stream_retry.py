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

from codepulse.agent import Agent, STREAM_MAX_RETRIES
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


def test_write_with_boolean_option_is_not_replayed_after_disconnect(tmp_path):
    write = [ToolCallStart('w', 'write'),
             ToolCallComplete('w', 'write', {'path': 'draft.md', 'content': 'test', 'overwrite': True}),
             StreamEnd(stop_reason='tool_calls')]
    events, provider = run(tmp_path, [write, [NetworkError('offline')], [TextDelta('完成'), StreamEnd()]])
    results = [e.tool.result for e in events if e.tool and e.tool.result is not None]
    assert len(results) == 1 and not results[0].is_error
    assert (tmp_path/'draft.md').read_text(encoding='utf-8') == 'test'
    assert provider.calls == 3 and error_of(events) is None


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
    retry_notices = notices(events)
    assert len(retry_notices) == STREAM_MAX_RETRIES + 2
    assert all(
        "网络连接失败，" in item and f"自动重试（第 1/{STREAM_MAX_RETRIES} 次）…" in item
        for item in retry_notices
    )


def test_long_session_recovers_beyond_historical_cumulative_retries(tmp_path):
    """长会话多轮推进时只按单次请求的连续失败计数，不因历史累计重试次数误杀。"""
    upstream = UpstreamError("上游返回 503：服务暂时不可用。")
    rounds = 8
    scripts = []
    for index in range(rounds):
        target = tmp_path / f"long_{index}.txt"
        target.write_text(f"ok-{index}", encoding="utf-8")
        # 每轮重试 4 次后成功（累计 32 次，超过旧的 25 次上限），单步仍未超过 STREAM_MAX_RETRIES=5
        scripts.extend([[upstream] for _ in range(STREAM_MAX_RETRIES - 1)])
        scripts.append([
            TextDelta("继续执行"),
            ToolCallStart(f"lt{index}", "read"),
            ToolCallComplete(f"lt{index}", "read", {"path": target.name}),
            StreamEnd(stop_reason="tool_calls"),
        ])
    scripts.append([TextDelta("长任务全部完成。"), StreamEnd()])
    events, provider = run(tmp_path, scripts)

    assert error_of(events) is None
    assert provider.calls == rounds * STREAM_MAX_RETRIES + 1
    assert any(ev.text == "长任务全部完成。" for ev in events)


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


def test_mid_stream_disconnect_rolls_back_and_recovers_cleanly(tmp_path):
    """流式输出中途断流时（工具尚未执行），通过 reset_text 撤销未完成内容后透明重试，不产生重复正文。"""
    events, provider = run(tmp_path, [
        [TextDelta("半截回答"), ToolCallStart("t-drop", "read"), NetworkError("connection reset mid-stream")],
        [TextDelta("完整恢复后的回答。"), StreamEnd()],
    ])
    assert provider.calls == 2
    assert error_of(events) is None
    assert any(ev.reset_text for ev in events)
    assert any(
        ev.tool is not None and ev.tool.tool_id == "t-drop" and ev.tool.execution_status == "not_applied"
        for ev in events
    )
    assert any(ev.text == "完整恢复后的回答。" for ev in events)
    assert len(notices(events)) == 1


def test_only_slow_network_failures_before_output_get_backoff_credit():
    from codepulse.agent.runner_stream import _remaining_backoff

    assert _remaining_backoff(4, 5, NetworkError('offline'), False) == 0.5
    assert _remaining_backoff(1, 5, NetworkError('offline'), False) == 0.125
    assert _remaining_backoff(8, 5, NetworkError('offline'), False) == 3
    assert _remaining_backoff(16, 5, NetworkError('offline'), False) == 11
    assert _remaining_backoff(16, 60, NetworkError('offline'), False) == 2
    assert _remaining_backoff(4, 0, NetworkError('offline'), False) == 4
    assert _remaining_backoff(4, 0.75, NetworkError('offline'), False) == 4
    assert _remaining_backoff(4, 5, NetworkError('partial'), True) == 4
    assert _remaining_backoff(4, 5, UpstreamError('503'), False) == 4
    assert _remaining_backoff(4, 5, RateLimitError('429'), False) == 4


def test_slow_connections_keep_exponential_start_spacing():
    from codepulse.agent.runner_stream import _remaining_backoff

    for interval in (0.75, 1, 2, 4, 8, 16, 30):
        for elapsed in (1, 1.5, 5, 30):
            pause = _remaining_backoff(interval, elapsed, NetworkError('offline'), False)
            assert 0 < pause <= interval
            assert elapsed + pause >= interval


def test_jittered_backoff_stays_within_bounds_and_grows(tmp_path, backoff_delays):
    """退避按指数增长并带 ±25% 抖动，避免多子 Agent 同时重试产生惊群。"""
    events, provider = run(tmp_path, [[UpstreamError("503")] for _ in range(STREAM_MAX_RETRIES + 1)])
    assert provider.calls == STREAM_MAX_RETRIES + 1
    assert len(backoff_delays) == STREAM_MAX_RETRIES
    expected_bases = [1.0, 2.0, 4.0, 8.0, 16.0]
    for delay, base in zip(backoff_delays, expected_bases):
        assert max(0.5, base * 0.75) <= delay <= min(30.0, base * 1.25)


@pytest.mark.parametrize('seconds', [7, 600])
def test_upstream_retry_after_and_actual_reconnects(tmp_path, monkeypatch, backoff_delays, seconds):
    from types import SimpleNamespace

    totals = []
    original = Agent._finalize_turn_epilogue

    async def record(self, *args, **kwargs):
        totals.append(args[5])
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(Agent, '_finalize_turn_epilogue', record)
    cause = Exception('503')
    cause.response = SimpleNamespace(headers={'retry-after': str(seconds)})
    error = UpstreamError('503')
    error.__cause__ = cause
    events, provider = run(tmp_path, [[error], [TextDelta('恢复'), StreamEnd()]])
    if seconds == 7:
        assert backoff_delays == [7.0] and error_of(events) is None
        assert provider.calls == 2 and totals == [1]
    else:
        assert not backoff_delays and isinstance(error_of(events), UpstreamError)
        assert provider.calls == 1 and totals == [0]


def test_parse_retry_after_supports_ms_numeric_and_http_date():
    """Retry-After 支持 retry-after-ms、数字秒数和 RFC 9110 HTTP-date 三种格式。"""
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime
    from types import SimpleNamespace
    from codepulse.llm.errors import parse_retry_after

    def err_with(headers):
        return SimpleNamespace(response=SimpleNamespace(headers=headers))

    assert parse_retry_after(err_with({"retry-after-ms": "1500"})) == pytest.approx(1.5)
    assert parse_retry_after(err_with({"retry-after": "12"})) == pytest.approx(12.0)
    future = datetime.now(timezone.utc) + timedelta(seconds=25)
    parsed = parse_retry_after(err_with({"retry-after": format_datetime(future, usegmt=True)}))
    assert parsed is not None and 20.0 <= parsed <= 27.0


def test_retry_after_honors_one_minute_window_up_to_cap(tmp_path, backoff_delays):
    """429 返回 45 秒 Retry-After（常见 1 分钟 TPM/RPM 窗口）应遵循等待并自动恢复。"""
    events, provider = run(tmp_path, [
        [RateLimitError("限流", retry_after=45.0)],
        [TextDelta("窗口恢复后成功。"), StreamEnd()],
    ])
    assert provider.calls == 2
    assert error_of(events) is None
    assert backoff_delays == [45.0]
    assert "45 秒后自动重试" in notices(events)[0]


def test_retry_after_header_wins_over_backoff(tmp_path):
    events, _ = run(tmp_path, [[RateLimitError("限流", retry_after=12.0)]])
    assert "12 秒后自动重试" in notices(events)[0]


def test_retry_events_distinguish_backoff_from_reconnecting(tmp_path, monkeypatch):
    seen = []

    async def no_wait(delay):
        seen.append(delay)

    monkeypatch.setattr(asyncio, 'sleep', no_wait)
    events, provider = run(tmp_path, [[NetworkError('offline')], [TextDelta('恢复'), StreamEnd()]])
    waiting, connecting = [event.retry for event in events if event.retry is not None]
    assert provider.calls == 2
    assert len(seen) == 1 and 0.75 <= seen[0] <= 1.25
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
    assert any(
        "上游服务暂时不可用" in item and f"自动重试（第 1/{STREAM_MAX_RETRIES} 次）…" in item
        for item in notices(events)
    )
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


def test_openai_compat_reused_zero_index_with_null_id_followup():
    """中转站复用 index=0 发第二个工具调用且后续分片 id=None 时，不能污染第一个工具的参数。"""
    from types import SimpleNamespace
    from codepulse.config import ProviderConfig
    from codepulse.llm import Message, Request, ToolCallComplete
    from codepulse.llm.openai_compat_provider import OpenAICompatProvider

    def make_chunk(tool_calls, finish_reason=None):
        delta = SimpleNamespace(content=None, reasoning_content=None, tool_calls=tool_calls)
        choice = SimpleNamespace(delta=delta, finish_reason=finish_reason)
        return SimpleNamespace(usage=None, choices=[choice])

    chunks = [
        make_chunk([SimpleNamespace(index=0, id="call_a", function=SimpleNamespace(name="read", arguments='{"path":'))]),
        make_chunk([SimpleNamespace(index=0, id=None, function=SimpleNamespace(name="", arguments=' "a.py"}'))]),
        make_chunk([SimpleNamespace(index=0, id="call_b", function=SimpleNamespace(name="read", arguments='{"path":'))]),
        make_chunk([SimpleNamespace(index=0, id=None, function=SimpleNamespace(name="", arguments=' "b.py"}'))], finish_reason="tool_calls"),
    ]

    class FakeStream:
        def __init__(self, items):
            self._items = iter(items)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self._items)
            except StopIteration:
                raise StopAsyncIteration from None

    class FakeClient:
        def __init__(self):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        async def _create(self, **_kwargs):
            return FakeStream(chunks)

    async def collect():
        cfg = ProviderConfig("demo", "openai-compat", "sk-test", "demo-model", base_url="https://api.example.com/v1")
        provider = OpenAICompatProvider(cfg)
        provider._client = FakeClient()
        req = Request(messages=[Message("user", "read both")])
        return [ev async for ev in provider.stream(req)]

    events = asyncio.run(collect())
    completed = [ev for ev in events if isinstance(ev, ToolCallComplete)]
    assert [(c.tool_id, c.tool_name, c.arguments) for c in completed] == [
        ("call_a", "read", {"path": "a.py"}),
        ("call_b", "read", {"path": "b.py"}),
    ]


def test_openai_compat_third_tool_index1_without_id_does_not_collide_after_remap():
    """index=0 被重映射到槽位 1 后，新来的 index=1 且 id=None 不得撞进槽位 1。"""
    from types import SimpleNamespace
    from codepulse.config import ProviderConfig
    from codepulse.llm import Message, Request, ToolCallComplete
    from codepulse.llm.openai_compat_provider import OpenAICompatProvider

    def make_chunk(tool_calls, finish_reason=None):
        delta = SimpleNamespace(content=None, reasoning_content=None, tool_calls=tool_calls)
        choice = SimpleNamespace(delta=delta, finish_reason=finish_reason)
        return SimpleNamespace(usage=None, choices=[choice])

    chunks = [
        make_chunk([SimpleNamespace(index=0, id="call_a", function=SimpleNamespace(name="read", arguments='{"path":"a.py"}'))]),
        make_chunk([SimpleNamespace(index=0, id="call_b", function=SimpleNamespace(name="read", arguments='{"path":"b.py"}'))]),
        make_chunk([SimpleNamespace(index=1, id=None, function=SimpleNamespace(name="read", arguments='{"path":"c.py"}'))], finish_reason="tool_calls"),
    ]

    class FakeStream:
        def __init__(self, items): self._items = iter(items)
        async def __aenter__(self): return self
        async def __aexit__(self, *_): return False
        def __aiter__(self): return self
        async def __anext__(self):
            try: return next(self._items)
            except StopIteration: raise StopAsyncIteration from None

    class FakeClient:
        def __init__(self):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))
        async def _create(self, **_kwargs):
            return FakeStream(chunks)

    async def collect():
        cfg = ProviderConfig("demo", "openai-compat", "sk-test", "demo-model", base_url="https://api.example.com/v1")
        provider = OpenAICompatProvider(cfg)
        provider._client = FakeClient()
        return [ev async for ev in provider.stream(Request(messages=[Message("user", "read three")]))]

    events = asyncio.run(collect())
    completed = [ev for ev in events if isinstance(ev, ToolCallComplete)]
    assert [(c.tool_name, c.arguments) for c in completed] == [
        ("read", {"path": "a.py"}),
        ("read", {"path": "b.py"}),
        ("read", {"path": "c.py"}),
    ]


LEAKED_DSML_SCREENSHOT = (
    "< | DSML | calls>\n"
    '< | DSML | invoke name="run">\n'
    '< | DSML | parameter name="command" string="true">"C:\n'
    '\\Users\\admin\\Desktop\\CodePulse.venv\\Scripts\\python.exe" -m codepulse.ui_test '
    "cyber-sky-striker.html --plan _mplan.json --output shots</ | DSML | parameter>\n"
    '< | DSML | parameter name="description" string="true">用短版移动计划验证触屏拖拽、EMP 与 Boss</ | DSML | parameter>\n'
    '< | DSML | parameter name="timeout" string="false">180</ | DSML | parameter>\n'
    "</ | DSML | invoke>\n"
    "</ | DSML | calls>"
)


def test_reply_retries_keep_diagnostics_on_the_same_turn(tmp_path, monkeypatch):
    from codepulse.request_trace import TurnTrace

    retries = []

    def record(trace, event, **values):
        if event in {"empty_reply_retry", "malformed_tool_markup_detected"}:
            retries.append((trace, event, values["iteration"], values["attempt"]))

    monkeypatch.setattr(TurnTrace, "write", record)
    events, provider = run(tmp_path, [
        [StreamEnd(stop_reason="stop")],
        [TextDelta(LEAKED_DSML_SCREENSHOT), StreamEnd(stop_reason="stop")],
        [TextDelta("ok"), StreamEnd(stop_reason="stop")],
    ])
    assert error_of(events) is None and provider.calls == 3
    assert [entry[1:] for entry in retries] == [
        ("empty_reply_retry", 1, 1),
        ("malformed_tool_markup_detected", 1, 1),
    ]
    assert retries[0][0] is retries[1][0]


def test_detect_leaked_tool_markup_variants_and_exclusions():
    from codepulse.agent.runner_stream import detect_leaked_tool_markup

    # Real leaked formats (spaced ASCII bars, fullwidth bars, truncated invoke)
    assert detect_leaked_tool_markup(LEAKED_DSML_SCREENSHOT, tool_names={"run"}) == "dsml"
    assert detect_leaked_tool_markup(
        "<｜DSML｜calls>\n<｜DSML｜invoke name=\"read\">\n"
        "<｜DSML｜parameter name=\"path\">a.txt</｜DSML｜parameter>\n"
        "</｜DSML｜invoke>\n</｜DSML｜calls>",
        tool_names={"read"},
    ) == "dsml"
    assert detect_leaked_tool_markup(
        '好的，我来执行。\n<|DSML|invoke name="run"><|DSML|parameter name="command">dir',
        tool_names={"run"},
    ) == "dsml"

    # Legitimate prose or Markdown code examples must not trigger retries
    assert detect_leaked_tool_markup("这是 DSML 格式说明。", tool_names={"run"}) is None
    assert detect_leaked_tool_markup(
        f"模型泄露了如下标记：\n```text\n{LEAKED_DSML_SCREENSHOT}\n```",
        tool_names={"run"},
    ) is None
    assert detect_leaked_tool_markup(
        '这里 `< | DSML | invoke name="run">` 只是行内示例。',
        tool_names={"run"},
    ) is None
    assert detect_leaked_tool_markup("示例里出现了 < | DSML | calls> 开头。", tool_names={"run"}) is None
    assert detect_leaked_tool_markup("<div>hello</div>", tool_names={"run"}) is None


def test_leaked_dsml_markup_retries_once_and_recovers(tmp_path):
    """模型把工具调用吐成 DSML 文本时自动清屏并重试一次，不误执行损坏命令。"""
    from codepulse.agent import MALFORMED_TOOL_CALL_MAX_RETRIES

    target = tmp_path / "ok.txt"
    target.write_text("hello", encoding="utf-8")
    seen_reminders: list[str] = []

    class RecordingProvider(ScriptedProvider):
        async def stream(self, request):
            seen_reminders.append(request.reminder)
            async for ev in super().stream(request):
                yield ev

    scripts = [
        [TextDelta(LEAKED_DSML_SCREENSHOT), StreamEnd(stop_reason="stop")],
        [
            TextDelta("重新调用读取。"),
            ToolCallStart("t1", "read"),
            ToolCallComplete("t1", "read", {"path": "ok.txt"}),
            StreamEnd(stop_reason="tool_calls"),
        ],
        [TextDelta("已完成读取。"), StreamEnd(stop_reason="stop")],
    ]
    conv = Conversation()
    conv.add_user("task")
    provider = RecordingProvider(scripts)

    async def collect():
        async def approve(_request):
            return "allow_once"

        agent = Agent(provider, new_default_registry(tmp_path), "system",
                      permission_prompt=approve, cwd=str(tmp_path))
        return [event async for event in agent.run(conv)]

    events = asyncio.run(collect())
    assert error_of(events) is None
    assert provider.calls == 3
    assert any(ev.reset_text for ev in events)
    retry_notices = notices(events)
    assert any(
        "DSML" in note and "未实际执行" in note and f"1/{MALFORMED_TOOL_CALL_MAX_RETRIES}" in note
        for note in retry_notices
    )
    assert "DSML" in seen_reminders[1]
    assert all("DSML" not in (msg.content or "") for msg in conv.history)
    assert conv.history[-1].content == "已完成读取。"


def test_repeated_leaked_dsml_markup_aborts_cleanly_without_polluting_history(tmp_path):
    """连续两次泄露 DSML 时清空脏文本并明确报错终止，不伪装成已完成回复。"""
    from codepulse.agent import MALFORMED_TOOL_CALL_MAX_RETRIES
    from codepulse.llm.errors import LLMError

    scripts = [[TextDelta(LEAKED_DSML_SCREENSHOT), StreamEnd(stop_reason="stop")] for _ in range(4)]
    conv = Conversation()
    conv.add_user("task")
    provider = ScriptedProvider(scripts)

    async def collect():
        async def approve(_request):
            return "allow_once"

        agent = Agent(provider, new_default_registry(tmp_path), "system",
                      permission_prompt=approve, cwd=str(tmp_path))
        return [event async for event in agent.run(conv)]

    events = asyncio.run(collect())
    assert provider.calls == MALFORMED_TOOL_CALL_MAX_RETRIES + 1
    assert sum(1 for ev in events if ev.reset_text) >= 2
    err = error_of(events)
    assert isinstance(err, LLMError)
    assert "DSML" in str(err)
    assert "未实际执行" in str(err)
    assert all("DSML" not in (msg.content or "") for msg in conv.history)
    assert conv.history[-1].turn_status == "failed"


def test_quoted_dsml_explanation_is_not_retried(tmp_path):
    """回复在 Markdown 代码块中解释 DSML 时，不得误判为工具调用泄露。"""
    explanation = f"这是服务端未解析的原始标记示例：\n\n```text\n{LEAKED_DSML_SCREENSHOT}\n```"
    conv = Conversation()
    conv.add_user("这是什么情况")
    provider = ScriptedProvider([[TextDelta(explanation), StreamEnd(stop_reason="stop")]])

    async def collect():
        agent = Agent(provider, new_default_registry(tmp_path), "system", cwd=str(tmp_path))
        return [event async for event in agent.run(conv)]

    events = asyncio.run(collect())
    assert provider.calls == 1
    assert error_of(events) is None
    assert not any(ev.reset_text for ev in events)
    assert conv.history[-1].content == explanation
