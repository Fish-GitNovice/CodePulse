"""Regression guards for P1 long-running stability, memory bounds, and UI responsiveness."""
from __future__ import annotations

import asyncio
import gc
import os
from types import SimpleNamespace
import weakref

import pytest

from codepulse.automation import paths as automation_paths
from codepulse.conversation import Conversation
from codepulse.mcp import catalog_cache
from codepulse.session.backends import ProjectBackend
from codepulse.session.controller import SessionController
from codepulse.task.manager import Manager, Status
from codepulse import usage_stats


@pytest.mark.skipif(os.name != "nt", reason="Windows process counters")
def test_windows_metrics_reuse_the_counter_type_across_samples():
    import ctypes
    from codepulse import observability

    def counter_types():
        gc.collect()
        return {cls for cls in ctypes.Structure.__subclasses__() if cls.__module__ == observability.__name__}

    assert observability._windows_memory_counters() is not None
    initial = counter_types()
    for _ in range(32):
        sample = observability._windows_memory_counters()
        assert sample is not None and min(sample) > 0
        handles = observability.open_handle_count()
        assert handles is not None and handles > 0
    assert counter_types() == initial


def test_task_manager_releases_asyncio_objects_and_failed_subagent_on_finalize(tmp_path):
    class _FailingWorker:
        async def run_to_completion(self, _conv, _task, _events):
            raise RuntimeError("boom")

    class _SuccessWorker:
        async def run_to_completion(self, _conv, _task, _events):
            return "ok"

    async def exercise():
        mgr = Manager(storage_dir=tmp_path / "tasks")
        failed_worker = _FailingWorker()
        ok_worker = _SuccessWorker()
        failed_ref = weakref.ref(failed_worker)

        tid_fail = await mgr.launch(failed_worker, Conversation(), "fail-job", "run fail")
        tid_ok = await mgr.launch(ok_worker, Conversation(), "ok-job", "run ok")
        del failed_worker, ok_worker
        await mgr.wait_all()
        gc.collect()

        bt_fail = mgr._tasks[tid_fail]
        assert bt_fail.status is Status.FAILED
        assert bt_fail.events is None and bt_fail.work is None and bt_fail.handle is None
        assert bt_fail.sub_agent is None
        assert failed_ref() is None

        bt_ok = mgr._tasks[tid_ok]
        assert bt_ok.status is Status.COMPLETED
        assert bt_ok.events is None and bt_ok.work is None and bt_ok.handle is None
        assert bt_ok.sub_agent is not None  # Completed tasks remain resumable via send_message.

    asyncio.run(exercise())


def test_session_controller_bounds_open_execution_journals_lru(tmp_path):
    from codepulse.tool import new_default_registry

    class _DummyProvider:
        name = "local"
        model = "m"
        context_window = 100_000

    projects = [tmp_path / f"proj_{i}" for i in range(6)]
    for p in projects:
        p.mkdir()

    ctrl = SessionController(projects[0])
    closed_roots: list[str] = []
    try:
        for proj in projects:
            ctrl.bind(proj, Conversation())
            agent = ctrl.create_agent(_DummyProvider(), new_default_registry(proj), "sys", cwd=str(proj))
            journal = agent.execution_journal
            assert journal is not None
            orig_close = journal.close

            resolved_root = str(proj.resolve())

            def _wrapped_close(root=resolved_root, fn=orig_close):
                closed_roots.append(root)
                return fn()

            journal.close = _wrapped_close
            assert len(ctrl._journals) <= ctrl._max_open_journals
        assert len(ctrl._journals) == ctrl._max_open_journals
        assert len(closed_roots) == len(projects) - ctrl._max_open_journals
    finally:
        ctrl.close(close_journals=True)


def test_project_backend_connection_pool_callback_has_no_strong_cycle(tmp_path):
    gc.collect()
    gc.disable()
    try:
        backend = ProjectBackend(tmp_path)
        ref = weakref.ref(backend)
        asyncio.run(backend.close())
        del backend
        assert ref() is None
    finally:
        gc.enable()
        gc.collect()


def test_model_price_caches_static_lookups_and_preserves_dynamic_deepseek():
    usage_stats._static_model_price.cache_clear()
    first = usage_stats.model_price("claude-sonnet-4-5", "USD")
    second = usage_stats.model_price("claude-sonnet-4-5", "USD")
    assert first is not None and first == second
    info = usage_stats._static_model_price.cache_info()
    assert info.hits >= 1

    # DeepSeek V4 peak vs off-peak timestamps still resolve dynamically.
    peak_ts = 1798509600.0  # 2026-12-29 10:00:00 +08:00 (Tuesday morning peak)
    offpeak_ts = 1798477200.0  # 2026-12-29 01:00:00 +08:00 (off-peak)
    p_peak = usage_stats.model_price("deepseek-v4-pro", "USD", timestamp=peak_ts)
    p_off = usage_stats.model_price("deepseek-v4-pro", "USD", timestamp=offpeak_ts)
    assert p_peak is not None and p_off is not None
    assert p_peak.fresh > p_off.fresh


def test_bounded_module_caches_evict_above_limit(tmp_path):
    old_doc = dict(catalog_cache._DOC_CACHE)
    old_res = dict(automation_paths._RESTRICTED_PATHS)
    try:
        catalog_cache._DOC_CACHE.clear()
        for idx in range(40):
            p = tmp_path / f"cat_{idx}.json"
            p.write_text('{"entries": {}, "cooldowns": {}}', encoding="utf-8")
            catalog_cache._read_doc(p)
        assert len(catalog_cache._DOC_CACHE) <= 32

        automation_paths._RESTRICTED_PATHS.clear()
        for idx in range(300):
            automation_paths._remember_restricted_path(f"k_{idx}", (1, idx, idx))
        assert len(automation_paths._RESTRICTED_PATHS) <= automation_paths._MAX_RESTRICTED_PATHS
    finally:
        catalog_cache._DOC_CACHE.clear()
        catalog_cache._DOC_CACHE.update(old_doc)
        automation_paths._RESTRICTED_PATHS.clear()
        automation_paths._RESTRICTED_PATHS.update(old_res)


@pytest.fixture
def document_clones(monkeypatch):
    """Count native destruction, even after PySide has discarded the wrapper."""
    from PySide6.QtGui import QTextDocument

    clone = QTextDocument.clone
    counts = SimpleNamespace(created=0, destroyed=0)

    def destroyed(*_):
        counts.destroyed += 1

    def tracked(document, *args, **kwargs):
        copy = clone(document, *args, **kwargs)
        counts.created += 1
        copy.destroyed.connect(destroyed)
        return copy

    monkeypatch.setattr(QTextDocument, "clone", tracked)
    return counts


@pytest.mark.desktop
def test_user_bubble_measurements_release_documents_during_page_churn(document_clones):
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication

    from codepulse.desktop.chat.desktop_chat import natural_text_width
    from codepulse.desktop.chat.desktop_session_cache import SessionPageCache
    from codepulse.desktop.chat.desktop_transcript import ChatTranscript

    app = QApplication.instance() or QApplication([])
    cache = SessionPageCache(max_pages=2)
    try:
        for page in range(8):
            transcript = ChatTranscript()
            cache.put(SimpleNamespace(key=page, transcript=transcript, cost=1))
            with transcript.restore_batch():
                for i in range(4):
                    transcript.start_message("user", f"Question {page} / {i} about `symbol`")
            row = transcript.messages[-1]
            browser = row.body
            width = natural_text_width(browser)
            before = document_clones.created
            assert width > 0 and natural_text_width(browser) == width
            assert document_clones.created == before
            row.append(" with a longer follow-up")
            assert natural_text_width(browser) > width
            app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            app.processEvents()
            # Even the pages that are still cached must release scratch copies.
            assert document_clones.destroyed == document_clones.created
        assert len(cache.pages) == 2
        assert document_clones.created >= 8
    finally:
        cache.clear()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.desktop
@pytest.mark.parametrize("truncated", [False, True])
def test_sealed_chat_document_lives_only_as_long_as_its_run(document_clones, truncated):
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication

    from codepulse.desktop.chat.desktop_chat import ChatMessage
    from codepulse.history_window import ASSISTANT_PREVIEW_CHARS

    app = QApplication.instance() or QApplication([])
    row = ChatMessage("assistant", "")
    try:
        row._append_markdown("Opening **summary**", done=True)
        text = row.body.toPlainText()
        if truncated:
            row._pending_seal_text = text + ("x" * ASSISTANT_PREVIEW_CHARS)
        row.seal_before_tool()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        run = row.activity._runs[0]
        assert run["browser"].toPlainText().startswith(text)
        assert (run["button"] is not None) == truncated
        assert document_clones.created - document_clones.destroyed == (0 if truncated else 1)
    finally:
        row.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert document_clones.destroyed == document_clones.created


@pytest.mark.desktop
@pytest.mark.parametrize("name", ["send", "addAttachment"])
def test_composer_buttons_release_finished_and_interrupted_animations(name):
    from PySide6.QtCore import QEvent, Qt, QVariantAnimation
    from PySide6.QtWidgets import QApplication

    from codepulse.glass.controls import LiquidButton

    app = QApplication.instance() or QApplication([])
    button = LiquidButton()
    button.setObjectName(name)
    button.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    button.show()
    try:
        for _ in range(12):
            if name == "send":
                # Restoring a draft enables send, leaving the page can interrupt it.
                button.setEnabled(False)
                button.setEnabled(True)
                wake = button._send_wake_anim
                wake.setCurrentTime(wake.duration() // 2)
                button.setEnabled(False)
                button.setEnabled(True)
                wake = button._send_wake_anim
                wake.setCurrentTime(wake.duration())
                assert button._send_wake_anim is None and button._send_wake_t == 1.0
            else:
                button.setProperty("menuOpen", True)
                opening = button._glyph_anim
                opening.setCurrentTime(opening.duration() // 2)
                assert 0 < button._glyph_angle < 45
                button.setProperty("menuOpen", False)
                closing = button._glyph_anim
                closing.setCurrentTime(closing.duration())
                assert button._glyph_anim is None and button._glyph_angle == 0.0
            app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not button.findChildren(QVariantAnimation)
    finally:
        button.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.desktop
def test_desktop_lazy_timers_and_transcript_dispose_release_resources(tmp_path):
    from PySide6.QtCore import QEvent, QTimer
    from PySide6.QtWidgets import QApplication

    from codepulse.desktop.chat.desktop_chat import ChatMessage
    from codepulse.desktop.chat.desktop_chat_widgets import MessageAction
    from codepulse.desktop.chat.desktop_session_cache import SessionPageCache
    from codepulse.desktop.chat.desktop_transcript import ChatTranscript

    app = QApplication.instance() or QApplication([])
    transcript = ChatTranscript()
    with transcript.restore_batch():
        for i in range(6):
            transcript.start_message("user", f"Q{i}")
            transcript.start_message("assistant", f"A{i}")

    # Static historical rows should not eagerly allocate stream/action/drag QTimers.
    row_timers = sum(len(m.findChildren(QTimer)) for m in transcript.messages)
    assert row_timers == 0

    # Lazy properties still work on demand when accessed.
    action = MessageAction("copy")
    assert action._confirmation_timer is None
    action.confirm_copy()
    assert action._confirmation.isActive()
    action._confirmation.stop()
    action.deleteLater()

    # Park & dispose must release idle browser pool and allow ChatTranscript GC.
    msg = transcript.messages[-1]
    assert isinstance(msg, ChatMessage)
    transcript._browser_pool.append(transcript._acquire_browser())
    assert len(transcript._browser_pool) == 1
    transcript.release_idle_buffers()
    assert len(transcript._browser_pool) == 0

    t_ref = weakref.ref(transcript)
    SessionPageCache.dispose(SimpleNamespace(transcript=transcript))
    del msg, transcript
    for _ in range(3):
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
    gc.collect()
    assert t_ref() is None


@pytest.mark.desktop
def test_overview_panel_defers_excess_tool_row_slices_while_hidden(tmp_path, monkeypatch):
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtWidgets import QApplication

    from codepulse import sessions as session_store
    from codepulse.desktop import desktop_glass
    from codepulse.desktop.shell.desktop_overview_state import ToolCallItem

    app = QApplication.instance() or QApplication([])
    session_store.set_client(session_store.CLIENT_DESKTOP)
    monkeypatch.setattr(
        desktop_glass,
        "load",
        lambda _p: SimpleNamespace(providers=[SimpleNamespace(name="local", model="m")]),
    )
    win = desktop_glass.SilverDesktopApp(tmp_path)
    win.user_config_path = tmp_path / "unused.yaml"
    win._appearance_controller._timer.stop()
    win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        panel = win.overview_controller.content
        assert not panel.isVisible()
        calls = tuple(
            ToolCallItem(f"t-{i}", "read", f"f{i}.py", "ok", 0.0, 10.0)
            for i in range(40)
        )
        panel._sync_tool_rows(calls)
        app.processEvents()
        # While hidden, only the initial batch is built; excess rows wait until panel is shown.
        assert len(panel._tool_rows) == panel._INITIAL_TOOL_ROW_BATCH
        assert panel._tool_rows_pending_start == panel._INITIAL_TOOL_ROW_BATCH

        # Showing the overview card resumes sliced construction cleanly to completion.
        win.show()
        win.overview_controller.show_floating()
        panel._sync_tool_rows(calls)
        for _ in range(10):
            app.processEvents()
        assert len(panel._tool_rows) == 40
        assert panel._tool_rows_pending == ()
    finally:
        win.close()
        win.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
