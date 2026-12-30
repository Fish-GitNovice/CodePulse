"""Exercise evidence visibility and on-disk validation independently of live tasks."""
import asyncio
import os
from types import SimpleNamespace

import pytest

from codepulse.agent import Agent, PlanMode
from codepulse.conversation import Conversation
from codepulse.llm import Message, StreamEnd, TextDelta, ToolCallComplete, ToolResultBlock, ToolUseBlock
from codepulse.prompt import build_system_prompt
from codepulse.prompt.request_hints import can_use_policy, routine_batch
from codepulse.tool import new_default_registry


def test_missing_evidence_requires_visible_failure():
    failure = dict(tool="read", tool_id="a", target="absent.md", code="file_not_found", read_only=True)
    report = {"failed_operations": [failure]}
    pair = [
        Message("assistant", "", tool_uses=[ToolUseBlock("a", "read", {"path": "absent.md"})]),
        Message("user", "", tool_results=[ToolResultBlock("a", "file_not_found", True)]),
    ]
    assert can_use_policy(report, pair, {"read"}, "check docs")
    assert not can_use_policy(report, pair, {"read"}, "check absent.md")
    assert not can_use_policy(report, pair[1:], {"read"}, "check docs")
    assert not can_use_policy(report, pair, set(), "check docs")
    assert not can_use_policy(dict(report, checks=[{}]), pair, {"read"}, "check docs")
    failure["code"] = "permission_denied"
    assert not can_use_policy(report, pair, {"read"}, "check docs")
    failure["code"] = "file_not_found"
    pair[-1] = Message("user", "", tool_results=[ToolResultBlock("a", "file_not_found", True, archive_path="x")])
    assert not can_use_policy(report, pair, {"read"}, "check docs")


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("changed", [False, True])
def test_verified_sources_in_write_receipt(tmp_path, changed, enabled, monkeypatch):
    paths = ["left.txt", "right.txt"]
    for p in paths:
        (tmp_path / p).write_bytes(b"old")

    class Provider:
        model = name = "offline"
        cache_guided_instructions = True
        context_window = 128000
        requests = []

        async def stream(self, request):
            self.requests.append(request)
            index = len(self.requests)
            if index <= 2:
                yield ToolCallComplete(str(index), "read", {"path": paths[index - 1]})
            elif index == 3:
                if changed:
                    source = tmp_path / paths[0]
                    stamp = source.stat()
                    source.write_bytes(b"new")
                    os.utime(source, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                yield ToolCallComplete("3", "write", {"path": "joined.txt", "content": "oldold"})
            else:
                yield TextDelta("Done.")
                yield StreamEnd(stop_reason="stop")
                return
            yield StreamEnd(stop_reason="tool_calls")

    async def approve(request):
        return "allow_once"

    provider = Provider()
    agent = Agent(provider, new_default_registry(tmp_path), build_system_prompt(), cwd=str(tmp_path),
                  permission_prompt=approve, allowed_tools=["read", "write"], tool_loading="full",
                  include_environment=False)
    if enabled:
        agent.verify_source_versions = True
    else:
        def unexpected_probe(*args):
            pytest.fail("source probe must be opt-in")

        monkeypatch.setattr("codepulse.agent.source_versions.version_note", unexpected_probe)
    conv = Conversation()
    conv.add_user("Combine both sources into joined.txt")

    async def run():
        return [event async for event in agent.run(conv, PlanMode.NORMAL)]

    events = asyncio.run(run())
    assert not [event.err for event in events if event.err]
    result = provider.requests[3].messages[-1].tool_results[0]
    assert not result.is_error
    assert ("文件内容摘要均" in result.content) == (enabled and not changed)
    version = provider.requests[1].messages[-1].tool_results[0].data_version
    assert version
    assert not agent.registry.get("read").matches_read_version(Conversation(), paths[0], version)


@pytest.mark.parametrize("readonly, error, expected", [(True, False, True), (False, False, False), (True, True, False)])
def test_extension_progress_requires_successful_readonly_pair(readonly, error, expected):
    registry = SimpleNamespace(is_builtin_tool=lambda name: False, get=lambda name: SimpleNamespace(read_only=readonly))
    pair = [
        Message("assistant", "", tool_uses=[ToolUseBlock("probe", "inspect", {})]),
        Message("user", "", tool_results=[ToolResultBlock("probe", "report", error)]),
    ]
    assert routine_batch(registry, pair) is expected
    pair[-1] = Message("user", "", tool_results=[ToolResultBlock("other", "report")])
    assert not routine_batch(registry, pair)
