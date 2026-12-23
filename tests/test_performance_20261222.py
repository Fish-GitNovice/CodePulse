"""Regression checks for the measured hot paths. No wall-clock speed assertions."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import gc
import json
import os
from pathlib import Path
from types import SimpleNamespace
import threading
import time
from unittest.mock import Mock
import weakref

import pytest

from codepulse import agent as agent_module
from codepulse.agent import Agent
from codepulse.agent.types import _Response
from codepulse.compact import ContextManager, new_session_runtime
from codepulse.compact.layer1 import deduplicate_results, offload_and_snip
from codepulse.conversation import Conversation
from codepulse.execution import ExecutionJournal
from codepulse.llm import (
    Message, Request, StreamEnd, System, TextDelta, ToolCallComplete,
    ToolCallDelta, ToolCallStart, ToolUseBlock, tools,
)
from codepulse.mcp.client import MCPClient, MCPTool, MCPToolInfo
from codepulse.prompt import environment
from codepulse.request_trace import TurnTrace
from codepulse.session.controller import SessionController
from codepulse.tool import new_default_registry
from codepulse.tool.search_cache import FileListCache


class Provider:
    name = model = "offline"
    context_window = 300_000

    async def stream(self, request):
        yield TextDelta("OK.")
        yield StreamEnd()


@pytest.mark.parametrize("text,attachment,git", [
    ("你好！", "", False), ("1+2=?", "", False), ("Hello", "", False),
    ("你好，请检查项目", "", True), ("你好", "README.md", True),
    ("用一句话概括当前仓库", "", True),
])
def test_opening_chat_omits_only_the_optional_git_hint(tmp_path, monkeypatch, text, attachment, git):
    probe = Mock(wraps=environment.gather_environment)
    monkeypatch.setattr(agent_module, "gather_environment", probe)
    agent = Agent(Provider(), new_default_registry(tmp_path), allowed_tools=["read"], cwd=tmp_path)

    async def run():
        history = [Message("user", text, attachment_context=attachment)]
        return [event async for event in agent.run(Conversation(history))]

    assert asyncio.run(run())[-1].outcome == "answered"
    assert probe.call_args.kwargs["include_git"] is git


def test_git_probe_out_of_time_never_claims_clean(tmp_path, monkeypatch):
    monkeypatch.setattr(environment, "_has_git_worktree", lambda _: True)
    monkeypatch.setattr(environment, "time", SimpleNamespace(monotonic=Mock(side_effect=[1., 3.1])))
    monkeypatch.setattr(environment, "inspection_environment", Mock(return_value={}))
    status = Mock(side_effect=AssertionError("no budget left"))
    monkeypatch.setattr(environment.subprocess, "run", status)
    assert environment.gather_environment("v", "offline", tmp_path).git_status == ""
    status.assert_not_called()


def test_repeated_maintenance_preserves_recovery_and_bounds_scans(tmp_path, monkeypatch):
    first, second = ExecutionJournal(tmp_path), ExecutionJournal(tmp_path)
    messages = [Message("user", "still needed")]
    try:
        interrupted = first.begin(messages, {})
        first.checkpoint(interrupted, messages, status="interrupted")
        parent = first.begin(messages, {})
        child = second.begin(messages, {"resumed_from": parent})
        with first.connect() as db:
            db.execute("UPDATE journal_maintenance SET completed_at=0")
        scans = []
        for journal in (first, second):
            original = journal.messages.collect

            def collect(tails, original=original, **kwargs):
                scans.append(tails)
                return original(tails, **kwargs)

            monkeypatch.setattr(journal.messages, "collect", collect)
        for i in range(106):
            journal = first if i % 2 else second
            rid = journal.begin(messages, {})
            journal.checkpoint(rid, messages, status="answered")
        assert len(scans) == 1
        with first.connect() as db:
            assert db.execute("SELECT count(*) FROM executions WHERE status='answered'").fetchone()[0] == 100
            db.execute("UPDATE journal_maintenance SET completed_at=0")
        second.checkpoint(second.begin(messages, {}), messages, status="answered")
        assert len(scans) == 2
        assert first.prune_completed(keep=2) > 0 and len(scans) == 3
        for rid in (interrupted, parent, child):
            assert first.get(rid)["messages"][0]["content"] == "still needed"
    finally:
        first.close()
        second.close()


def test_other_session_sweep_invalidates_shared_history_prefix(tmp_path):
    first, second = ExecutionJournal(tmp_path), ExecutionJournal(tmp_path)
    try:
        messages = [Message("user", "repeated"), Message("assistant", "reply")]
        first.checkpoint(first.begin(messages, {}), messages, status="answered")
        old = time.time() - 90_000
        files = list(first.messages.directory.glob("*.json"))
        for path in files:
            os.utime(path, (old, old))
        newer = [Message("user", "other")]
        second.checkpoint(second.begin(newer, {}), newer, status="answered")
        assert second.prune_completed(keep=1) == 1
        assert files and all(not path.exists() for path in files)
        assert second._last_prefix[0] == newer
        assert second._message_generation != first._message_generation
        restored = first.get(first.begin(messages, {}))
        assert second._message_generation == first._message_generation
        assert [m["content"] for m in restored["messages"]] == ["repeated", "reply"]
    finally:
        first.close()
        second.close()


def test_journal_lock_is_released_after_checkpoint_failure(tmp_path, monkeypatch):
    from filelock import FileLock, Timeout

    journal = ExecutionJournal(tmp_path)
    messages = [Message("user", "retry")]
    other = FileLock(str(journal.path.parent / "journal.gc.lock"), timeout=0)
    original = journal.messages._put

    def fail(value):
        with pytest.raises(Timeout):
            with other:
                pytest.fail("checkpoint must retain the OS lock")
        raise OSError("simulated write failure")

    try:
        monkeypatch.setattr(journal.messages, "_put", fail)
        with pytest.raises(OSError, match="simulated"):
            journal.begin(messages, {})
        with other:
            pass
        monkeypatch.setattr(journal.messages, "_put", original)
        with ThreadPoolExecutor(max_workers=1) as worker:
            run = worker.submit(journal.begin, messages, {}).result(timeout=5)
        journal.checkpoint(run, messages, status="answered")
        assert journal.get(run)["messages"][0]["content"] == "retry"
    finally:
        journal.close()


def test_atomic_publication_only_cleans_up_failed_temporary_files(tmp_path, monkeypatch):
    from codepulse import mutations

    target = tmp_path / "output"
    unlink = Path.unlink
    deleted = []

    def counted(path, **kwargs):
        deleted.append(path.name)
        return unlink(path, **kwargs)

    monkeypatch.setattr(Path, "unlink", counted)
    mutations.atomic_write_bytes(target, b"original")
    assert not deleted
    monkeypatch.setattr(mutations, "_WRITE_RETRIES", 1)
    monkeypatch.setattr(mutations.os, "replace", Mock(side_effect=PermissionError("busy")))
    with pytest.raises(PermissionError, match="busy"):
        mutations.atomic_write_bytes(target, b"replacement")
    assert len(deleted) == 1 and deleted[0].startswith(".codepulse-")
    assert list(tmp_path.iterdir()) == [target] and target.read_bytes() == b"original"


def test_interleaved_previews_stop_at_limit_without_changing_arguments(tmp_path, monkeypatch):
    args = {"content": "X" * (tools.TOOL_ARGUMENT_PREVIEW_BYTES * 2), "path": "file.txt"}
    preview = Mock(wraps=tools.preview_tool_arguments)
    monkeypatch.setattr(tools, "preview_tool_arguments", preview)

    class Streams(Provider):
        async def stream(self, request):
            yield ToolCallStart("a", "write")
            yield ToolCallStart("b", "read")
            yield ToolCallDelta(json.dumps(args), "a")
            yield ToolCallDelta('{"path": "a\\', "b")
            yield ToolCallDelta(" ", "a")
            yield ToolCallDelta('"b"}', "b")
            yield ToolCallDelta(" ", "a")
            yield ToolCallComplete("a", "write", args)
            yield ToolCallComplete("b", "read", {"path": 'a"b'})
            yield StreamEnd(stop_reason="tool_calls")

    agent = Agent(Streams(), new_default_registry(tmp_path), "system", cwd=str(tmp_path))
    agent._trace = TurnTrace(tmp_path)
    conv = Conversation([Message("user", "write")])
    req = Request(messages=conv.messages(), system=System("system"))
    response = _Response()

    async def run():
        return [event async for event in agent._stream_once(conv, response, req)]

    try:
        asyncio.run(run())
    finally:
        agent._trace.close()
    assert [call.arguments for call in response.calls] == [args, {"path": 'a"b'}]
    assert preview.call_count == 3
    assert len(preview.call_args_list[0].args[0]) == tools.TOOL_ARGUMENT_PREVIEW_BYTES


def test_stream_followers_recheck_complete_listing(tmp_path):
    cache = FileListCache(ttl=30)
    barrier = threading.Barrier(4)
    path = tmp_path / "file.py"
    path.touch()
    loader = Mock(return_value=[path])

    def scan(_):
        barrier.wait(timeout=5)
        return list(cache.stream(tmp_path, loader, ignored=set(), limit=10))

    with ThreadPoolExecutor(max_workers=4) as workers:
        result = list(workers.map(scan, range(4)))
    assert loader.call_count == 1
    assert result.count([(path, True)]) == 3
    assert result.count([(path, False)]) == 1
    assert not list(cache.stream(tmp_path, lambda _: [], ignored={"different"}, limit=10))


def test_incomplete_listing_is_never_shared(tmp_path):
    cache = FileListCache()
    paths = [tmp_path / "a", tmp_path / "b"]
    loader = Mock(return_value=paths)
    first = cache.stream(tmp_path, loader, ignored=(), limit=3)
    assert next(first) == (paths[0], False)
    first.close()
    assert len(list(cache.stream(tmp_path, loader, ignored=(), limit=1))) == 1
    assert list(cache.stream(tmp_path, loader, ignored=(), limit=3)) == [(p, False) for p in paths]
    assert loader.call_count == 3


@pytest.mark.parametrize("managed", [False, True])
def test_unsent_queue_timeout_does_not_poison_stdio_or_bypass_approval(managed):
    async def run():
        approval = SimpleNamespace(current=Mock(return_value=True))
        client = MCPClient(SimpleNamespace(name="offline", call_timeout=.1, plugin_approval=approval))
        tool = MCPTool(client, MCPToolInfo("demo", "demo", {}, True))

        async def call():
            if managed:
                return await tool._call_managed(client, {})
            return await client.call_tool("demo", {}, allow_reconnect=False)

        client.healthy = True
        sent = []

        class Pipe:
            async def request(self, payload):
                sent.append(payload)
                await asyncio.Event().wait()

        client.transport = Pipe()
        async with client._request_lock:
            result = await call()
            assert result.is_error and "排队" in result.content
            assert client.healthy and not sent
            approval.current.assert_not_called()
        result = await call()
        approval.current.assert_called_once_with()
        assert result.is_error and not client.healthy and len(sent) == 1
        assert not client._request_lock.locked()

    asyncio.run(run())


def test_one_archive_verification_per_projection(tmp_path, monkeypatch):
    rt = new_session_runtime(tmp_path)
    conv = Conversation()
    for i in range(5):
        conv.add_assistant("", tool_uses=[ToolUseBlock(str(i), "read", {"path": "x"})])
        conv.add_tool_result(str(i), "x" * 500_000)
    projected, _ = offload_and_snip(conv.messages(), rt)
    reads = []
    original = Path.read_bytes

    def counted(path):
        reads.append(path)
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", counted)
    assert deduplicate_results(projected, runtime=rt) != projected
    assert len(reads) == 1
    reads[0].write_bytes(b"x" * 499_999 + b"!")
    assert deduplicate_results(projected, runtime=rt) == projected
    assert len(reads) == 2


def test_successful_compaction_drops_identity_cache(tmp_path):
    class Summary(Provider):
        async def stream(self, request):
            yield TextDelta("<summary>Completed writes. Further steps pending.</summary>")
            yield StreamEnd()

    async def run():
        rt = new_session_runtime(tmp_path)
        mgr = ContextManager(Summary(), rt, context_window=300_000)
        conv = Conversation()
        for i in range(32):
            conv.add_user("Next")
            use = ToolUseBlock(str(i), "write", {"path": f"{i}.txt", "content": "x" * 24_000})
            conv.add_assistant("Done.", tool_uses=[use])
            conv.add_tool_result(str(i), "Success")
            conv.add_assistant("Completed.")
        projected, _ = await mgr.aprepare_messages(conv)
        assert rt.replacements.elided_messages
        assert await mgr.acompact(conv, [], messages=projected)
        assert not rt.replacements.elided_messages

    asyncio.run(run())


def test_released_controller_drops_history_but_borrowed_journal_still_works(tmp_path):
    controller = SessionController(tmp_path)
    agent = controller.create_agent(Provider(), new_default_registry(tmp_path), "system", cwd=str(tmp_path))
    controller.submit_user("test", attachment_context="X" * 250_000)
    identity = controller.identity
    journal = agent.execution_journal
    rid = journal.begin(controller.conversation.messages(), {})
    original = weakref.ref(controller.conversation.history[0])
    live_dbs = journal._live_dbs
    controller.release_finished()
    assert controller.identity == identity and not controller._journals
    assert controller.writer is None and controller._file_history is None
    assert journal.get(rid)["messages"][0]["content"] == "test"
    del agent, journal
    gc.collect()
    assert not live_dbs and original() is None


@pytest.mark.parametrize("value", [
    "DB_PASSWORD='fixture-value-123'", "api_key: fixture-value-123",
    "Cookie: session=fixture-value", "Authorization: Bearer abcdefghijklmno12345",
    "https://user:fixture-value@host.test/path", "?token=fixture-value-123",
    "AKIA" + "A" * 16, "ASIA" + "A" * 16, "sk-" + "x" * 24,
    "-----BEGIN PRIVATE KEY-----\n" + "A" * 36 + "\n-----END PRIVATE KEY-----",
    "session_secret =\n'fixture-value-123'", "密码 password: fixture-value",
])
def test_large_log_masks_like_short_input(value):
    from codepulse.secret_guard import redact
    padding = "Build 03: step complete.\n" * 250
    expected, hits = redact(value)
    assert hits > 0
    assert redact(padding + value) == (padding + expected, hits)


def test_live_append_respects_selection_and_closed_fence_contents():
    from PySide6.QtGui import QTextCursor
    from PySide6.QtWidgets import QApplication
    from codepulse.desktop.chat.desktop_chat import ChatMessage

    app = QApplication.instance() or QApplication([])
    row = ChatMessage("assistant", "10:00")
    row._generating = True
    row.set_width(760)
    row._append_markdown("select this", live=True)
    cursor = row.body.textCursor()
    cursor.setPosition(0)
    cursor.setPosition(6, QTextCursor.MoveMode.KeepAnchor)
    row.body.setTextCursor(cursor)
    row._append_markdown(" suffix", live=True)
    assert row.body.textCursor().selectedText() == "select"
    assert row.body.toPlainText() == "select this suffix"
    code = "return functionName(value, 42)\n" * 100
    row._append_markdown("\n\n" + "\x60" * 3 + "python\n" + code, live=True)
    row._append_markdown("\x60" * 3, live=True)
    assert row._code_buttons[-1]._code_text == code.rstrip()
    assert not row.body._inline_codes
    row.deleteLater()
    app.processEvents()
