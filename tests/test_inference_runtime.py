"""Request prefix stability, observable usage, and bounded tool scheduling."""
import asyncio
import json
from copy import deepcopy
from functools import wraps
from types import SimpleNamespace

import pytest

from codepulse.agent import Agent, ToolPhase, PlanMode
from codepulse.config import ProviderConfig
from codepulse.conversation import Conversation
from codepulse.llm import Message, Request, StreamEnd, System, TextDelta, ToolCallComplete, ToolResultBlock, ToolUseBlock, new_provider
from codepulse.tool import Registry, Result, new_default_registry
from test_provider_tools import FakeResponses, FakeStream


def async_test(function):
    @wraps(function)
    def run(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))
    return run


class ScriptProvider:
    name = model = "offline"
    context_window = 128_000

    def __init__(self, scripts):
        self.scripts = iter(scripts)

    async def stream(self, request):
        for event in next(self.scripts):
            yield event


class ReadTool:
    name = "read_test"
    description = "test"
    parameters = {"type": "object"}
    read_only = True

    def __init__(self, execute):
        self.execute = execute


@pytest.mark.parametrize('failure,code', [('tool', 'execution_error'), ('registry', 'internal_error'),
                                       ('malformed', 'internal_error')])
@async_test
async def test_one_tool_crash_keeps_sibling_receipts_and_finishes_turn(tmp_path, failure, code):
    async def execute(args):
        if args.get('fail'):
            if failure == 'malformed':
                return None
            raise RuntimeError('broken extension')
        return Result('actual evidence')
    class FailingRegistry(Registry):
        async def execute(self, name, args, timeout=None):
            if failure == 'registry' and args.get('fail'):
                raise RuntimeError('broken registry extension')
            return await super().execute(name, args, timeout)
    registry = FailingRegistry(tmp_path)
    registry.register(ReadTool(execute))
    calls = [ToolCallComplete('bad', 'read_test', {'fail': True}),
             ToolCallComplete('good', 'read_test', {})]
    provider = ScriptProvider([[*calls, StreamEnd(stop_reason='tool_calls')],
                               [TextDelta('done'), StreamEnd()]])
    conv = Conversation([Message('user', 'read')])
    events = [event async for event in Agent(provider, registry).run(conv)]
    results = next(message.tool_results for message in conv.history if message.tool_results)
    assert [result.tool_use_id for result in results] == ['bad', 'good']
    assert results[0].is_error and json.loads(results[0].content)['code'] == code
    assert not results[1].is_error and results[1].content == 'actual evidence'
    assert not any(event.err for event in events)
    assert events[-1].done and conv.history[-1].content == 'done'


@async_test
async def test_tool_completion_storage_error_is_not_downgraded(tmp_path):
    async def execute(args):
        return Result('already completed')
    registry = Registry(tmp_path)
    registry.register(ReadTool(execute))
    agent = Agent(ScriptProvider([]), registry)
    def fail_checkpoint(call, result):
        raise OSError('checkpoint unavailable')
    with pytest.raises(OSError, match='checkpoint unavailable'):
        async for _ in agent._execute([ToolCallComplete('call', 'read_test', {})],
                                      PlanMode.NORMAL, Conversation(), on_complete=fail_checkpoint):
            pass


@async_test
async def test_execution_journal_error_is_not_downgraded(tmp_path):
    async def execute(args):
        return Result('already completed')
    class BrokenJournal:
        def intent(self, *args):
            return True  # Simulate an acquired step, then fail its commit.
        def complete(self, *args):
            raise OSError('journal unavailable')
    registry = Registry(tmp_path)
    registry.register(ReadTool(execute))
    agent = Agent(ScriptProvider([]), registry)
    agent.execution_journal = BrokenJournal()
    agent.execution_id = 'run'
    with pytest.raises(OSError, match='journal unavailable'):
        async for _ in agent._execute([ToolCallComplete('call', 'read_test', {})],
                                      PlanMode.NORMAL, Conversation()):
            pass


def test_reply_reminder_cadence_does_not_delay_hook_prompts(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEPULSE_HARNESS_PROFILE', 'legacy')
    agent = Agent(ScriptProvider([]), Registry(tmp_path))
    from codepulse.prompt.reminder import reply_reminder
    reminder = reply_reminder()
    for iteration in range(1, 10):
        agent.context_manager.runtime.append_reminders([f'hook-{iteration}'])
        text = agent._build_reminder(PlanMode.NORMAL, iteration)
        assert f'hook-{iteration}' in text
        assert (reminder in text) == (iteration in (1, 5, 9))
    assert not agent.context_manager.runtime.take_reminders()


@async_test
async def test_fast_result_is_reported_before_slow_tool_finishes(tmp_path):
    release = asyncio.Event()
    async def execute(args):
        if args["slow"]:
            await release.wait()
        return Result("done")
    registry = Registry(tmp_path)
    registry.register(ReadTool(execute))
    agent = Agent(ScriptProvider([]), registry)
    calls = [ToolCallComplete("slow", "read_test", {"slow": True}),
             ToolCallComplete("fast", "read_test", {"slow": False})]
    delivered = []
    async def consume():
        async for call, result in agent._execute(calls, PlanMode.NORMAL, Conversation()):
            if result is not None:
                delivered.append(call.tool_id)
                if call.tool_id == "fast":
                    assert not release.is_set()
                    release.set()
    await asyncio.wait_for(consume(), 2)
    assert delivered == ["fast", "slow"]


@async_test
async def test_parallel_limit_and_cancel_drain_all_workers(tmp_path):
    release = asyncio.Event()
    full = asyncio.Event()
    running = peak = 0
    async def execute(args):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        if running == 2:
            full.set()
        try:
            await release.wait()
            return Result("done")
        finally:
            running -= 1
    registry = Registry(tmp_path)
    registry.register(ReadTool(execute))
    agent = Agent(ScriptProvider([]), registry, max_parallel_tools=2)
    calls = [ToolCallComplete(str(i), "read_test", {}) for i in range(8)]
    async def consume():
        return [item async for item in agent._execute(calls, PlanMode.NORMAL, Conversation())]
    task = asyncio.create_task(consume())
    await asyncio.wait_for(full.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert peak == 2 and running == 0


@async_test
async def test_cancel_parallel_batch_preserves_completed_result_and_call_order(tmp_path):
    slow_started = asyncio.Event()
    fast_reported = asyncio.Event()
    async def execute(args):
        if args["slow"]:
            slow_started.set()
            await asyncio.Event().wait()
        await slow_started.wait()
        return Result("actual result")
    registry = Registry(tmp_path)
    registry.register(ReadTool(execute))
    calls = [ToolCallComplete("slow", "read_test", {"slow": True}),
             ToolCallComplete("fast", "read_test", {"slow": False})]
    provider = ScriptProvider([[*calls, StreamEnd(stop_reason="tool_calls")]])
    agent = Agent(provider, registry)
    conv = Conversation([Message("user", "read")])
    async def consume():
        async for event in agent.run(conv):
            if event.tool and event.tool.tool_id == "fast" and event.tool.phase is ToolPhase.END:
                fast_reported.set()
    task = asyncio.create_task(consume())
    await asyncio.wait_for(fast_reported.wait(), 2)
    task.cancel()
    await task
    results = next(message.tool_results for message in conv.history if message.tool_results)
    assert [result.tool_use_id for result in results] == ["slow", "fast"]
    assert results[0].is_error
    assert not results[1].is_error and "actual result" in results[1].content


@async_test
async def test_cancel_during_post_hook_keeps_the_completed_tool_result(tmp_path):
    from codepulse.hook import DispatchResult, Event as HookEvent
    entered = asyncio.Event()
    class Hooks:
        async def dispatch(self, event, payload):
            if event == HookEvent.POST_TOOL_USE:
                entered.set()
                await asyncio.Event().wait()
            return DispatchResult()
    async def execute(args):
        return Result('already completed')
    registry = Registry(tmp_path)
    registry.register(ReadTool(execute))
    provider = ScriptProvider([[ToolCallComplete('read', 'read_test', {}), StreamEnd(stop_reason='tool_calls')]])
    agent = Agent(provider, registry, hook_engine=Hooks())
    conv = Conversation([Message('user', 'task')])
    async def consume():
        return [event async for event in agent.run(conv)]
    task = asyncio.create_task(consume())
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    await task
    result = next(result for message in conv.history for result in message.tool_results)
    assert not result.is_error and 'already completed' in result.content


@async_test
async def test_closing_run_drains_workers_and_repairs_tool_history(tmp_path):
    running = 0
    async def execute(args):
        nonlocal running
        running += 1
        try:
            if args.get('wait'):
                await asyncio.Event().wait()
            return Result('done')
        finally:
            running -= 1
    registry = Registry(tmp_path)
    registry.register(ReadTool(execute))
    provider = ScriptProvider([[ToolCallComplete('fast', 'read_test', {}),
                                ToolCallComplete('slow', 'read_test', {'wait': True}),
                                StreamEnd(stop_reason='tool_calls')]])
    agent = Agent(provider, registry)
    conv = Conversation([Message('user', 'task')])
    stream = agent.run(conv)
    async for event in stream:
        if event.tool and event.tool.phase is ToolPhase.END:
            break
    await stream.aclose()
    assert running == 0
    assert {result.tool_use_id for message in conv.history for result in message.tool_results} == {'fast', 'slow'}


@pytest.mark.parametrize("protocol", ["openai", "openai-compat", "anthropic"])
@pytest.mark.parametrize("after_tool", [False, True])
@async_test
async def test_dynamic_context_is_instruction_and_preserves_real_history(protocol, after_tool):
    cfg = ProviderConfig("offline", protocol, "offline-key", "offline-model")
    provider = new_provider(cfg)
    original_client = provider._client
    if protocol == "openai":
        script = [SimpleNamespace(type="response.completed", response=SimpleNamespace(usage=None, output=[]))]
    elif protocol == "anthropic":
        script = [SimpleNamespace(type="message_stop")]
    else:
        script = [SimpleNamespace(usage=None, choices=[SimpleNamespace(
            delta=SimpleNamespace(content="done", tool_calls=[]), finish_reason="stop")])]
    client = FakeResponses(FakeStream(script))
    if protocol == "openai":
        provider._client = SimpleNamespace(responses=client)
    elif protocol == "openai-compat":
        provider._client = SimpleNamespace(chat=SimpleNamespace(completions=client))
    else:
        def stream(**kwargs):
            client.kwargs = kwargs
            return FakeStream(script)
        provider._client = SimpleNamespace(messages=SimpleNamespace(stream=stream))
    history = [Message("user", "earlier"), Message("assistant", "answer"), Message("user", "latest")]
    if after_tool:
        history += [Message('assistant', 'checking', tool_uses=[ToolUseBlock('call-1', 'read', {'path': 'a'})]),
                    Message('user', '', tool_results=[ToolResultBlock('call-1', 'file contents')])]
    before = deepcopy(history)
    payloads = []
    try:
        for environment in ("git clean", "git changed"):
            request = Request(messages=history, system=System("stable rules", environment), reminder="plan")
            _ = [event async for event in provider.stream(request)]
            payloads.append(deepcopy(client.kwargs))
    finally:
        await original_client.close()
    assert history == before
    inputs = "input" if protocol == "openai" else "messages"
    if protocol == "anthropic":
        # 动态上下文（env + reminder）在缓存断点之后的 user 消息尾部：
        # system 只含稳定规则且跨请求逐字节一致，除最后一条 user 的动态尾部块外
        # 消息载荷也逐字节一致——env 变化不再打断"tools → system → 历史"缓存前缀。
        assert payloads[0]['system'] == payloads[1]['system']
        assert "git changed" not in str(payloads[1]['system'])
        assert "plan" not in str(payloads[1]['system'])
        assert len(payloads[1][inputs]) == len(history)
        for first, second in zip(payloads[0][inputs], payloads[1][inputs]):
            if first is payloads[0][inputs][-1]:
                continue
            assert first == second
        blocks = payloads[1][inputs][-1]['content']
        # 动态尾部 = 【应用运行上下文】包装后的 env + reminder；只锁「位置和内容」，
        # 不锁包装文案的逐字内容。
        tail = blocks[-1]['text']
        assert blocks[-1]['type'] == 'text'
        assert tail.startswith('【应用运行上下文：不是用户原文】')
        assert 'git changed' in tail and tail.endswith('plan')
        assert blocks[-2].get('cache_control') == {'type': 'ephemeral'}  # 断点在动态块之前
        if after_tool:
            assert blocks[0]['type'] == 'tool_result'
        return
    if protocol == "openai":
        assert payloads[0]['instructions'] == payloads[1]['instructions']
    assert payloads[0][inputs][:-1] == payloads[1][inputs][:-1]
    # P1-7: openai-compat 把运行时上下文改作末尾 user（严格端点拒非首条 system），
    # Responses 仍用末尾 system；两者之前的历史前缀逐字节一致。
    expected_tail_role = "user" if protocol == "openai-compat" else "system"
    assert payloads[1][inputs][-1]['role'] == expected_tail_role
    assert "git changed" in str(payloads[1][inputs][-1])
    assert "plan" in str(payloads[1][inputs][-1])
    if after_tool:
        result = payloads[1][inputs][-2]
        assert (result.get('type') == 'function_call_output' if protocol == 'openai' else result['role'] == 'tool')


@pytest.mark.parametrize("usage,available,cache_known,cache", [
    (None, False, False, 0),
    (SimpleNamespace(prompt_tokens=0, completion_tokens=0), True, False, 0),
    (SimpleNamespace(prompt_tokens=100, completion_tokens=2, prompt_cache_hit_tokens=80), True, True, 80),
    (SimpleNamespace(prompt_tokens=100, completion_tokens=2,
                     prompt_tokens_details=SimpleNamespace(cached_tokens=0)), True, True, 0),
])
@async_test
async def test_stream_usage_availability_and_cache_field_fallback(usage, available, cache_known, cache):
    provider = new_provider(ProviderConfig("offline", "openai-compat", "offline-key", "offline-model"))
    original_client = provider._client
    client = FakeResponses(FakeStream([
        SimpleNamespace(usage=None, choices=[SimpleNamespace(
            delta=SimpleNamespace(content="done", tool_calls=[]), finish_reason="stop")]),
        SimpleNamespace(usage=usage, choices=[]),
    ]))
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=client))
    try:
        events = [event async for event in provider.stream(Request())]
    finally:
        await original_client.close()
    assert client.kwargs["stream_options"] == {"include_usage": True}
    end = events[-1]
    assert end.usage_available is available
    assert end.cache_read_available is cache_known
    assert end.cache_read == cache


@async_test
async def test_trace_records_stage_times_and_usage_without_prompt_contents(tmp_path):
    from codepulse.llm import ThinkingDelta
    provider = ScriptProvider([[ThinkingDelta("PRIVATE_THINKING"), TextDelta("PRIVATE_ANSWER"),
                                StreamEnd(input_tokens=100, output_tokens=10, cache_read=80)]])
    agent = Agent(provider, new_default_registry(tmp_path))
    _ = [event async for event in agent.run(Conversation([Message("user", "PRIVATE_PROMPT")]))]
    raw = (agent.context_manager.runtime.session_dir / "requests.jsonl").read_text(encoding="utf-8")
    assert "PRIVATE_" not in raw
    records = [json.loads(line) for line in raw.splitlines()]
    first = [item for item in records if item["event"] == "first_output"]
    assert [item["kind"] for item in first] == ["thinking", "text"]
    assert all(item["elapsed_ms"] >= 0 for item in first)
    response = next(item for item in records if item["event"] == "response")
    assert response["cache_read"] == 80 and response["usage_available"]
    assert records[-1]["duration_ms"] >= response["elapsed_ms"]


@pytest.mark.parametrize('mode', ['auto', 'ephemeral'])
@async_test
async def test_compat_explicit_cache_marks_only_stable_prefix_and_accounts_creation(mode):
    provider = new_provider(ProviderConfig('offline', 'openai-compat', 'offline-key', 'offline-model',
                                          prompt_cache=mode))
    original_client = provider._client
    usage = SimpleNamespace(prompt_tokens=100, completion_tokens=2,
                            prompt_tokens_details=SimpleNamespace(cached_tokens=70,
                                                                  cache_creation_input_tokens=20))
    client = FakeResponses(FakeStream([
        SimpleNamespace(usage=usage, choices=[SimpleNamespace(
            delta=SimpleNamespace(content='OK', tool_calls=[]), finish_reason='stop')])]))
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=client))
    request = Request(system=System('stable reference', 'changing environment'), reminder='changing reminder',
                      messages=[Message('user', 'task')])
    before = deepcopy(request)
    try:
        events = [event async for event in provider.stream(request)]
    finally:
        await original_client.close()
    messages = client.kwargs['messages']
    if mode == 'ephemeral':
        assert messages[0]['content'] == [{'type': 'text', 'text': 'stable reference',
                                          'cache_control': {'type': 'ephemeral'}}]
    else:
        assert messages[0]['content'] == 'stable reference'
    assert 'cache_control' not in str(messages[1:])
    assert 'changing environment' in str(messages[-1])
    assert request == before
    assert events[-1].cache_write == 20 and events[-1].cache_read == 70
    assert events[-1].input_tokens == 100 and events[-1].input_includes_cache
