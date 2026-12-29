from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from codepulse.config import ProviderConfig
from codepulse.conversation import Conversation
from codepulse.llm import (StreamEnd, TextComplete, TextDelta, ThinkingComplete, ThinkingDelta,
                           ToolCallComplete, ToolCallStart)
from codepulse.llm.errors import LLMError
from codepulse.llm.openai_provider import OpenAIProvider


class FakeStream:
    def __init__(self, events):
        self.events = events

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def __aiter__(self):
        return self._events()

    async def _events(self):
        for event in self.events:
            yield event


class FakeResponses:
    def __init__(self, stream):
        self.stream = stream
        self.kwargs = None

    async def create(self, **kwargs):
        self.kwargs = kwargs
        return self.stream


def event(kind: str, **fields):
    return SimpleNamespace(type=kind, **fields)


def output_item(item_type: str, **fields):
    item = SimpleNamespace(type=item_type, **fields)
    item.model_dump = lambda **kwargs: {"type": item_type, **fields}
    return item


def provider_with(events):
    cfg = ProviderConfig("test", "openai", "test-key", "gpt-test")
    provider = OpenAIProvider(cfg)
    responses = FakeResponses(FakeStream(events))
    provider._client = SimpleNamespace(responses=responses)
    return provider, responses


def test_responses_tool_events_are_mapped_and_schema_is_sent():
    asyncio.run(_test_responses_tool_events_are_mapped_and_schema_is_sent())


async def _test_responses_tool_events_are_mapped_and_schema_is_sent():
    item = output_item(
        "function_call",
        id="item_1",
        call_id="call_1",
        name="read",
        arguments='{"path":"README.md"}',
    )
    response = SimpleNamespace(
        usage=SimpleNamespace(input_tokens=4, output_tokens=3),
        output=[item],
    )
    provider, client = provider_with([
        event("response.output_item.added", item=item),
        event("response.function_call_arguments.delta", delta='{"path":"README.md"}', item_id="item_1"),
        event("response.output_item.done", item=item),
        event("response.completed", response=response),
    ])

    conversation = Conversation()
    conversation.add_user("读取 README")
    events = [event async for event in provider.stream(conversation, tools=[{
        "name": "read", "description": "read", "input_schema": {"type": "object"}
    }])]

    assert isinstance(events[0], ToolCallStart)
    complete = next(item for item in events if isinstance(item, ToolCallComplete))
    assert complete.arguments == {"path": "README.md"}
    assert isinstance(events[-1], StreamEnd)
    assert events[-1].stop_reason == "tool_calls"
    assert client.kwargs["tools"][0]["type"] == "function"
    assert client.kwargs["tools"][0]["parameters"] == {"type": "object"}


def test_reasoning_summary_requested_and_mapped_when_thinking_on():
    async def check():
        response = SimpleNamespace(usage=None, output=[])
        cfg = ProviderConfig("test", "openai", "test-key", "gpt-test", thinking=True)
        provider = OpenAIProvider(cfg)
        responses = FakeResponses(FakeStream([
            event("response.reasoning_summary_text.delta", delta="先想一下"),
            event("response.output_text.delta", delta="答"),
            event("response.completed", response=response),
        ]))
        provider._client = SimpleNamespace(responses=responses)
        events = [item async for item in provider.stream(Conversation())]
        assert responses.kwargs["reasoning"] == {"summary": "auto"}
        assert any(isinstance(item, ThinkingDelta) and item.text == "先想一下" for item in events)

    asyncio.run(check())


def test_reasoning_summary_is_closed_with_a_thinking_block():
    """只发 delta 会让"思考过程"区永远停在流式态：收尾必须补 ThinkingComplete。"""
    async def check():
        response = SimpleNamespace(usage=None, output=[])
        cfg = ProviderConfig("test", "openai", "test-key", "gpt-test", thinking=True)
        provider = OpenAIProvider(cfg)
        provider._client = SimpleNamespace(responses=FakeResponses(FakeStream([
            event("response.reasoning_summary_text.delta", delta="先想"),
            event("response.reasoning_summary_text.delta", delta="一下"),
            event("response.output_text.delta", delta="答"),
            event("response.completed", response=response),
        ])))
        events = [item async for item in provider.stream(Conversation())]
        kinds = [type(item) for item in events]
        assert ThinkingComplete in kinds
        block = next(item for item in events if isinstance(item, ThinkingComplete))
        assert block.thinking == "先想一下"
        assert kinds.index(ThinkingComplete) < kinds.index(StreamEnd)

    asyncio.run(check())


def test_no_thinking_block_without_a_reasoning_summary():
    async def check():
        response = SimpleNamespace(usage=None, output=[])
        provider, _ = provider_with([
            event("response.output_text.delta", delta="答"),
            event("response.completed", response=response),
        ])
        events = [item async for item in provider.stream(Conversation())]
        assert not any(isinstance(item, ThinkingComplete) for item in events)

    asyncio.run(check())


def test_no_reasoning_param_when_thinking_off():
    async def check():
        response = SimpleNamespace(usage=None, output=[])
        provider, client = provider_with([event("response.completed", response=response)])
        [item async for item in provider.stream(Conversation())]
        assert "reasoning" not in client.kwargs

    asyncio.run(check())


def test_summary_does_not_overwrite_explicit_reasoning_effort():
    async def check():
        response = SimpleNamespace(usage=None, output=[], id='response-a', model='reported-model')
        cfg = ProviderConfig('test', 'openai', 'test-key', 'gpt-test', thinking=True,
                             params={'reasoning': {'effort': 'high'}})
        provider = OpenAIProvider(cfg)
        responses = FakeResponses(FakeStream([event('response.completed', response=response)]))
        provider._client = SimpleNamespace(responses=responses)
        events = [item async for item in provider.stream(Conversation())]
        assert responses.kwargs['reasoning'] == {'effort': 'high', 'summary': 'auto'}
        assert cfg.params == {'reasoning': {'effort': 'high'}}
        assert events[-1].response_model == 'reported-model' and events[-1].response_id == 'response-a'
    asyncio.run(check())


def test_responses_stream_without_completed_is_rejected():
    asyncio.run(_test_responses_stream_without_completed_is_rejected())


def test_responses_context_length_error_is_classified_for_emergency_compaction():
    from codepulse.llm.errors import PromptTooLongError
    async def run():
        response = SimpleNamespace(error={"code": "context_length_exceeded", "message": "request rejected"})
        provider, _ = provider_with([event("response.failed", response=response)])
        with pytest.raises(PromptTooLongError):
            [item async for item in provider.stream(Conversation())]
    asyncio.run(run())


async def _test_responses_stream_without_completed_is_rejected():
    provider, _ = provider_with([event("response.output_text.delta", delta="partial")])
    with pytest.raises(LLMError, match="response.completed"):
        [event async for event in provider.stream(Conversation())]


def test_responses_completed_does_not_wait_for_connection_eof():
    async def check():
        class HeldOpenStream(FakeStream):
            closed = False

            async def _events(self):
                async for item in super()._events():
                    yield item
                await asyncio.Event().wait()

            async def __aexit__(self, exc_type, exc, tb):
                self.closed = True
                return False

        response = SimpleNamespace(usage=None, output=[])
        stream = HeldOpenStream([
            event("response.output_text.delta", delta="hello"),
            event("response.completed", response=response),
        ])
        provider, _ = provider_with([])
        provider._client = SimpleNamespace(responses=FakeResponses(stream))

        async def consume():
            return [item async for item in provider.stream(Conversation())]

        events = await asyncio.wait_for(consume(), timeout=1)
        assert isinstance(events[-1], StreamEnd)
        assert stream.closed

    asyncio.run(check())


def test_text_done_is_reported_before_final_response_confirmation():
    async def check():
        provider, _ = provider_with([
            event('response.output_text.delta', delta='你好'),
            event('response.output_text.done', text='你好'),
            event('response.completed', response=SimpleNamespace(usage=None, output=[])),
        ])
        stream = provider.stream(Conversation())
        assert isinstance(await anext(stream), TextDelta)
        assert isinstance(await anext(stream), TextComplete)
        assert isinstance(await anext(stream), StreamEnd)
        await stream.aclose()
    asyncio.run(check())


def test_text_done_without_terminal_response_is_still_a_failure():
    async def check():
        provider, _ = provider_with([
            event('response.output_text.delta', delta='看起来完整的文字'),
            event('response.output_text.done', text='看起来完整的文字'),
        ])
        with pytest.raises(LLMError, match='response.completed'):
            [item async for item in provider.stream(Conversation())]
    asyncio.run(check())


def test_responses_deferred_call_id_does_not_orphan_tool_start():
    async def check():
        added_item = output_item("function_call", id="fc_1", call_id=None, name="read", arguments="")
        done_item = output_item("function_call", id="fc_1", call_id="call_real", name="read", arguments='{"path":"a.py"}')
        response = SimpleNamespace(usage=SimpleNamespace(input_tokens=2, output_tokens=2), output=[done_item])
        provider, _ = provider_with([
            event("response.output_item.added", item=added_item),
            event("response.output_item.done", item=done_item),
            event("response.completed", response=response),
        ])
        events = [item async for item in provider.stream(Conversation())]
        starts = [item for item in events if isinstance(item, ToolCallStart)]
        completes = [item for item in events if isinstance(item, ToolCallComplete)]
        assert [s.tool_id for s in starts] == ["call_real"]
        assert [c.tool_id for c in completes] == ["call_real"]
    asyncio.run(check())

