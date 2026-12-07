"""Regression tests for desktop shutdown, thread pool, worker loop, and lock cleanup."""
from __future__ import annotations

import asyncio
import threading
import time

import pytest
from PySide6.QtCore import QEvent, QThread
from PySide6.QtWidgets import QApplication

from codepulse.desktop import desktop_glass
from codepulse.desktop.chat import desktop_attachments
from codepulse.desktop.settings.desktop_provider_editor import finish_qthread_before_quit
from codepulse.desktop.shell import desktop_instance, desktop_launch, desktop_loop
from codepulse.desktop.theme.desktop_wallpaper_motion import WallpaperMotion


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


def write_config(project):
    from codepulse.config import project_config_path

    path = project_config_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "providers:\n"
        "  - use: deepseek\n"
        "    api_key: sk-test\n"
        "    model: deepseek-chat\n",
        encoding="utf-8",
    )
    return path


def test_image_executor_shuts_down_and_recreates():
    executor = desktop_attachments._image_executor()
    future = executor.submit(lambda: 42)
    assert future.result(timeout=2) == 42

    desktop_attachments.shutdown_image_executor(wait=True)
    assert desktop_attachments._IMAGE_EXECUTOR is None

    next_executor = desktop_attachments._image_executor()
    assert next_executor is not executor
    assert next_executor.submit(lambda: 7).result(timeout=2) == 7
    desktop_attachments.shutdown_image_executor(wait=True)


def test_finish_qthread_before_quit_bounds_blocked_threads(qapp):
    release = threading.Event()

    class BlockedThread(QThread):
        def run(self):
            release.wait(timeout=5.0)

    thread = BlockedThread(qapp)
    thread.start()
    try:
        started = time.monotonic()
        finish_qthread_before_quit(thread, timeout_ms=80)
        elapsed = time.monotonic() - started
        assert elapsed < 1.0
        assert thread.isInterruptionRequested()
        assert thread.signalsBlocked()
        assert thread.parent() is None
    finally:
        release.set()
        thread.wait(2000)


def test_worker_loop_closes_even_when_backend_close_times_out(qapp, tmp_path, monkeypatch):
    project = tmp_path / "proj"
    write_config(project)
    window = desktop_glass.SilverDesktopApp(project)
    try:
        loop = window.worker_loop()
        assert not loop.is_closed()

        class HangingBackend:
            async def close(self):
                await asyncio.sleep(10)

        window._project_backends[project / "hanging"] = HangingBackend()
        monkeypatch.setattr(asyncio, "wait_for", _fast_wait_for(0.05))
        window.close()
        QApplication.processEvents()

        thread = getattr(window, "_worker_thread", None)
        assert thread is None or not thread.is_alive()
        assert loop.is_closed()
    finally:
        window.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()


def _fast_wait_for(cap: float):
    real_wait_for = asyncio.wait_for

    async def wrapped(awaitable, timeout=None):
        effective = cap if timeout is None else min(timeout, cap)
        return await real_wait_for(awaitable, timeout=effective)

    return wrapped


def test_close_event_closes_conversation_view_teams_dialog_and_image_executor(qapp, tmp_path):
    project = tmp_path / "proj"
    write_config(project)
    window = desktop_glass.SilverDesktopApp(project)
    try:
        desktop_attachments._image_executor()
        window._show_teams()
        teams_dialog = window.teams_dialog
        assert teams_dialog is not None
        assert not window.conversation_view._closed

        window.close()
        QApplication.processEvents()

        assert window.conversation_view._closed is True
        assert desktop_attachments._IMAGE_EXECUTOR is None
        assert window.teams_dialog is None
        assert not any(t.name == "codepulse-worker" and t.is_alive() for t in threading.enumerate())
    finally:
        window.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()


def test_single_instance_releases_only_after_desktop_main_returns(monkeypatch, tmp_path):
    events = []

    class FakeSignal:
        def __init__(self):
            self._slots = []

        def connect(self, fn):
            self._slots.append(fn)

        def emit(self):
            for fn in list(self._slots):
                fn()

    class FakeApp:
        def __init__(self):
            self.aboutToQuit = FakeSignal()

        def setApplicationName(self, *_a):
            pass

        def setStyle(self, *_a):
            pass

        def setWindowIcon(self, *_a):
            pass

        def processEvents(self):
            pass

    fake_app = FakeApp()

    class TrackingInstance:
        def acquire(self):
            events.append("acquire")
            return True

        def release(self):
            events.append("release")

    monkeypatch.setattr(desktop_instance, "SingleInstance", TrackingInstance)
    monkeypatch.setattr(desktop_launch, "QApplication", type("StubQApp", (), {"instance": staticmethod(lambda: fake_app)}))
    monkeypatch.setattr("codepulse.desktop.shell.desktop_process_job.bind_process_job", lambda: False)
    monkeypatch.setattr(desktop_launch, "configure_windows_app_id", lambda: None)
    monkeypatch.setattr(desktop_launch, "configure_windows_webengine_sandbox", lambda: None)
    monkeypatch.setattr(desktop_launch, "apply_app_icon", lambda *_a, **_k: None)
    monkeypatch.setattr(desktop_launch, "startup_account", lambda *_a, **_k: None)
    monkeypatch.setattr(desktop_launch, "_start_orphan_reconcile", lambda: None)
    monkeypatch.setattr(desktop_launch, "_report_job_status", lambda: None)
    monkeypatch.setattr("codepulse.desktop.shell.desktop_logging.configure_desktop_logging", lambda *_a, **_k: None)
    monkeypatch.setattr("codepulse.desktop.shell.desktop_boot_animation.create_boot_splash", lambda *_a, **_k: None)
    monkeypatch.setattr("codepulse.desktop.settings.desktop_settings.open_desktop_settings", lambda: None)
    monkeypatch.setattr("codepulse.desktop.theme.desktop_theme_prefs.committed_theme", lambda *_a: None)

    class FakeAccounts:
        root = tmp_path

        def close(self):
            events.append("accounts.close")

    monkeypatch.setattr("codepulse.account.AccountStore", FakeAccounts)

    def fake_desktop_main(**_kwargs):
        events.append("desktop_main.enter")
        fake_app.aboutToQuit.emit()
        assert "release" not in events, "SingleInstance 锁不应在 aboutToQuit 期间提前释放"
        events.append("desktop_main.exit")

    monkeypatch.setattr(desktop_glass, "main", fake_desktop_main)
    monkeypatch.setattr(desktop_glass.typography, "configure_high_dpi", lambda: None)

    desktop_launch.main()
    assert events == [
        "acquire",
        "desktop_main.enter",
        "accounts.close",
        "desktop_main.exit",
        "release",
    ]


def test_wallpaper_motion_stop_terminates_composer_thread(qapp, tmp_path):
    from PySide6.QtWidgets import QWidget

    host = QWidget()
    host.background_image_path = str(tmp_path / "missing.png")
    host._wallpaper_effects_active = False
    motion = WallpaperMotion(host)
    assert motion._thread.isRunning()
    motion.stop()
    assert not motion._thread.isRunning()
    host.close()
    host.deleteLater()


def test_worker_loop_shuts_down_default_executor(qapp):
    class LoopOwner(desktop_loop.TurnRunner):
        pass

    owner = LoopOwner()
    loop = owner.worker_loop()
    ran = asyncio.run_coroutine_threadsafe(asyncio.to_thread(lambda: "ok"), loop).result(timeout=2)
    assert ran == "ok"
    loop.call_soon_threadsafe(loop.stop)
    owner._worker_thread.join(timeout=2)
    assert not owner._worker_thread.is_alive()
    assert loop.is_closed()


def test_shutdown_runtime_resources_is_idempotent_for_app_quit_path(qapp, tmp_path):
    project = tmp_path / "proj"
    write_config(project)
    window = desktop_glass.SilverDesktopApp(project)
    try:
        desktop_attachments._image_executor()
        loop = window.worker_loop()
        window._shutdown_runtime_resources()

        assert window._runtime_shut_down is True
        assert window._shutdown_event.is_set()
        assert window.conversation_view._closed is True
        assert desktop_attachments._IMAGE_EXECUTOR is None
        assert loop.is_closed()

        # Subsequent closeEvent remains safe and idempotent.
        window.close()
        QApplication.processEvents()
    finally:
        window.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()


def test_resume_service_if_configured_skips_inactive_db_and_forwards_cancel(tmp_path, monkeypatch):
    from PySide6.QtCore import QThreadPool

    from codepulse.automation.store import Store
    from codepulse.desktop.automation import desktop_automation

    home = tmp_path / "auto"
    store = Store(home)
    store.put("t1", tmp_path, {"name": "paused"}, state="paused")

    monkeypatch.setattr(desktop_automation, "automation_home", lambda: home)
    calls = []
    monkeypatch.setattr(desktop_automation, "ensure_service", lambda **kw: calls.append(kw))

    class StubWindow:
        _automation_start_job = None

    stub = StubWindow()
    desktop_automation.resume_service_if_configured(stub)
    assert stub._automation_start_job is None
    assert calls == []

    store.put("t2", tmp_path, {"name": "active"}, state="active")
    desktop_automation.resume_service_if_configured(stub)
    assert stub._automation_start_job is not None
    QThreadPool.globalInstance().waitForDone(3000)
    assert len(calls) == 1
    assert calls[0]["cancel_event"] is stub._automation_start_job.cancelled


def test_ensure_service_respects_cancel_event(tmp_path, monkeypatch):
    from codepulse.automation import client

    called = []
    monkeypatch.setattr(client, "detach", lambda *a, **kw: called.append(a))
    cancel = threading.Event()
    cancel.set()

    with pytest.raises(client.AutomationUnavailable):
        client.ensure_service(home=tmp_path, cancel_event=cancel)
    assert called == []


def test_relative_probe_task_skips_work_when_cancelled(tmp_path, monkeypatch):
    from codepulse.desktop.chat import desktop_chat_code

    probed = []
    monkeypatch.setattr(desktop_chat_code, "relative_file_href", lambda root, tok: probed.append(tok) or None)
    cancel = threading.Event()
    cancel.set()

    task = desktop_chat_code._RelativeProbeTask(tmp_path, "src/app.py", cancel)
    task.run()
    assert probed == []
