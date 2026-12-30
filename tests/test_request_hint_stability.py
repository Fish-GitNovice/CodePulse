"""Check prompt projection independently of benchmark tasks and remote model output."""
import asyncio
from types import SimpleNamespace

import pytest

from codepulse.agent import Agent, PlanMode
from codepulse.conversation import Conversation
from codepulse.llm import Message, StreamEnd, TextDelta, ToolCallComplete, ToolResultBlock, ToolUseBlock
from codepulse.prompt import build_system_prompt, request_hints
from codepulse.tool import new_default_registry
from codepulse.work_updates import WorkUpdates


def test_catalog_only_skipped_for_explicit_denial():
    assert request_hints.show_catalog(())
    assert request_hints.show_catalog(("other",))
    assert not request_hints.show_catalog(("load_skill", "other"))


@pytest.mark.parametrize("prompt", ["only final answer", "report each step", "progress every 20 seconds"])
def test_user_update_preferences_override_default(prompt):
    agent = SimpleNamespace(provider=SimpleNamespace(cache_guided_instructions=True), system=build_system_prompt())
    assert not request_hints.routine_policy_present(agent, WorkUpdates(prompt))


def test_custom_policy_never_treated_as_builtin():
    agent = SimpleNamespace(provider=SimpleNamespace(cache_guided_instructions=True), system="custom instructions")
    assert not request_hints.routine_policy_present(agent, WorkUpdates())


def write_pair():
    return [
        Message("assistant", "", tool_uses=[ToolUseBlock("w", "write", {"path": "doc", "content": "value"})]),
        Message("user", "", tool_results=[ToolResultBlock("w", "saved")]),
    ]


def pending():
    return {"unverified_operations": [{"tool": "write", "tool_id": "w"}]}


@pytest.mark.parametrize("key", ["failed_operations", "unverified_artifacts", "checks"])
def test_evidence_gaps_preserve_detail(key):
    assert not request_hints.visible_writes_only({**pending(), key: [{}]}, write_pair())


def test_compaction_or_new_turn_restores_receipt():
    msgs = write_pair()
    assert request_hints.visible_writes_only(pending(), msgs)
    assert not request_hints.visible_writes_only(pending(), msgs[1:])
    assert not request_hints.visible_writes_only(pending(), msgs[:1])
    assert not request_hints.visible_writes_only(pending(), msgs + [Message("user", "another task")])
    archived = Message("user", "", tool_results=[ToolResultBlock("w", "summary", archive_path="stored")])
    assert not request_hints.visible_writes_only(pending(), [msgs[0], archived])
    error = Message("user", "", tool_results=[ToolResultBlock("w", "failed", True)])
    assert not request_hints.visible_writes_only(pending(), [msgs[0], error])


def test_cache_stability_and_failed_read(tmp_path):
    class Provider:
        model = name = "offline"
        cache_guided_instructions = True
        context_window = 128000
        requests = []

        async def stream(self, request):
            self.requests.append(request)
            i = len(self.requests)
            if i <= 3:
                yield ToolCallComplete(str(i), "read", {"path": f"input{i}"})
                yield StreamEnd(stop_reason="tool_calls")
            else:
                yield TextDelta("The last file was missing.")
                yield StreamEnd(stop_reason="stop")

    for i in (1, 2):
        (tmp_path / f"input{i}").write_text(str(i))
    provider = Provider()
    agent = Agent(provider, new_default_registry(tmp_path), build_system_prompt(), cwd=str(tmp_path),
                  allowed_tools=["read"], tool_loading="full", include_environment=False)
    conv = Conversation()
    conv.add_user("Check input1, input2 and input3.")

    async def run():
        return [event async for event in agent.run(conv, PlanMode.NORMAL)]

    events = asyncio.run(run())
    assert not [event.err for event in events if event.err]
    first, second, third, failed = provider.requests
    assert first.system.stable == second.system.stable == third.system.stable
    assert first.reminder == second.reminder == third.reminder
    assert "input3" in failed.reminder
    assert request_hints.read_reuse_hint({"read"}) in first.system.stable
    assert failed.messages[-1].tool_results[0].is_error
