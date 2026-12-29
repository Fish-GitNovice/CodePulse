"""Protective performance guardrails for enlarged HTML/WebGL previews and host stability."""
import gc
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QPoint, QSettings, Qt, QUrl
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWebEngineCore import QWebEnginePage
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from codepulse.desktop import desktop_glass
from codepulse.desktop.shell import desktop_visual_shell as visual_shell
from codepulse.desktop.shell.desktop_splash import SplashScreen
from codepulse.desktop.workspace.desktop_workspace_browser import (
    PREVIEW_HTTP_CACHE_MAX_BYTES,
    PREVIEW_PERF_GUARD_NAME,
    PREVIEW_SVG_TITLE_SUPPRESSOR_NAME,
    HtmlPreview,
    WorkspaceBrowser,
    build_preview_perf_guard_source,
)


@pytest.fixture(scope="module")
def app():
    instance = QApplication.instance() or QApplication([])
    instance.setStyle("Fusion")
    instance.setQuitOnLastWindowClosed(False)
    return instance


@pytest.fixture
def window(app, monkeypatch, tmp_path):
    ini = QSettings(str(tmp_path / "desktop.ini"), QSettings.Format.IniFormat)
    ini.setValue("preferences/theme", "dark")
    ini.setValue("preferences/wallpaper_effects_enabled", False)
    ini.sync()
    monkeypatch.setattr(
        "codepulse.desktop.settings.desktop_settings.open_desktop_settings",
        lambda **_kw: QSettings(str(tmp_path / "desktop.ini"), QSettings.Format.IniFormat),
    )
    monkeypatch.setattr(
        desktop_glass,
        "load",
        lambda _: SimpleNamespace(providers=[SimpleNamespace(name="local", model="offline", context_window=200_000)]),
    )
    win = desktop_glass.SilverDesktopApp(tmp_path)
    win.user_config_path = tmp_path / "user-config.yaml"
    win.show()
    QApplication.processEvents()
    yield win
    win.close()
    win.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def _wait_until(app, predicate, timeout_ms=6000):
    steps = max(1, timeout_ms // 40)
    for _ in range(steps):
        if predicate():
            return True
        QTest.qWait(40)
        app.processEvents()
    return bool(predicate())


def _run_js(app, page, expr, timeout_ms=2000):
    box = []
    wrapped = f"JSON.stringify((() => ({expr}))())"
    page.runJavaScript(wrapped, box.append)
    _wait_until(app, lambda: bool(box), timeout_ms=timeout_ms)
    if not box or not isinstance(box[0], str) or not box[0]:
        return None
    import json
    return json.loads(box[0])


def test_configure_desktop_gc_raises_low_thresholds_only():
    before = gc.get_threshold()
    try:
        gc.set_threshold(700, 10, 10)
        raised = desktop_glass.configure_desktop_gc()
        assert raised[0] >= 2000 and raised[1] >= 15 and raised[2] >= 30
        gc.set_threshold(5000, 25, 45)
        kept = desktop_glass.configure_desktop_gc()
        assert kept == (5000, 25, 45)
    finally:
        gc.set_threshold(*before)


def test_html_preview_perf_guard_caps_dpr_above_floor_and_handles_scale(app, tmp_path):
    """DPR guard must clamp >= 1.0 (preserving OrbitControls `dpr | 0`) and apply adaptive scales."""
    html_file = tmp_path / "scene.html"
    html_file.write_text(
        """<!DOCTYPE html>
<html><body>
<canvas id="c"></canvas>
<script>
window.__scaleEvents = [];
window.__appliedPR = [];
window.__cp = {
  renderer: {
    setPixelRatio(r) { window.__appliedPR.push(['renderer', r]); },
    setSize(w, h) {},
  },
  composer: {
    setPixelRatio(r) { window.__appliedPR.push(['composer', r]); },
    setSize(w, h) {},
  },
};
window.addEventListener('codepulse:perfscale', (e) => window.__scaleEvents.push(e.detail.scale));
</script>
</body></html>""",
        encoding="utf-8",
    )
    host = QWidget()
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    host.setLayout(QVBoxLayout())
    host.layout().setContentsMargins(0, 0, 0, 0)
    preview = HtmlPreview(host)
    preview.root = tmp_path
    host.layout().addWidget(preview)
    host.resize(1300, 900)
    host.show()

    try:
        assert preview.load(html_file)
        assert _wait_until(
            app,
            lambda: preview.view is not None and not preview.view.page().isLoading()
            and bool(_run_js(app, preview.view.page(), "Boolean(window.__codepulsePerfGuard)")),
            timeout_ms=6000,
        )
        assert preview.profile.httpCacheMaximumSize() == PREVIEW_HTTP_CACHE_MAX_BYTES
        assert preview.profile.scripts().find(PREVIEW_PERF_GUARD_NAME)

        # Effective DPR must be capped safely while never dipping below 1.0 (`dpr | 0` === 1).
        info = _run_js(
            app,
            preview.view.page(),
            "({dpr: window.devicePixelRatio, bitOr: (window.devicePixelRatio | 0), scale: window.__codepulseRenderScale, overBudget: window.__codepulsePerfGuard.budgetScaleForArea(1400 * 900)})",
        )
        assert info["dpr"] >= 1.0 and info["dpr"] <= 1.0
        assert info["bitOr"] >= 1
        assert info["scale"] == 1.0
        assert 0.72 <= info["overBudget"] < 1.0

        # Adaptive scale adjustment updates Three.js renderer + composer without lowering window.devicePixelRatio < 1.
        _run_js(app, preview.view.page(), "(window.__codepulsePerfGuard.setScale(0.75), true)")
        state = _run_js(
            app,
            preview.view.page(),
            "({dpr: window.devicePixelRatio, pr: window.__appliedPR, ev: window.__scaleEvents})",
        )
        assert state["dpr"] == 1.0
        assert ["renderer", 0.75] in state["pr"]
        assert ["composer", 0.75] in state["pr"]
        assert 0.75 in state["ev"]
    finally:
        preview.unload()
        host.close()


def test_html_preview_suppresses_svg_title_tooltip(app, tmp_path):
    """整页 SVG 的 <title> 说明要被转成 aria-label 并移除——鼠标放哪都不再弹原生气泡。

    回归背景：生成的 pelican 动画把整幅画的描述写成 `<svg><title>`，SVG 铺满
    整页后鼠标悬浮处处触发原生 tooltip。预览层必须在文档创建时清掉它，同时
    保留无障碍名称。
    """
    html_file = tmp_path / "scene.html"
    html_file.write_text(
        """<!DOCTYPE html>
<html><head><meta charset="utf-8"></head><body style="margin:0">
<svg id="scene" viewBox="0 0 100 100" role="img" style="width:100vw;height:100vh">
  <title>一只鹈鹕骑着自行车沿黄昏公路前进</title>
  <rect width="100" height="100" fill="#345"/>
</svg>
</body></html>""",
        encoding="utf-8",
    )
    host = QWidget()
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    host.setLayout(QVBoxLayout())
    host.layout().setContentsMargins(0, 0, 0, 0)
    preview = HtmlPreview(host)
    preview.root = tmp_path
    host.layout().addWidget(preview)
    host.resize(800, 600)
    host.show()

    try:
        assert preview.load(html_file)
        assert _wait_until(
            app,
            lambda: preview.view is not None and not preview.view.page().isLoading()
            and bool(_run_js(app, preview.view.page(), "Boolean(window.__codepulseSvgTitleClean)")),
            timeout_ms=6000,
        )
        assert preview.view.page().scripts().find(PREVIEW_SVG_TITLE_SUPPRESSOR_NAME)
        state = _run_js(
            app,
            preview.view.page(),
            "({label: document.querySelector('#scene').getAttribute('aria-label'),"
            " titles: document.querySelectorAll('svg title').length})",
        )
        assert state["label"] == "一只鹈鹕骑着自行车沿黄昏公路前进"
        assert state["titles"] == 0
    finally:
        preview.unload()
        host.close()


def test_html_tab_switch_freezes_and_close_tab_unloads_webgl(app, window, tmp_path):
    """Switching to code freezes HtmlPreview immediately; closing the HTML tab unloads WebGL/DOM."""
    html_file = tmp_path / "demo.html"
    html_file.write_text("<!DOCTYPE html><html><body><h1>Hi</h1><script>window.__ok=1;</script></body></html>", encoding="utf-8")
    py_file = tmp_path / "note.py"
    py_file.write_text("print('hi')\n", encoding="utf-8")

    ws = window.file_workspace
    ws.set_open(True)
    ws.open_file(py_file)
    assert _wait_until(app, lambda: ws.active_path == py_file and ws._preview_kind == "text")

    ws.open_file(html_file)
    assert _wait_until(
        app,
        lambda: ws._html_preview_page is not None
        and ws._html_preview_page.view is not None
        and not ws._html_preview_page._unloaded
        and ws.pages.currentWidget() is ws._html_preview_page,
        timeout_ms=6000,
    )
    hp = ws._html_preview_page
    assert hp.theme_live_surface() is True

    # Switching preview tab to Code stops & freezes Chromium right away.
    ws.view_modes.setCurrentIndex(1)
    QApplication.processEvents()
    assert ws.pages.currentWidget() is ws.text
    assert hp.view.page().lifecycleState() == QWebEnginePage.LifecycleState.Frozen

    # Back to HTML preview reactivates it, then closing the HTML tab unloads GPU/JS state completely.
    ws.view_modes.setCurrentIndex(0)
    assert _wait_until(
        app,
        lambda: ws.pages.currentWidget() is hp and hp.view.page().lifecycleState() == QWebEnginePage.LifecycleState.Active,
        timeout_ms=4000,
    )
    html_idx = ws._find_tab(ws.TAB_FILE, html_file)
    assert html_idx >= 0
    ws.close_tab(html_idx)
    QApplication.processEvents()
    assert hp._unloaded is True
    assert hp.path is None
    assert hp.theme_live_surface() is False
    assert hp.view.url() == QUrl("about:blank")
    assert hp.view.page().lifecycleState() == QWebEnginePage.LifecycleState.Frozen


def test_wallpaper_motion_yields_when_expanded_and_window_skips_covered_surfaces(app, window, monkeypatch):
    """Expanded HTML workspace pauses wallpaper dispatch & skips redundant covered surface repaints."""
    ws = window.file_workspace
    ws.set_open(True)
    window.showing_chat = True

    stub = QWidget()
    ws.pages.addWidget(stub)
    stub.theme_live_surface = lambda: True
    stub.theme_live_rect = lambda: stub
    ws.pages.setCurrentWidget(stub)
    stub.show()

    ws_updates = []
    monkeypatch.setattr(ws, "update", lambda *a: ws_updates.append(a))
    ground_invalidations = []
    monkeypatch.setattr(window.transcript.viewport(), "invalidate_ground", lambda: ground_invalidations.append(True))

    window._refresh_background_surfaces()
    assert ws_updates == [], "Wallpaper tick should skip FileWorkspace covered by opaque live preview"

    ws.expanded = True
    ground_invalidations.clear()
    window._refresh_background_surfaces()
    assert ground_invalidations == [], "Expanded workspace hides chat stage and must skip ground rebuilds"

    WallpaperMotion = pytest.importorskip("codepulse_transparent_theme.motion").WallpaperMotion
    motion_win = QWidget()
    motion_win._wallpaper_effects_active = False
    motion_win.resize(1000, 600)
    motion_win.file_workspace = ws
    motion = WallpaperMotion(motion_win)
    try:
        motion._active = True
        monkeypatch.setattr(motion, "_visible", lambda: True)
        dispatched = []
        monkeypatch.setattr(motion, "_dispatch", dispatched.append)
        monkeypatch.setattr(motion, "_live_media_visible", lambda: True)
        frame = SimpleNamespace(isValid=lambda: True, startTime=lambda: 7_000_000)

        # Expanded live workspace pauses wallpaper composition completely.
        ws.expanded = True
        motion._frame(frame)
        assert dispatched == []

        # Enlarged (>= 45% window width) split workspace also yields wallpaper completely.
        ws.expanded = False
        ws.resize(520, 600)
        motion._frame_clock = SimpleNamespace(isValid=lambda: True, elapsed=lambda: 300, start=lambda: None)
        motion._frame(frame)
        assert dispatched == []

        # Narrow (< 45% window width) restored split workspace allows throttled 5fps publication.
        ws.resize(360, 600)
        motion._frame_clock = SimpleNamespace(isValid=lambda: True, elapsed=lambda: 300, start=lambda: None)
        motion._frame(frame)
        assert dispatched == [frame]
    finally:
        motion_win.close()


def test_desktop_event_filter_skips_hover_ancestry_walk_when_idle(app, window, monkeypatch):
    """500Hz NoButton hover moves should not trigger WallpaperMotion activity churn or busy checks."""
    motion_calls = []
    monkeypatch.setattr(window, "_wallpaper_motion", SimpleNamespace(note_input=lambda *a, **k: motion_calls.append(a)), raising=False)
    monkeypatch.setattr(window, "_busy", False)
    target = QWidget(window)
    target.show()
    ev = QMouseEvent(
        QEvent.Type.MouseMove,
        QPoint(5, 5),
        QPoint(target.mapToGlobal(QPoint(5, 5))),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    window.eventFilter(target, ev)
    assert motion_calls == []


def test_workspace_browser_loopback_only_script_and_shutdown_cleanup(app, tmp_path):
    from shiboken6 import isValid

    owner = SimpleNamespace(
        host=SimpleNamespace(project=tmp_path),
        TAB_BROWSER="browser",
        _find_tab=lambda *_args: -1,
        _tool=lambda *_args: QWidget(),
    )
    browser = WorkspaceBrowser(owner)
    try:
        assert "location.hostname" in build_preview_perf_guard_source(loopback_only=True)
        assert browser._ensure_view()
        assert browser.profile.scripts().find(PREVIEW_PERF_GUARD_NAME)
        view = browser.view
        page = view.page()
        browser.shutdown()
        # Unlike a temporary unload, final shutdown releases the whole view.
        assert browser.view is None and browser.profile is None
        assert not isValid(view) and not isValid(page)
        browser.shutdown()
    finally:
        browser.close()
        browser.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()


def test_warm_html_preview_preattaches_frozen_view_before_show(app, monkeypatch, tmp_path):
    """warm_html_preview() must initialize HtmlPreview while the window is hidden, then freeze."""
    ini_path = tmp_path / "desktop.ini"
    monkeypatch.setattr(
        "codepulse.desktop.settings.desktop_settings.open_desktop_settings",
        lambda **_kw: QSettings(str(ini_path), QSettings.Format.IniFormat),
    )
    monkeypatch.setattr(
        desktop_glass,
        "load",
        lambda _: SimpleNamespace(providers=[SimpleNamespace(name="local", model="offline", context_window=200_000)]),
    )
    win = desktop_glass.SilverDesktopApp(tmp_path)
    try:
        ws = win.file_workspace
        assert not win.isVisible()
        assert ws.warm_html_preview() is True
        hp = ws._html_preview_page
        assert hp is not None and hp.view is not None
        assert hp.view.url() == QUrl("about:blank")
        assert hp.view.page().lifecycleState() == QWebEnginePage.LifecycleState.Frozen
        # Subsequent call is a no-op; once visible it also skips.
        assert ws.warm_html_preview() is False

        html_file = tmp_path / "first.html"
        html_file.write_text("<!DOCTYPE html><html><body style='background:#111'><p>ok</p></body></html>", encoding="utf-8")
        ws.open_file(html_file)
        assert ws.pages.currentWidget() is hp
        assert _wait_until(
            app,
            lambda: hp.view.url().scheme() == "http" and hp.view.page().lifecycleState() == QWebEnginePage.LifecycleState.Active,
            timeout_ms=6000,
        )
    finally:
        win.close()
        win.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()


def test_normal_theme_settings_use_minimal_splash_not_animated_reveal(app, tmp_path):
    s = QSettings(str(tmp_path / "desktop.ini"), QSettings.Format.IniFormat)
    s.setValue("preferences/theme", "dark")
    s.setValue("preferences/wallpaper_effects_enabled", False)
    s.setValue("preferences/startup_animation", True)
    s.sync()
    splash = visual_shell.create_startup_shell(s)
    try:
        assert type(splash) is SplashScreen
    finally:
        splash.close()


@pytest.mark.parametrize("browser_tab", [False, True], ids=["html", "browser"])
def test_continuous_drag_defers_web_view_resize_until_pause_or_release(
        window, app, tmp_path, browser_tab, monkeypatch):
    from codepulse.desktop.workspace import desktop_workspace_browser as browser_mod
    from test_workspace_drag_frames import open_workspace

    splitter, workspace = open_workspace(window)
    path = tmp_path / "resize.html"
    path.write_text("<title>resize ready</title><p>Testing viewport resize</p>", encoding="utf-8")
    if browser_tab:
        workspace.open_in_browser()
        page = workspace.browser_page
        page.open_path(path)
        container = page.pages
    else:
        workspace.open_file(path)
        assert _wait_until(app, lambda: workspace._html_preview_page is not None)
        page = workspace._html_preview_page
        container = page
    assert _wait_until(app, lambda: page.view is not None and page.view.isVisible()
                       and page.view.title() == "resize ready" and not page.view.page().isLoading())
    assert page.view.size() == container.size()

    # 模拟超过旧版 100/180ms 阈值的连续拖动。只检查是否安排了延迟提交，
    # 避免在慢机器上把一次很长的绘制误判为指针停顿。
    now = 1.0
    monkeypatch.setattr(browser_mod, "time", SimpleNamespace(monotonic=lambda: now))
    initial = splitter.sizes()[0]
    original_width = page.view.width()
    splitter.begin_live_drag()
    try:
        for offset in (-20, -100, 90, 60, -80):
            now += 0.25
            splitter.request_resize(initial + offset)
            splitter.flush_resize()
            timer = page._web_resize._settle_timer
            assert timer.isActive() and timer.interval() == page._web_resize.SETTLE_WAIT_MS
            assert container.width() == original_width - offset
            assert page.view.isVisible() and page.view.width() == original_width
            assert not page.freeze._active
        assert _wait_until(app, lambda: page.view.size() == container.size())
        assert page._web_resize.holding
        splitter.request_resize(initial + 40)
        splitter.flush_resize()
        assert page.view.width() != container.width()
    finally:
        splitter.finish_live_drag()
    assert page.view.size() == container.size()
    assert not page._web_resize.holding
    assert not page._web_resize._settle_timer.isActive()


def test_drag_keeps_html_preview_live_without_freeze_overlay_or_grab(window, tmp_path, monkeypatch):
    """Dragging the workspace splitter must not freeze live HTML behind LiveResizeFrame or grabFramebuffer."""

    from codepulse.desktop.workspace import desktop_workspace_browser as browser_mod
    from codepulse.desktop.workspace.desktop_workspace import CanvasPane, CanvasSplitter

    html_file = tmp_path / "live_drag.html"
    html_file.write_text(
        "<!doctype html><html><body style='margin:0;background:#111'><canvas id='c'></canvas>"
        "<script>window.__t=0;setInterval(()=>{window.__t++;},16);</script></body></html>",
        encoding="utf-8",
    )

    ws = window.file_workspace
    ws.set_open(True)
    ws.open_file(html_file)
    # 网页视图是按需创建的：open_file 之后还要跳过几拍才轮到它，先等实体出现。
    assert _wait_until(
        QApplication.instance(),
        lambda: ws._html_preview_page is not None
        and ws._html_preview_page.view is not None
        and ws._html_preview_page.view.isVisible(),
        timeout_ms=6000,
    )
    page_obj = ws._html_preview_page

    # 预览挂在 viewer 这个画布窗格里；body 是承载浏览区的分割器。
    # 两者的实心与否跟窗口圆角相关（圆角窗口要留缺口），这里只确认结构没换。
    assert isinstance(ws.body, CanvasSplitter)
    assert isinstance(ws.viewer, CanvasPane)

    grabs = []
    real_snapshot = browser_mod.screen_snapshot
    snapshot_ready = {"on": False}

    def fake_snapshot(*args, **kwargs):
        grabs.append(1)
        # 拖动期不该调到它；展开过渡要真拍一帧，否则 freeze.begin 直接放弃。
        return real_snapshot(*args, **kwargs) if snapshot_ready["on"] else None

    monkeypatch.setattr(browser_mod, "screen_snapshot", fake_snapshot)

    freeze_calls = []
    orig_begin = page_obj.freeze.begin

    def track_begin(*args, **kwargs):
        freeze_calls.append((args, kwargs))
        return orig_begin(*args, **kwargs)

    monkeypatch.setattr(page_obj.freeze, "begin", track_begin)

    # Active drag widening & shrinking must never pin LiveResizeFrame or call screen_snapshot.
    assert page_obj.begin_live_resize() is True
    resize_ctrl = page_obj._web_resize
    assert resize_ctrl.holding is True

    w, h = page_obj.width(), page_obj.height()
    resize_ctrl.note_resize(w + 140, h)
    resize_ctrl._sync_once_during_drag()
    resize_ctrl.note_resize(w - 60, h)
    resize_ctrl._sync_once_during_drag()

    assert not freeze_calls
    assert not grabs
    assert page_obj.freeze.frame is None or not page_obj.freeze.frame.isVisible()

    page_obj.end_live_resize()
    assert resize_ctrl.holding is False

    # Expand transitions keep their freeze hook behavior intact.
    snapshot_ready["on"] = True
    assert page_obj.begin_expand_transition() is True
    assert len(freeze_calls) == 1
    page_obj.finish_expand_transition()


@pytest.mark.desktop
def test_html_preview_zoom_reset_and_file_menu(window, tmp_path):
    """HTML preview zoom resets on reopen/switch and exposes menu/shortcut reset."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    html_a = tmp_path / "a.html"
    html_a.write_text("<!doctype html><html><body><p>A</p></body></html>", encoding="utf-8")
    html_b = tmp_path / "b.html"
    html_b.write_text("<!doctype html><html><body><p>B</p></body></html>", encoding="utf-8")

    ws = window.file_workspace
    ws.set_open(True)
    ws.open_file(html_a)
    app = QApplication.instance()
    assert _wait_until(
        app,
        lambda: ws._html_preview_page is not None
        and ws._html_preview_page.view is not None
        and not ws._html_preview_page.view.page().isLoading(),
        timeout_ms=6000,
    )
    page_obj = ws._html_preview_page
    assert page_obj.zoom_factor() == pytest.approx(1.0)

    # Simulate accidental Ctrl+wheel zoom out, then reset via file menu action.
    assert page_obj.set_zoom_factor(0.25) == pytest.approx(0.25)
    menu = ws.build_file_menu()
    reset_row = next(row for row in menu.rows if row.text() == "重置缩放 · Ctrl+0")
    reset_row.click()
    assert page_obj.zoom_factor() == pytest.approx(1.0)

    # Ctrl+0 shortcut resets zoom even when focus is inside the preview subtree.
    assert page_obj.set_zoom_factor(0.5) == pytest.approx(0.5)
    target = page_obj.view.focusProxy() or page_obj.view
    target.setFocus()
    QTest.keyClick(target, Qt.Key.Key_0, Qt.KeyboardModifier.ControlModifier)
    assert _wait_until(app, lambda: abs(page_obj.zoom_factor() - 1.0) < 0.01, timeout_ms=2000)

    # Switching or reopening after unload resets zoom to 100% so shared profile zoom never leaks.
    assert page_obj.set_zoom_factor(0.25) == pytest.approx(0.25)
    assert page_obj.load(html_b)
    assert page_obj.zoom_factor() == pytest.approx(1.0)
    assert page_obj.set_zoom_factor(0.4) == pytest.approx(0.4)
    page_obj.unload()
    assert page_obj.load(html_a)
    assert page_obj.zoom_factor() == pytest.approx(1.0)


@pytest.mark.desktop
def test_html_preview_ignores_wheel_zoom_from_chromium(window, tmp_path):
    """Chromium 内建 Ctrl+滚轮缩放不该改预览倍率。

    滚轮缩放的效果就是"把倍率改掉"——绕过 zoom_in / zoom_out 直接设倍率，
    模拟的正是它。预览里的媒体撑满容器后尺寸不变，只有按钮、滑块、文字变大，
    看起来像"只有组件被放大"，而且没有倍率读数也没有复位入口。
    """
    html = tmp_path / "wheel.html"
    html.write_text(
        "<!doctype html><html><body style='margin:0'>"
        "<video style='display:block;width:100%;height:100%'></video></body></html>",
        encoding="utf-8",
    )
    ws = window.file_workspace
    ws.set_open(True)
    ws.open_file(html)
    app = QApplication.instance()
    assert _wait_until(
        app,
        lambda: ws._html_preview_page is not None
        and ws._html_preview_page.view is not None
        and not ws._html_preview_page.view.page().isLoading(),
        timeout_ms=6000,
    )
    page_obj = ws._html_preview_page
    assert page_obj.zoom_factor() == pytest.approx(1.0)

    page_obj.view.setZoomFactor(1.4)
    assert _wait_until(app, lambda: abs(page_obj.view.zoomFactor() - 1.0) < 0.01, timeout_ms=2000)
    page_obj.view.setZoomFactor(0.5)
    assert _wait_until(app, lambda: abs(page_obj.view.zoomFactor() - 1.0) < 0.01, timeout_ms=2000)

    # 显式入口仍然要能改倍率。
    assert page_obj.zoom_in() == pytest.approx(1.1)
    assert _wait_until(app, lambda: abs(page_obj.view.zoomFactor() - 1.1) < 0.01, timeout_ms=2000)

    # 显式缩放要有读数：菜单里能看到当前档位，并且能一键复位。
    from PySide6.QtWidgets import QLabel

    menu = ws.build_file_menu()
    assert "当前缩放 110%" in [label.text() for label in menu.findChildren(QLabel)]
    next(row for row in menu.rows if row.text() == "重置缩放 · Ctrl+0").click()
    assert page_obj.zoom_factor() == pytest.approx(1.0)
    assert "当前缩放 110%" not in [label.text() for label in ws.build_file_menu().findChildren(QLabel)]


def test_workspace_browser_ignores_wheel_zoom(app, tmp_path):
    """浏览器页同样只认显式缩放：整页滚轮缩放改动会被收回。"""
    owner = SimpleNamespace(
        host=SimpleNamespace(project=tmp_path),
        TAB_BROWSER="browser",
        _find_tab=lambda *_args: -1,
        _tool=lambda *_args: QWidget(),
    )
    browser = WorkspaceBrowser(owner)
    try:
        assert browser._ensure_view()
        browser.resize(420, 640)
        browser.show()
        # 倍率信号只有在文档真正提交后才回得来：先加载一页，模拟真实使用顺序。
        browser.view.setUrl(QUrl("data:text/html,<h1>probe</h1>"))
        assert _wait_until(app, lambda: not browser.view.page().isLoading(), timeout_ms=4000)
        assert browser.view.zoomFactor() == pytest.approx(1.0)

        browser.view.setZoomFactor(1.4)
        assert _wait_until(app, lambda: abs(browser.view.zoomFactor() - 1.0) < 0.01, timeout_ms=2000)
        browser.view.setZoomFactor(0.5)
        assert _wait_until(app, lambda: abs(browser.view.zoomFactor() - 1.0) < 0.01, timeout_ms=2000)

        # 显式入口照旧可用。
        assert browser.zoom_web(0.1) == pytest.approx(1.1)
        assert _wait_until(app, lambda: abs(browser.view.zoomFactor() - 1.1) < 0.01, timeout_ms=2000)
        assert browser.zoom_web(None) == pytest.approx(1.0)
        assert _wait_until(app, lambda: abs(browser.view.zoomFactor() - 1.0) < 0.01, timeout_ms=2000)
    finally:
        browser.close()
        browser.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()


@pytest.mark.desktop
def test_transcript_scroll_keeps_live_html_preview_raf_running(window, tmp_path):
    """Scrolling the chat transcript must not pause live HTML/SVG/WebGL rAF animations on the right."""
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QWheelEvent

    html = tmp_path / "loop.html"
    html.write_text(
        "<!doctype html><html><body><canvas id='c'></canvas><script>"
        "window.__frames = 0;"
        "function tick(){ window.__frames++; requestAnimationFrame(tick); }"
        "requestAnimationFrame(tick);"
        "</script></body></html>",
        encoding="utf-8",
    )
    app = QApplication.instance()
    window.resize(1400, 900)
    window._set_chat_mode(True)
    tr = window.transcript
    with tr.restore_batch():
        for i in range(6):
            tr.start_message("user").append(f"Turn {i}")
            assistant = tr.start_message("assistant")
            assistant.append("Paragraph content.\n\n" * 16)
            assistant.stream.finish()

    ws = window.file_workspace
    ws.set_open(True)
    ws.open_file(html)
    assert _wait_until(
        app,
        lambda: ws._html_preview_page is not None
        and ws._html_preview_page.view is not None
        and not ws._html_preview_page.view.page().isLoading(),
        timeout_ms=6000,
    )
    page_obj = ws._html_preview_page
    assert _wait_until(
        app,
        lambda: (_run_js(app, page_obj.view.page(), "window.__frames") or 0) > 0,
        timeout_ms=3000,
    )

    vp = tr.viewport()
    center = QPointF(vp.width() / 2, vp.height() / 2)
    global_center = QPointF(vp.mapToGlobal(center.toPoint()))
    frames_before = _run_js(app, page_obj.view.page(), "window.__frames") or 0
    ev = QWheelEvent(
        center,
        global_center,
        QPoint(0, 0),
        QPoint(0, 120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(vp, ev)
    app.processEvents()

    # Live preview stays unpaused while smooth wheel scroll interleaves at <= 60Hz (>= 16ms).
    assert tr._wheel_scroll._frame_interval() >= 16
    assert _run_js(app, page_obj.view.page(), "window.__codepulsePerfGuard.paused") is False
    assert _wait_until(
        app,
        lambda: (_run_js(app, page_obj.view.page(), "window.__frames") or 0) > frames_before,
        timeout_ms=1500,
    )


@pytest.mark.desktop
def test_dragging_transcript_scrollbar_keeps_live_html_preview_running(window, tmp_path):
    """Holding and dragging the transcript scrollbar thumb must keep live HTML preview running."""
    html = tmp_path / "hold_loop.html"
    html.write_text(
        "<!doctype html><html><body><canvas id='c'></canvas><script>"
        "window.__frames = 0;"
        "function tick(){ window.__frames++; requestAnimationFrame(tick); }"
        "requestAnimationFrame(tick);"
        "</script></body></html>",
        encoding="utf-8",
    )
    app = QApplication.instance()
    window.resize(1400, 900)
    window._set_chat_mode(True)
    tr = window.transcript
    with tr.restore_batch():
        for i in range(6):
            tr.start_message("user").append(f"Turn {i}")
            assistant = tr.start_message("assistant")
            assistant.append("Paragraph content.\n\n" * 16)
            assistant.stream.finish()

    ws = window.file_workspace
    ws.set_open(True)
    ws.open_file(html)
    assert _wait_until(
        app,
        lambda: ws._html_preview_page is not None
        and ws._html_preview_page.view is not None
        and not ws._html_preview_page.view.page().isLoading(),
        timeout_ms=6000,
    )
    page_obj = ws._html_preview_page
    assert _wait_until(
        app,
        lambda: (_run_js(app, page_obj.view.page(), "window.__frames") or 0) > 0,
        timeout_ms=3000,
    )

    bar = tr.verticalScrollBar()
    assert bar.maximum() > 0

    # 1. Press & hold without moving: live preview stays running.
    bar.setSliderDown(True)
    app.processEvents()
    assert _run_js(app, page_obj.view.page(), "window.__codepulsePerfGuard.paused") is False
    frames_before = _run_js(app, page_obj.view.page(), "window.__frames") or 0
    assert _wait_until(
        app,
        lambda: (_run_js(app, page_obj.view.page(), "window.__frames") or 0) > frames_before,
        timeout_ms=1500,
    )

    # 2. Actively drag the scrollbar thumb: live preview still stays running.
    moved_pos = max(0, bar.value() - 40) if bar.value() >= 40 else min(bar.maximum(), bar.value() + 40)
    frames_before_drag = _run_js(app, page_obj.view.page(), "window.__frames") or 0
    bar.sliderMoved.emit(moved_pos)
    bar.setValue(moved_pos)
    app.processEvents()
    assert _run_js(app, page_obj.view.page(), "window.__codepulsePerfGuard.paused") is False
    assert _wait_until(
        app,
        lambda: (_run_js(app, page_obj.view.page(), "window.__frames") or 0) > frames_before_drag,
        timeout_ms=1500,
    )

    # 3. Release scrollbar thumb: still unpaused.
    bar.setSliderDown(False)
    app.processEvents()
    assert _run_js(app, page_obj.view.page(), "window.__codepulsePerfGuard.paused") is False


@pytest.mark.desktop
def test_solid_theme_stage_uses_opaque_backdrop_and_navigator_clears_viewport(window):
    """In solid themes with the right panel open, stage paints opaquely and navigator stays outside viewport."""
    app = QApplication.instance()
    window.resize(1280, 820)
    window._set_chat_mode(True)
    tr = window.transcript
    with tr.restore_batch():
        for i in range(4):
            tr.start_message("user", f"Question {i}")
            assistant = tr.start_message("assistant")
            assistant.append("Detailed reply body.\n\n" * 10)
            assistant.stream.finish()

    ws = window.file_workspace
    ws.set_open(True)
    assert _wait_until(
        app,
        lambda: ws.isVisible() and window.chat_panel.isVisible() and window.stage.isVisible() and tr.height() > 0,
        timeout_ms=2000,
    )
    if window.main_panel_frame.isVisible():
        assert window.stage.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent) is True

    nav = window.message_navigator
    nav.refresh()
    assert _wait_until(
        app,
        lambda: nav.has_entries and nav.isVisible() and nav.width() < 30 and window.stage.pos() == QPoint(0, 0),
        timeout_ms=2000,
    )
    nav_right_in_panel = nav.mapTo(window.chat_panel, QPoint(nav.width(), 0)).x()
    vp_left_in_panel = tr.viewport().mapTo(window.chat_panel, QPoint(0, 0)).x()
    assert nav_right_in_panel <= vp_left_in_panel

