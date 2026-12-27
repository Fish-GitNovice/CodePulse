"""Regression coverage for coupled journal, cache, recovery and transport state."""
import json
import os
import sqlite3
from types import SimpleNamespace

import pytest

from codepulse.conversation import Conversation
from codepulse.execution import ExecutionJournal, RecoveryBlocked, result_status
from codepulse.llm import Message, Request, StreamEnd, TextDelta, ToolCallComplete, ToolResultBlock, ToolUseBlock
from codepulse.permission.sandbox import PathSandbox
from codepulse.tool.apply_patch import ApplyPatch
from codepulse.tool.base import Result
from codepulse.tool.files import ReadFile


@pytest.fixture
def journal(tmp_path):
    ledger = ExecutionJournal(tmp_path)
    try:
        yield ledger
    finally:
        ledger.close()


@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("pending_status", ["running", "uncertain"])
def test_pruning_keeps_pending_writes_and_ancestors_until_resolved(journal, automatic, pending_status):
    history = [Message("user", "save")]
    parent = journal.begin(history, {})
    journal.checkpoint(parent, history, status="partial")
    child = journal.begin(history, {"resumed_from": parent})
    call = ToolCallComplete("w", "write", {"path": "version.txt", "content": "version"})
    assert journal.intent(child, call, False)
    if pending_status == "uncertain":
        journal.interrupt(child)
    journal.checkpoint(child, history, status="failed")
    if automatic:
        journal._KEEP_COMPLETED = 1
    for _ in range(3):
        run = journal.begin(history, {})
        journal.checkpoint(run, history, status="answered")
    if not automatic:
        journal.prune_completed(keep=1)
    assert journal.get(child)["steps"][0]["status"] == pending_status
    assert journal.get(parent)["report"]["resumed_by"] == child
    assert journal.get(run)["status"] == "answered"
    journal.resolve(child, "w", "not_applied")
    journal.prune_completed(keep=1)
    with pytest.raises(ValueError):
        journal.get(child)


def test_retry_requires_lease_and_only_repairs_local_stopped_run(journal, tmp_path):
    history = [Message("user", "read and write")]
    stopped = journal.begin(history, {})
    live = journal.begin(history, {})
    for tool in ("read", "write"):
        assert journal.intent(stopped, ToolCallComplete(tool, tool, {}), tool == "read")
    other = ExecutionJournal(tmp_path)
    try:
        with journal.claim(stopped):
            journal.defer_interrupt(stopped)
            assert other.reconcile_stale_runs() == 0
        writer = sqlite3.connect(journal.path)
        try:
            writer.execute("BEGIN IMMEDIATE")
            assert other.reconcile_stale_runs() == 0
        finally:
            writer.rollback()
            writer.close()
        assert other.reconcile_stale_runs() == 1
        assert journal.reconcile_stale_runs() == 0
        assert journal.get(live)["status"] == "running"
        recovered = journal.get(stopped)
        assert recovered["status"] == "interrupted"
        assert [s["status"] for s in recovered["steps"]] == ["not_applied", "uncertain"]
        with pytest.raises(RecoveryBlocked):
            journal.restore(stopped)
    finally:
        other.close()


@pytest.mark.parametrize("already_finished", [False, True])
def test_next_turn_retries_fallback_without_replacing_a_committed_turn(journal, already_finished):
    history = [Message("user", "read")]
    run = journal.begin(history, {})
    journal.defer_interrupt(run)
    if already_finished:
        journal.checkpoint(run, history, status="answered")
    journal.begin(history, {})
    assert journal.get(run)["status"] == ("answered" if already_finished else "interrupted")


@pytest.mark.asyncio
async def test_real_writer_blocks_both_terminal_updates_then_next_turn_repairs(journal, tmp_path, monkeypatch):
    from test_harness_audit_regressions import build

    agent = build(tmp_path, "first", "second")
    agent.execution_journal = journal
    conv = Conversation()
    conv.add_user("请回复 first。")
    checkpoint = journal.checkpoint
    borrow = journal._borrow_db
    writer = sqlite3.connect(journal.path, check_same_thread=False)

    def hold_before_commit(*args, **kwargs):
        if kwargs.get("status", "running") != "running" and not writer.in_transaction:
            writer.execute("BEGIN IMMEDIATE")
        return checkpoint(*args, **kwargs)

    try:
        with monkeypatch.context() as patch:
            # Keep both failures real, but skip the production busy timeouts.
            patch.setattr(journal, "_borrow_db", lambda timeout: borrow(0))
            patch.setattr(journal, "checkpoint", hold_before_commit)
            events = [event async for event in agent.run(conv)]
            stopped = agent.execution_id
            assert writer.in_transaction
            assert events[-1].stop_reason == "persistence_failed" and events[-1].err
            assert journal.get(stopped)["status"] == "running"
    finally:
        writer.rollback()
        writer.close()
    conv.add_user("请回复 second。")
    events = [event async for event in agent.run(conv)]
    assert events[-1].outcome == "answered"
    assert journal.get(stopped)["status"] == "interrupted"
    assert journal.get(agent.execution_id)["status"] == "answered"
    assert journal.reconcile_stale_runs() == 0


@pytest.mark.parametrize("deferred", [False, True])
def test_stale_interrupt_does_not_touch_new_owners_steps(journal, deferred):
    run = journal.begin([Message("user", "save")], {})
    assert journal.intent(run, ToolCallComplete("w", "write", {}), False)
    if deferred:
        journal.defer_interrupt(run)
    with journal.connect() as db:
        db.execute("UPDATE executions SET owner='other-owner' WHERE id=?", (run,))
    if deferred:
        journal.begin([Message("user", "next")], {})
    else:
        assert journal.interrupt(run) == 0
    record = journal.get(run)
    assert record["status"] == "running"
    assert record["steps"][0]["status"] == "running"


def test_rejected_checkpoints_and_resumes_do_not_leak_history(journal):
    history = [Message("user", "save")]
    parent = journal.begin(history, {})
    journal.checkpoint(parent, history, status="partial")
    child = journal.begin(history, {"resumed_from": parent})
    for n in range(5):
        with pytest.raises(RecoveryBlocked):
            journal.checkpoint(f"missing-{n}", history, status="completed")
        with pytest.raises(RecoveryBlocked):
            journal.begin(history, {"resumed_from": parent})
    assert set(journal._prefixes) == {child}
    assert journal.get(parent)["report"]["resumed_by"] == child


def test_caught_resume_rejection_cannot_commit_orphan_in_outer_transaction(journal):
    history = [Message("user", "resume")]
    parent = journal.begin(history, {})
    journal.checkpoint(parent, history, status="partial")
    first = journal.begin(history, {"resumed_from": parent})
    with journal.connect():
        sibling = journal.begin(history, {})
        with pytest.raises(RecoveryBlocked):
            journal.begin(history, {"resumed_from": parent}, run_id="second")
    assert journal.get(sibling)["status"] == "running"
    assert journal.get(parent)["report"]["resumed_by"] == first
    with pytest.raises(ValueError):
        journal.get("second")


def test_nested_success_still_belongs_to_callers_transaction(journal):
    with pytest.raises(RuntimeError, match="abort"):
        with journal.connect():
            run = journal.begin([Message("user", "resume")], {})
            raise RuntimeError("abort")
    with pytest.raises(ValueError):
        journal.get(run)
    assert run not in journal._prefixes


def test_rolled_back_steering_can_still_be_marked_processed(journal):
    history = [Message("user", "start")]
    run = journal.begin(history, {})
    sid = journal.accept_steering(run, "update")
    assert sid
    history.append(Message("user", "update", steering_id=sid))
    with pytest.raises(RuntimeError, match="abort"):
        with journal.connect():
            journal.checkpoint(run, history)
            raise RuntimeError("abort")
    assert journal.get(run)["steering"][0]["status"] == "pending"
    journal.checkpoint(run, history)
    assert journal.get(run)["steering"][0]["status"] == "processed"


def test_reusing_agent_after_resume_keeps_single_parent_link(tmp_path, journal):
    from test_agent_maturity import collect
    from test_backend_chain import Provider, agent_for

    conv = Conversation()
    conv.add_user("原任务")
    parent = journal.begin(conv.messages(), {"task_goal": "原任务"})
    journal.checkpoint(parent, conv.messages(), status="interrupted")
    provider = Provider([[TextDelta("收到。"), StreamEnd()] for _ in range(3)])
    agent = agent_for(tmp_path, provider)
    agent.execution_journal = journal
    agent.resume_execution_id = parent
    collect(agent, conv)
    first = agent.execution_id
    assert journal.get(first)["policy"]["resumed_from"] == parent
    for goal in ("介绍一下当前版本。", "解释编译器的用途。"):
        conv.add_user(goal)
        collect(agent, conv)
        row = journal.get(agent.execution_id)
        assert not row["policy"].get("resumed_from")
        assert row["report"]["goal"]["original"] == goal
    assert journal.get(parent)["report"]["resumed_by"] == first


@pytest.mark.asyncio
@pytest.mark.parametrize("offset", [1, 2])
async def test_read_rechecks_content_when_size_and_timestamp_are_preserved(tmp_path, offset):
    path = tmp_path / "state.txt"
    path.write_bytes(b"head\nold")
    tool = ReadFile(tmp_path, sandbox=PathSandbox(tmp_path))
    before = await tool.execute({"path": path.name})
    st = path.stat()
    path.write_bytes(b"head\nnew")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert path.stat().st_mtime_ns == st.st_mtime_ns
    after = await tool.execute({"path": path.name, "offset": offset})
    assert after.code == "ok" and "new" in after.content and "old" not in after.content
    assert before.data_version != after.data_version
    if offset == 1:
        assert (await tool.execute({"path": path.name})).code == "already_read"


@pytest.mark.parametrize("mode", ["receipt_only", "checkpoint", "legacy"])
def test_restore_keeps_result_identity_across_checkpoint_boundaries(journal, mode):
    history = [Message("user", "read"), Message("assistant", "", tool_uses=[
        ToolUseBlock("r", "read", {"path": "state.txt"})])]
    run = journal.begin(history, {})
    call = ToolCallComplete("r", "read", {"path": "state.txt"})
    assert journal.intent(run, call, True)
    receipt = Result("state", data_version="v1", archive_path="archive.txt")
    journal.complete(run, call, receipt)
    if mode != "receipt_only":
        block = ToolResultBlock("r", "state", archive_path="archive.txt", raw_hash="digest",
                                data_version="v1", env_key=journal.project)
        history.append(Message("user", "", tool_results=[block]))
    if mode == "legacy":
        with journal.connect() as db:
            db.execute("UPDATE steps SET result=? WHERE run_id=?", (json.dumps({"content": "state"}), run))
    journal.checkpoint(run, history, status="interrupted")
    restored, _ = journal.restore(run)
    saved = restored.history[-1].tool_results[0]
    assert (saved.data_version, saved.env_key, saved.archive_path) == ("v1", journal.project, "archive.txt")
    assert saved.execution_status == "completed"
    if mode != "receipt_only":
        assert saved.raw_hash == "digest"


@pytest.mark.asyncio
async def test_patch_mismatch_is_safe_only_before_any_file_is_committed(tmp_path, journal):
    for name in ("a", "b"):
        (tmp_path / name).write_text("old\n", encoding="utf-8")
    args = {"patch": "*** Begin Patch\n*** Update File: a\n@@\n-old\n+new\n"
                     "*** Update File: b\n@@\n-missing\n+new\n*** End Patch"}
    run = journal.begin([Message("user", "patch")], {})
    call = ToolCallComplete("patch", "apply_patch", args)
    assert journal.intent(run, call, False)
    result = await ApplyPatch(tmp_path, sandbox=PathSandbox(tmp_path)).execute(args)
    assert result.code == "match_count"
    assert all((tmp_path / name).read_text() == "old\n" for name in ("a", "b"))
    journal.complete(run, call, result)
    journal.interrupt(run)
    _, record = journal.restore(run)
    assert record["steps"][0]["status"] == "failed"
    assert result_status(Result("ambiguous", True, "match_count")) == "uncertain"


@pytest.mark.asyncio
async def test_compat_stream_keeps_first_nonempty_response_id():
    from codepulse.config import _config_from_mapping
    from codepulse.llm import new_provider
    from test_provider_tools import FakeResponses, FakeStream

    cfg = _config_from_mapping({"providers": [
        {"use": "zhipu", "api_key": "offline", "model": "glm-5.3-flash"}]}).providers[0]
    provider = new_provider(cfg)
    from codepulse.runtime_services import close_provider
    await close_provider(provider)
    chunks = [
        SimpleNamespace(id="", usage=None, choices=[]),
        SimpleNamespace(id="first", model="test-model", usage=None, choices=[SimpleNamespace(
            delta=SimpleNamespace(content="ok", tool_calls=[]), finish_reason="stop")]),
        SimpleNamespace(id="trailing", usage=None, choices=[]),
    ]
    client = FakeResponses(FakeStream(chunks))
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=client))
    events = [event async for event in provider.stream(Request(messages=[Message("user", "hello")]))]
    assert (events[-1].response_model, events[-1].response_id) == ("test-model", "first")
