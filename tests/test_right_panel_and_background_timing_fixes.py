"""Regression tests for right-panel QQuickWidget safety, HtmlPreview root sync, and background turn timing."""
from __future__ import annotations

import os
import threading
import time
from types import SimpleNamespace

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QWidget
from shiboken6 import delete as cpp_delete

from codepulse.agent import Event
from codepulse.conversation import Conversation
from codepulse.desktop import desktop_events as events
from codepulse.desktop.chat.desktop_runs import SessionRun
from codepulse.desktop.chat.desktop_session_cache import session_key
from codepulse.desktop.shell import desktop_launch
from codepulse.desktop.workspace.desktop_workspace_browser import (
    HtmlPreview,
    _BackdropGuard,
    _DeferredWebResize,
    _quick_widget,
    release_opaque_backdrop,
    screen_snapshot,
)
from test_desktop_glass import qapp, wait_until, window  # noqa: F401


def test_backdrop_guard_and_deferred_resize_tolerate_deleted_qquickwidget(qapp):
    from PySide6.QtQuickWidgets import QQuickWidget

    host = QWidget()
    host.resize(320, 240)
    view = QWidget(host)
    view.resize(320, 240)
    qqw = QQuickWidget(view)
    qqw.resize(320, 240)
    qqw.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)

    release_opaque_backdrop(view)
    guard = view._backdrop_guard
    assert isinstance(guard, _BackdropGuard)
    assert _quick_widget(view) is qqw

    resize = _DeferredWebResize(
        host,
        SimpleNamespace(begin=lambda **_kw: True, end=lambda: None),
        lambda: view,
        lambda _holding: None,
        lambda: None,
    )

    # Simulate QtWebEngine tearing down its internal QQuickWidget delegate.
    cpp_delete(qqw)
    qapp.processEvents()

    guard.watch_paint(lambda: None)
    guard.watch_paint(None)
    guard.set_color(Qt.GlobalColor.black)
    assert not guard.eventFilter(view, QEvent(QEvent.Type.Show))
    assert not guard.eventFilter(view, QEvent(QEvent.Type.ChildAdded))
    assert resize._qqw_frame_ready(qqw, 320, 240) is True
    resize.cancel()
    screen_snapshot(view)
    host.deleteLater()


def test_html_preview_render_crash_shows_diagnostic_and_clears_on_reload(qapp, tmp_path, monkeypatch):
    html = tmp_path / "demo.html"
    html.write_text("<html><body><h1>ok</h1></body></html>", encoding="utf-8")

    preview = HtmlPreview()
    preview.root = tmp_path
    preview.resize(400, 300)
    preview.show()

    class _FakeSettings:
        def setAttribute(self, *_args):
            pass

    class _FakePage:
        def isLoading(self):
            return False

        def setBackgroundColor(self, _color):
            pass

        def settings(self):
            return _FakeSettings()

    class _FakeView(QWidget):
        def __init__(self, parent=None):
            super().__init__(parent)
            self._url = None

        def page(self):
            return _FakePage()

        def url(self):
            from PySide6.QtCore import QUrl
            return self._url or QUrl()

        def setUrl(self, url):
            self._url = url

        def setZoomFactor(self, _z):
            pass

        def zoomFactor(self):
            return 1.0

        def stop(self):
            pass

    fake_view = _FakeView(preview)
    preview.view = fake_view
    monkeypatch.setattr(HtmlPreview, "page_url", staticmethod(lambda p, root=None: __import__("PySide6.QtCore").QtCore.QUrl(f"http://127.0.0.1:9999/{p.name}")))

    assert preview.load(html)
    preview._on_render_process_terminated(2, -1073741515)
    assert preview.hint.isVisible()
    assert "-1073741515" in preview.hint.text()
    assert preview._load_failed is True

    # Re-opening the same file after a crash must reset _load_failed and attempt reload instead of hiding hint silently.
    reloaded = []
    fake_view.setUrl = lambda url: reloaded.append(url.toString())
    assert preview.load(html)
    assert preview._load_failed is False
    assert reloaded == ["http://127.0.0.1:9999/demo.html"]
    preview.deleteLater()


def test_workspace_syncs_html_preview_root_across_project_switches(window, qapp, tmp_path, monkeypatch):
    proj_a = (tmp_path / "proj_a").resolve()
    proj_b = (tmp_path / "proj_b").resolve()
    proj_a.mkdir()
    proj_b.mkdir()
    html_a = proj_a / "a.html"
    html_b = proj_b / "b.html"
    html_a.write_text("<html><body>A</body></html>", encoding="utf-8")
    html_b.write_text("<html><body>B</body></html>", encoding="utf-8")

    ws = window.file_workspace
    captured = []

    class _StubHtmlPage(QWidget):
        def __init__(self, parent=None):
            super().__init__(parent)
            self.root = None
            self.path = None
            self._unloaded = False
            self.view = None

        def load(self, path):
            self.path = path
            self._unloaded = False
            captured.append((path, self.root))
            return True

        def reload(self):
            captured.append((self.path, self.root))
            return True

        def stop(self, **_kw):
            pass

        def unload(self):
            self._unloaded = True

        def shutdown(self):
            self.stop()
            self.unload()

        def sync_theme(self):
            pass

    monkeypatch.setattr(
        "codepulse.desktop.workspace.desktop_workspace_browser.HtmlPreview",
        _StubHtmlPage,
    )

    window._set_project(proj_a, opened=True, silent=True)
    ws.open_file(html_a)
    wait_until(lambda: len(captured) == 1)
    assert captured[0] == (html_a, proj_a)

    window._set_project(proj_b, opened=True, silent=True)
    assert ws._html_preview_page.root == proj_b
    assert ws._html_preview_page._unloaded is True

    # Small HTML file takes fast sync path; root must still be proj_b.
    ws.open_file(html_b)
    wait_until(lambda: len(captured) == 2)
    assert captured[1] == (html_b, proj_b)


def test_background_run_uses_actual_finished_time_not_restore_time(window, qapp, tmp_path):
    other_project = (tmp_path / "bg_proj").resolve()
    other_project.mkdir()

    window._set_project(other_project, opened=True, silent=True)
    controller = window.session_controller
    controller.bind(other_project, Conversation(), "bg-timing")
    controller.conversation.add_user("build page")
    controller.prepare_turn()
    window.conversation_view._view_conversation = controller.conversation
    window.conversation_view._view_key = session_key(other_project, "bg-timing")

    started = time.monotonic() - 25.0  # Pretend turn started 25s ago.
    window._turn_started = started
    window._turn_finished = None
    window.transcript.start_message("user").append("build page")
    window.transcript.start_message("assistant")
    window.transcript.start_activity(started)

    runner = SimpleNamespace(
        session_controller=controller,
        cancel=lambda: None,
        _cancel_requested=threading.Event(),
    )
    run = SessionRun(runner, "Timing Run")
    key = session_key(other_project, "bg-timing")
    window.session_runs.runs[key] = run
    window.session_runs.park()
    try:
        scope = events.EventScope.session(controller.identity)
        controller.conversation.add_assistant("done")
        assert window.session_runs.route(events.ModelEvent(Event(text="done", done=True), scope=scope))
        assert window.session_runs.route(events.Finished(scope=scope))
        assert run.running is False
        assert run.finished_at is not None

        # Simulate user staying away for a long time after background completion.
        run.finished_at = started + 12.0

        assert window.session_runs.restore(run)
        wait_until(lambda: not window.busy)

        # Elapsed time recorded in overview & activity must match ~12s, not ~25s+!
        assert abs(window._overview_last_elapsed_sec - 12.0) < 0.5
        head = window.transcript.current.turn_head or window.transcript.current
        assert head.activity is not None
        assert abs(head.activity.elapsed - 12.0) < 0.5
        assert getattr(window, "_turn_finished", None) is None
    finally:
        window.session_runs.runs.pop(key, None)
        controller.close()


def test_configure_windows_webengine_sandbox_sets_env_when_acl_missing(monkeypatch, tmp_path):
    if os.name != "nt":
        return
    fake_pyside = tmp_path / "PySide6"
    fake_pyside.mkdir()
    (fake_pyside / "__init__.py").write_text("", encoding="utf-8")
    (fake_pyside / "QtWebEngineProcess.exe").write_bytes(b"")
    (fake_pyside / "Qt6WebEngineCore.dll").write_bytes(b"")

    monkeypatch.delenv("QTWEBENGINE_DISABLE_SANDBOX", raising=False)
    monkeypatch.delenv("QTWEBENGINE_CHROMIUM_FLAGS", raising=False)
    monkeypatch.setattr(
        desktop_launch.importlib.util,
        "find_spec",
        lambda name: SimpleNamespace(origin=str(fake_pyside / "__init__.py")) if name == "PySide6" else None,
    )
    monkeypatch.setattr(desktop_launch, "_has_sandbox_read_acl", lambda _p: False)

    flagged = desktop_launch.configure_windows_webengine_sandbox()
    assert flagged is not None
    assert os.environ.get("QTWEBENGINE_DISABLE_SANDBOX") == "1"

    # When ACL is present, sandbox must remain enabled.
    monkeypatch.delenv("QTWEBENGINE_DISABLE_SANDBOX", raising=False)
    monkeypatch.setattr(desktop_launch, "_has_sandbox_read_acl", lambda _p: True)
    assert desktop_launch.configure_windows_webengine_sandbox() is None
    assert "QTWEBENGINE_DISABLE_SANDBOX" not in os.environ


def test_settings_web_bridge_freezes_hidden_view_and_thaws_on_reopen(qapp):
    from PySide6.QtWebEngineCore import QWebEnginePage
    from codepulse.desktop.settings.desktop_settings_web import SettingsWebBridge

    states = []

    class _FakePage:
        def __init__(self):
            self.state = QWebEnginePage.LifecycleState.Active

        def lifecycleState(self):
            return self.state

        def setLifecycleState(self, state):
            self.state = state
            states.append(state)

    class _FakeView:
        def __init__(self):
            self._page = _FakePage()

        def page(self):
            return self._page

    from PySide6.QtWidgets import QWidget

    main_win = QWidget()
    dialog = QWidget()
    view = _FakeView()
    bridge = SettingsWebBridge.__new__(SettingsWebBridge)
    bridge._window = main_win
    bridge._dialog = dialog
    bridge._web_view = view
    bridge._alive = True
    bridge._js_ready = False
    bridge._lifecycle_seq = 0

    try:
        # Keep the main window visible throughout (real production condition!).
        main_win.show()
        # Visible settings dialog must never be frozen.
        dialog.show()
        qapp.processEvents()
        bridge.freeze_if_hidden()
        assert view.page().lifecycleState() == QWebEnginePage.LifecycleState.Active

        # Closing the settings dialog freezes it even though the main window stays visible.
        dialog.hide()
        qapp.processEvents()
        bridge.freeze_if_hidden()
        assert view.page().lifecycleState() == QWebEnginePage.LifecycleState.Frozen

        bridge._set_web_lifecycle(active=True)
        assert view.page().lifecycleState() == QWebEnginePage.LifecycleState.Active
        assert states == [
            QWebEnginePage.LifecycleState.Frozen,
            QWebEnginePage.LifecycleState.Active,
        ]
    finally:
        dialog.close()
        dialog.deleteLater()
        main_win.close()
        main_win.deleteLater()


def test_quota_login_dialog_freezes_when_hidden_and_idle(qapp, tmp_path, monkeypatch):
    from PySide6.QtWebEngineCore import QWebEnginePage
    from codepulse.desktop.settings import desktop_quota_login as login
    from codepulse.provider_quota_cookie import ConsoleProfile

    monkeypatch.setattr(login.userdirs, "path", lambda *args: tmp_path)
    dlg = login.QuotaLoginDialog(
        None,
        provider_id="lifecycle-test",
        provider_name="测试",
        profile_cfg=ConsoleProfile(login_url="about:blank", cookie_domains=("scnet.cn",), adapter="scnet_cookie"),
    )
    try:
        wait_until(lambda: not dlg._web_view.page().isLoading())
        # Hidden & waiting on background sync timer -> Frozen.
        dlg._background.show()
        dlg._sync_url = "https://www.scnet.cn/"
        dlg._sync_timer.start(60000)
        dlg._pause_scnet("login")
        assert dlg._web_page.lifecycleState() == QWebEnginePage.LifecycleState.Frozen

        # Reloading or showing the dialog thaws back to Active.
        dlg.resume_scnet()
        assert dlg._web_page.lifecycleState() == QWebEnginePage.LifecycleState.Active

        # Hiding after sync completes freezes again.
        dlg._restoring = False
        dlg._sync_loading = False
        dlg.show()
        qapp.processEvents()
        assert dlg._web_page.lifecycleState() == QWebEnginePage.LifecycleState.Active
        dlg.hide()
        qapp.processEvents()
        assert dlg._web_page.lifecycleState() == QWebEnginePage.LifecycleState.Frozen
    finally:
        dlg._finalize_close()
        dlg.close()
        qapp.processEvents()


def test_html_preview_freeze_and_unload_emit_no_visible_lifecycle_warning(qapp, tmp_path):
    from PySide6.QtCore import qInstallMessageHandler
    from PySide6.QtWebEngineCore import QWebEnginePage

    html = tmp_path / "anim.html"
    html.write_text("<!DOCTYPE html><html><body><h1>Hi</h1></body></html>", encoding="utf-8")

    qt_warnings = []
    prev_handler = qInstallMessageHandler(lambda _mode, _ctx, msg: qt_warnings.append(msg))
    hp = HtmlPreview()
    try:
        hp.root = tmp_path
        hp.resize(400, 300)
        hp.show()
        assert hp.load(html)
        assert hp._loading_cover.isVisible() is True
        wait_until(lambda: hp.view is not None and not hp.view.page().isLoading() and not hp._loading_cover.isVisible())

        qt_warnings.clear()
        hp.stop(freeze=True)
        qapp.processEvents()
        assert hp.view.page().lifecycleState() == QWebEnginePage.LifecycleState.Frozen
        assert not any("setLifecycleState" in msg for msg in qt_warnings)

        # Reopen after unload must still engage loading cover cleanly.
        hp.unload()
        qapp.processEvents()
        assert hp.view.page().lifecycleState() == QWebEnginePage.LifecycleState.Frozen
        assert not any("setLifecycleState" in msg for msg in qt_warnings)

        assert hp.load(html)
        assert hp._loading_cover.isVisible() is True
        wait_until(lambda: not hp.view.page().isLoading() and not hp._loading_cover.isVisible())
    finally:
        qInstallMessageHandler(prev_handler)
        hp.unload()
        hp.deleteLater()


def test_async_file_switch_keeps_existing_preview_until_loaded(window, qapp, tmp_path):
    from PySide6.QtGui import QImage

    ws = window.file_workspace
    ws.set_open(True)

    py_file = tmp_path / "code.py"
    py_file.write_text("x = 1\n", encoding="utf-8")
    png_file = tmp_path / "pic.png"
    img = QImage(32, 32, QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.blue)
    assert img.save(str(png_file))

    ws.open_file(py_file)
    wait_until(lambda: ws.pages.currentWidget() is ws.text)

    switched_to_empty = []
    orig_set_current = ws.pages.setCurrentWidget

    def spy_set_current(widget):
        if widget is ws.empty:
            switched_to_empty.append(True)
        return orig_set_current(widget)

    ws.pages.setCurrentWidget = spy_set_current
    try:
        ws.open_file(png_file)
        wait_until(lambda: ws.pages.currentWidget() is ws.image_scroll)
        assert switched_to_empty == []
    finally:
        ws.pages.setCurrentWidget = orig_set_current
