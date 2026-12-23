"""Cost/latency regressions, using real SDK transports without paid requests."""
import asyncio
import importlib
from copy import deepcopy
import json
from pathlib import Path
import runpy
from types import SimpleNamespace

import pytest

from codepulse.agent import Agent
from codepulse.compact import ContextManager, new_session_runtime
from codepulse.compact.layer1 import deduplicate_results, offload_and_snip
from codepulse.config import ProviderConfig
from codepulse.conversation import Conversation
from codepulse.llm import ImageBlock, Message, Request, StreamEnd, TextDelta, ToolCallComplete, ToolResultBlock, ToolUseBlock, new_provider
from codepulse.tool import new_default_registry


def sdk_http_module(sdk):
    # Recent SDK releases may use httpx2; older supported versions use httpx.
    bases = sdk.DefaultAsyncHttpxClient.__mro__
    return importlib.import_module(next(cls.__module__.split('.')[0] for cls in bases
                                       if cls.__module__.split('.')[0] in {'httpx', 'httpx2'}))


def read_pair(call_id, content, *, tool='read', args=None, error=False, image=None):
    return [Message('assistant', '', tool_uses=[ToolUseBlock(call_id, tool, args or {'path': 'data.txt'})]),
            Message('user', '', tool_results=[ToolResultBlock(call_id, content, error, image)])]


def test_repeated_reads_preserve_full_history_and_stable_prefix():
    payload = '准确原文\n' * 1800
    original = read_pair('first', payload) + read_pair('second', payload)
    snapshot = deepcopy(original)
    first = deduplicate_results(original)
    assert original == snapshot
    assert first[1].tool_results[0].content == payload
    assert 'first' in first[3].tool_results[0].content
    assert len(first[3].tool_results[0].content.encode()) < 512
    later = deduplicate_results(original + read_pair('third', payload))
    assert later[:4] == first
    # Rebuild after the first call is compacted away: the retained duplicate
    # must become complete evidence, not reference an absent call ID.
    kept = original[2:]
    assert deduplicate_results(kept)[1].tool_results[0].content == payload


@pytest.mark.parametrize('change', ['arguments', 'content', 'tool', 'error', 'image', 'duplicate_id', 'small'])
def test_distinct_or_unsafe_results_are_never_deduplicated(change):
    payload = 'x' * 10000
    first = read_pair('first', payload)
    second = read_pair('second', payload)
    if change == 'arguments':
        second[0].tool_uses[0].input['path'] = 'other.txt'
    elif change == 'content':
        second[1].tool_results[0].content += 'changed'
    elif change == 'tool':
        first[0].tool_uses[0].name = second[0].tool_uses[0].name = 'run'
    elif change == 'error':
        second[1].tool_results[0].is_error = True
    elif change == 'image':
        second[1].tool_results[0].image = ImageBlock('image/png', 'image-data')
    elif change == 'duplicate_id':
        second = read_pair('first', payload)
    else:
        first = read_pair('first', 'short')
        second = read_pair('second', 'short')
    original = first + second
    assert deduplicate_results(original) == original


def test_spill_and_compaction_inputs_keep_full_duplicates(tmp_path):
    runtime = new_session_runtime(tmp_path)
    original = read_pair('a', 'x' * 10000) + read_pair('b', 'x' * 10000)
    prepared, count = offload_and_snip(original, runtime)
    assert count == 0 and prepared == original
    assert deduplicate_results(prepared) != original
    # Only a model request may get references; the compactor's source stays full.
    assert prepared == original
    assert offload_and_snip(original[2:], runtime)[0] == original[2:]


def test_agent_only_projects_duplicate_reads_in_sent_requests(tmp_path):
    payload = ('important line with enough source details to exceed the duplicate threshold\n') * 180
    (tmp_path/'data.txt').write_text(payload)

    class Provider:
        name = model = 'test'
        context_window = 200000

        def __init__(self):
            self.requests = []

        async def stream(self, request):
            self.requests.append(deepcopy(request))
            if len(self.requests) <= 2:
                yield ToolCallComplete(str(len(self.requests)), 'read', {'path': 'data.txt'})
                yield StreamEnd(stop_reason='tool_calls')
            else:
                yield TextDelta('done')
                yield StreamEnd()

    provider = Provider()
    conv = Conversation()
    conv.add_user('Check file')
    async def run():
        return [event async for event in Agent(provider, new_default_registry(tmp_path), 'system', cwd=tmp_path).run(conv)]
    events = asyncio.run(run())
    assert not any(event.err for event in events)
    sent = [r.content for m in provider.requests[-1].messages for r in m.tool_results]
    saved = [r.content for m in conv.history for r in m.tool_results]
    # 第二次读取命中会话级缓存（ReadFile._reads）：历史里只留一条 already_read
    # 回执，不再存第二份全文，请求里也不会重复带上万字符的同一段内容。
    assert len(saved[0]) > 10000 and 'already_read' in saved[1]
    assert sent[0] == saved[0] and sent[1] == saved[1]
    assert all(request.managed_retries for request in provider.requests)


@pytest.mark.parametrize('protocol', ['openai', 'openai-compat', 'anthropic'])
# 一次请求 + agent.STREAM_MAX_RETRIES（5）次自动重试 = 6 个 HTTP 尝试；
# 配置 max_retries=1 时 SDK 自己再翻一倍。
@pytest.mark.parametrize('configured_retries,expected', [(None, 6), (0, 6), (1, 12)])
def test_agent_retry_budget_matches_real_http_attempts(tmp_path, monkeypatch, protocol, configured_retries, expected):
    import openai
    import anthropic
    import codepulse.llm.openai_provider as responses
    import codepulse.llm.openai_compat_provider as compat
    import codepulse.llm.anthropic_provider as messages

    requests = []
    http = sdk_http_module(anthropic if protocol == 'anthropic' else openai)
    def reject(request):
        requests.append(request)
        body = json.loads(request.content)
        assert 'managed_retries' not in body
        return http.Response(503, json={'error': {'type': 'api_error', 'message': 'temporary'}})

    async def no_wait(*args, **kwargs):
        pass
    monkeypatch.setattr(asyncio, 'sleep', no_wait)

    async def run():
        transport = http.AsyncClient(transport=http.MockTransport(reject))
        sdk = anthropic.AsyncAnthropic if protocol == 'anthropic' else openai.AsyncOpenAI
        module = {'openai': responses, 'openai-compat': compat, 'anthropic': messages}[protocol]
        monkeypatch.setattr(module, 'AsyncAnthropic' if protocol == 'anthropic' else 'AsyncOpenAI',
                            lambda **kwargs: sdk(http_client=transport, **kwargs))
        provider = new_provider(ProviderConfig('test', protocol, 'test-key', 'test-model',
                                              base_url='https://example.test/v1', max_retries=configured_retries,
                                              context_window=200000))
        original_client = provider._client
        conv = Conversation()
        conv.add_user('Hello')
        try:
            events = [event async for event in Agent(provider, new_default_registry(tmp_path), 'system', cwd=tmp_path).run(conv)]
            assert any(event.err for event in events)
            assert provider._client is original_client
            assert not transport.is_closed
        finally:
            await original_client.close()
    asyncio.run(run())
    assert len(requests) == expected


@pytest.mark.parametrize('protocol', ['openai', 'openai-compat', 'anthropic'])
def test_direct_sdk_streams_retain_default_retry_policy(monkeypatch, protocol):
    import openai
    import anthropic
    import codepulse.llm.openai_provider as responses
    import codepulse.llm.openai_compat_provider as compat
    import codepulse.llm.anthropic_provider as messages
    from codepulse.llm.errors import NetworkError

    attempts = []
    http = sdk_http_module(anthropic if protocol == 'anthropic' else openai)
    def reject(request):
        attempts.append(request)
        return http.Response(503, json={'error': {'type': 'api_error', 'message': 'temporary'}})
    async def no_wait(*args, **kwargs):
        pass
    monkeypatch.setattr(asyncio, 'sleep', no_wait)
    async def run():
        transport = http.AsyncClient(transport=http.MockTransport(reject))
        sdk = anthropic.AsyncAnthropic if protocol == 'anthropic' else openai.AsyncOpenAI
        module = {'openai': responses, 'openai-compat': compat, 'anthropic': messages}[protocol]
        monkeypatch.setattr(module, 'AsyncAnthropic' if protocol == 'anthropic' else 'AsyncOpenAI',
                            lambda **kwargs: sdk(http_client=transport, **kwargs))
        provider = new_provider(ProviderConfig('test', protocol, 'test-key', 'test-model', base_url='https://example.test/v1'))
        try:
            with pytest.raises(NetworkError):
                [event async for event in provider.stream(Request(messages=[Message('user', 'hi')]))]
        finally:
            await provider._client.close()
    asyncio.run(run())
    assert len(attempts) == 3


def test_token_report_separates_cache_and_reasoning_without_double_counting():
    analyze = runpy.run_path(str(Path(__file__).resolve().parents[1]/'scripts/analyze_requests.py'))['analyze']
    report = analyze([
        {'event': 'response', 'usage_available': True, 'cache_read_available': True,
         'input_tokens': 100, 'input_includes_cache': True, 'cache_read': 80,
         'output_tokens': 50, 'reasoning_tokens': 30, 'reasoning_tokens_available': True},
        {'event': 'response', 'usage_available': True, 'cache_read_available': True,
         'input_tokens': 10, 'cache_read': 80, 'cache_write': 10, 'output_tokens': 20},
        {'event': 'response', 'usage_available': True, 'input_tokens': 300, 'output_tokens': 60},
        {'event': 'response', 'usage_available': False},
    ])
    assert report['cache_hit_fraction'] == .8
    assert report['tokens'] == {
        'measured_requests': 3, 'input_tokens': 500, 'output_tokens': 130,
        'cache_measured_requests': 2, 'cache_read_tokens': 160, 'cache_write_tokens': 10,
        'fresh_input_tokens': 30, 'reasoning_measured_requests': 1,
        'reasoning_tokens': 30, 'non_reasoning_output_tokens': 20,
    }


@pytest.mark.parametrize('protocol', ['openai', 'openai-compat'])
@pytest.mark.parametrize('reasoning', [None, 0, 37])
def test_provider_reports_reasoning_subset_and_missing_statistics(monkeypatch, protocol, reasoning):
    from test_provider_tools import FakeStream
    import codepulse.llm.openai_provider as responses
    import codepulse.llm.openai_compat_provider as compat

    output_details = SimpleNamespace(reasoning_tokens=reasoning) if reasoning is not None else None
    if protocol == 'openai':
        usage = SimpleNamespace(input_tokens=100, output_tokens=50,
                                input_tokens_details=SimpleNamespace(cached_tokens=80),
                                output_tokens_details=output_details)
        events = [SimpleNamespace(type='response.completed', response=SimpleNamespace(usage=usage, output=[]))]
        class Endpoint:
            async def create(self, **kwargs):
                return FakeStream(events)
        client = SimpleNamespace(responses=Endpoint())
        monkeypatch.setattr(responses, 'AsyncOpenAI', lambda **kwargs: client)
    else:
        usage = SimpleNamespace(prompt_tokens=100, completion_tokens=50,
                                prompt_tokens_details=SimpleNamespace(cached_tokens=80),
                                completion_tokens_details=output_details)
        events = [SimpleNamespace(choices=[], usage=usage), SimpleNamespace(usage=None, choices=[SimpleNamespace(
            finish_reason='stop', delta=SimpleNamespace(content='ok', tool_calls=[]))])]
        class Endpoint:
            async def create(self, **kwargs):
                return FakeStream(events)
        client = SimpleNamespace(chat=SimpleNamespace(completions=Endpoint()))
        monkeypatch.setattr(compat, 'AsyncOpenAI', lambda **kwargs: client)
    provider = new_provider(ProviderConfig('test', protocol, 'key', 'test-model'))
    async def run():
        return [event async for event in provider.stream(Request(messages=[Message('user', 'hello')]))]
    result = asyncio.run(run())[-1]
    assert result.output_tokens == 50 and result.input_tokens == 100 and result.cache_read == 80
    assert result.reasoning_tokens == (reasoning or 0)
    assert result.reasoning_tokens_available == (reasoning is not None)


def test_summary_owns_retries_and_agent_persists_reasoning_measurements(tmp_path):
    class Provider:
        name = model = 'test'
        context_window = 200000

        def __init__(self):
            self.requests = []

        async def stream(self, request):
            self.requests.append(deepcopy(request))
            yield TextDelta('Summary or answer')
            yield StreamEnd(input_tokens=100, output_tokens=50, usage_available=True,
                            input_includes_cache=True, cache_read=80, cache_read_available=True,
                            reasoning_tokens=30, reasoning_tokens_available=True)

    provider = Provider()
    runtime = new_session_runtime(tmp_path)
    manager = ContextManager(provider, runtime)
    async def run():
        await manager._summary_once('History to summarize')
        conv = Conversation()
        conv.add_user('Hello')
        events = [event async for event in Agent(provider, new_default_registry(tmp_path), 'system', cwd=tmp_path,
                                                context_runtime=runtime).run(conv)]
        assert not any(event.err for event in events)
    asyncio.run(run())
    assert all(request.managed_retries for request in provider.requests)
    records = [json.loads(line) for line in (runtime.session_dir/'requests.jsonl').read_text().splitlines()]
    response = next(item for item in records if item['event'] == 'response')
    assert response['reasoning_tokens'] == 30 and response['reasoning_tokens_available']


def test_compaction_keeps_duplicate_evidence_after_its_original_is_summarized(tmp_path):
    payload = 'source evidence\n' * 1400
    history = ([Message('user', 'old discussion ' * 8000)] + read_pair('old-read', payload)
               + [Message('assistant', 'old conclusion'), Message('user', 'Read again')]
               + read_pair('recent-read', payload)
               + [Message('assistant', 'recent context ' * 1400), Message('user', 'Continue')])
    assert '[重复工具结果]' in deduplicate_results(history)[6].tool_results[0].content

    class Provider:
        name = model = 'test'
        context_window = 200000

        async def stream(self, request):
            assert '[重复工具结果]' not in request.messages[0].content
            yield TextDelta('Summary of earlier work')
            yield StreamEnd()

    runtime = new_session_runtime(tmp_path)
    manager = ContextManager(Provider(), runtime)
    conv = Conversation.from_messages(history)
    prepared, _ = manager.prepare_messages(conv)
    assert asyncio.run(manager.acompact(conv, [], messages=prepared))
    results = [r for m in deduplicate_results(conv.messages()) for r in m.tool_results]
    assert [r.tool_use_id for r in results] == ['recent-read']
    assert results[0].content == payload
    archive = next((runtime.session_dir/'compactions').glob('*.json'))
    saved = json.loads(archive.read_text(encoding='utf-8'))
    assert [m['tool_results'][0]['content'] for m in saved if m['tool_results']] == [payload, payload]


@pytest.mark.parametrize('timeout,retries', [(42., None), (None, 5), (42., 5), (42., 0)])
def test_desktop_preserves_explicit_transport_settings(timeout, retries):
    from codepulse.desktop.shell.desktop_runtime import DesktopProvider
    cfg = ProviderConfig('test', 'openai', 'test-key', 'test-model', timeout=timeout, max_retries=retries)
    provider = new_provider(cfg)
    original_transport = provider._client._client
    wrapped = DesktopProvider(provider, cfg)
    try:
        assert provider._client.max_retries == (retries if retries is not None else 0)
        assert provider._client.timeout == (timeout if timeout is not None else 600.)
        assert provider._client._client is original_transport
    finally:
        asyncio.run(wrapped.close())


@pytest.mark.parametrize('has_thinking,has_reasoning_item,expected_anchor', [
    (False, False, 45052),
    (True, False, 79991),
    (False, True, 79991),
])
def test_context_anchor_omits_unreturned_reasoning_tokens(has_thinking, has_reasoning_item, expected_anchor):
    from codepulse.agent.runner_helpers import record_turn_usage
    from codepulse.agent.types import _Response
    from codepulse.llm import ThinkingBlock

    conv = Conversation()
    conv.add_user('hello')
    conv.add_assistant('', thinking_blocks=[ThinkingBlock('t')] if has_thinking else [])
    end = StreamEnd(
        input_tokens=44963,
        output_tokens=35028,
        input_includes_cache=True,
        usage_available=True,
        reasoning_tokens=34939,
        reasoning_tokens_available=True,
        response_items=[{'type': 'reasoning', 'encrypted_content': 'opaque'}] if has_reasoning_item else [],
    )
    req = Request(messages=[conv.history[0]], tools=[{'name': 'read', 'description': 'r', 'input_schema': {}}])
    resp = _Response(end=end, thinking=[ThinkingBlock('t')] if has_thinking else [], usage_request=req)
    record_turn_usage(conv, resp, req, model='deepseek-v4.1-flash', provider='api.megaseek.dev', window_tokens=1_000_000)
    assert conv.usage_anchor().input_tokens == expected_anchor
