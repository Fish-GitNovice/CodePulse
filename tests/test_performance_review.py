"""Regression coverage for archive recovery, bounded work and event delivery."""

import asyncio
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from codepulse import filehistory, sessions
from codepulse.conversation import Conversation
from codepulse.filehistory import FileHistory
from codepulse.llm import Message, ToolResultBlock, ToolUseBlock
from codepulse.session.controller import SessionController


@pytest.mark.parametrize("corrupt", ["{", '{"tracked": {}, "snapshots": [{"backups": {}}]}', None])
def test_invalid_index_preserves_original_and_backups(tmp_path, corrupt):
    path = tmp_path / "file.txt"
    path.write_bytes(b"original")
    hist = FileHistory(tmp_path, "index")
    hist.make_snapshot([], "turn")
    hist.track_edit(path.name)
    index = hist.directory / "checkpoints.json"
    backup, = hist.directory.glob("*.bak")
    if corrupt is None:
        index.unlink()
    else:
        index.write_text(corrupt, encoding="utf8")
    reopened = FileHistory(tmp_path, "index")
    with pytest.raises(ValueError):
        reopened.make_snapshot([], "next")
    assert backup.read_bytes() == b"original"
    assert (index.read_text(encoding="utf8") if index.exists() else None) == corrupt


def test_unreadable_file_is_never_a_deletion_or_backfilled(tmp_path, monkeypatch):
    path = tmp_path / "file.txt"
    path.write_bytes(b"initial")
    hist = FileHistory(tmp_path, "stat")
    hist.track_edit(path.name)
    stat = Path.stat

    def deny(self, *args, **kwargs):
        if self.name == path.name:
            raise PermissionError("temporary lock")
        return stat(self, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "stat", deny)
        hist.make_snapshot([], "blocked")
    reopened = FileHistory(tmp_path, "stat")
    reopened.commit_edit(reopened.prepare_edit(path.name))
    path.write_bytes(b"later edit")
    assert path.name not in reopened.snapshots[0].backups
    reopened.rewind(0)
    assert path.read_bytes() == b"later edit"


def test_same_mtime_and_size_do_not_reuse_stale_bytes(tmp_path):
    path = tmp_path / "file.txt"
    path.write_bytes(b"old")
    hist = FileHistory(tmp_path, "mtime")
    hist.track_edit(path.name)
    st = path.stat()
    path.write_bytes(b"new")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    hist.make_snapshot([], "new")
    path.write_bytes(b"end")
    hist.rewind(0)
    assert path.read_bytes() == b"new"


def test_evicted_prefix_and_incomplete_collection(tmp_path, monkeypatch):
    monkeypatch.setattr(filehistory, "MAX_SNAPSHOTS", 2)
    hist = FileHistory(tmp_path, "chain")
    messages = []
    read = Mock(side_effect=OSError("busy"))
    monkeypatch.setattr(hist.store, "_read", read)
    for i in range(4):
        messages.append(Message(role="user", content=str(i)))
        hist.make_snapshot(messages, str(i))
    read.assert_not_called()
    before = set(hist.store.directory.glob("*.json"))
    hist.store.collect([hist.snapshots[-1].message_ref])
    assert before and before == set(hist.store.directory.glob("*.json"))


@pytest.mark.parametrize("complete", [False, True])
def test_resume_partial_tool_chain_with_hot_and_cold_caches(tmp_path, monkeypatch, complete):
    root = str(tmp_path)
    calls = [ToolUseBlock(key, "read", {}, "{}") for key in ("a", "b")]
    conv = Conversation([Message(role="user", content="first"),
                         Message(role="assistant", content="pending", tool_uses=calls)])
    sessions.save_session(root, "resume", conv)
    path = sessions.get_session_file_path(root, "resume")
    original = path.read_bytes()
    for cache in ("hot", "cold"):
        if cache == "cold":
            monkeypatch.setenv("CODEPULSE_CACHE_DIR", str(tmp_path / cache))
        meta, saved = sessions.load_session(root, "resume")
        assert [m.content for m in saved.history] == ["first"]
        assert meta.needs_recovery and "pending" not in meta.preview
    with sessions.Writer(root, "resume") as writer:
        writer.patch((0, 1, "user", {"turn_status": "answered"}))
        writer.append(Message(role="user", content="", tool_results=[ToolResultBlock("a", "ok")]))
        if complete:
            writer.append(Message(role="user", content="", tool_results=[ToolResultBlock("b", "ok")]))
        writer.append(Message(role="user", content="next"))
        writer.append(Message(role="assistant", content="answer"))
    assert path.read_bytes().startswith(original)
    meta, saved = sessions.load_session(root, "resume")
    assert not meta.needs_recovery
    assert len(saved.history) == (6 if complete else 3)
    assert saved.history[0].turn_status == "answered"
    assert [m.content for m in saved.history[-2:]] == ["next", "answer"]


def test_save_validates_serialized_snapshot_without_reading_it_back(tmp_path, monkeypatch):
    root = str(tmp_path)
    conv = Conversation([Message(role="user", content="hello")])
    with monkeypatch.context() as mp:
        mp.setattr(sessions._ArchiveReplay, "feed_file", lambda *_: pytest.fail("snapshot reread"))
        meta = sessions.save_session(root, "new", conv)
    assert meta.message_count == 1
    assert sessions.load_session(root, "new")[1].history[0].content == "hello"


def test_message_status_updates_replay_incrementally(tmp_path, monkeypatch):
    root = str(tmp_path)
    controller = SessionController(root)
    controller.conversation.add_user("first")
    controller.conversation.add_assistant("a" * 100_000)
    controller.save()
    path = controller.writer.path
    sid = controller.writer.session_id
    sessions.load_session(root, sid)
    size = path.stat().st_size
    controller.conversation.patch_message(-1, turn_status="failed", turn_error="error")
    controller.conversation.patch_message(-1, completion_report={"summary": "partial"})
    controller.close()
    assert path.stat().st_size - size < 2048
    for cache in ("hot", "cold"):
        if cache == "cold":
            monkeypatch.setenv("CODEPULSE_CACHE_DIR", str(tmp_path / cache))
        last = sessions.load_session(root, sid)[1].history[-1]
        assert last.turn_status == "failed" and last.turn_error == "error"
        assert last.completion_report == {"summary": "partial"}


def test_legacy_stats_survive_migration(tmp_path):
    root = str(tmp_path)
    path = sessions.sessions_dir(root) / "legacy.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"id": "legacy", "title": "legacy", "usage": [100, 10, 20, 0],
                                "messages": [{"role": "user", "content": "first"}]}))
    assert sessions.load_session(root, "legacy")[1].usage == (100, 10, 20, 0)
    with sessions.Writer(root, "legacy") as writer:
        writer.append(Message(role="assistant", content="ok"))
    assert sessions.load_session(root, "legacy")[1].usage == (100, 10, 20, 0)


def test_expired_preview_budget_and_live_metadata(tmp_path):
    root = str(tmp_path)
    path = sessions.get_session_file_path(root, "preview")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"role": "user", "content": "first", "ts": time.time()}) + "\n")
    deferred = []
    listed = sessions.list_sessions(root, fast_uncached_bytes=65536, deferred=deferred, preview_deadline=0)
    assert len(listed) == len(deferred) == 1
    sessions.warm_jsonl_meta(root, *deferred.pop())
    assert sessions.list_sessions(root, deferred=deferred, preview_deadline=0)[0].title == "first"
    assert not deferred
    live = [Message(role="user", content="first"), Message(role="assistant", content="unsaved")]
    assert sessions.list_sessions(root, live={"preview": live})[0].message_count == 2
    assert sessions.list_sessions(root)[0].message_count == 1


def test_scheduled_claim_checks_state_and_revision(tmp_path):
    from codepulse.automation.store import Store

    store = Store(tmp_path / "sched")
    spec = dict(name="x", revision="r", trigger="date")
    store.put("task", str(tmp_path), spec)
    task = store.get("task")
    store.state("task", "paused")
    assert store.begin(task, scheduled=True) is None
    store.complete_once(task)
    assert store.get("task")["state"] == "paused"
    store.put("task", str(tmp_path), dict(spec, revision="new"))
    assert store.begin(task, scheduled=True) is None
    store.complete_once(task)
    assert store.get("task")["state"] == "active"
    store.delete("task")
    assert store.begin(task, scheduled=True) is None
    assert not store.runs(str(tmp_path))


def test_usage_titles_request_counts_and_iterators(tmp_path):
    from codepulse import usage_stats as stats

    projects = [(tmp_path, "demo")]
    with sessions.Writer(str(tmp_path), "usage", model="demo") as writer:
        writer.append(Message(role="user", content="first"))
        writer.save_stats(usage=(100, 10, 10, 0))
        path = writer.path.parent / "requests.jsonl"
    records = [dict(event="response", time=time.time(), model="demo", usage_available=False)]
    path.write_text(json.dumps(records[0]) + "\n")
    initial = stats.scan_usage_dataset(projects)
    assert sum(event.requests for event in initial.dataset.events) == 1
    sessions.rename_session(str(tmp_path), "usage", "renamed")
    renamed = stats.scan_usage_dataset(projects, cached_dataset=initial.dataset,
                                       cached_fingerprint=initial.fingerprint, session_cache=initial.session_cache)
    assert renamed.changed and "renamed" in renamed.dataset.session_titles.values()
    records.append(dict(event="response", time=time.time(), model="demo", input_tokens=10, output_tokens=2))
    records.append(dict(event="response", time=time.time(), model="gpt-4o"))
    path.write_text("".join(json.dumps(rec) + "\n" for rec in records))
    scanned = stats.scan_usage_dataset(projects).dataset.events
    assert sum(event.requests for event in scanned) == 3
    assert all(event.cost_usd is None for event in scanned if not event.total_tokens)
    cfg = SimpleNamespace(name="demo", model="local")
    events = [stats.UsageEvent(1, "2026-01-01", 1, str(tmp_path), "demo", "s", "local", "demo", 5, 3, 0, 0)]
    assert stats.provider_usage_rows([cfg], iter(events))[0].requests == 1


def test_quota_refreshes_share_a_single_scan(tmp_path, monkeypatch):
    from codepulse import provider_quota as quota

    started, release = threading.Event(), threading.Event()

    def delayed(projects, **kwargs):
        started.set()
        assert release.wait(3)
        return SimpleNamespace(events=(), scanned_at=time.time())

    scan = Mock(side_effect=delayed)
    monkeypatch.setattr(quota, "collect_usage_dataset", scan)
    with ThreadPoolExecutor(4) as pool:
        jobs = [pool.submit(quota._get_usage_dataset, [(tmp_path, "demo")]) for _ in range(4)]
        assert started.wait(3)
        release.set()
        first = jobs[0].result()
        assert first is not None and all(job.result() is first for job in jobs)
    scan.assert_called_once()


@pytest.mark.parametrize("src", ["~~~py\r\nx = 1\r\n~~~\r\n", "   ~~~\n  example\n~~~", "~~~\nx\n~~~~\ntext"])
def test_incremental_fence_matches_full_parse(src):
    from codepulse.stream_markdown import fence_tail, stable_cut, stream_tail

    previous, code = "", None
    for pos in range(1, len(src) + 1):
        current = src[:pos]
        cut, code = stream_tail(current, previous, code)
        assert cut == stable_cut(current)
        assert code == fence_tail(current[cut:])
        previous = current[cut:]


def test_exit_without_delta_and_late_start():
    from codepulse.stream.adapt import adapt
    from codepulse.stream_contract import initialState, reduce

    state = initialState
    params = dict(processHandle="p", exitCode=1, stderr="failed")
    for event in adapt({"method": "process/exited", "params": params}, state):
        state = reduce(state, event)
    assert len(state.blocks) == 1 and state.blocks[0].done and state.blocks[0].buf == "failed"
    assert state.blocks[0].status == "failed"
    ended = reduce(initialState, {"t": "turn.end", "reason": "interrupted"})
    start = dict(t="tool.start", id="late", title="T", kind="execute", status="in_progress")
    assert reduce(ended, start) == ended


@pytest.mark.desktop
def test_merged_stream_keeps_individual_delivery_identities():
    from codepulse.desktop.chat.desktop_stream import StreamRenderer
    from codepulse.stream_contract import initialState

    renderer = SimpleNamespace(_pending_ids=set(), _pending_events=[], state=initialState,
                               replaying_history=False, requesting=SimpleNamespace(stop=lambda: None),
                               timer=SimpleNamespace(isActive=lambda: True))
    a = {"t": "text.delta", "text": "a"}
    for event in (a, {"t": "text.delta", "text": "b"}):
        StreamRenderer.apply(renderer, event)
    StreamRenderer._drain_pending(renderer)
    for event in (a, dict(a)):
        StreamRenderer.apply(renderer, event)
    StreamRenderer._drain_pending(renderer)
    assert renderer.state.blocks[0].buf == "aba"


@pytest.mark.desktop
def test_warm_failure_can_retry(tmp_path, monkeypatch):
    from codepulse.desktop.chat.desktop_conversations_sessions import _ConversationSessionsMixin

    signal = Mock()
    obj = SimpleNamespace(_closed=False, _meta_warm_seen=set(), _meta_warm_pending=[], _meta_warm_active=False,
                          _meta_warm_lock=threading.Lock(), _meta_warm_idle=threading.Event(),
                          _session_load_bridge=SimpleNamespace(meta_warmed=signal))
    obj._meta_warm_idle.set()
    warm = Mock(side_effect=[OSError("busy"), sessions.SessionMeta("s", "title", 1, 1, "", "")])
    monkeypatch.setattr(sessions, "warm_jsonl_meta", warm)
    monkeypatch.setattr(threading.Thread, "start", lambda self: self.run())
    item = (tmp_path, tmp_path / "log", "s", (), ())
    for _ in range(2):
        _ConversationSessionsMixin._schedule_meta_warm(obj, [item, item])
        assert not obj._meta_warm_seen and not obj._meta_warm_active
    assert warm.call_count == 2
    signal.emit.assert_called_once()


@pytest.mark.parametrize("cancel", [False, True])
def test_blocked_native_output_obeys_deadline(tmp_path, monkeypatch, cancel):
    from codepulse.tool import search

    killed, cancelled = threading.Event(), threading.Event()

    class Pipe:
        def __iter__(self):
            if cancel:
                cancelled.set()
            assert killed.wait(3)
            return iter(())

        def close(self):
            pass

    wait = Mock(return_value=-1)
    proc = SimpleNamespace(stdout=Pipe(), poll=lambda: -1 if killed.is_set() else None, kill=killed.set, wait=wait)
    monkeypatch.setattr(search.subprocess, "Popen", lambda *args, **kwargs: proc)
    budget = search.ScanBudget(deadline=time.monotonic() + (10 if cancel else .2))
    lines = search._rg_lines("rg", "needle", tmp_path, [str(tmp_path / "a")], budget, cancelled)
    assert list(lines) == []
    assert killed.is_set() and wait.called and budget.reasons


def test_native_and_python_search_agree_on_candidate_scope_and_limits(tmp_path):
    from codepulse.tool import search

    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "other.py").write_text("needle")
    (tmp_path / "match.py").write_text("needle \ufffd", encoding="utf8")
    args = dict(path=str(tmp_path), base=str(tmp_path), pattern="needle", glob="*.py")
    python = search.grep_sync(args)
    assert "match.py:1:needle" in python.content and "other.py" not in python.content
    if search._rg_executable():
        native = search._grep_with_rg(args, tmp_path, tmp_path, search.ScanBudget())
        assert native is not None and native.content == python.content
    (tmp_path / "big.py").write_bytes(b"needle" + b" " * search.MAX_CONTENT)
    assert search._grep_with_rg(args, tmp_path, tmp_path, search.ScanBudget()) is None
    result = search.grep_sync(args)
    assert "big.py:1:needle" in result.content and result.truncated


def test_ui_quality_can_use_published_bytes_without_reopening(tmp_path, monkeypatch):
    from codepulse.tool.base import Result
    from codepulse.ui_quality import UIQuality, probe_ui_content

    quality = UIQuality(tmp_path)
    monkeypatch.setattr(quality, "_read_probe_slices", lambda *_: pytest.fail("unexpected file read"))
    probe = probe_ui_content(tmp_path / "index.html", b" " * 600_000 + b"<script>new THREE.WebGLRenderer();</script>")
    call = SimpleNamespace(tool_id="id", tool_name="edit", arguments={"path": "index.html", "new_string": " "})
    quality.observe(call, Result("ok", ui_probe=probe))
    assert quality.active and quality.graphics


def test_write_and_edit_return_ui_flags_for_the_full_document(tmp_path):
    from codepulse.tool.files import EditFile, WriteFile

    data = '<style>body { color: red }</style><script>new THREE.WebGLRenderer();</script>'
    created = asyncio.run(WriteFile(tmp_path).execute({"path": "scene.html", "content": data}))
    edited = asyncio.run(EditFile(tmp_path).execute({"path": "scene.html", "old_string": "red", "new_string": "blue"}))
    assert not created.is_error and not edited.is_error
    assert created.ui_probe == edited.ui_probe == (True, True)


def test_other_branch_is_collected_after_eviction(tmp_path, monkeypatch):
    monkeypatch.setattr(filehistory, "MAX_SNAPSHOTS", 1)
    hist = FileHistory(tmp_path, "branch")
    hist.make_snapshot([Message(role="user", content="old")], "before")
    old_path = hist.store._path(hist.snapshots[-1].message_ref)
    hist.make_snapshot([Message(role="user", content="new")], "after")
    assert old_path.exists()  # 新写入的对象可能仍有其他读者。
    yesterday = time.time() - 90_000
    os.utime(old_path, (yesterday, yesterday))
    hist.store.collect([hist.snapshots[-1].message_ref])
    assert not old_path.exists()
    assert hist.snapshots[-1].messages[0]["content"] == "new"


def test_silent_exit_and_exit_after_output():
    from codepulse.stream.adapt import adapt
    from codepulse.stream_contract import initialState, reduce

    for prefix in ("", "partial"):
        state = initialState
        if prefix:
            state = reduce(state, dict(t="tool.start", id="proc", title="proc", kind="execute", status="in_progress"))
            state = reduce(state, dict(t="tool.update", id="proc", output=prefix))
        params = dict(processHandle="proc", exitCode=0, stdout=prefix)
        for event in adapt({"method": "process/exited", "params": params}, state):
            state = reduce(state, event)
        assert len(state.blocks) == 1 and state.blocks[0].done
        assert state.blocks[0].status == "completed" and state.blocks[0].buf == prefix
