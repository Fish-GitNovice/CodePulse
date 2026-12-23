"""Behavioural tests for reducing work in parallel read batches."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest

from codepulse.compact import layer1, new_session_runtime
from codepulse.execution import ExecutionJournal
from codepulse.llm import Message, ToolCallComplete, ToolResultBlock, ToolUseBlock
from codepulse.prompt.scoped import ScopedInstructions


def test_root_read_retires_scoped_entries_but_directory_still_loads_rules(tmp_path, monkeypatch):
    from codepulse.memory import instructions

    folder = tmp_path / "src"
    folder.mkdir()
    (folder / "AGENTS.md").write_text("use four spaces", encoding="utf-8")
    rules = ScopedInstructions(tmp_path)
    assert rules.observe(rules.load("src/a.py", strict=False))
    assert "use four spaces" in rules.render()
    with monkeypatch.context() as mp:
        mp.setattr(instructions, "load_instructions", lambda *a, **kw: pytest.fail("unexpected scan"))
        empty = rules.load("app.py", strict=False)
        assert empty == (str(tmp_path.resolve()), "", sha256(b"").hexdigest())
        assert not rules.observe(empty)
        assert not rules.render()
    assert "use four spaces" in rules.load("src", strict=False)[1]
    assert "use four spaces" in rules.load("src/a.py", strict=True)[1]
    assert rules.load(str(tmp_path.parent / "outside"), strict=False) is None


@pytest.mark.parametrize("length,expected", [(8000, 0), (8001, 1)])
def test_archive_reread_threshold_is_preserved(tmp_path, monkeypatch, length, expected):
    runtime = new_session_runtime(tmp_path)
    target = runtime.tool_results_dir / "existing"
    target.write_text("x" * length, encoding="utf-8")
    calls = []
    original = layer1._archive_target

    def track(*args):
        calls.append(args)
        return original(*args)

    monkeypatch.setattr(layer1, "_archive_target", track)
    messages = [
        Message("assistant", "", tool_uses=[ToolUseBlock("r", "read", {"path": str(target)})]),
        Message("user", "", tool_results=[ToolResultBlock("r", "x" * length)]),
    ]
    layer1.offload_and_snip(messages, runtime)
    assert len(calls) == expected
    assert sum(runtime.replacements.archive_reads.values()) == expected
    assert list(target.parent.iterdir()) == [target]


def test_total_budget_can_still_spill_short_items(tmp_path):
    runtime = new_session_runtime(tmp_path)
    runtime.message_result_chars = 10000
    messages = [Message("user", "", tool_results=[
        ToolResultBlock("left", "l" * 7000), ToolResultBlock("right", "r" * 7000),
    ])]
    projected, count = layer1.offload_and_snip(messages, runtime)
    assert count > 0 and projected[0].tool_results[0].archive_path
    assert not messages[0].tool_results[0].archive_path


@pytest.mark.parametrize("failure", [False, True])
def test_queued_small_receipts_commit_or_fail_together(tmp_path, monkeypatch, failure):
    journal = ExecutionJournal(tmp_path)
    try:
        rid = journal.begin([Message("user", "read")], {})
        calls = [ToolCallComplete(str(i), "read", {"path": str(i)}) for i in range(16)]
        for call in calls:
            journal.intent(rid, call, True)
        batches = []
        original = journal.connect

        @contextmanager
        def observed(**kwargs):
            with original(**kwargs) as db:
                yield db
                batches.append(db.execute("SELECT count(*) FROM steps WHERE status='completed'").fetchone()[0])
                if failure:
                    raise sqlite3.OperationalError("commit failed")

        with monkeypatch.context() as mp, ThreadPoolExecutor(len(calls)) as pool:
            mp.setattr(journal, "connect", observed)
            with journal._step_lock:
                jobs = [
                    pool.submit(journal.complete, rid, call, SimpleNamespace(
                        content=call.tool_id, code="ok", is_error=False, verification=None))
                    for call in calls
                ]
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    with journal._step_ready:
                        if len(journal._pending_steps) == len(calls):
                            break
                    time.sleep(.001)
                assert not any(job.done() for job in jobs)
            for job in jobs:
                if failure:
                    with pytest.raises(sqlite3.OperationalError, match="commit failed"):
                        job.result(timeout=5)
                else:
                    job.result(timeout=5)
        assert batches == [len(calls)] and not journal._pending_steps
        journal.close()
        steps = journal.get(rid)["steps"]
        assert len(steps) == len(calls)
        if failure:
            assert all(step["status"] == "running" and step["result"] is None for step in steps)
        else:
            assert all(json.loads(step["result"])["content"] == step["tool_id"] for step in steps)
    finally:
        journal.close()
