"""Regression coverage for context accounting at the request and persistence boundaries."""

import asyncio
from copy import deepcopy
from dataclasses import replace
import json

import pytest

from codepulse import sessions
from codepulse.agent import Agent
from codepulse.agent.runner_helpers import record_turn_usage
from codepulse.agent.types import _Response
from codepulse.compact import ContextManager, new_session_runtime
from codepulse.compact import manager as compact
from codepulse.compact.layer1 import meter_history
from codepulse.compact.token import estimate_request, usage_categories
from codepulse.conversation import Conversation
from codepulse.llm import Message, Request, StreamEnd, System, TextDelta, ThinkingBlock, ToolResultBlock, ToolUseBlock
from codepulse.llm.errors import PromptTooLongError
from codepulse.llm.serialization import build_chat_completion_messages
from codepulse.llm.validator import canonical_deepseek_slug, resolve_context_window_info
from codepulse.tool import new_default_registry


class Offline:
    name = "offline"
    model = "deepseek-v4.1-flash-1214"
    chat_reasoning = True
    context_window = 100_000
    _max_output_tokens = 4096

    def __init__(self, *, emergency=False):
        self.requests = []
        self.emergency = emergency

    async def stream(self, request):
        self.requests.append(deepcopy(request))
        if self.emergency and len(self.requests) == 1:
            raise PromptTooLongError("oversized")
        yield TextDelta("done" if request.tools else "<summary>Previous work completed.</summary>")
        yield StreamEnd(input_tokens=12000, output_tokens=100)


def run_agent(tmp_path, provider, conv, runtime):
    async def run():
        agent = Agent(provider, new_default_registry(tmp_path), cwd=tmp_path, context_runtime=runtime)
        return [event async for event in agent.run(conv)]
    return asyncio.run(run())


@pytest.mark.parametrize("emergency", [False, True])
def test_first_request_after_compaction_reuses_spill(tmp_path, monkeypatch, emergency):
    monkeypatch.setattr(compact, "_AUTO_COMPACT_ENABLED", not emergency)
    provider = Offline(emergency=emergency)
    runtime = new_session_runtime(tmp_path)
    history = [m for _ in range(3) for m in (Message("user", "old"), Message("assistant", "old" * 26000))]
    original = "b" * 350_000
    conv = Conversation(history + [
        Message("user", "read file"), Message("assistant", "", tool_uses=[ToolUseBlock("a", "read", {})]),
        Message("user", "", tool_results=[ToolResultBlock("a", original)]),
        Message("assistant", "ok"), Message("user", "continue"),
    ])
    events = run_agent(tmp_path, provider, conv, runtime)
    assert not any(e.err for e in events)
    assert [e.compact.phase for e in events if e.compact] == ["before", "after"]
    assert conv.compactions == 1
    request = provider.requests[-1]
    assert request.tools and estimate_request(request, Conversation()) < provider.context_window
    result, = [b for msg in request.messages for b in msg.tool_results]
    assert "<persisted-output>" in result.content and len(result.content) < 10_000
    assert next(b for m in conv.history for b in m.tool_results).content == original
    assert (runtime.tool_results_dir / "a").read_text(encoding="utf-8") == original


def test_disabled_auto_cannot_be_bypassed_by_full_request(tmp_path, monkeypatch):
    monkeypatch.setattr(compact, "_AUTO_COMPACT_ENABLED", False)
    runtime = new_session_runtime(tmp_path)
    provider = Offline()
    conv = Conversation([Message("user", "x" * 8000) for _ in range(30)])
    events = run_agent(tmp_path, provider, conv, runtime)
    assert not any(e.err or e.compact for e in events)
    assert len(provider.requests) == 1
    manager = ContextManager(provider, runtime)
    assert not asyncio.run(manager.acompact(conv, [], reason="auto"))
    assert asyncio.run(manager.acompact(conv, [], reason="manual"))


def test_tool_mode_change_reprices_reasoning_and_does_not_mutate_messages():
    conv = Conversation([Message("user", "question"), Message("assistant", "answer",
                          thinking_blocks=[ThinkingBlock("a" * 700_000, "signature" * 5000)])])
    chat = Request(messages=conv.messages(), chat_reasoning=True, context_identity=("model", "p"))
    tools = replace(chat, tools=[{"name": "read"}])
    assert estimate_request(chat, conv) < 10
    assert 200_000 <= estimate_request(tools, conv) < 201_000
    for req in (chat, tools):
        wire = build_chat_completion_messages(req.messages, include_reasoning=req.replay_thinking)
        assert ("reasoning_content" in wire[-1]) == bool(req.tools)
    conv.update_usage(100, 10, messages=chat.messages, replay_thinking=False, model="model", provider="p")
    assert estimate_request(chat, conv) == 110
    assert estimate_request(tools, conv) >= 200_000
    conv.update_usage(210_000, messages=tools.messages, replay_thinking=True, model="model", provider="p")
    assert estimate_request(chat, conv) == 10_000  # retain the measured text correction
    assert estimate_request(replace(tools, context_identity=("different", "p")), conv) < 201_000
    conv.update_usage(170_000, messages=tools.messages, replay_thinking=True, model="model", provider="p")
    assert estimate_request(chat, conv) == conv._sum_units(chat.messages, replay_thinking=False)
    assert len(conv.history[-1].thinking_blocks[0].thinking) == 700_000


def test_tool_free_retry_uses_actual_usage_request_and_excludes_generated_reasoning():
    conv = Conversation([Message("user", "hello")])
    req = Request(messages=conv.messages(), tools=[{"name": "read"}], chat_reasoning=True)
    retry = replace(req, tools=[])
    conv.add_assistant("done", thinking_blocks=[ThinkingBlock("abc" * 2000)])
    response = _Response(end=StreamEnd(input_tokens=120, output_tokens=2002, reasoning_tokens=2000),
                         usage_request=retry)
    record_turn_usage(conv, response, req)
    assert conv.estimate_tokens() == 122
    assert estimate_request(replace(retry, messages=conv.messages()), conv) == 122
    assert estimate_request(replace(req, messages=conv.messages()), conv) > 1600


def test_skill_in_environment_does_not_reclassify_user_history():
    conv = Conversation([Message("user", "x" * 35_000)])
    req = Request(messages=conv.messages(), system=System(environment="env\n\nskill content"))
    categories = usage_categories(req, conv, skill_text="skill content")
    assert categories["history"] == 10_000
    assert 0 < categories["skill_block"] < 10
    assert sum(categories.values()) == estimate_request(req, conv)


def test_relay_without_reasoning_breakdown_keeps_visible_answer():
    conv = Conversation([Message("user", "hello")])
    req = Request(messages=conv.messages(), chat_reasoning=True)
    thoughts = [ThinkingBlock("a" * 70_000)]
    conv.add_assistant("x" * 35, thinking_blocks=thoughts)
    response = _Response(text="x" * 35, thinking=thoughts,
                         end=StreamEnd(input_tokens=100, output_tokens=19_000))
    record_turn_usage(conv, response, req)
    assert conv.estimate_tokens() == 110
    assert response.end.output_tokens == 19_000


def test_controller_save_preserves_calibration_across_restart(tmp_path):
    from codepulse.session.controller import SessionController

    controller = SessionController(tmp_path)
    controller.conversation.add_user("question")
    controller.conversation.add_assistant("done")
    controller.conversation.update_usage(10_000, 22, model=Offline.model, window_tokens=1_000_000)
    controller.save()
    session_id = controller.session_id
    controller.close()
    _, restored = sessions.load_session(str(tmp_path), session_id)
    assert restored.estimate_tokens() == 10_022
    assert restored.usage_anchor().window == 1_000_000


def test_alias_capabilities_respect_explicit_limits():
    from codepulse.llm.openai_compat_provider import OpenAICompatProvider

    alias = "raccoon/sn-deepseek-v4-1-flash-1214"
    provider = object.__new__(OpenAICompatProvider)
    provider._model = alias
    assert provider.chat_reasoning and provider.model == alias
    assert canonical_deepseek_slug(alias) == "deepseek-v4.1-flash-1214"
    assert resolve_context_window_info(None, alias).tokens == 1_000_000
    assert resolve_context_window_info(192_000, alias).tokens == 192_000
    assert resolve_context_window_info(None, "other/sn-deepseek-v4-1-flash-1214").source == "default"


def test_cold_meter_does_not_write_or_reinflate_large_tool_results(tmp_path):
    conv = Conversation([Message("user", "look up file"),
                         Message("assistant", "", tool_uses=[ToolUseBlock("file", "read", {})]),
                         Message("user", "", tool_results=[ToolResultBlock("file", "a" * 350_000)])])
    runtime = new_session_runtime(tmp_path)
    projection = meter_history(conv, runtime)
    assert projection is not None
    assert conv.estimate_tokens(projection) < 3000 < conv.estimate_tokens()
    assert not runtime.session_dir.exists()
    assert not runtime.replacements.seen_ids
    conv.update_usage(5200, messages=projection)
    assert conv.estimate_tokens() == conv.estimate_tokens(projection) == 5200
    conv.add_user("x" * 35)
    assert conv.estimate_tokens() == 5210


def test_session_anchor_roundtrip_and_stale_archive_invalidation(tmp_path):
    conv = Conversation([Message("user", "task"), Message("assistant", "done",
                        thinking_blocks=[ThinkingBlock("reasoning" * 12000)])])
    conv.update_usage(1420, 30, messages=conv.messages(), model=Offline.model, provider=Offline.name,
                      window_tokens=1_000_000, replay_thinking=False, request_overhead_tokens=500)
    sessions.save_session(str(tmp_path), "longchat", conv)
    _, restored = sessions.load_session(str(tmp_path), "longchat")
    assert restored.usage_anchor() == conv.usage_anchor()
    assert restored.estimate_tokens() == 1450
    assert restored.usage_anchor().breakdown[1] == 0
    path = sessions.get_session_file_path(tmp_path, "longchat")
    stats = path.with_name("usage.json")
    payload = json.loads(stats.read_text(encoding="utf-8"))
    payload["context_anchor"]["units"] = -1
    stats.write_text(json.dumps(payload), encoding="utf-8")
    assert sessions.load_session(str(tmp_path), "longchat")[1].usage_anchor().input_tokens is None
    payload["context_anchor"]["units"] = conv.usage_anchor().units
    stats.write_text(json.dumps(payload), encoding="utf-8")
    with sessions.Writer(tmp_path, "longchat") as writer:
        writer.append(Message("user", "new turn"))
    assert sessions.load_session(str(tmp_path), "longchat")[1].usage_anchor().input_tokens is None


def test_old_turn_reasoning_is_stripped_in_wire_and_estimate_sync(monkeypatch):
    monkeypatch.delenv("CODEPULSE_REPLAY_OLD_THINKING", raising=False)
    old_thought = "old " * 2_000  # 8,000 chars >= threshold
    cur_thought = "cur " * 500
    conv = Conversation([
        Message("user", "turn 1"),
        Message("assistant", "reply 1", thinking_blocks=[ThinkingBlock(old_thought)]),
        Message("user", "turn 2"),
        Message("assistant", "working", thinking_blocks=[ThinkingBlock(cur_thought)]),
    ])
    req = Request(messages=conv.messages(), tools=[{"name": "read"}], chat_reasoning=True)
    monkeypatch.setenv("CODEPULSE_HARNESS_PROFILE", "legacy")
    wire = build_chat_completion_messages(req.messages, include_reasoning=True, strip_old_reasoning=True)
    assert wire[1]["role"] == "assistant" and wire[1]["reasoning_content"] == ""
    assert wire[3]["role"] == "assistant" and wire[3]["reasoning_content"] == cur_thought
    # Underlying history is never mutated.
    assert conv.history[1].thinking_blocks[0].thinking == old_thought

    stripped_est = estimate_request(req, conv)
    monkeypatch.setenv("CODEPULSE_REPLAY_OLD_THINKING", "1")
    full_est = estimate_request(req, conv)
    wire_full = build_chat_completion_messages(req.messages, include_reasoning=True, strip_old_reasoning=True)
    assert wire_full[1]["reasoning_content"] == old_thought
    assert full_est - stripped_est > 1_500

    # Small completed-turn thinking (<4000 chars) stays intact to protect Turn-1 cache.
    monkeypatch.delenv("CODEPULSE_REPLAY_OLD_THINKING", raising=False)
    small_msgs = [
        Message("user", "hi"),
        Message("assistant", "hello", thinking_blocks=[ThinkingBlock("tiny")]),
        Message("user", "next"),
    ]
    wire_small = build_chat_completion_messages(small_msgs, include_reasoning=True, strip_old_reasoning=True)
    assert wire_small[1]["reasoning_content"] == "tiny"

    # A team_notification message must not falsely strip active-turn reasoning.
    team_msgs = [
        Message("user", "start"),
        Message("assistant", "thinking", thinking_blocks=[ThinkingBlock(old_thought)]),
        Message("user", "", turn_status="team_notification", attachment_context="done"),
    ]
    wire_team = build_chat_completion_messages(team_msgs, include_reasoning=True, strip_old_reasoning=True)
    assert wire_team[1]["reasoning_content"] == old_thought
