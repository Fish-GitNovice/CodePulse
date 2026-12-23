"""Compaction has bounded waits, yields during local I/O and preserves history."""
import asyncio
from copy import deepcopy
import json
import threading

import pytest

from codepulse.agent import Agent
from codepulse.compact import ContextCompactionError, ContextManager, new_session_runtime
from codepulse.compact import manager as compact_module
from codepulse.compact.images import ImageArchive
from codepulse.compact.manager import keep_start
from codepulse.conversation import Conversation
from codepulse.llm import Message, StreamEnd, TextDelta, ToolCallComplete
from codepulse.llm.errors import NetworkError, PromptTooLongError, RateLimitError
from codepulse.tool import new_default_registry
from test_context_management import ScriptProvider, SUMMARY


def long_conversation():
    return Conversation([Message("user", f"turn-{index}:" + "x" * 6000) for index in range(20)])


def test_summary_excludes_retained_tail_but_archive_keeps_every_message(tmp_path):
    provider = ScriptProvider([SUMMARY])
    runtime = new_session_runtime(tmp_path)
    conversation = long_conversation()
    raw = deepcopy(conversation.history)
    start = keep_start(raw)
    assert asyncio.run(ContextManager(provider, runtime).acompact(conversation, []))
    submitted = provider.requests[0].messages[0].content
    assert raw[start - 1].content in submitted
    assert all(message.content not in submitted for message in raw[start:])
    assert conversation.history[1:] == raw[start:]
    archive = next((runtime.session_dir / "compactions").glob("*.json"))
    assert [item["content"] for item in json.loads(archive.read_text(encoding="utf-8"))] == [
        message.content for message in raw
    ]


def test_total_deadline_closes_stalled_stream_and_preserves_history(tmp_path, monkeypatch):
    monkeypatch.setattr(compact_module, "SUMMARY_TIMEOUT", 0.05)

    class StalledProvider:
        context_window = 200_000
        closed = False

        async def stream(self, request):
            try:
                yield TextDelta("unfinished")
                await asyncio.Event().wait()
            finally:
                self.closed = True

    async def run():
        provider = StalledProvider()
        runtime = new_session_runtime(tmp_path)
        conversation = long_conversation()
        raw = deepcopy(conversation.history)
        with pytest.raises(ContextCompactionError, match="总等待上限"):
            await asyncio.wait_for(ContextManager(provider, runtime).acompact(
                conversation, [], reason="auto"), timeout=2)
        assert provider.closed
        assert conversation.history == raw
        assert runtime.auto_compact.consecutive_failures == 0
        assert not (runtime.session_dir / "compactions").exists()
    asyncio.run(run())


def test_deadline_also_bounds_retry_backoff(tmp_path, monkeypatch):
    monkeypatch.setattr(compact_module, "SUMMARY_TIMEOUT", 0.05)
    provider = ScriptProvider([[NetworkError("offline")], SUMMARY])
    async def run():
        with pytest.raises(ContextCompactionError, match="超时"):
            await asyncio.wait_for(ContextManager(provider, new_session_runtime(tmp_path)).request_summary(
                [Message("user", "task")]), timeout=2)
    asyncio.run(run())
    assert len(provider.requests) == 1


def test_long_retry_after_fails_fast_without_retrying_too_early(tmp_path):
    provider = ScriptProvider([[RateLimitError("limited", retry_after=3600)], SUMMARY])
    async def run():
        with pytest.raises(ContextCompactionError, match="3600 秒"):
            await asyncio.wait_for(ContextManager(provider, new_session_runtime(tmp_path)).request_summary(
                [Message("user", "task")]), timeout=2)
    asyncio.run(run())
    assert len(provider.requests) == 1


def test_input_reductions_have_a_limit_even_with_many_turns(tmp_path, monkeypatch):
    monkeypatch.setattr(compact_module, "SUMMARY_MAX_REDUCTIONS", 2)
    provider = ScriptProvider([[PromptTooLongError("too large")]] * 10)
    async def run():
        with pytest.raises(ContextCompactionError, match="无法完整覆盖"):
            await ContextManager(provider, new_session_runtime(tmp_path)).request_summary(
                [Message("user", f"turn-{index}") for index in range(100)])
    asyncio.run(run())
    assert len(provider.requests) == 3


@pytest.mark.parametrize("operation", ["spill", "archive"])
def test_local_disk_work_does_not_block_worker_loop(tmp_path, monkeypatch, operation):
    entered, release = threading.Event(), threading.Event()
    owner, name = ((compact_module, "offload_and_snip") if operation == "spill"
                   else (ImageArchive, "serialize_history"))
    original = getattr(owner, name)
    owner_thread = threading.get_ident()
    threads = []

    def held(*args, **kwargs):
        threads.append(threading.get_ident())
        entered.set()
        if not release.wait(2):
            raise AssertionError("local I/O blocked the event loop")
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, name, held)

    async def run():
        manager = ContextManager(ScriptProvider([SUMMARY]), new_session_runtime(tmp_path))
        conversation = long_conversation()
        action = manager.aprepare_messages(conversation) if operation == "spill" else manager.acompact(conversation, [])
        task = asyncio.create_task(action)
        try:
            # This coroutine must run while the disk operation is still held.
            async with asyncio.timeout(1):
                while not entered.is_set():
                    await asyncio.sleep(0.001)
            assert not task.done()
        finally:
            release.set()
        await task
    asyncio.run(run())
    assert threads and owner_thread not in threads


def test_failed_auto_summary_is_not_repeated_in_each_tool_iteration(tmp_path):
    (tmp_path / "file.txt").write_text("local file", encoding="utf-8")

    class Provider:
        name = model = "offline"
        context_window = 100_000
        summaries = 0
        replies = 0

        async def stream(self, request):
            if request.system.stable == compact_module.SUMMARY_SYSTEM_PROMPT:
                self.summaries += 1
                raise RuntimeError("summary unavailable")
            self.replies += 1
            if self.replies == 1:
                yield ToolCallComplete("read", "read", {"path": "file.txt"})
            else:
                yield TextDelta("finished")
            yield StreamEnd(stop_reason="tool_calls" if self.replies == 1 else "end_turn",
                            input_tokens=70_000, output_tokens=10)

    provider = Provider()
    conversation = long_conversation()
    conversation.update_usage(70_000)
    runtime = new_session_runtime(tmp_path)
    async def run():
        return [event async for event in Agent(provider, new_default_registry(tmp_path),
                                              context_runtime=runtime).run(conversation)]
    events = asyncio.run(run())
    assert not [event.err for event in events if event.err]
    assert provider.summaries == 1 and provider.replies == 2
    assert runtime.auto_compact.consecutive_failures == 1
    assert [event.compact.phase for event in events if event.compact] == ["before", "failed"]
    assert events[-1].done and not any(event.err for event in events)
    assert conversation.history[-1].content == "finished"


def test_full_200k_context_compacts_before_main_request_and_continues(tmp_path):
    provider = ScriptProvider([SUMMARY, [TextDelta("continued"), StreamEnd()]])
    provider.context_window = 200_000
    provider._max_output_tokens = 4096
    conversation = long_conversation()
    latest = conversation.history[-1].content
    conversation.update_usage(198_000)
    runtime = new_session_runtime(tmp_path)
    async def run():
        return [event async for event in Agent(provider, new_default_registry(tmp_path),
                                              context_runtime=runtime).run(conversation)]
    events = asyncio.run(run())
    assert not any(event.err for event in events)
    assert [event.compact.phase for event in events if event.compact] == ["before", "after"]
    assert events[-1].done and conversation.history[-1].content == "continued"
    assert provider.requests[-1].messages[-1].content == latest
    assert conversation.estimate_tokens() < 175_000
    assert len(list((runtime.session_dir / "compactions").glob("*.json"))) == 1


def test_declined_summary_has_a_terminal_status_instead_of_staying_in_progress(tmp_path):
    provider = ScriptProvider([SUMMARY, [TextDelta("continued"), StreamEnd()]])
    conversation = Conversation([Message("user", "short history")])
    conversation.update_usage(70_000)
    async def run():
        return [event async for event in Agent(provider, new_default_registry(tmp_path)).run(conversation)]
    events = asyncio.run(run())
    assert [event.compact.phase for event in events if event.compact] == ["before", "failed"]
    assert events[-1].done and not any(event.err for event in events)
    assert conversation.history[0].content == "short history"


def test_failed_auto_summary_does_not_start_another_summary_after_model_rejects_input(tmp_path):
    provider = ScriptProvider([[RuntimeError("summary offline")], [PromptTooLongError("too long")]])
    conversation = long_conversation()
    raw = deepcopy(conversation.history)
    conversation.update_usage(70_000)
    async def run():
        return [event async for event in Agent(provider, new_default_registry(tmp_path)).run(conversation)]
    events = asyncio.run(run())
    assert len(provider.requests) == 2
    assert isinstance(events[-1].err, ContextCompactionError)
    assert "未再次等待摘要" in str(events[-1].err)
    # Agent may append its normal failure notice; the entire original prefix
    # must remain intact and must never be replaced by a partial summary.
    assert conversation.history[:len(raw)] == raw
    assert not any(message.content.startswith("<context-summary>") for message in conversation.history)


def test_transient_auto_compaction_failure_does_not_permanently_block_later_emergency_compaction(tmp_path):
    (tmp_path / "note.txt").write_text("ok", encoding="utf-8")
    provider = ScriptProvider([
        [RuntimeError("summary blip")],
        [ToolCallComplete("c1", "read", {"path": "note.txt"}), StreamEnd(stop_reason="tool_calls")],
        [PromptTooLongError("too long")],
        SUMMARY,
        [TextDelta("紧急压缩后继续完成。"), StreamEnd()],
    ])
    conversation = long_conversation()
    conversation.update_usage(70_000)
    runtime = new_session_runtime(tmp_path)

    async def run():
        return [event async for event in Agent(provider, new_default_registry(tmp_path),
                                              context_runtime=runtime).run(conversation)]

    events = asyncio.run(run())
    assert not any(event.err for event in events)
    assert events[-1].done and conversation.history[-1].content == "紧急压缩后继续完成。"
    assert [event.compact.phase for event in events if event.compact] == ["before", "failed", "before", "after"]


def test_transient_failure_allows_auto_compaction_after_tool_round(tmp_path, monkeypatch):
    (tmp_path / "note.txt").write_text("ok", encoding="utf-8")
    provider = ScriptProvider([
        [ToolCallComplete("c1", "read", {"path": "note.txt"}), StreamEnd(stop_reason="tool_calls")],
        SUMMARY,
        [TextDelta("done"), StreamEnd()],
    ])
    runtime = new_session_runtime(tmp_path)
    conv = long_conversation()
    original = ContextManager.acompact
    attempts = []

    async def fail_once(manager, *args, **kwargs):
        attempts.append(kwargs["reason"])
        if len(attempts) == 1:
            raise ContextCompactionError("temporary") from NetworkError("temporary")
        return await original(manager, *args, **kwargs)

    monkeypatch.setattr(ContextManager, "should_auto_compact", lambda *args: True)
    monkeypatch.setattr(ContextManager, "acompact", fail_once)

    async def run():
        agent = Agent(provider, new_default_registry(tmp_path), context_runtime=runtime)
        return [event async for event in agent.run(conv)]

    events = asyncio.run(run())
    assert not any(event.err for event in events)
    assert attempts == ["auto", "auto"]
    assert conv.compactions == 1 and conv.history[-1].content == "done"


def test_replace_messages_oserror_during_auto_compaction_preserves_conversation_and_continues(tmp_path, monkeypatch):
    provider = ScriptProvider([SUMMARY, [TextDelta("保留原对话继续完成。"), StreamEnd()]])
    conversation = long_conversation()
    raw = deepcopy(conversation.history)
    conversation.update_usage(70_000)

    def disk_full(_messages):
        raise OSError("No space left on device")

    monkeypatch.setattr(conversation, "replace_messages", disk_full)
    runtime = new_session_runtime(tmp_path)

    async def run():
        return [event async for event in Agent(provider, new_default_registry(tmp_path),
                                              context_runtime=runtime).run(conversation)]

    events = asyncio.run(run())
    assert not any(event.err for event in events)
    assert [event.compact.phase for event in events if event.compact] == ["before", "failed"]
    assert runtime.auto_compact.consecutive_failures == 1
    assert conversation.history[:len(raw)] == raw
    assert conversation.history[-1].content == "保留原对话继续完成。"


def test_large_downshift_bounds_parallel_summaries_and_keeps_order(tmp_path):
    class BusyProvider:
        context_window = 200_000
        active = peak = calls = 0

        async def stream(self, request):
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.calls += 1
            try:
                await asyncio.sleep(0)
                text = request.messages[0].content
                marker, = [f"turn-{i}" for i in range(8) if f"turn-{i}" in text]
                yield TextDelta(f"<summary>{marker}</summary>")
                yield StreamEnd()
            finally:
                self.active -= 1

    provider = BusyProvider()
    messages = [Message("user", f"turn-{i} " + "x" * 360_000) for i in range(8)]
    manager = ContextManager(provider, new_session_runtime(tmp_path))
    result = asyncio.run(manager.request_summary(messages))
    assert provider.peak == 2 and provider.calls == 8 and provider.active == 0
    assert [word for word in result.split() if word.startswith("turn-")] == [f"turn-{i}" for i in range(8)]


def test_failed_downshift_closes_sibling_before_returning(tmp_path):
    async def run():
        started = asyncio.Event()
        closed = asyncio.Event()

        class LimitedProvider:
            context_window = 200_000

            async def stream(self, request):
                if "first" in request.messages[0].content:
                    await started.wait()
                    raise RateLimitError("limited", retry_after=3600)
                started.set()
                try:
                    yield TextDelta("in progress")
                    await asyncio.Event().wait()
                finally:
                    closed.set()

        manager = ContextManager(LimitedProvider(), new_session_runtime(tmp_path))
        history = [Message("user", prefix + "x" * 360_000) for prefix in ("first", "last")]
        with pytest.raises(ContextCompactionError, match="限流"):
            await asyncio.wait_for(manager.request_summary(history), timeout=3)
        assert closed.is_set()

    asyncio.run(run())


def test_missing_summary_end_tag_retries_without_committing_partial_text(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_HARNESS_PROFILE", "legacy")
    provider = ScriptProvider([
        [TextDelta("<summary>partial response"), StreamEnd(stop_reason="stop")],
        [TextDelta("<summary>early constraint</summary>"), StreamEnd()],
        [TextDelta("<summary>latest correction</summary>"), StreamEnd()],
    ])
    history = [Message("user", f"turn-{i}") for i in range(4)]
    manager = ContextManager(provider, new_session_runtime(tmp_path))
    result = asyncio.run(manager.request_summary(history))
    assert "partial response" not in result
    assert result.index("early constraint") < result.index("latest correction")
    assert [req.messages[0].content.count("turn-") for req in provider.requests] == [4, 2, 2]
