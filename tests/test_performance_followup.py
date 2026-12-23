"""Follow-up regressions for persistence, hot paths and delayed notifications."""

import json
import os
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from codepulse import background, sessions, sessions_codec, usage_stats
from codepulse.filehistory import FileHistory
from codepulse.llm import Message, ToolResultBlock, ToolUseBlock
from codepulse.tool import search


def _contents(root, sid):
    return [msg.content for msg in sessions.load_session(str(root), sid)[1].history]


@pytest.mark.parametrize("operation", ["append", "snapshot", "replace"])
@pytest.mark.parametrize("complete", [True, False])
def test_reuse_writer_after_incomplete_chain(tmp_path, operation, complete, monkeypatch):
    calls = [ToolUseBlock(key, "read", {}, "{}") for key in ("a", "b")]
    prefix = [Message("user", "first"), Message("assistant", "pending", tool_uses=calls)]
    with sessions.Writer(tmp_path, "chain") as writer:
        if operation == "snapshot":
            writer.snapshot(prefix, "first")
        elif operation == "replace":
            writer.replace_all(prefix)
        else:
            for message in prefix:
                writer.append(message)
        writer.append(Message("user", "", tool_results=[ToolResultBlock("a", "ok")]))
        with monkeypatch.context() as mp:
            if complete:
                writer.append(Message("user", "", tool_results=[ToolResultBlock("b", "ok")]))
                mp.setattr(sessions, "_load_jsonl", lambda *a, **kw: pytest.fail("normal tool caused archive reload"))
            writer.append(Message("user", "next"))
            writer.append(Message("assistant", "done"))
    expected = ["first", "pending", "", ""] if complete else ["first"]
    assert _contents(tmp_path, "chain") == expected + ["next", "done"]


def test_deferred_cache_does_not_persist_live_edits(tmp_path):
    with sessions.Writer(tmp_path, "chat") as writer:
        writer.append(Message("user", "saved"))
    with sessions.defer_cache_writes() as batch:
        _, conv = sessions.load_session(str(tmp_path), "chat")
    assert batch
    conv.patch_message(0, content="edited")
    conv.add_user("unsaved")
    sessions.flush_deferred_cache_writes(batch)
    assert _contents(tmp_path, "chat") == ["saved"]


def test_torn_record_can_be_completed_after_a_cached_read(tmp_path):
    path = sessions.get_session_file_path(tmp_path, "chat")
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"role":"user","content":"one"}\n{"role":"assistant","content":"tw')
    assert _contents(tmp_path, "chat") == ["one"]
    with path.open("ab") as stream:
        stream.write(b'o"}\n')
    assert _contents(tmp_path, "chat") == ["one", "two"]


def test_same_size_archive_rewritten_before_tail_guard(tmp_path):
    with sessions.Writer(tmp_path, "chat") as writer:
        writer.append(Message("user", "first"))
        writer.append(Message("assistant", "x" * 90_000))
        path = writer.path
    assert _contents(tmp_path, "chat")[0] == "first"
    stamp = path.stat().st_mtime_ns + 2_000_000_000
    path.write_bytes(path.read_bytes().replace(b"first", b"other"))
    os.utime(path, ns=(stamp, stamp))
    assert _contents(tmp_path, "chat")[0] == "other"


@pytest.mark.parametrize("record", [
    {"type": "snapshot", "messages": [{"role": "invalid", "content": "bad"}]},
    {"type": "snapshot", "title": "missing messages"},
    {"type": "compact", "messages": {}},
])
def test_invalid_replacement_never_discards_valid_middle_records(tmp_path, record):
    path = sessions.get_session_file_path(tmp_path, "large")
    path.parent.mkdir(parents=True)
    rows = [dict(role="user", content="first"), dict(role="assistant", content="x" * 290_000),
            dict(role="user", content="middle"), record, dict(role="assistant", content="last")]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    assert _contents(tmp_path, "large")[-2:] == ["middle", "last"]
    assert sessions.list_sessions(str(tmp_path))[0].message_count == 4


def test_summary_formats_only_latest_committed_assistant(tmp_path, monkeypatch):
    path = sessions.get_session_file_path(tmp_path, "many")
    path.parent.mkdir(parents=True)
    row = json.dumps(dict(role="assistant", content="large response " * 200)) + "\n"
    path.write_text(row * 200 + json.dumps(dict(role="assistant", content="~~~py\nx\n~~~")) + "\n")
    format_preview = Mock(wraps=sessions_codec._preview_text)
    monkeypatch.setattr(sessions_codec, "_preview_text", format_preview)
    meta = sessions.list_sessions(str(tmp_path))[0]
    assert meta.preview == "" and meta.message_count == 201
    format_preview.assert_called_once()


def test_first_live_refresh_uses_memory_and_preserves_client_scope(tmp_path, monkeypatch):
    root = str(tmp_path)
    sessions.set_client("terminal")
    sessions.seed_live_meta(root, "chat", [Message("user", "terminal")])
    sessions.set_client("desktop")
    with sessions.Writer(root, "chat") as writer:
        writer.append(Message("user", "desktop"))
        writer.append(Message("assistant", "x" * 300_000))
    deferred = []
    with monkeypatch.context() as mp:
        mp.setattr(sessions._ArchiveReplay, "feed_file", lambda *a: pytest.fail("live archive replay"))
        metas = sessions.list_sessions(root, live={"chat": [Message("user", "desktop")]},
                                       deferred=deferred, preview_deadline=0)
    assert metas[0].title == "desktop" and len(deferred) == 1
    sessions.warm_jsonl_meta(root, *deferred[0])
    assert sessions.list_sessions(root, live={"chat": [Message("user", "desktop")]})[0].preview == ""
    assert sessions.list_sessions(root)[0].message_count == 2


def test_last_checkpoint_rewind_preserves_target_and_retries_busy_file(tmp_path, monkeypatch):
    hist = FileHistory(tmp_path, "negative")
    path = tmp_path / "test.txt"
    path.write_bytes(b"initial")
    hist.track_edit(path.name)
    with monkeypatch.context() as mp:
        mp.setattr(hist, "_backup", Mock(side_effect=PermissionError("busy")))
        hist.make_snapshot([], "skipped")
    path.write_bytes(b"available")
    hist.make_snapshot([Message("user", "ok")], "current")
    path.write_bytes(b"changed")
    hist.rewind(-1)
    assert path.read_bytes() == b"available"
    recovered = FileHistory(tmp_path, "negative")
    assert len(recovered.snapshots) == 2
    assert recovered.snapshots[-1].messages[0]["content"] == "ok"
    assert path.name not in recovered.snapshots[0].backups


def test_conflicting_checkpoint_state_preserves_backup(tmp_path):
    hist = FileHistory(tmp_path, "partial")
    path = tmp_path / "test.txt"
    path.write_bytes(b"first")
    hist.make_snapshot([], "initial")
    hist.track_edit(path.name)
    index = hist.directory / "checkpoints.json"
    backup, = hist.directory.glob("*.bak")
    raw = json.loads(index.read_text(encoding="utf8"))
    raw["snapshots"][0]["skipped"] = [path.name]
    raw["snapshots"][0]["backups"] = {path.name: None}
    raw["tracked"] = {}
    index.write_text(json.dumps(raw), encoding="utf8")
    with pytest.raises(ValueError):
        FileHistory(tmp_path, "partial").save()
    assert backup.read_bytes() == b"first"


def test_missed_callback_never_overwrites_paused_or_rescheduled_task(tmp_path):
    from codepulse.automation.server import AutomationService
    from codepulse.automation.store import Store

    store = Store(tmp_path / "home")
    service = SimpleNamespace(store=store, _parse_utc=AutomationService._parse_utc)
    previous = datetime.now(timezone.utc) - timedelta(minutes=10)
    event = SimpleNamespace(job_id="a", scheduled_run_time=previous)
    spec = dict(name="once", trigger="date", revision="1", run_at=previous.isoformat())
    store.put("a", str(tmp_path), spec, "paused")
    AutomationService._missed(service, event)
    assert store.get("a")["state"] == "paused"
    store.put("a", str(tmp_path), dict(spec, revision="2", run_at=(previous + timedelta(days=1)).isoformat()))
    AutomationService._missed(service, event)
    assert store.get("a")["state"] == "active" and not store.runs(str(tmp_path))


def test_provider_spelling_and_client_session_collisions(tmp_path):
    projects = [(tmp_path, "demo")]
    now = time.time()
    for client, provider, tokens in (("desktop", "Demo", 4), ("terminal", "demo", 7)):
        sessions.set_client(client)
        directory = sessions.get_session_file_path(tmp_path, "same").parent
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "metadata.json").write_text(json.dumps({"title": client}))
        record = dict(event="response", provider=provider, time=now, model="m", input_tokens=tokens)
        (directory / "requests.jsonl").write_text(json.dumps(record) + "\n")
    scan = usage_stats.scan_usage_dataset(projects)
    for _ in range(2):
        assert len(scan.session_cache) == 2
        assert set(scan.dataset.session_titles.values()) == {"desktop", "terminal"}
        summary = usage_stats.summarize_usage(scan.dataset, "all")
        assert len(summary.top_sessions) == 2
        rows = usage_stats.provider_usage_rows([SimpleNamespace(name="DEMO", model="m")], iter(scan.dataset.events))
        assert (rows[0].requests, rows[0].total_tokens) == (2, 11)
        scan = usage_stats.scan_usage_dataset(projects, session_cache=scan.session_cache)


def test_calendar_filters_exclude_future_days(tmp_path):
    directory = sessions.get_session_file_path(tmp_path, "now").parent
    directory.mkdir(parents=True)
    now = time.time()
    records = [dict(event="response", time=ts, input_tokens=tokens) for ts, tokens in [(now, 3), (now + 172800, 5)]]
    (directory / "requests.jsonl").write_text("".join(json.dumps(row) + "\n" for row in records))
    dataset = usage_stats.scan_usage_dataset([(tmp_path, "demo")], now=now).dataset
    assert dataset.week_tokens == dataset.month_tokens == 3
    for period in ["day", "this_week", "this_month", "last_30d"]:
        assert usage_stats.summarize_usage(dataset, period, now=now).total_tokens == 3


def test_long_line_match_is_visible_in_both_engines(tmp_path):
    path = tmp_path / "long.py"
    path.write_text("文" * 3300 + "needle" + "z" * 1000, encoding="utf8")
    args = dict(pattern="needle", path=str(tmp_path), base=str(tmp_path))
    results = [search.grep_sync(args)]
    if search._rg_executable():
        results.append(search._grep_with_rg(args, tmp_path, tmp_path, search.ScanBudget(), [str(path)]))
    for result in results:
        assert result is not None and result.truncated
        assert "needle" in result.content.splitlines()[0]
    assert "long.py:1:" not in search.grep_sync(dict(args, pattern="文$")).content


@pytest.mark.parametrize("truncated", [True, False])
def test_terminal_output_consumes_incomplete_suffix_only_when_final(truncated):
    hub = background.BackgroundTasks()
    task = background._Task("t", "", "", "", ("", ""))
    task.output.extend(b"ok\xe4")
    hub._tasks["t"] = task
    assert hub.output_text("t") == ("ok", 2)
    if truncated:
        task.truncated = True
    else:
        task.drained.set()
    assert hub.output_text("t", 2) == ("\ufffd", 3)
    assert hub.full_output("t") == "ok\ufffd"
    assert hub.output_text("t", 3) == ("", 3)


def test_concurrent_append_does_not_stamp_old_sidebar_view_with_new_fingerprint(tmp_path, monkeypatch):
    root = str(tmp_path)
    original_stats = sessions._read_stats
    with sessions.Writer(tmp_path, "race") as writer:
        writer.append(Message("user", "first"))

        def concurrent_write(*args):
            writer.append(Message("assistant", "arrived during load"))
            return original_stats(*args)

        with monkeypatch.context() as mp:
            mp.setattr(sessions, "_read_stats", concurrent_write)
            assert sessions.load_session(root, "race")[0].message_count == 1
        assert sessions.list_sessions(root)[0].message_count == 2


def test_deferred_cache_reuses_warmed_units_and_metadata_patches(tmp_path, monkeypatch):
    from codepulse import conversation

    root = str(tmp_path)
    with sessions.Writer(tmp_path, "units") as writer:
        writer.append(Message("user", "hello"))
    with sessions.defer_cache_writes() as batch:
        _, live = sessions.load_session(root, "units")
    expected = live.units()
    monkeypatch.setattr(conversation, "_message_units_detailed", lambda *a: pytest.fail("recomputed units"))
    sessions.flush_deferred_cache_writes(batch)
    with sessions.Writer(tmp_path, "units") as writer:
        writer.patch((0, 1, "user", {"turn_status": "answered"}))
    _, loaded = sessions.load_session(root, "units")
    assert loaded.history[0].turn_status == "answered" and loaded.units() == expected


def test_metadata_patch_does_not_reuse_estimates_after_replacement(tmp_path):
    from codepulse.conversation import Conversation

    with sessions.Writer(tmp_path, "changed") as writer:
        writer.append(Message("user", "short"))
    sessions.load_session(str(tmp_path), "changed")
    new = Message("user", "long answer " * 4000)
    with sessions.Writer(tmp_path, "changed") as writer:
        writer.replace_all([new])
    assert sessions.load_session(str(tmp_path), "changed")[1].units() == Conversation([new]).units()


@pytest.mark.desktop
def test_desktop_cache_includes_images_non_tail_changes_and_usage(tmp_path):
    from codepulse.conversation import Conversation
    from codepulse.desktop.chat.desktop_session_cache import archive_version, history_version, page_cost
    from codepulse.llm import ImageBlock

    blob = "QUJD" * 10_000
    conv = Conversation([Message("user", "one", images=[ImageBlock("image/png", blob, "x.png")]),
                         Message("assistant", "last")])
    assert page_cost(conv, 0) >= len(blob)
    previous = history_version(conv)
    conv.patch_message(0, turn_status="answered")
    assert previous != history_version(conv)
    with sessions.Writer(tmp_path, "chat") as writer:
        writer.append(Message("user", "one"))
        original = archive_version(tmp_path, "chat")
        writer.save_stats(usage=(123, 4, 0, 0))
        assert original != archive_version(tmp_path, "chat")


@pytest.mark.desktop
def test_duplicate_session_open_delivers_first_read_extras_to_latest_request(tmp_path):
    from codepulse.desktop.chat.desktop_conversations import DesktopConversationView

    sessions.set_client("desktop")
    calls = [ToolUseBlock("a", "read", {}, "{}")]
    with sessions.Writer(tmp_path, "chat") as writer:
        writer.append(Message("user", "one"))
        writer.append(Message("assistant", "tool", tool_uses=calls))
        writer.append(Message("user", "", tool_results=[ToolResultBlock("a", '{"content":"result"}')]))

    submitted = []
    loader = SimpleNamespace(cancel_pending=lambda: None, submit=lambda *args: submitted.append(args))
    bridge = SimpleNamespace(completed=Mock())
    view = SimpleNamespace(window=SimpleNamespace(project=tmp_path, session_id=None, conversation=None),
                           _navigation_timer=Mock(), _session_load_generation=0, _cancel_staged_restore=Mock(),
                           _deferred_cache_timer=SimpleNamespace(isActive=lambda: False),
                           _user_activity_generation=0, _loader=loader, _session_load_bridge=bridge,
                           _sync_meta_warm_gate=Mock(), session_cache=SimpleNamespace(take=lambda *a: None),
                           _open_request_state=lambda *a: "valid", _start_staged_restore=Mock(), _closed=False)
    for _ in range(2):
        DesktopConversationView._request_session_open(view, tmp_path, "chat", title="chat",
                                                       from_sidebar=True, interactive=True)
    # LatestSessionLoader reuses the first worker with the newest delivery callback.
    result = submitted[0][1]()
    submitted[1][2](result)
    payload = bridge.completed.emit.call_args.args[0]
    DesktopConversationView._complete_background_load(view, payload)
    restored = view._start_staged_restore.call_args
    assert restored.args[0][0] == 2
    assert restored.kwargs["pending_cache"]
    assert restored.kwargs["predecoded_tools"] == {"a": ("result", "ok")}


@pytest.mark.desktop
def test_sidebar_warm_detects_preview_only_change():
    from dataclasses import replace
    from codepulse.desktop.chat.desktop_conversations_sessions import _sidebar_signature

    before = sessions.SessionMeta("id", "title", 1, 2, "m", "p")
    assert _sidebar_signature(before) != _sidebar_signature(replace(before, preview="ready"))


def test_request_timeline_preserves_errors_and_refreshes_sidecar(tmp_path):
    from codepulse.session_telemetry import load_session_telemetry

    path = tmp_path / "requests.jsonl"
    records = [dict(event="request_error", elapsed_ms=10),
               dict(event="response", elapsed_ms=1, usage_available=False)]
    path.write_text("".join(json.dumps(row) + "\n" for row in records))
    first = load_session_telemetry(tmp_path, fallback_usage=(11, 0, 0, 0))
    second = load_session_telemetry(tmp_path, fallback_usage=(72, 0, 0, 0))
    assert first.total_fresh_input == 11 and second.total_fresh_input == 72
    with path.open("a") as stream:
        stream.write('  {"event":"response","input_tokens":12,"output_tokens":3}\n')
    loaded = load_session_telemetry(tmp_path)
    assert loaded.request_count == 3 and loaded.total_fresh_input == 12
    loaded.begin_step()
    loaded.finish_step(input_tokens=5, output_tokens=3)
    assert loaded.request_count == 4
    assert load_session_telemetry(tmp_path).request_count == 3


def test_thirty_day_trend_includes_first_day(tmp_path):
    now = datetime(2026, 1, 31, 11)
    folder = sessions.get_session_file_path(tmp_path, "trend").parent
    folder.mkdir(parents=True)
    records = [dict(event="response", time=(now - timedelta(days=n)).timestamp(), input_tokens=3)
               for n in (0, 29, 30)]
    (folder / "requests.jsonl").write_text("".join(json.dumps(row) + "\n" for row in records))
    dataset = usage_stats.scan_usage_dataset([(tmp_path, "demo")], now=now.timestamp()).dataset
    for key, days, total in (("last_30d", 30, 6), ("this_month", 31, 9)):
        summary = usage_stats.summarize_usage(dataset, key)
        assert len(summary.trend_days) == days
        assert sum(row.total_tokens for row in summary.trend_days) == summary.total_tokens == total


def test_cancelled_first_edit_can_be_retried_after_reopening(tmp_path):
    path = tmp_path / "first.txt"
    path.write_bytes(b"first")
    history = FileHistory(tmp_path, "abort")
    history.prepare_edit(path.name)
    reopened = FileHistory(tmp_path, "abort")
    reopened.make_snapshot([], "retry")
    reopened.track_edit(path.name)
    path.write_bytes(b"next")
    reopened.rewind(0)
    assert path.read_bytes() == b"first"


def test_new_reader_does_not_collect_staged_backup(tmp_path):
    path = tmp_path / "file.txt"
    path.write_bytes(b"before")
    history = FileHistory(tmp_path, "staged")
    history.make_snapshot([], "edit")
    staged = history.prepare_edit(path.name)
    FileHistory(tmp_path, "staged")
    path.write_bytes(b"after")
    history.commit_edit(staged)
    history.rewind(0)
    assert path.read_bytes() == b"before"


def test_telemetry_only_decodes_new_rows_and_detects_replacement(tmp_path, monkeypatch):
    from codepulse import session_telemetry as telemetry

    path = tmp_path / "requests.jsonl"
    row = '{"event":"request_error","elapsed_ms":10}\n'
    path.write_text(row * 50)
    assert telemetry.load_session_telemetry(tmp_path).request_count == 50
    decoded = []
    load = json.loads
    monkeypatch.setattr(telemetry.json, "loads", lambda line: decoded.append(line) or load(line))
    with path.open("a") as stream:
        stream.write(row)
    assert telemetry.load_session_telemetry(tmp_path).request_count == 51
    assert len(decoded) == 1
    path.write_text("{}\n" * 1500 + row)
    assert telemetry.load_session_telemetry(tmp_path).request_count == 1
