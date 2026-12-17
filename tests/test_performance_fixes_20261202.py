"""Regression tests for complex-scenario performance fixes (2026-12-02)."""
from __future__ import annotations

import threading

import pytest
from PIL import Image
from PySide6.QtCore import QEvent, QEventLoop, QSettings
from PySide6.QtWidgets import QApplication

from codepulse import mutations, session_cache
from codepulse.agent import ToolEvent, ToolPhase
from codepulse.desktop.chat import desktop_markdown
from codepulse.desktop.chat.desktop_chat import ChatMessage, ChatTranscript
from codepulse.desktop.settings.desktop_appearance import AppearanceCoordinator
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.workspace import desktop_document_preview as doc_preview
from codepulse.desktop.workspace.desktop_workspace import (
    DocumentPreview,
    MAX_RICH_MARKDOWN_CHARS,
    _bounded_markdown_preview,
)
from codepulse.preferences import Preferences
from codepulse.tool import Result


@pytest.fixture
def app():
    instance = QApplication.instance() or QApplication([])
    return instance


def test_refresh_markdown_frames_batches_table_updates_in_single_edit_block(app):
    """Theme switches over table-heavy Markdown must trigger at most one document layout pass."""
    preview = DocumentPreview()
    chunk = "| col_a | col_b |\n| --- | --- |\n| 1 | 2 |\n\n"
    preview.setMarkdown(chunk * 30)
    doc = preview.document()
    relayouts = 0

    def count_change():
        nonlocal relayouts
        relayouts += 1

    doc.documentLayout().documentSizeChanged.connect(count_change)
    previous = theme.current()
    try:
        theme.set_theme(theme.DARK if previous != theme.DARK else theme.LIGHT)
        relayouts = 0
        desktop_markdown.refresh_markdown_frames(doc.rootFrame(), avail_width=640.0)
        assert relayouts <= 1
    finally:
        theme.set_theme(previous)
        preview.close()
        preview.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()


def test_appearance_slow_poll_skips_reentering_active_theme_restyle(app, tmp_path, monkeypatch):
    """_slow_poll must not re-enter apply_theme while ThemeSlicer is yielding."""
    class _Win:
        _applying_theme = True
        _rendered_theme = theme.LIGHT

    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    controller = AppearanceCoordinator(settings, Preferences(), app)
    controller._timer.stop()
    try:
        fake_window = _Win()
        controller._windows.add(fake_window)
        refreshes = 0

        def record_refresh(*args, **kwargs):
            nonlocal refreshes
            refreshes += 1

        monkeypatch.setattr(controller, "refresh", record_refresh)
        controller._slow_poll()
        assert refreshes == 0

        fake_window._applying_theme = False
        monkeypatch.setattr(theme, "is_restyle_active", lambda: True)
        controller._slow_poll()
        assert refreshes == 0
    finally:
        controller._debounce.stop()
        controller._timer.stop()
        controller.setParent(None)
        controller.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()


def test_bounded_markdown_preview_caps_large_docs_and_closes_open_fence():
    small = "# Title\n\nNormal markdown.\n"
    out_small, truncated_small = _bounded_markdown_preview(small)
    assert out_small == small
    assert truncated_small is False

    prefix = "# Title\n\n```python\n" + ("x = 1\n" * 12_000)
    out_large, truncated_large = _bounded_markdown_preview(prefix, limit=1000)
    assert truncated_large is True
    assert len(out_large) < len(prefix)
    # Fence should be closed before the truncation notice.
    body_part, _, notice_part = out_large.partition("---")
    assert body_part.count("```") % 2 == 0
    assert "代码" in notice_part
    assert MAX_RICH_MARKDOWN_CHARS <= 60_000


def test_paginated_preview_rasterizes_pages_off_gui_thread(app, monkeypatch):
    """PaginatedPreview must dispatch render_pdf_width onto QThreadPool instead of GUI thread."""
    from io import BytesIO
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    for page_num in range(3):
        c.drawString(40, 760, f"Page {page_num + 1}")
        c.showPage()
    c.save()
    pdf_bytes = buf.getvalue()

    gui_thread = threading.get_ident()
    worker_threads = []

    def fake_render(source, index=1, width=1000, cancelled=None):
        worker_threads.append(threading.get_ident())
        return Image.new("RGB", (200, 280), "white")

    import codepulse.documents.document_images as doc_images
    monkeypatch.setattr(doc_images, "render_pdf_width", fake_render)

    viewer = doc_preview.PaginatedPreview()
    viewer.resize(500, 600)
    viewer.show()
    viewer.load(pdf_bytes)

    loop = QEventLoop()
    deadline_timer = __import__("PySide6.QtCore", fromlist=["QTimer"]).QTimer()
    deadline_timer.setInterval(10)
    steps = [0]

    def check():
        steps[0] += 1
        if (viewer._rendered and viewer._in_flight is None and not viewer._timer.isActive()) or steps[0] > 200:
            deadline_timer.stop()
            loop.quit()

    deadline_timer.timeout.connect(check)
    deadline_timer.start()
    loop.exec()

    try:
        assert viewer._rendered
        assert worker_threads and all(tid != gui_thread for tid in worker_threads)
    finally:
        viewer.shutdown()
        viewer.close()
        viewer.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()


def test_large_activity_panel_expands_in_batches_and_ensure_details_drains_all(app):
    row = ChatMessage("assistant", "")
    row.resize(700, 200)
    row.stream.begin_history()
    for idx in range(25):
        row.stream.tool(
            ToolEvent(f"t-{idx}", "read", {"path": f"f{idx}.py"}, ToolPhase.END, Result(f"out {idx}"), "completed"),
            immediate=False,
        )
    row.stream.replaying_history = False
    row.stream.flush()
    activity = row.activity
    assert activity is not None
    assert activity._deferred_stream is not None

    activity.set_activities_expanded(True)
    # Initial interactive expansion builds a bounded batch first rather than all 25 at once.
    assert 0 < len(activity._records) < 25

    # Explicit ensure_history_details() still drains remaining items synchronously when needed.
    activity.ensure_history_details()
    assert len(activity._records) == 25
    assert activity._deferred_stream is None
    row.close()
    row.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def test_chat_transcript_defers_offscreen_relayout_beyond_threshold(app):
    transcript = ChatTranscript()
    transcript.resize(900, 500)
    transcript.show()
    with transcript.restore_batch():
        for i in range(72):
            transcript.start_message("assistant", f"Message {i}\n" + ("word " * 15))
    app.processEvents()
    initial_width = transcript._laid_out_width
    assert initial_width is not None

    transcript.resize(620, 500)
    with transcript.relayout_batch(defer_offscreen=True):
        pass

    # Offscreen rows are queued for sliced layout while visible rows updated immediately.
    assert transcript._relayout_slice_timer.isActive() or transcript._laid_out_width == max(150, transcript.viewport().width())
    for _ in range(30):
        if not transcript._relayout_slice_queue:
            break
        app.processEvents()
    assert not transcript._relayout_slice_queue
    assert transcript._laid_out_width == max(150, transcript.viewport().width())
    transcript.close()
    transcript.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def test_session_cache_write_skips_hardware_fsync(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_CACHE_DIR", str(tmp_path / "cache"))
    calls = []
    orig = mutations.atomic_write

    def spy(path, text, *, mode=None, durable=True):
        calls.append(durable)
        return orig(path, text, mode=mode, durable=durable)

    monkeypatch.setattr(mutations, "atomic_write", spy)
    session_cache.write(tmp_path / "proj", "s1", session_cache.META, {"ok": True}, {"offset": 0, "guard": "", "fingerprint": [0, 0, 0]})
    assert calls == [False]


def test_reply_review_incremental_visible_chars_matches_full_scan():
    from codepulse.agent import reply_review

    samples = [
        "你好！这是第一句。```python\nprint('有需要随时找我。')\n```还有第二句。我可以帮你处理。",
        "前文说明。\n> 引用：有需要随时找我。\n正常句。如果需要我来。",
        "示例：`code` 以及“如果还需要”。我能帮你。",
        "普通文本没有保护符号。第一句。第二句。随时告诉我。",
    ]
    for sample in samples:
        # Clear incremental state and verify chunked calls match one-shot full scan.
        reply_review._SCAN_CACHE = None
        chunked = [reply_review.review_visible_chars(sample[:i]) for i in range(1, len(sample) + 1)]
        assert all(earlier <= later for earlier, later in zip(chunked, chunked[1:]))
        final_chunked = chunked[-1]
        reply_review._SCAN_CACHE = None
        assert final_chunked == reply_review.review_visible_chars(sample)


def test_layer1_elision_reuses_message_identity_for_unit_cache(tmp_path):
    from codepulse.compact import new_session_runtime
    from codepulse.compact.layer1 import offload_and_snip
    from codepulse.conversation import Conversation
    from codepulse.llm import Message, ToolResultBlock, ToolUseBlock

    runtime = new_session_runtime(tmp_path)
    big_content = "x = 1\n" * 400
    msgs = [Message("user", "write files")]
    for idx in range(5):
        call_id = f"w-{idx}"
        msgs.append(Message("assistant", "", tool_uses=[ToolUseBlock(call_id, "write", {"path": f"f{idx}.py", "content": big_content})]))
        msgs.append(Message("user", "", tool_results=[ToolResultBlock(call_id, "ok")]))

    conv = Conversation.from_messages(msgs)
    first_proj, _ = offload_and_snip(conv.messages(), runtime, elide_mutations=True)
    second_proj, _ = offload_and_snip(conv.messages(), runtime, elide_mutations=True)
    assert first_proj[1] is second_proj[1]
    assert conv._sum_units(first_proj) == conv._sum_units(second_proj)


def test_scoped_instructions_caches_email_and_at_decorators(tmp_path, monkeypatch):
    from codepulse.memory import instructions as instr_mod
    from codepulse.prompt.scoped import ScopedInstructions

    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "CODEPULSE.md").write_text("Contact dev@example.com or use @dataclass.\n", encoding="utf-8")
    target = tmp_path / "sub" / "app.py"
    target.write_text("pass\n", encoding="utf-8")

    calls = 0
    orig_load = instr_mod.load_instructions

    def spy(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig_load(*args, **kwargs)

    monkeypatch.setattr(instr_mod, "load_instructions", spy)
    scoped = ScopedInstructions(tmp_path)
    first = scoped.load(str(target))
    second = scoped.load(str(target))
    assert first == second
    assert calls == 1


def test_filehistory_rewind_preserves_remaining_snapshot_messages(tmp_path):
    from codepulse.filehistory import FileHistory
    from codepulse.llm import Message

    target = tmp_path / "demo.txt"
    target.write_text("v1", encoding="utf-8")
    fh = FileHistory(tmp_path, "sess-rewind")
    m1 = [Message("user", "turn 1")]
    m2 = [*m1, Message("assistant", "ok 1"), Message("user", "turn 2")]
    m3 = [*m2, Message("assistant", "ok 2"), Message("user", "turn 3")]
    fh.make_snapshot(m1, "turn 1")
    fh.track_edit("demo.txt")
    fh.make_snapshot(m2, "turn 2")
    fh.make_snapshot(m3, "turn 3")

    fh.rewind(1, restore_files=False)
    assert len(fh.snapshots) == 2
    assert len(fh.snapshots[0].messages) == 1
    assert len(fh.snapshots[1].messages) == 3


def test_task_update_diamond_dag_is_linear_time(tmp_path):
    import asyncio
    import time as time_mod
    from codepulse.team.manager import TeamManager
    from codepulse.team.tools import TaskUpdateTool

    mgr = TeamManager(tmp_path)
    mgr.create("dag-team")
    # Build a 36-node diamond chain (would be ~2^18 paths if unmemoized).
    rows = [{"id": str(i), "title": f"t{i}", "status": "pending", "blocked_by": []} for i in range(36)]
    for i in range(2, 36, 2):
        rows[i]["blocked_by"] = [str(i - 2)]
        rows[i + 1]["blocked_by"] = [str(i - 2), str(i - 1)] if i + 1 < 36 else []
    mgr.update_tasks("dag-team", lambda r: (r.clear(), r.extend(rows)))

    tool = TaskUpdateTool(mgr)
    t0 = time_mod.perf_counter()
    res = asyncio.run(tool.run({"team": "dag-team", "task_id": "35", "status": "pending"}))
    elapsed = time_mod.perf_counter() - t0
    assert res["id"] == "35"
    assert elapsed < 0.5
