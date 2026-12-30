"""Wire fidelity, provenance, budget and capability regression tests."""
import json

import pytest

from codepulse.agent import Agent
from codepulse.agent.headless_runtime import CoreSessionService, HeadlessProtocolServer, event_to_dict
from codepulse.agent.reply_review import strip_leaked_system_reminders
from codepulse.agent.tool_loading import ToolLoading, guided_tools
from codepulse.agent.types import Event
from codepulse.config import ProviderConfig
from codepulse.conversation import Conversation
from codepulse.harness_profile import harness_profile_scope
from codepulse.llm import Message, StreamEnd, TextDelta, ToolResultBlock, ToolUseBlock
from codepulse.llm.errors import ResponseIncompleteError
from codepulse.llm.openai_compat_provider import OpenAICompatProvider
from codepulse.prompt import build_system_prompt
from codepulse.prompt.projection import project_system_prompt
from codepulse.tool import new_default_registry
from test_artifact_output_budget import BudgetProvider, collect


@pytest.mark.parametrize("tag", ["system-reminder", "context-summary", "task-notification"])
def test_only_attested_read_literals_survive(tag):
    span = f'<{tag} lang="en">one\ntwo</{tag}>'
    numbered = "     9\t" + span.replace("\n", "\n    10\t")
    result = ToolResultBlock("id", numbered)
    history = [Message("user", "show document"),
               Message("assistant", "", tool_uses=[ToolUseBlock("id", "read")]),
               Message("user", "", tool_results=[result])]
    draft = f"<section>{span}</section>"
    secret = "<system-reminder>internal</system-reminder>"
    clean = strip_leaked_system_reminders
    assert clean(draft + secret, messages=history, internal=secret) == draft
    assert clean(draft, messages=history, internal=span) != draft
    assert clean(draft, messages=history + [Message("user", "next")]) != draft
    result.is_error = True
    assert clean(draft, messages=history) != draft
    result.is_error = False
    result.tool_use_id = "other"
    assert clean(draft, messages=history) != draft


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", ["  a = 2\t  \r\n", "\n\t  ", "  中文\n"])
async def test_jsonl_verbatim_and_usage(prompt):
    class Agent:
        async def run(self, conv, mode):
            yield Event(input_tokens=7, output_tokens=4, stop_reason="tool_calls")
            yield Event(input_tokens=13, output_tokens=2, stop_reason="stop")
            yield Event(done=True, outcome="answered", stop_reason="stop")

    frames = []
    service = CoreSessionService(Agent(), Conversation())
    server = HeadlessProtocolServer(service, frames.append)
    await server.handle_line(json.dumps(dict(id=7, op="run_turn", prompt=prompt)))
    assert service.conversation.history[-1].content == prompt
    events = [frame["event"] for frame in frames if frame["type"] == "event"]
    assert "usage" not in events[-1]
    assert events[-1]["turn_usage"] == dict(input_tokens=20, output_tokens=6,
                                           cache_read=0, cache_write=0, measured_requests=2)
    assert "usage" not in event_to_dict(Event(stop_reason="stop"))
    assert event_to_dict(Event(usage_available=True))["usage"]["output_tokens"] == 0


@pytest.mark.parametrize("profile", ["slim", "minimal", "legacy"])
def test_confirmation_channel_preserves_policy_and_suffix(profile):
    with harness_profile_scope(profile):
        system = build_system_prompt()
        suffix = "\ncustom ask_user directive"
        closed = project_system_prompt(system + suffix, can_ask=False)
        assert closed.endswith(suffix)
        assert "ask_user" not in closed[:-len(suffix)]
        assert "二次确认" in closed and "暂停" in closed
        assert "ask_user" in project_system_prompt(system, can_ask=True)
        assert project_system_prompt(suffix, can_ask=False) == suffix


@pytest.mark.parametrize("length", [1, 700])
def test_reduced_registry_discoverable_and_authorized(length):
    names = {"read", "write", "edit", "run", "find", "search"} | {f"extension_{i}" for i in range(32)}
    defs = [dict(name=n, description="details " * 60, input_schema={"type": "object"}) for n in names]
    loader = ToolLoading()
    loader.loaded.update(guided_tools("请处理" * length + " extension_1", names))
    selected, directory = loader.select(defs)
    assert "extension_1" in {d["name"] for d in selected}
    assert len(selected) < len(defs) and "extension_2" in directory
    loader.discover({"names": ["extension_2"]}, defs)
    assert "extension_2" in {d["name"] for d in loader.select(defs)[0]}
    revoked = [d for d in defs if d["name"] != "extension_2"]
    assert "extension_2" not in {d["name"] for d in loader.select(revoked)[0]}


def test_large_snapshot_recovery_respects_capacity(tmp_path):
    cfg = ProviderConfig(name="test", protocol="openai-compat", api_key="unused",
                         model="deepseek-v4.1-flash-1214",
                         base_url="https://dashscope.aliyuncs.com/compatible-mode/v1")
    provider = BudgetProvider([[TextDelta("partial"), ResponseIncompleteError("length")],
                               [TextDelta("complete"), StreamEnd()]], budget=65_536)
    provider.retry_output_ceiling = OpenAICompatProvider(cfg).retry_output_ceiling
    assert provider.retry_output_ceiling == 393_216
    conv = Conversation([Message("user", "Explain the process")])
    collect(provider, conv, tmp_path)
    assert provider.budgets == [None, 131_072]
    assert conv.history[-1].content == "complete"


@pytest.mark.asyncio
@pytest.mark.parametrize("quoted,disabled,expected", [
    (False, False, "needs_input"), (True, False, "answered"), (False, True, "answered"),
])
async def test_fallback_confirmation_never_grants_permission(tmp_path, quoted, disabled, expected):
    question = "请选择处理方式？\n1. 保留原件\n2. 覆盖原件"
    goal = "请按以下格式结尾：\n" + question if quoted else "请先确认如何处理旧文件"
    provider = BudgetProvider([[TextDelta(question), StreamEnd()]])
    agent = Agent(provider, new_default_registry(tmp_path), build_system_prompt(),
                  cwd=str(tmp_path), denied_tools=["ask_user"], dont_ask=disabled)
    conv = Conversation([Message("user", goal)])
    events = [e async for e in agent.run(conv)]
    assert events[-1].outcome == expected
    assert conv.history[-1].turn_status == expected
    assert all(tool["name"] != "ask_user" for tool in provider.requests[0].tools)
    assert not any(e.tool for e in events)
