"""Regression coverage for journal durability, writer ownership and large cards."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from codepulse import checkpoint_store
from codepulse.execution import ExecutionJournal, RecoveryBlocked
from codepulse.llm import Message, ToolCallComplete, ToolResultBlock, ToolUseBlock
from codepulse.sessions import _message_to_dict


def _exchange(size=6000):
    return [
        Message("user", "Question"),
        Message("assistant", "", tool_uses=[ToolUseBlock("call", "read", {"path": "example.txt"})]),
        Message("user", "", tool_results=[ToolResultBlock("call", "x" * size)]),
        Message("assistant", "Answer"),
    ]


def test_tool_nodes_survive_reopen_mixed_history_and_collection(tmp_path):
    messages = _exchange()
    expected = [_message_to_dict(m) for m in messages]
    journal = ExecutionJournal(tmp_path)
    try:
        # Seed an actual old-style chain including a tool call. Readers must
        # understand both generations, even within a single linked list.
        store = journal.messages
        legacy = store.save(expected[:2])
        mixed = store.put_journal_node(legacy, expected[2])
        assert store.load(mixed) == expected[:3]
        assert store.chain_counts(mixed)[mixed] == 3
        rid = journal.begin(messages, {})
        journal.checkpoint(rid, messages, status="interrupted")
        with journal.connect() as db:
            db.execute("UPDATE executions SET messages=? WHERE id=?", (json.dumps({"tail": mixed}), rid))
        old = time.time() - 90_000
        for path in store.directory.glob("*.json"):
            os.utime(path, (old, old))
        for i in range(2):
            m = [Message("user", str(i))]
            journal.checkpoint(journal.begin(m, {}), m, status="answered")
        assert journal.prune_completed(keep=1) == 1
    finally:
        journal.close()
    reopened = ExecutionJournal(tmp_path)
    try:
        assert reopened.get(rid)["messages"] == expected[:3]
        # Successful content verification is required on every reload.
        path = reopened.messages._path(mixed)
        path.write_bytes(path.read_bytes().replace(b"xxxxx", b"yyyyy"))
        with pytest.raises(ValueError, match="校验"):
            reopened.get(rid)
    finally:
        reopened.close()


def test_tool_checkpoint_write_failure_does_not_publish_partial_history(tmp_path, monkeypatch):
    messages = _exchange()
    j = ExecutionJournal(tmp_path)
    try:
        rid = j.begin(messages[:1], {})
        before = set(j.messages.directory.iterdir())
        with monkeypatch.context() as mp:
            def fail(_fd):
                raise OSError("simulated sync failure")

            mp.setattr(os, "fsync", fail)
            with pytest.raises(OSError, match="sync failure"):
                j.checkpoint(rid, messages[:2])
        assert before == set(j.messages.directory.iterdir())
        assert j.get(rid)["messages"] == [_message_to_dict(messages[0])]
        j.checkpoint(rid, messages)
        assert len(list(j.messages.directory.glob("*.json"))) == 6
        assert j.get(rid)["messages"] == [_message_to_dict(m) for m in messages]
    finally:
        j.close()


def test_process_exit_after_tool_checkpoint_preserves_unconfirmed_write(tmp_path):
    program = """
import os
import sys
from codepulse.execution import ExecutionJournal
from codepulse.llm import Message, ToolCallComplete, ToolUseBlock

journal = ExecutionJournal(sys.argv[1])
messages = [Message("user", "persist")]
rid = journal.begin(messages, {}, "exit-test")
args = {"path": "a.txt", "content": "example"}
messages.append(Message("assistant", "", tool_uses=[ToolUseBlock("one", "write", args)]))
journal.checkpoint(rid, messages)
journal.intent(rid, ToolCallComplete("one", "write", args), False)
os._exit(0)
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    subprocess.run([sys.executable, "-B", "-c", program, str(tmp_path)], env=env, check=True, timeout=30)
    j = ExecutionJournal(tmp_path)
    try:
        record = j.get("exit-test")
        assert record["messages"][-1]["tool_uses"][0]["name"] == "write"
        assert record["steps"][0]["status"] == "running"
        with pytest.raises(RecoveryBlocked):
            j.restore("exit-test")
    finally:
        j.close()


def test_large_tool_payload_still_deduplicates_across_parents(tmp_path):
    s = checkpoint_store.MessageStore(tmp_path)
    result = _message_to_dict(_exchange(20000)[2])
    a = s.put_journal_node(None, result)
    b = s.put_journal_node(a, result)
    assert s._read(a)["message"] == s._read(b)["message"]
    assert len(list(s.directory.glob("*.json"))) == 3
    assert s.load(b) == [result, result]


def test_simultaneous_step_writes_are_durable_and_independent_of_reads(tmp_path):
    first, second = ExecutionJournal(tmp_path), ExecutionJournal(tmp_path)
    try:
        assert first._step_lock is second._step_lock
        rid = first.begin([Message("user", "question")], {})
        barrier = threading.Barrier(6)
        result = SimpleNamespace(content="ok", is_error=False, code="ok", verification=None)

        def run(i):
            journal = first if i % 2 else second
            call = ToolCallComplete(str(i), "read", {"path": f"{i}.txt"})
            barrier.wait(timeout=10)
            journal.intent(rid, call, True)
            other = second if journal is first else first
            assert any(r["tool_id"] == str(i) for r in other.get(rid)["steps"])
            journal.complete(rid, call, result)

        with ThreadPoolExecutor(6) as pool:
            list(pool.map(run, range(6)))
            with first._step_lock:
                assert pool.submit(second.get, rid).result(timeout=3)["status"] == "running"
        # 重复 tool_id 不再抛裸唯一键错误，也不能把已完成的步骤改回 running（审计 P1-1）。
        assert first.intent(rid, ToolCallComplete("1", "read", {}), True) is False
        assert {s["tool_id"]: s["status"] for s in first.get(rid)["steps"]}["1"] == "completed"
        second.intent(rid, ToolCallComplete("mut", "write", {"path": "x"}), False)
        steps = first.get(rid)["steps"]
        assert len(steps) == 7 and all(s["status"] == "completed" for s in steps[:6])
        with pytest.raises(RecoveryBlocked):
            first.restore(rid)
    finally:
        first.close()
        second.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 handle validation")
def test_windows_mismatched_handle_rejected_before_read(tmp_path, monkeypatch):
    store = checkpoint_store.MessageStore(tmp_path)
    key = store._put({"value": "safe"})
    outside = tmp_path / "elsewhere"
    outside.write_bytes(store._path(key).read_bytes())
    original = Path.open

    def redirected(path, *args, **kw):
        return original(outside, *args, **kw)

    monkeypatch.setattr(Path, "open", redirected)
    with pytest.raises(ValueError, match="越界"):
        store._read(key)


@pytest.mark.parametrize("ending", ["", "\n"])
def test_literal_single_card_keeps_verbatim_text_colours_and_copy(ending):
    from PySide6.QtWidgets import QApplication
    from codepulse.desktop.chat.desktop_chat import ChatMessage

    app = QApplication.instance() or QApplication([])
    row = ChatMessage("assistant", "")
    row._generating = True
    row.set_width(760)
    code = "return call(42)\n" * 600 + "print('你好')\n# https://example.com\n"
    fence = chr(96) * 3
    try:
        row._append_markdown(fence + "python\n" + code + fence + ending, live=True)
        assert row._markdown_stream.parses == 0
        assert row.body.toPlainText() == code.rstrip()
        assert row.body.document().firstBlock().begin().fragment().text() == "return"
        assert not row.body.document().lastBlock().begin().fragment().charFormat().isAnchor()
        assert row._code_buttons[0]._code_text == code.rstrip()
        assert not row._md_pending
        row._append_markdown("\n\n**after**", done=True)
        assert row.body.toPlainText().endswith("after")
        assert row._code_buttons[0]._code_text == code.rstrip()
    finally:
        row.deleteLater()
        app.processEvents()


def test_multiple_sections_do_not_take_single_fence_shortcut():
    from codepulse.desktop.chat.desktop_stream import MarkdownStream

    fence = chr(96) * 3
    code = fence + "python\n" + "return call(42)\n" * 600 + fence + "\n"
    assert MarkdownStream._standalone_fence(code + "more\n" + code) is None
    assert MarkdownStream._standalone_fence(code + "more\n") is None


def test_failed_large_render_restores_layout(monkeypatch):
    from PySide6.QtWidgets import QApplication
    from codepulse.desktop.chat.desktop_chat import ChatMessage

    app = QApplication.instance() or QApplication([])
    row = ChatMessage("assistant", "")
    row.set_width(760)

    def fail(*args, **kwargs):
        raise ValueError("format failure")

    try:
        monkeypatch.setattr(row, "_highlight_code_blocks", fail)
        with pytest.raises(ValueError, match="format failure"):
            row._append_markdown("~~~python\n" + "print(1)\n" * 700, live=True)
        assert row.body.document().isLayoutEnabled()
        assert not row._in_md_append
    finally:
        row.deleteLater()
        app.processEvents()
