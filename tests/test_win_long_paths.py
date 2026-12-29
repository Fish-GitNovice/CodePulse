"""End-to-end tests for Windows MAX_PATH (>260 char) session & checkpoint persistence."""
from __future__ import annotations

import shutil
import threading
import time
from pathlib import Path

from codepulse import sessions
from codepulse.conversation import Conversation
from codepulse.desktop.chat.desktop_command_handlers import DesktopCommandHandlers
from codepulse.desktop.workspace.desktop_workspace_data import restore_change_file, session_changes
from codepulse.filehistory import FileHistory
from codepulse.llm import Message
from codepulse.mutations import win_long_path
from codepulse.session.list import list_sessions as list_session_infos
from codepulse.session.load import load_session as load_session_dir


def _make_deep_project(tmp_path: Path, target_len: int) -> Path:
    """Create a nested project directory whose absolute path is at least *target_len* chars."""
    current = tmp_path
    idx = 0
    while len(str(current)) < target_len:
        remaining = target_len - len(str(current)) - 1
        seg_len = min(48, max(8, remaining))
        current = current / f"p{idx}_{'x' * max(1, seg_len - 3)}"
        idx += 1
    win_long_path(current).mkdir(parents=True, exist_ok=True)
    return current


def test_long_session_request_log_roundtrip(tmp_path):
    from codepulse.request_trace import TurnTrace, prune_session_traces
    from codepulse.session_telemetry import load_session_telemetry
    from codepulse.usage_events import LEDGER

    project = _make_deep_project(tmp_path, 210)
    try:
        directory = sessions.get_session_file_path(project, sessions.new_session_id()).parent
        assert len(str(directory / "requests.jsonl")) > 260
        trace = TurnTrace(directory)
        trace.write("response", input_tokens=100, output_tokens=12, model="long-model")
        trace.close()
        assert win_long_path(directory / LEDGER).is_file()
        assert load_session_telemetry(directory).request_count == 1
        assert prune_session_traces(directory.parent, max_total_bytes=1) == 1
        restored = load_session_telemetry(directory)
        assert (restored.total_fresh_input, restored.total_output, restored.request_count) == (100, 12, 1)
        assert restored.actual_model == "long-model"
    finally:
        shutil.rmtree(win_long_path(project, force=True), ignore_errors=True)


def test_long_project_checkpoint_changes_backup_and_rewind(tmp_path: Path):
    """~130-char project path crosses MAX_PATH on .bak (+151) and messages/<43>.json (+140)."""
    project = _make_deep_project(tmp_path, 132)
    try:
        sid = sessions.new_session_id()
        target = project / "app.py"
        win_long_path(target).write_text("line1\nline2\n", encoding="utf-8")

        conv = Conversation([Message("user", "edit app"), Message("assistant", "done")])
        sessions.save_session(str(project), sid, conv, model="test-model", provider="test-provider")

        history = FileHistory(project, sid)
        history.make_snapshot(conv.messages(), "turn 1")
        history.track_edit(str(target))
        win_long_path(target).write_text("line1\nline2_changed\nline3\n", encoding="utf-8")

        backup_name = history.snapshots[0].backups["app.py"]
        assert backup_name is not None
        backup_path = history.directory / backup_name
        assert len(str(backup_path)) > 260
        assert win_long_path(backup_path).is_file()

        # Reload FileHistory fresh from disk (reads checkpoints.json + seeds MessageStore).
        reloaded = FileHistory(project, sid)
        assert len(reloaded.snapshots) == 1

        # 1) Turn diff backup reader must return original text, not empty string.
        assert DesktopCommandHandlers.backup_text(reloaded, backup_name) == "line1\nline2\n"

        # 2) FileHistory.summarize_changes must compute incremental diff, not full-file insert.
        summary = reloaded.summarize_changes(0)
        assert summary == [("app.py", 2, 1)]

        # 3) Workspace session_changes must return the changed row with omitted == 0.
        rows, omitted = session_changes(project, sid, threading.Event())
        assert omitted == 0
        assert len(rows) == 1
        assert rows[0][0] == "app.py"
        assert rows[0][1] == 2 and rows[0][2] == 1

        # 4) Single-file restore_change_file must restore baseline bytes.
        msg = restore_change_file(project, sid, "app.py", scope="session")
        assert "恢复" in msg
        assert win_long_path(target).read_text(encoding="utf-8") == "line1\nline2\n"

        # Modify again, then verify full /rewind reads messages/<43>.json + .bak cleanly.
        win_long_path(target).write_text("line1\nmodified_again\n", encoding="utf-8")
        changes, restored_messages = reloaded.rewind(0, restore_files=True)
        assert changes == ["app.py"]
        assert len(restored_messages) == 2
        assert restored_messages[0].content == "edit app"
        assert win_long_path(target).read_text(encoding="utf-8") == "line1\nline2\n"

        # 5) delete_session must remove the tree even when session_dir < 240 but .bak > 260.
        assert sessions.delete_session(str(project), sid) is True
        assert not win_long_path(sessions.get_session_file_path(project, sid).parent).exists()
    finally:
        shutil.rmtree(win_long_path(project, force=True), ignore_errors=True)


def test_very_long_project_full_session_persistence_roundtrip(tmp_path: Path, monkeypatch):
    """~210-char project path crosses MAX_PATH on conversation.jsonl (+88), metadata, usage, and checkpoints."""
    monkeypatch.setenv("CODEPULSE_CACHE_DIR", str(tmp_path / "cache"))
    project = _make_deep_project(tmp_path, 210)
    try:
        sid = sessions.new_session_id()
        conv_path = sessions.get_session_file_path(project, sid)
        assert len(str(conv_path)) > 260

        # Writer create, append, stats, metadata, close.
        with sessions.Writer(project, sid, model="model-a", provider="prov-a") as writer:
            writer.mark_created()
            writer.append(Message("user", "hello from a very long path"), sync=True)
            writer.append(Message("assistant", "world reply"), sync=True)
            writer.save_stats(usage=(100, 20, 50, 10), compactions=2, last_input=80)

        # Rename, record_session_model, first_screen_work.
        assert sessions.rename_session(project, sid, "长路径标题") == "长路径标题"
        assert sessions.has_title_override(project, sid) is True
        assert sessions.record_session_model(project, sid, model="model-b", provider="prov-b") is True
        assert sessions.first_screen_work(project, sid, records=10) > 0

        # list_sessions & load_session (cold + cached).
        listed = sessions.list_sessions(str(project))
        assert [m.session_id for m in listed] == [sid]
        assert listed[0].title == "长路径标题"
        assert listed[0].model == "model-b"

        meta, loaded = sessions.load_session(str(project), sid)
        assert meta.title == "长路径标题"
        assert [m.content for m in loaded.messages()] == ["hello from a very long path", "world reply"]
        assert loaded.usage == (100, 20, 50, 10)
        assert loaded.compactions == 2
        assert loaded.last_input_tokens == 80

        # Compatibility helpers in codepulse.session.{list,load}.
        sdir = sessions.sessions_dir(project)
        infos = list_session_infos(sdir)
        assert [info.id for info in infos] == [sid]
        compat_msgs = load_session_dir(sdir / sid)
        assert len(compat_msgs) == 2

        # FileHistory snapshot + rewind + orphan collection under >260 char directory.
        doc = project / "nested" / "note.txt"
        win_long_path(doc.parent).mkdir(parents=True, exist_ok=True)
        win_long_path(doc).write_text("v1\n", encoding="utf-8")

        fh = FileHistory(project, sid)
        fh.make_snapshot(loaded.messages(), "snap 0")
        fh.track_edit(str(doc))
        win_long_path(doc).write_text("v2\n", encoding="utf-8")
        fh.make_snapshot(loaded.messages() + [Message("user", "turn 2")], "snap 1")
        win_long_path(doc).write_text("v3\n", encoding="utf-8")

        changes, msgs = fh.rewind(0, restore_files=True)
        assert len(changes) == 1
        assert len(msgs) == 2
        assert win_long_path(doc).read_text(encoding="utf-8") == "v1\n"

        # Expired session cleanup under long path.
        old_sid = "20200101-000000-deadbeef"
        sessions.save_session(str(project), old_sid, Conversation([Message("user", "old")]))
        old_archive = win_long_path(sessions.get_session_file_path(project, old_sid))
        old_ts = time.time() - 90 * 86400
        import os
        os.utime(old_archive, (old_ts, old_ts))
        removed = sessions.clean_expired_sessions(project, max_age_days=30, current_session=sid)
        assert removed == [old_sid]

        # Delete remaining session.
        assert sessions.delete_session(str(project), sid) is True
        assert sessions.list_sessions(str(project)) == []
    finally:
        shutil.rmtree(win_long_path(project, force=True), ignore_errors=True)
