"""Context compaction failure, budget and Agent integration regressions."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import pytest

from codepulse.agent import Agent
from codepulse.compact import ContextCompactionError, ContextManager, new_session_runtime
from codepulse.compact.layer1 import offload_and_snip
from codepulse.compact.manager import keep_start
from codepulse.compact.recovery import build_recovery_attachment
from codepulse.command import parse
from codepulse.conversation import Conversation
from codepulse.llm import Message, StreamEnd, TextDelta, ToolCallComplete, ToolResultBlock, ToolUseBlock
from codepulse.llm.errors import PromptTooLongError
from codepulse.llm.validator import resolve_context_window
from codepulse.tool import new_default_registry
from codepulse.tui.commands import new_command_registry


class ScriptProvider:
    name = "test"
    model = "test"
    context_window = 100_000

    def __init__(self, scripts):
        self.scripts = scripts
        self.requests = []

    async def stream(self, request):
        index = len(self.requests)
        self.requests.append(deepcopy(request))
        for event in self.scripts[index]:
            if isinstance(event, BaseException):
                raise event
            yield event


SUMMARY = [TextDelta("<analysis>不要保留分析</analysis><summary>任务目标、约束与待办。</summary>"), StreamEnd()]


def test_usage_anchor_includes_anthropic_cache_and_avoids_openai_double_count():
    conv = Conversation()
    conv.add_user("旧输入")
    conv.add_assistant("旧回答")
    conv.update_usage(100, 20, 300, 40)
    assert conv.estimate_tokens() == 460
    conv.add_user("x" * 35)
    assert conv.estimate_tokens() == 470
    conv.update_usage(400, 20, 300, input_includes_cache=True)
    assert conv.estimate_tokens() == 420
    conv.replace_messages([Message("user", "x" * 35)])
    assert conv.estimate_tokens() == 10


def test_layer1_aggregate_budget_freezes_decisions(tmp_path):
    runtime = new_session_runtime(tmp_path)
    blocks = [ToolResultBlock(str(i), "x" * 45_000) for i in range(5)]
    original = [Message("user", "", tool_results=blocks)]
    first, count = offload_and_snip(original, runtime)
    assert count == 1
    assert sum(len(b.content.encode()) for b in first[0].tool_results) < 200_000
    repeated, count = offload_and_snip(original, runtime)
    assert count == 0 and repeated == first
    assert repeated[0].tool_results[0].content is first[0].tool_results[0].content
    assert all(b.content == "x" * 45_000 for b in original[0].tool_results)


def test_failed_spill_retries_without_losing_raw_result(tmp_path):
    runtime = new_session_runtime(tmp_path)
    (tmp_path / ".codepulse").write_text("blocks directory creation")
    messages = [Message("user", "", tool_results=[ToolResultBlock("a", "x" * 50_001)])]
    prepared, count = offload_and_snip(messages, runtime)
    assert count == 0 and prepared == messages
    assert not runtime.replacements.seen_ids
    (tmp_path / ".codepulse").unlink()
    assert offload_and_snip(messages, runtime)[1] == 1


def test_concurrent_spill_has_one_stable_decision(tmp_path):
    runtime = new_session_runtime(tmp_path)
    messages = [Message("user", "", tool_results=[ToolResultBlock("a", "中" * 20_000)])]
    with ThreadPoolExecutor(max_workers=8) as pool:
        outputs = list(pool.map(lambda _: offload_and_snip(messages, runtime), range(20)))
    assert sum(count for _, count in outputs) == 1
    previews = [items[0].tool_results[0].content for items, _ in outputs]
    assert all(text is previews[0] for text in previews)


def test_unsafe_tool_ids_cannot_collide_or_escape(tmp_path):
    runtime = new_session_runtime(tmp_path)
    messages = [Message("user", "", tool_results=[ToolResultBlock("a/b", "x" * 51_000), ToolResultBlock("a_b", "y" * 51_000)])]
    _, count = offload_and_snip(messages, runtime)
    assert count == 2
    files = list(runtime.tool_results_dir.iterdir())
    assert len(files) == 2 and all(path.parent == runtime.tool_results_dir for path in files)
    assert {path.read_text() for path in files} == {"x" * 51_000, "y" * 51_000}


def test_recent_tail_keeps_both_minima_and_call_owner():
    messages = [Message("user", "old"), Message("assistant", "old"), Message("user", "read"),
                Message("assistant", "", tool_uses=[ToolUseBlock("a", "read_file")]),
                Message("user", "", tool_results=[ToolResultBlock("a", "x" * 35_000)]),
                Message("assistant", "ok"), Message("user", "continue"), Message("assistant", "ok"), Message("user", "latest")]
    assert keep_start(messages) == 3
    assert len(messages[keep_start(messages):]) >= 5


@pytest.mark.parametrize("events", [[TextDelta("partial")], [TextDelta("<analysis>unfinished") , StreamEnd()], [StreamEnd()], [ToolCallComplete("a", "bash"), StreamEnd()]])
def test_bad_summary_preserves_history_and_manual_does_not_trip_fuse(tmp_path, events):
    provider = ScriptProvider([events])
    runtime = new_session_runtime(tmp_path)
    conv = Conversation([Message("user", "task")])
    before = deepcopy(conv.messages())
    with pytest.raises(ContextCompactionError):
        asyncio.run(ContextManager(provider, runtime).acompact(conv, []))
    assert conv.messages() == before
    assert runtime.auto_compact.consecutive_failures == 0


def test_auto_failure_fuse_manual_bypass_and_reset(tmp_path):
    provider = ScriptProvider([[RuntimeError("offline")]] * 3 + [SUMMARY])
    runtime = new_session_runtime(tmp_path)
    manager = ContextManager(provider, runtime)
    # 压缩必须真的能变小才会替换，所以样本要有可被摘要替换掉的历史头；
    # 用单条短消息时 keep_start() 会退到 0，压缩恒等于「原历史 + 摘要」。
    conv = Conversation([Message("user", "task")] + [Message("user", f"旧输入 {i}：" + "u" * 6000) for i in range(10)])
    before_all = deepcopy(conv.messages())
    conv.update_usage(70_000)
    async def run():
        for _ in range(4):
            _, _, changed = await manager.aprepare(conv, [])
            assert not changed
        assert len(provider.requests) == 3 and runtime.auto_compact.tripped()
        assert conv.messages() == before_all
        assert await manager.acompact(conv, [], reason="manual")
    asyncio.run(run())
    assert runtime.auto_compact.consecutive_failures == 0
    assert "不要保留分析" not in conv.history[0].content


def test_summary_ptl_drops_whole_turns_then_twenty_percent(tmp_path):
    provider = ScriptProvider([[PromptTooLongError("too long")]] * 4 + [SUMMARY])
    messages = []
    for i in range(10):
        messages.extend([Message("user", f"turn-{i}"), Message("assistant", "", tool_uses=[ToolUseBlock(f"call-{i}", "read_file")]),
                         Message("user", "", tool_results=[ToolResultBlock(f"call-{i}", "ok")])])
    manager = ContextManager(provider, new_session_runtime(tmp_path))
    asyncio.run(manager.request_summary(messages))
    # Initial 10 turns, then 9, 8, 7, then ceil(7*.2)=2 dropped -> 5.
    assert [request.messages[0].content.count("tool_use ") for request in provider.requests] == [10, 9, 8, 7, 5]
    assert all(not request.tools for request in provider.requests)
    for request in provider.requests:
        assert request.messages[0].content.count("tool_use ") == request.messages[0].content.count("tool_result ")


def test_ptl_exhaustion_counts_as_one_auto_failure(tmp_path):
    provider = ScriptProvider([[PromptTooLongError("too long")]] * 3)
    runtime = new_session_runtime(tmp_path)
    conv = Conversation([Message("user", "one"), Message("assistant", "ok"), Message("user", "two")])
    before = deepcopy(conv.history)
    with pytest.raises(ContextCompactionError):
        asyncio.run(ContextManager(provider, runtime).acompact(conv, [], reason="auto"))
    assert len(provider.requests) == 2
    assert conv.history == before
    assert runtime.auto_compact.consecutive_failures == 1


def test_real_reduction_retains_latest_request_and_archives_raw_history(tmp_path):
    provider = ScriptProvider([SUMMARY])
    runtime = new_session_runtime(tmp_path)
    conv = Conversation()
    for i in range(20):
        conv.add_user(f"request-{i}:" + "u" * 6000)
        conv.add_assistant("a" * 6000)
    before = conv.estimate_tokens()
    raw = deepcopy(conv.messages())
    _, _, changed = asyncio.run(ContextManager(provider, runtime).aprepare(conv, []))
    assert changed and conv.estimate_tokens() < before // 2
    assert conv.history[-2].content == raw[-2].content
    assert len(conv.history[1:]) >= 5
    archives = list((runtime.root / ".codepulse" / "sessions" / runtime.session_id / "compactions").glob("*.json"))
    assert len(archives) == 1 and len(json.loads(archives[0].read_text(encoding="utf-8"))) == len(raw)


@pytest.mark.parametrize("second_failure", [False, True])
def test_agent_emergency_retries_only_once(tmp_path, second_failure):
    provider = ScriptProvider([[TextDelta("partial"), PromptTooLongError("too long")], SUMMARY,
                               [PromptTooLongError("again")] if second_failure else [TextDelta("finished"), StreamEnd()]])
    conv = Conversation([Message("user", "latest request")])
    async def run():
        return [event async for event in Agent(provider, new_default_registry(tmp_path)).run(conv)]
    events = asyncio.run(run())
    assert len(provider.requests) == 3
    assert any(event.reset_text for event in events)
    assert [event.compact.phase for event in events if event.compact] == ["before", "after"]
    assert provider.requests[-1].messages[-1].content == "latest request"
    assert all("partial" not in m.content for m in conv.messages())
    assert bool(events[-1].err) == second_failure


def test_emergency_summary_precheck_preserves_oversized_single_turn(tmp_path):
    provider = ScriptProvider([[PromptTooLongError("too long")], SUMMARY])
    conv = Conversation([Message("user", "x" * int(97_000 * 3.5))])
    # Suppress automatic trigger to test the emergency post-compression guard.
    runtime = new_session_runtime(tmp_path)
    runtime.auto_compact.consecutive_failures = 3
    async def run():
        return [event async for event in Agent(provider, new_default_registry(tmp_path), context_runtime=runtime).run(conv)]
    events = asyncio.run(run())
    assert len(provider.requests) == 1  # Summary precheck also cannot fit one turn.
    assert isinstance(events[-1].err, ContextCompactionError)


def test_emergency_guard_checks_size_after_successful_summary(tmp_path):
    provider = ScriptProvider([[PromptTooLongError("too long")], SUMMARY])
    conv = Conversation()
    for i in range(5):
        conv.add_user(f"turn {i}:" + "x" * 70_000)
    runtime = new_session_runtime(tmp_path)
    runtime.auto_compact.consecutive_failures = 3
    async def run():
        return [event async for event in Agent(provider, new_default_registry(tmp_path), context_runtime=runtime).run(conv)]
    events = asyncio.run(run())
    assert len(provider.requests) == 2  # Main request + successful summary, no retry.
    assert any(event.compact and event.compact.phase == "after" for event in events)
    assert isinstance(events[-1].err, ContextCompactionError)
    assert "安全预算" in str(events[-1].err)


def test_agent_automatic_status_is_separate_from_saved_reply_and_tool_defs_match(tmp_path):
    provider = ScriptProvider([SUMMARY, [TextDelta("final reply"), StreamEnd(input_tokens=8000, output_tokens=30)]])
    runtime = new_session_runtime(tmp_path)
    registry = new_default_registry(tmp_path)
    conv = Conversation()
    for i in range(20):
        conv.add_user("u" * 6000)
        conv.add_assistant("a" * 6000)
    async def run():
        return [event async for event in Agent(provider, registry, context_runtime=runtime).run(conv)]
    events = asyncio.run(run())
    assert [event.compact.phase for event in events if event.compact] == ["before", "after"]
    assert conv.history[-1].content == "final reply"
    attachment = provider.requests[-1].messages[0].content
    for definition in provider.requests[-1].tools:
        assert json.dumps(definition["input_schema"], ensure_ascii=False, indent=2).splitlines()[0] in attachment
        assert f'"name": "{definition["name"]}"' in attachment
    assert conv.estimate_tokens(provider.requests[-1].messages + [conv.history[-1]]) == 8030


def test_legacy_provider_receives_spilled_request_copy(tmp_path):
    class LegacyProvider:
        name = model = "test"
        context_window = 200_000
        seen = None
        async def stream(self, conversation, system="", tools=None):
            self.seen = conversation.messages()
            yield TextDelta("ok")
            yield StreamEnd()
    provider = LegacyProvider()
    raw = "大" * 30_000
    conv = Conversation([Message("user", "task"), Message("assistant", "", tool_uses=[ToolUseBlock("call", "read_file")]),
                         Message("user", "", tool_results=[ToolResultBlock("call", raw)])])
    async def run():
        return [event async for event in Agent(provider, new_default_registry(tmp_path)).run(conv)]
    events = asyncio.run(run())
    assert events[-1].done
    assert "<persisted-output>" in provider.seen[2].tool_results[0].content
    assert conv.history[2].tool_results[0].content == raw


def test_legacy_provider_can_generate_summary(tmp_path):
    class LegacyProvider:
        context_window = 100_000
        async def stream(self, conversation, system="", tools=None):
            assert isinstance(conversation, Conversation) and tools == []
            yield TextDelta("<summary>legacy summary</summary>")
            yield StreamEnd()
    conv = Conversation([Message("user", f"旧输入 {i}：" + "u" * 6000) for i in range(10)])
    assert asyncio.run(ContextManager(LegacyProvider(), new_session_runtime(tmp_path)).acompact(conv, []))


def test_read_snapshots_are_exact_successful_bounded_and_restored_with_schema(tmp_path):
    (tmp_path / "source.txt").write_bytes("中文原文\nsecond line".encode("utf-8"))
    provider = ScriptProvider([[ToolCallComplete("read", "read_file", {"path": "source.txt"}),
                                ToolCallComplete("failed", "read_file", {"path": "missing.txt"}), StreamEnd("tool_calls")],
                               [TextDelta("done"), StreamEnd(input_tokens=100, output_tokens=20)]])
    runtime = new_session_runtime(tmp_path)
    registry = new_default_registry(tmp_path)
    conv = Conversation([Message("user", "read")])
    async def run():
        return [event async for event in Agent(provider, registry, context_runtime=runtime).run(conv)]
    events = asyncio.run(run())
    assert events[-1].done
    records = runtime.recovery.recent_files()
    assert len(records) == 1 and records[0].content == "中文原文\nsecond line"
    for index in range(7):
        runtime.recovery.record_file(str(index), "x" * 20_000)
    records = runtime.recovery.recent_files()
    assert [item.path for item in records] == ["6", "5", "4", "3", "2"]
    assert all(item.content.endswith("(content truncated)") and len(item.content) < 17_550 for item in records)
    attachment = build_recovery_attachment(runtime.recovery, registry.definitions(read_only_only=True))
    assert '"input_schema"' in attachment and '"bash"' not in attachment


def test_agent_usage_anchor_saved_after_reply(tmp_path):
    provider = ScriptProvider([[TextDelta("x" * 350), StreamEnd(input_tokens=100, output_tokens=20)]])
    conv = Conversation([Message("user", "task")])
    async def run():
        return [event async for event in Agent(provider, new_default_registry(tmp_path)).run(conv)]
    asyncio.run(run())
    assert conv.estimate_tokens() == 120  # Output must not be counted again as a delta.
    conv.add_user("x" * 35)
    assert conv.estimate_tokens() == 130


def test_protocol_defaults_and_command_registry():
    assert resolve_context_window(None, "unknown", "anthropic") == 200_000
    assert resolve_context_window(None, "unknown", "openai") == 128_000
    assert resolve_context_window(100_000, "unknown", "openai") == 100_000
    # 断言真实 registry 索引：别名归一化与"是否接受参数"由它决定，
    # normalize_command 包装层无生产调用者，已删除。
    registry = new_command_registry()
    assert parse("/compact")[0] == "compact"
    assert registry.lookup("config").name == "settings"
    assert registry.lookup("history").name == "resume"
    assert not registry.lookup("compact").accepts_arguments
    assert registry.lookup("permission").accepts_arguments
    assert registry.lookup("unknown-command") is None
