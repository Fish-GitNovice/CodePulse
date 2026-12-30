"""Projection, source coverage and independence must remain distinct from acceptance."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from codepulse.agent import Agent, PlanMode
from codepulse.agent.aggregate_evidence import coverage_gap
from codepulse.conversation import Conversation
from codepulse.llm import Message, StreamEnd, TextDelta, ToolCallComplete, ToolUseBlock
from codepulse.prompt import build_system_prompt, request_hints
from codepulse.tool import Result, new_default_registry


@pytest.mark.parametrize("code,expected", [
    ("match_count", True), ("permission_denied", False), ("verification_failed", False), ("timeout", False),
])
def test_failure_receipt_is_conservative(code, expected):
    names = {"edit", "read"}
    reg = SimpleNamespace(is_builtin_tool=lambda name: True)
    issue = dict(tool="edit", tool_id="e", code=code)
    report = {"failed_operations": [issue]}
    block = Result("no match", True, code).to_block("e", "failed", "")
    pair = [Message("assistant", "", tool_uses=[ToolUseBlock("e", "edit", {"path": "a"})]),
            Message("user", "", tool_results=[block])]

    def visible(history, exposed=names):
        return request_hints.visible_failure_receipts(report, history, names, "update", reg, exposed)

    assert visible(pair) is expected
    assert not visible(pair[1:])
    assert not visible(pair, {"read"})
    assert not visible(pair + [Message("user", "new turn")])
    block.archive_path = "archive"
    assert not visible(pair)
    assert report["failed_operations"] == [issue]


def test_structured_coverage_is_advisory():
    records = [{"city": v} for v in ("Erfurt", "Bonn", "Dresden", "Dortmund")]
    gap = coverage_gap(records, [r for r in records if r["city"] != "Bonn"])
    assert "2" in gap and "Bonn" not in gap
    assert not coverage_gap(records, records)
    assert not coverage_gap(records, records[:1])
    assert not coverage_gap(records + records, records[:3])
    assert not coverage_gap([dict(r, alias=str(i)) for i, r in enumerate(records)], [*records[:3], "1", "2", "3"])


@pytest.mark.parametrize("omit", [False, True])
def test_aggregate_note_does_not_rewrite_output(tmp_path, omit):
    names = ["Mercury", "Venus", "Earth", "Mars"]
    for name in names:
        (tmp_path / name).write_text(json.dumps({"planet": name}))
    submitted = json.dumps({"items": names[:-1] if omit else names})

    class Provider:
        model = name = "offline"
        cache_guided_instructions = True
        context_window = 128000
        requests = []

        async def stream(self, request):
            self.requests.append(request)
            i = len(self.requests) - 1
            if i < len(names):
                yield ToolCallComplete(str(i), "read", {"path": names[i]})
            elif i == len(names):
                yield ToolCallComplete("w", "write", {"path": "inventory", "content": submitted})
            else:
                yield TextDelta("Saved.")
                yield StreamEnd(stop_reason="stop")
                return
            yield StreamEnd(stop_reason="tool_calls")

    async def approve(request):
        return "allow_once"

    provider = Provider()
    agent = Agent(provider, new_default_registry(tmp_path), build_system_prompt(), cwd=str(tmp_path),
                  permission_prompt=approve, allowed_tools=["read", "write"], tool_loading="full",
                  include_environment=False)
    conv = Conversation()
    conv.add_user("Create a complete inventory.")

    async def run():
        return [event async for event in agent.run(conv, PlanMode.NORMAL)]

    events = asyncio.run(run())
    assert not [event.err for event in events if event.err]
    assert (tmp_path / "inventory").read_text() == submitted
    block = provider.requests[len(names)+1].messages[-1].tool_results[0]
    assert not block.is_error
    assert ("逐条唯一" in block.content) is omit
