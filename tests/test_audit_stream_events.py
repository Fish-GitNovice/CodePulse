"""Offline provider events for the audit's stream ordering and usage cases."""
import asyncio
from types import SimpleNamespace as NS

import pytest

from codepulse.config import ProviderConfig
from codepulse.llm import Message, Request, StreamEnd, ThinkingComplete, ToolCallComplete
from codepulse.llm.anthropic_provider import AnthropicProvider
from codepulse.llm.errors import stream_failure_kind, UpstreamError
from codepulse.llm.openai_compat_provider import OpenAICompatProvider
from codepulse.session_telemetry import SessionTelemetry


class Stream:
    def __init__(self, *items):
        self.items = items

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        pass

    async def __aiter__(self):
        for item in self.items:
            yield item


def collect(provider):
    async def read():
        request = Request(messages=[Message("user", "demo")])
        return [event async for event in provider.stream(request)]
    return asyncio.run(read())


def anthropic(monkeypatch, *events):
    client = NS(messages=NS(stream=lambda **_: Stream(*events)))
    monkeypatch.setattr("codepulse.llm.anthropic_provider.AsyncAnthropic", lambda **_: client)
    return AnthropicProvider(ProviderConfig("offline", "anthropic", "local", "demo"))


def start(index, kind, **fields):
    return NS(type="content_block_start", index=index, content_block=NS(type=kind, **fields))


def delta(index, kind, **fields):
    return NS(type="content_block_delta", index=index, delta=NS(type=kind, **fields))


def stop(index):
    return NS(type="content_block_stop", index=index)


def test_interleaved_blocks_have_independent_json_and_signature_buffers(monkeypatch):
    provider = anthropic(monkeypatch,
        NS(type="message_start", message=None),
        start(0, "thinking"), start(1, "tool_use", id="a", name="read"),
        delta(1, "input_json_delta", partial_json='{"path":'),
        start(2, "tool_use", id="b", name="search"),
        delta(0, "thinking_delta", thinking="example"),
        delta(2, "input_json_delta", partial_json='{"query":"text"}'),
        delta(0, "signature_delta", signature="sig"),
        stop(2), stop(0),
        delta(1, "input_json_delta", partial_json='"a.txt"}'), stop(1),
        NS(type="message_delta", delta=NS(stop_reason="tool_use"),
           usage=NS(input_tokens=50, cache_creation_input_tokens=4, cache_read_input_tokens=30, output_tokens=8)),
        NS(type="message_stop"))
    events = collect(provider)
    calls = {item.tool_id: item.arguments for item in events if isinstance(item, ToolCallComplete)}
    assert calls == {"a": {"path": "a.txt"}, "b": {"query": "text"}}
    assert [item for item in events if isinstance(item, ThinkingComplete)] == [ThinkingComplete("example", "sig")]
    end = events[-1]
    assert isinstance(end, StreamEnd) and end.usage_available and end.cache_read_available
    assert (end.input_tokens, end.output_tokens, end.cache_write, end.cache_read) == (50, 8, 4, 30)


def test_incomplete_tool_block_is_never_reported_as_success(monkeypatch):
    provider = anthropic(monkeypatch, start(0, "tool_use", name="read", id="t"), NS(type="message_stop"))
    with pytest.raises(UpstreamError):
        collect(provider)


def test_compat_missing_and_zero_usage_do_not_reset_totals(monkeypatch):
    async def create(**kwargs):
        return Stream(
            NS(choices=[NS(delta=None, finish_reason="stop")], usage=NS(
                prompt_tokens=40, completion_tokens=12, completion_tokens_details=NS(reasoning_tokens=6),
                prompt_tokens_details=NS(cached_tokens=25, cache_write_tokens=2))),
            NS(choices=[], usage=NS(prompt_tokens=0, completion_tokens=0)),
        )
    client = NS(chat=NS(completions=NS(create=create)))
    monkeypatch.setattr("codepulse.llm.openai_compat_provider.AsyncOpenAI", lambda **_: client)
    end = collect(OpenAICompatProvider(ProviderConfig("offline", "openai-compat", "local", "demo")))[-1]
    assert end.cache_read_available and end.reasoning_tokens_available
    assert (end.input_tokens, end.output_tokens, end.reasoning_tokens, end.cache_read, end.cache_write) == (40, 12, 6, 25, 2)


@pytest.mark.parametrize("message,kind", [
    ("bad parameter named internal_timeout", ""), ("request ID 42951", ""),
    ("parameter timeout must be positive", ""), ("internal-only resource", ""),
    ("the field contains 502 tokens", ""), ("HTTP 500", "upstream"),
    ("status code: 503", "upstream"), ("internal server error", "upstream"),
    ("rate_limit_exceeded", "rate_limit"), ("429 Too Many Requests", "rate_limit"),
])
def test_stream_error_classification(message, kind):
    assert stream_failure_kind(RuntimeError(message)) == kind


def test_status_takes_precedence_over_free_text():
    assert stream_failure_kind(NS(status_code=400, body={"message": "rate limit settings invalid"})) == ""
    assert stream_failure_kind(NS(body={"error": {"code": "internal_server_error"}})) == "upstream"


def test_cache_writes_are_not_hits_in_steps_aggregates_or_legacy_snapshots():
    data = SessionTelemetry()
    data.finish_step(input_tokens=30, cache_read=20, cache_write=50)
    assert data.steps[-1].cache_hit_rate == pytest.approx(0.2)
    data.finish_step(input_tokens=100, input_includes_cache=True, cache_write=80, cache_read=0)
    assert data.clone().snapshot().cache_hit_rate == pytest.approx(0.1)
    restored = SessionTelemetry()
    restored.seed_legacy_usage((100, 0, 20, 50))
    assert restored.snapshot().cache_hit_rate == pytest.approx(0.2)
