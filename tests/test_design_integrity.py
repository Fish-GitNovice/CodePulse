"""Regression tests for cross-component data integrity and recovery."""
import asyncio
from datetime import datetime, timedelta
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from codepulse import background, history
from codepulse.automation.runner import run_task
from codepulse.automation.server import AutomationService
from codepulse.documents.document_text import read_document
from codepulse.memory.manager import MemoryManager
from codepulse.plugins.installer import PluginInstallError, install_from_directory
from codepulse.plugins.store import PluginStore
from codepulse.request_trace import TurnTrace, prune_session_traces
from codepulse.session.projects import ProjectRegistry
from codepulse.session_telemetry import load_session_telemetry
from codepulse.sessions_codec import write_usage
from codepulse.tool.files import EditFile
from codepulse.usage_stats import collect_usage_dataset, summarize_usage


@pytest.mark.parametrize("kind", ["reminder", "agent"])
def test_manual_run_while_paused_and_subsequent_pause(tmp_path, kind):
    service = AutomationService(tmp_path / "service")
    service.scheduler.start(paused=True)

    def schedule(action, **args):
        return service.dispatch("schedule", tmp_path, dict(action=action, **args))

    def finish(run_id, *args, **kwargs):
        service.store.finish(run_id, "completed", "ok")
        return SimpleNamespace(wait=lambda timeout: None, returncode=0)

    try:
        task_id = schedule("create", kind=kind, name="manual", prompt="demo", trigger="interval",
                           seconds=3600, timezone="UTC", notifications="none")["task"]["id"]
        schedule("pause", task_id=task_id)
        with patch.object(service.scheduler, "add_job") as job:
            schedule("run_now", task_id=task_id)
        submitted = job.call_args.kwargs
        with patch("codepulse.automation.runner.ServiceWorkers.start", side_effect=finish) as start:
            run_task(*submitted["args"], **submitted["kwargs"])
            assert service.store.runs(tmp_path, task_id)[0]["status"] == "completed"
            assert start.called == (kind == "agent")
            assert service.store.get(task_id)["state"] == "paused"
            schedule("resume", task_id=task_id)
            schedule("pause", task_id=task_id)
            run_task(*submitted["args"], **submitted["kwargs"])
            assert len(service.store.runs(tmp_path, task_id)) == 1
    finally:
        service.close()


@pytest.mark.parametrize("text,old", [("ababa", "aba"), ("aaaa", "aaa"), ("a\r\na\r\na", "a\na")])
def test_overlapping_candidates_abort_batch(tmp_path, text, old):
    path = tmp_path / "sample.txt"
    original = ("first\n" + text).encode()
    path.write_bytes(original)
    result = asyncio.run(EditFile(tmp_path).execute(dict(path=path.name, edits=[
        dict(old_string="first", new_string="changed"), dict(old_string=old, new_string="new")
    ])))
    assert result.is_error and result.code == "match_count"
    assert path.read_bytes() == original


@pytest.mark.parametrize("newline", ["\r\n", "\n"])
@pytest.mark.parametrize("old", ["foo", "bar", "foo\nbar"])
def test_multiline_edits_follow_original_eol(tmp_path, newline, old):
    path = tmp_path / "sample.txt"
    text = "\ufefffoo" + newline + "bar"
    path.write_bytes(text.encode())
    result = asyncio.run(EditFile(tmp_path).execute(dict(path=path.name, old_string=old, new_string="one\ntwo")))
    assert not result.is_error
    assert path.read_bytes() == text.replace(old.replace("\n", newline), "one" + newline + "two").encode()


def test_nested_word_cell_order_and_merge(tmp_path):
    from docx import Document

    doc = Document()
    row = doc.add_table(rows=1, cols=2).rows[0]
    cell = row.cells[0].merge(row.cells[1])
    cell.text = "项目进度"
    cell.add_table(rows=1, cols=1).cell(0, 0).text = "最终截止日周五"
    cell.add_paragraph("备注完毕")
    path = tmp_path / "test.docx"
    doc.save(path)
    result = read_document(path)
    assert not result.truncated
    assert result.text.count("最终截止日周五") == 1
    assert result.text.index("项目进度") < result.text.index("周五") < result.text.index("备注完毕")


def test_same_metadata_replacement_and_in_place_change(tmp_path):
    from docx import Document
    from zipfile import ZipFile, ZIP_STORED

    doc = Document()
    doc.add_paragraph("第一次")
    source = tmp_path / "template.docx"
    doc.save(source)
    path = tmp_path / "sample.docx"

    def write(target, value):
        with ZipFile(source) as src, ZipFile(target, "w", compression=ZIP_STORED) as out:
            for name in src.namelist():
                out.writestr(name, src.read(name).replace("第一次".encode(), value.encode()))

    write(path, "第一次")
    stat = path.stat()
    assert read_document(path).text == "第一次"
    for value, dest in [("第二次", tmp_path / "new.docx"), ("第三次", path)]:
        write(dest, value)
        if dest != path:
            dest.replace(path)
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        assert path.stat().st_size == stat.st_size
        result = read_document(path)
        assert result.text == value
        assert read_document(path) is result


def test_desktop_history_two_stale_windows(tmp_path):
    from codepulse.desktop.desktop_glass_account import _GlassAccountMixin

    folder = tmp_path / ".codepulse"
    folder.mkdir()
    pending = []
    with patch("codepulse.desktop.desktop_glass.threading.Thread"):
        for prompt in ("/one", "/two"):
            host = SimpleNamespace(input=SimpleNamespace(), prompt_history=history.load(folder), project=tmp_path,
                                   command_registry=None, command_ui=None,
                                   _enqueue_persist=lambda *args: pending.append(args))
            _GlassAccountMixin._dispatch_command(host, prompt)
    for fn, *args in pending:
        fn(*args)
    assert history.load(folder) == ["/one", "/two"]


def test_project_merge_add_remove_and_reopen(tmp_path):
    from PySide6.QtCore import QSettings

    a, b, c, d = [tmp_path / name for name in "abcd"]
    for path in (a, b, c, d):
        path.mkdir()

    def registry():
        return ProjectRegistry(QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat), a)

    first = registry()
    first.persist()
    second = registry()
    first.add(b)
    first.persist()
    second.prune_missing()
    second.add(c)
    second.persist(sync=False)
    assert set(registry().paths) == {a, b, c}
    stale = registry()
    first.remove(b)
    stale.add(d)
    stale.persist()
    assert set(registry().paths) == {a, c, d}
    reopened = registry()
    reopened.add(b)
    reopened.persist()
    assert set(registry().paths) == {a, b, c, d}


def note(kind, slug, content):
    return dict(action="create", type=kind, slug=slug, title=slug, content=content)


def test_personal_index_capacity_after_visibility_and_expiry(tmp_path, monkeypatch):
    monkeypatch.delenv("CODEPULSE_SHARE_PERSONAL_MEMORY", raising=False)
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    one, two = [MemoryManager(project, user_dir=tmp_path / "user") for project in (a, b)]
    assert one.apply([note("fact", "zz", "visible-to-a")])
    assert len(two.apply([note("fact", f"other{i}", "other-project" * 20) for i in range(105)])) == 105
    for _ in range(2):
        result = one.read_index("user")
        assert "visible-to-a" in result and "other-project" not in result
        one.rebuild_index()
    assert "visible-to-a" in one.build_system_reminder()
    monkeypatch.setenv("CODEPULSE_SHARE_PERSONAL_MEMORY", "1")
    assert "other-project" in one.read_index("user")


def test_partial_memory_clear_reports_and_retries(tmp_path, monkeypatch):
    from codepulse.desktop.chat.desktop_command_handlers import DesktopCommandHandlers

    manager = MemoryManager(tmp_path, user_dir=tmp_path / "shared")
    manager.apply([note("project", "one", "keep"), note("project", "two", "remove")])
    host = SimpleNamespace(memory_manager=manager, _confirm=lambda *_: True, _command_output=Mock())
    unlink = Path.unlink

    def busy(path, *args, **kwargs):
        if path.name == "project_one.md":
            raise PermissionError("busy")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patcher:
        patcher.setattr(Path, "unlink", busy)
        DesktopCommandHandlers(host).memory_command("clear project")
    message = host._command_output.call_args.args[0]
    assert "失败" in message and "已清空" not in message and "已删除 1" in message
    assert "keep" in manager.read_index("project") and "remove" not in manager.read_index("project")
    DesktopCommandHandlers(host).memory_command("clear project")
    assert "已清空" in host._command_output.call_args.args[0]
    assert not manager.read_index("project")


@pytest.mark.parametrize("suffix", ["", "\n", "x", "xy", "xyz"])
@pytest.mark.parametrize("unit", ["测试内容", "🚀", "abc"])
def test_task_output_tail_utf8_boundary(unit, suffix):
    raw = (unit * 4000 + suffix).encode()
    start = len(raw) - 8192
    result, next_offset, skipped, _ = background._slice_redacted_window(
        raw, b"", len(raw), start, max_bytes=8192, final=True,
    )
    assert result == raw[start:].decode("utf-8", errors="ignore")
    assert next_offset == len(raw) and not skipped


def test_usage_migration_rotation_then_pruning_preserves_unique_outcomes(tmp_path, monkeypatch):
    monkeypatch.setattr("codepulse.request_trace.MAX_TRACE_FILE_BYTES", 1)
    root = tmp_path / ".codepulse" / "sessions"
    folder = root / "desktop" / "one"
    folder.mkdir(parents=True)
    trace = folder / "requests.jsonl"
    now = datetime.now().replace(hour=12)
    ts = (now - timedelta(days=2)).timestamp()
    trace.write_text(json.dumps(dict(event="response", input_tokens=100, time=ts, model="old",
                                     prompt="never copy content")) + "\n", encoding="utf-8")

    def summary():
        return summarize_usage(collect_usage_dataset([(tmp_path, "one")]))

    assert summary().total_tokens == 100
    for added, total in [(20, 120), (10, 130), (5, 135)]:
        writer = TurnTrace(folder)
        writer.write("response", input_tokens=added, model="new", prompt="never copy content")
        writer.close()
        write_usage(folder, [total, 0, 0, 0])
        assert summary().total_tokens == total
        assert load_session_telemetry(folder).total_fresh_input == total
    assert prune_session_traces(root, max_total_bytes=1) == 2
    assert not trace.exists()
    assert "never copy content" not in (folder / "usage-events.jsonl").read_text(encoding="utf-8")
    assert (summary().total_tokens, summary().requests, summary().active_days) == (135, 4, 2)
    restored = load_session_telemetry(folder)
    assert (restored.total_fresh_input, restored.request_count, restored.actual_model) == (135, 4, "new")
    assert {row.model: row.total_tokens for row in summary().models} == {"old": 100, "new": 35}


def test_usage_error_and_zero_days_count_in_health_only(tmp_path):
    folder = tmp_path / ".codepulse" / "sessions" / "desktop" / "one"
    folder.mkdir(parents=True)
    now = datetime.now().replace(hour=12)
    writer = TurnTrace(folder)
    for days_ago, event, tokens in [(0, "request_error", 0), (1, "response", 0), (2, "response", 100)]:
        writer.write(event, time=(now - timedelta(days=days_ago)).timestamp(), input_tokens=tokens)
    writer.close()
    dataset = collect_usage_dataset([(tmp_path, "one")])
    summary = summarize_usage(dataset)
    assert summary.active_days == dataset.active_days_total == 1
    assert summary.requests == 3 and summary.avg_daily_tokens == 100
    day = summarize_usage(dataset, "day")
    assert day.requests == 1 and day.active_days == day.avg_daily_tokens == 0


def test_partial_legacy_usage_tracks_only_the_missing_balance(tmp_path):
    from codepulse.usage_stats import load_usage_snapshot, save_usage_snapshot, format_usage_summary_text

    folder = tmp_path / ".codepulse" / "sessions" / "desktop" / "old"
    folder.mkdir(parents=True)
    now = datetime.now().replace(hour=12)
    row = dict(time=now.timestamp(), event="response", model="gpt-5", input_tokens=20,
               cache_read=5, input_includes_cache=True)
    (folder / "requests.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    usage = (120, 0, 5, 0)
    write_usage(folder, usage)
    dataset = collect_usage_dataset([(tmp_path, "demo")], now=now.timestamp())
    summary = summarize_usage(dataset)
    assert dataset.all_tokens == summary.total_tokens == 120
    assert dataset.today_tokens == summary.avg_daily_tokens == 20
    assert summary.undated_tokens == 100
    assert summary.active_days == dataset.active_days_total == len(summary.daily) == 1
    assert summary.cache_hit_rate == 0.25
    assert summary.top_sessions[0].model == "gpt-5"
    assert summary.requests == summary.priced_requests == len(summary.model_health) == 1
    assert summarize_usage(dataset, "day").total_tokens == 20
    assert summarize_usage(dataset, "custom", start_ts=0, end_ts=now.timestamp()+1).total_tokens == 20
    assert summarize_usage(dataset, model_filter="gpt-5").total_tokens == 20
    assert "100 个历史 Token" in format_usage_summary_text(dataset, summary)
    snapshot = tmp_path / "usage-snapshot.json"
    save_usage_snapshot(snapshot, dataset)
    assert summarize_usage(load_usage_snapshot(snapshot)).undated_tokens == 100
    tel = load_session_telemetry(folder, fallback_usage=usage).snapshot()
    assert (tel.total_tokens, tel.undated_tokens, tel.main_tokens) == (120, 100, 20)
    # A later refresh may have a different snapshot without any new requests.
    assert load_session_telemetry(folder, fallback_usage=(10, 0, 0, 0)).snapshot().total_tokens == 20
    earlier = dict(row, time=(now - timedelta(days=1)).timestamp(), input_tokens=100, cache_read=0)
    (folder / "requests.jsonl.prev").write_text(json.dumps(earlier) + "\n", encoding="utf-8")
    reconciled = summarize_usage(collect_usage_dataset([(tmp_path, "demo")]))
    assert (reconciled.total_tokens, reconciled.requests, reconciled.undated_tokens) == (120, 2, 0)
    assert load_session_telemetry(folder, fallback_usage=usage).snapshot().undated_tokens == 0


def test_legacy_balance_does_not_double_count_cache_or_auxiliary_usage(tmp_path):
    folder = tmp_path / ".codepulse" / "sessions" / "desktop" / "old"
    folder.mkdir(parents=True)
    writer = TurnTrace(folder)
    writer.write("response", input_tokens=20, cache_read=10, input_includes_cache=False, model="main")
    writer.write("response", input_tokens=5, output_tokens=3, purpose="reply_review", model="aux")
    writer.close()
    usage = (25, 3, 10, 0)
    write_usage(folder, usage)
    ds = collect_usage_dataset([(tmp_path, "demo")])
    tel = load_session_telemetry(folder, fallback_usage=usage).snapshot()
    assert summarize_usage(ds).undated_tokens == tel.undated_tokens == 0
    assert ds.all_tokens == tel.billable_total_tokens == 38
    assert tel.main_tokens == 30 and tel.auxiliary_tokens == 8


@pytest.fixture
def plugin_setup(tmp_path):
    store = PluginStore(tmp_path / "plugins")

    def install(version):
        src = tmp_path / version
        (src / "skills" / "demo").mkdir(parents=True, exist_ok=True)
        (src / "plugin.json").write_text(json.dumps(dict(id="demo", name="Demo", version=version, skills="skills")))
        (src / "skills" / "demo" / "SKILL.md").write_text(
            "---\nname: demo\ndescription: Simple text\n---\nExample\n", encoding="utf-8"
        )
        return install_from_directory(src, store, enable=True)

    original = install("1.0.0")
    assert original.enabled and original.trusted
    return store, install, original


def test_update_failing_final_verification_rolls_back_everything(plugin_setup):
    store, install, original = plugin_setup
    state = store.state_file.read_bytes()
    with patch.object(store, "get", return_value=None), pytest.raises(PluginInstallError):
        install("2.0.0")
    assert PluginStore(store.root).get("demo") == original
    assert store.state_file.read_bytes() == state
    assert install("2.0.0").enabled


@pytest.mark.parametrize("failure", ["state", "trust"])
def test_uninstall_failure_is_recoverable(plugin_setup, failure):
    store, _, original = plugin_setup
    fault = (patch.object(store, "_write_state", side_effect=OSError("disk full")) if failure == "state"
             else patch("codepulse.trust_store.revoke", side_effect=OSError("busy")))
    with fault, pytest.raises(OSError):
        store.uninstall("demo")
    assert PluginStore(store.root).get("demo") == original
    assert store.uninstall("demo")
    assert not store.uninstall("demo") and not store.get("demo")


def test_unfinished_plugin_transaction_recovers_on_reopen(plugin_setup):
    store, _, original = plugin_setup
    with patch.object(store, "_rollback", side_effect=OSError("interrupted")):
        with patch.object(store, "_write_state", side_effect=OSError("disk full")), pytest.raises(OSError):
            store.uninstall("demo")
    assert store._journal.exists()
    assert PluginStore(store.root).get("demo") == original
    assert not store._journal.exists()


def test_independent_project_processes_preserve_each_others_updates(tmp_path):
    from PySide6.QtCore import QSettings

    a, b, c = [tmp_path / name for name in "abc"]
    for p in (a, b, c):
        p.mkdir()
    path = str(tmp_path / "desktop.ini")
    settings = QSettings(path, QSettings.Format.IniFormat)
    registry = ProjectRegistry(settings, a)
    registry.persist()
    child = """
from pathlib import Path
import sys
from PySide6.QtCore import QSettings
from codepulse.session.projects import ProjectRegistry
settings = QSettings(sys.argv[1], QSettings.Format.IniFormat)
registry = ProjectRegistry(settings, Path(sys.argv[2]))
registry.add(Path(sys.argv[3]))
registry.persist(sync=False)
"""
    subprocess.run([sys.executable, "-c", child, path, str(a), str(b)], check=True, timeout=30)
    registry.add(c)
    registry.persist(sync=False)
    result = ProjectRegistry(QSettings(path, QSettings.Format.IniFormat), a)
    assert result.paths == [a, b, c]


def test_history_repeated_after_intervening_window(tmp_path):
    folder = tmp_path / ".codepulse"
    folder.mkdir()
    host = SimpleNamespace(prompt_history=[], _enqueue_persist=lambda fn, *args: fn(*args))
    history.record_input(host, tmp_path, "one")
    history.append(folder, "two")
    history.record_input(host, tmp_path, "one")
    history.record_input(host, tmp_path, "one")
    assert history.load(folder) == ["one", "two", "one"]


def test_snapshot_isolation_and_no_mutation():
    from codepulse.automation.store import task_preview

    full = {"spec": {"prompt": "a" * 900, "execution": {"allowed_tools": list(range(40))}}}
    preview = task_preview(full)
    assert preview["is_preview"] and preview["prompt_truncated"] and preview["tools_truncated"]
    assert len(full["spec"]["prompt"]) == 900
    assert len(full["spec"]["execution"]["allowed_tools"]) == 40


def test_byte_window_preserves_oem_origin_and_handles_dropped_characters():
    raw = b"\x81a-plain"
    assert background._redact_segment(raw, 0, len(raw), final=True)[0] == background._decode_text(raw)
    raw = ("正文🚀" * 2000).encode()
    head, tail = raw[:257], raw[-257:]
    first, offset, skipped, _ = background._slice_redacted_window(
        head, tail, len(raw), 0, max_bytes=512, final=True
    )
    assert first == head.decode("utf-8", errors="ignore")
    assert skipped >= len(raw) - len(head) - len(tail)
    last, offset, _, _ = background._slice_redacted_window(
        head, tail, len(raw), offset, max_bytes=512, final=True
    )
    assert last == tail.decode("utf-8", errors="ignore")
    assert offset == len(raw)


def test_session_telemetry_retains_purpose_across_diagnostic_cleanup(tmp_path):
    root = tmp_path / ".codepulse" / "sessions"
    folder = root / "one"
    folder.mkdir(parents=True)
    writer = TurnTrace(folder)
    writer.write("first_output", request_id="r1", elapsed_ms=50)
    writer.write("response", request_id="r1", input_tokens=25, output_tokens=7, model="main")
    assert load_session_telemetry(folder).total_fresh_input == 25
    writer.write("response", request_id="r2", purpose="reply_review", input_tokens=25, output_tokens=3)
    writer.close()
    before = load_session_telemetry(folder)
    assert before.total_fresh_input == 25
    assert prune_session_traces(root, max_total_bytes=1) == 1
    after = load_session_telemetry(folder)
    assert (after.total_fresh_input, after.total_output, after.request_count) == (25, 7, 1)
    assert after.actual_model == before.actual_model
