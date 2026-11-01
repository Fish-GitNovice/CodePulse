"""Reasoning selections reach protocol requests and preserve stored config."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest

from codepulse.config import ProviderConfig
from codepulse.conversation import Conversation
from codepulse.llm import ThinkingBlock, ThinkingComplete, ThinkingDelta, ToolCallComplete, ToolUseBlock, new_provider
from codepulse.preferences import Preferences, load_preferences, save_preferences
from codepulse.reasoning import effective_reasoning_level, reasoning_label, reasoning_options, with_reasoning_level
from test_provider_tools import FakeResponses, FakeStream


@pytest.mark.parametrize("protocol,model,key,expected", [
    ("openai-compat", "deepseek-v4-pro", "reasoning_effort", "max"),
    ("openai", "deepseek-v4-pro", "reasoning", {"effort": "max"}),
    ("openai", "gpt-5.6-sol", "reasoning", {"effort": "xhigh"}),
    ("openai", "gpt-6-astra", "reasoning", {"effort": "max"}),
    ("openai", "gpt-6.1-sol", "reasoning", {"effort": "max"}),
    ("openai-compat", "gpt-5.1", "reasoning_effort", "high"),
    ("anthropic", "claude-opus-4-6", "output_config", {"effort": "max"}),
    ("anthropic", "anthropic/claude-opus-4.6", "output_config", {"effort": "max"}),
    ("anthropic", "claude-opus-4-7", "output_config", {"effort": "xhigh"}),
    ("anthropic", "claude-sonnet-4-8", "output_config", {"effort": "max"}),
])
def test_selected_effort_is_sent_in_the_actual_sdk_request(protocol, model, key, expected):
    config = ProviderConfig("offline", protocol, "offline-key", model, temperature=.7)
    effective = with_reasoning_level(config, "max")
    provider = new_provider(effective)
    if protocol == "openai":
        events = [SimpleNamespace(type="response.completed",
                                  response=SimpleNamespace(usage=None, output=[]))]
    elif protocol == "openai-compat":
        events = [SimpleNamespace(usage=None, choices=[SimpleNamespace(
            delta=SimpleNamespace(content=None, tool_calls=[]), finish_reason="stop")])]
    else:
        events = [SimpleNamespace(type="message_stop")]
    client = FakeResponses(FakeStream(events))
    if protocol == "openai":
        provider._client = SimpleNamespace(responses=client)
    elif protocol == "openai-compat":
        provider._client = SimpleNamespace(chat=SimpleNamespace(completions=client))
    else:
        def stream(**kwargs):
            client.kwargs = kwargs
            return FakeStream(events)
        provider._client = SimpleNamespace(messages=SimpleNamespace(stream=stream))
    conversation = Conversation()
    conversation.add_user("offline transport check")
    async def collect():
        return [event async for event in provider.stream(conversation)]
    asyncio.run(collect())
    actual = client.kwargs[key]
    if isinstance(expected, dict):
        assert all(actual[item] == value for item, value in expected.items())
    else:
        assert actual == expected
    if protocol == 'anthropic':
        assert client.kwargs['thinking'] == {'type': 'adaptive'}
    assert "temperature" not in client.kwargs
    assert config.params == {} and not config.thinking


def test_effort_merge_preserves_custom_params_and_never_mutates_nested_config():
    params = {"extra_body": {"vendor_flag": True, "thinking": {"type": "disabled"}},
              "reasoning_effort": "low"}
    original = deepcopy(params)
    cfg = ProviderConfig("offline", "openai-compat", "key", "deepseek-v4-pro", params=params)
    effective = with_reasoning_level(cfg, "max")
    assert cfg.params == original
    assert effective.params["extra_body"] == {"vendor_flag": True, "thinking": {"type": "enabled"}}
    assert effective.params["reasoning_effort"] == "max"


def test_default_and_unsupported_models_preserve_existing_reasoning_configuration():
    cfg = ProviderConfig("offline", "openai", "key", "gpt-5.5",
                         params={"reasoning": {"effort": "low", "summary": "auto"}})
    assert effective_reasoning_level(cfg) == "low"
    assert with_reasoning_level(cfg) is cfg
    unknown = ProviderConfig("offline", "openai-compat", "key", "custom-model")
    assert reasoning_options(unknown) == ()
    assert with_reasoning_level(unknown, "max") is unknown


@pytest.mark.parametrize("model,level,expected", [
    ("qwen3.6-flash", "max", "Max"),
    ("qwen3.6-flash", "low", "Low"),
    ("deepseek-v4-pro", "high", "High"),
    ("gpt-5.1", "max", "High"),      # 只有 low/high 的型号：max 落到最高档，标签说 high
    ("gpt-4o", "max", ""),           # 没有档位控制：不声明，让模型说无法确认
])
def test_reasoning_label_reports_the_effective_level_without_inventing_one(model, level, expected):
    config = ProviderConfig("offline", "openai-compat", "key", model, provider="dashscope")
    assert reasoning_label(with_reasoning_level(config, level)) == expected


def test_reasoning_label_is_empty_when_thinking_is_off():
    config = ProviderConfig("offline", "openai-compat", "key", "qwen3.6-flash", provider="dashscope")
    assert reasoning_label(with_reasoning_level(config, "max")) == "Max"
    assert reasoning_label(with_reasoning_level(ProviderConfig("offline", "openai-compat", "key", "qwen3.6-flash",
                                                              provider="dashscope", thinking=False), "max")) == ""


def test_provider_exposes_the_reasoning_label_used_by_the_environment_block():
    config = ProviderConfig("offline", "openai-compat", "key", "qwen3.6-flash", provider="dashscope")
    assert new_provider(config).reasoning_label == ""
    assert new_provider(with_reasoning_level(config, "max")).reasoning_label == "Max"


def test_reasoning_preferences_round_trip_separately_from_legacy_verbosity(tmp_path):
    path = tmp_path / "settings.yaml"
    save_preferences(path, Preferences(reasoning_level="max", capability_mode="fast"))
    restored = load_preferences(path, 1)
    assert restored.reasoning_level == "max"
    assert restored.capability_mode == "fast"
    path.write_text("reasoning_level: invalid\n", encoding="utf-8")
    assert load_preferences(path, 1).reasoning_level == ""


def test_deepseek_tool_continuation_replays_the_complete_reasoning_content():
    config = ProviderConfig("offline", "openai-compat", "key", "deepseek-v4-pro")
    provider = new_provider(with_reasoning_level(config, "max"))
    call = SimpleNamespace(index=0, id="call-read", function=SimpleNamespace(
        name="read", arguments='{"path":"note.txt"}'))
    chunk = SimpleNamespace(usage=None, choices=[SimpleNamespace(delta=SimpleNamespace(
        content=None, reasoning_content="Read the file first.", tool_calls=[call]), finish_reason="tool_calls")])
    client = FakeResponses(FakeStream([chunk]))
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=client))
    conversation = Conversation()
    conversation.add_user("read the note")
    tools = [{"name": "read", "description": "read a file", "input_schema": {"type": "object"}}]
    async def collect():
        return [event async for event in provider.stream(conversation, tools=tools)]
    events = asyncio.run(collect())
    assert any(isinstance(event, ThinkingDelta) for event in events)
    thought = next(event for event in events if isinstance(event, ThinkingComplete))
    tool = next(event for event in events if isinstance(event, ToolCallComplete))
    conversation.add_assistant("", thinking_blocks=[ThinkingBlock(thought.thinking)],
                               tool_uses=[ToolUseBlock(tool.tool_id, tool.tool_name, tool.arguments)])
    conversation.add_tool_result(tool.tool_id, "note content")
    client.stream = FakeStream([SimpleNamespace(usage=None, choices=[SimpleNamespace(delta=SimpleNamespace(
        content="Done", tool_calls=[]), finish_reason="stop")])])
    asyncio.run(collect())
    assistant = next(message for message in client.kwargs["messages"] if message["role"] == "assistant")
    assert assistant["reasoning_content"] == "Read the file first."
    assert assistant["tool_calls"][0]["id"] == "call-read"


def test_explicit_disabled_reasoning_is_not_displayed_as_the_deepseek_default():
    config = ProviderConfig("offline", "openai-compat", "key", "deepseek-v4-pro",
                            params={"extra_body": {"thinking": {"type": "disabled"}}})
    assert effective_reasoning_level(config) == ""


def test_selected_effort_wins_over_extra_body_without_forcing_response_summaries():
    cfg = ProviderConfig("offline", "openai", "key", "gpt-5.5", params={
        "extra_body": {"reasoning": {"effort": "low", "summary": "auto"}, "vendor": True}})
    changed = with_reasoning_level(cfg, "max")
    assert changed.params["reasoning"] == {"effort": "xhigh", "summary": "auto"}
    assert changed.params["extra_body"] == {"vendor": True}
    assert not changed.thinking
    assert cfg.params["extra_body"]["reasoning"]["effort"] == "low"


def test_switching_from_deepseek_to_claude_does_not_send_unsigned_thinking_blocks():
    from codepulse.llm import Message
    from codepulse.llm.serialization import build_anthropic_messages
    message = Message("assistant", "answer", thinking_blocks=[ThinkingBlock("previous provider reasoning")])
    assert build_anthropic_messages([message])[0]["content"] == [{"type": "text", "text": "answer"}]
    assert build_anthropic_messages([message], include_unsigned_thinking=True)[0]["content"][0]["type"] == "thinking"
