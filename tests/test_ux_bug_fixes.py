"""Regression tests for real interactive desktop UX bugs."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, Qt, QUrl
from PySide6.QtGui import QColor, QKeyEvent, QMouseEvent, QPixmap, QTextDocument, QWheelEvent
from PySide6.QtWidgets import QApplication, QComboBox, QWidget
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_editable_combo_popup_forwards_keys_and_escape_restores(app):
    from codepulse.desktop.theme.desktop_combo_popup import ComboPopup

    host = QWidget()
    host.resize(400, 300)
    combo = QComboBox(host)
    combo.setEditable(True)
    combo.setProperty("modelCatalogue", True)
    combo.addItems(["gpt-4o", "gpt-5", "claude-sonnet"])
    combo.setCurrentIndex(0)
    combo.setGeometry(20, 20, 220, 32)
    host.show()

    popup = ComboPopup(combo)
    popup.open_at_combo()
    app.processEvents()

    # Simulate OS routing key events directly to activePopupWidget (ComboPopup).
    ev_g = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_G, Qt.KeyboardModifier.NoModifier, "g")
    QApplication.sendEvent(popup, ev_g)
    ev_p = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_P, Qt.KeyboardModifier.NoModifier, "p")
    QApplication.sendEvent(popup, ev_p)
    assert combo.lineEdit().text() == "gp"

    ev_bs = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Backspace, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(popup, ev_bs)
    assert combo.lineEdit().text() == "g"

    ev_p2 = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_P, Qt.KeyboardModifier.NoModifier, "p")
    QApplication.sendEvent(popup, ev_p2)
    assert combo.lineEdit().text() == "gp"

    ev_down = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(popup, ev_down)
    assert popup.view.currentIndex().isValid()

    ev_esc = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(popup, ev_esc)
    app.processEvents()
    assert combo.lineEdit().text() == "gpt-4o"
    assert not isValid(popup) or not popup.isVisible()
    host.close()
    host.deleteLater()


def test_provider_search_combo_popup_fit_includes_summary_height(app):
    from codepulse.desktop.theme.desktop_combo_popup import ChoiceDelegate, ComboPopup
    from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN
    from codepulse.desktop.theme.desktop_typography import ui_px

    host = QWidget()
    combo = QComboBox(host)
    combo.setProperty("popupSearch", True)
    combo.addItems([f"Provider {i}" for i in range(10)])
    combo.setGeometry(20, 20, 220, 32)

    popup = ComboPopup(combo)
    expected_min = (
        8 * ui_px(ChoiceDelegate.HEIGHT)
        + 2 * (POPUP_MARGIN + 6)
        + popup._search.sizeHint().height()
        + popup._summary.height()
    )
    assert popup.height() >= expected_min
    popup.close()
    host.deleteLater()


def test_model_picker_wheel_and_scrollbar_work_while_reasoning_submenu_open(app):
    from codepulse.desktop.chat.desktop_model_picker import ModelSettingsPopup

    items = [(f"Model {i}", f"m-{i}", "openai", "") for i in range(18)]

    class FakeSelector(QWidget):
        def __init__(self):
            super().__init__()
            self.items = items
            self._current = 0
            self.popup = None

        def currentIndex(self):
            return self._current

        def reasoning_info(self, index):
            return ("default", [("low", "低"), ("high", "高")], "high", True)

        def isEnabled(self):
            return True

    host = QWidget()
    host.resize(800, 600)
    selector = FakeSelector()
    selector.setParent(host)
    selector.setGeometry(40, 40, 180, 28)
    host.show()

    popup = ModelSettingsPopup(selector)
    popup.move(60, 80)
    popup.show()
    app.processEvents()

    assert popup.open_submenu(0, keyboard=False) is True
    app.processEvents()
    submenu = popup.submenu
    assert submenu is not None and submenu.isVisible()

    bar = popup.choice_page.scroll.verticalScrollBar()
    assert bar.maximum() > 0
    before = bar.value()

    center_global = popup.mapToGlobal(popup.rect().center())
    wheel = QWheelEvent(
        QPointF(popup.rect().center()),
        QPointF(center_global),
        QPoint(0, 0),
        QPoint(0, -120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(submenu, wheel)
    app.processEvents()
    assert bar.value() > before

    # Clicking the vertical scrollbar inside root closes submenu and presses the scrollbar.
    submenu = popup.submenu
    assert submenu is not None and submenu.isVisible()
    bar.show()
    app.processEvents()
    bar_global = bar.mapToGlobal(bar.rect().center())
    press = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        QPointF(submenu.mapFromGlobal(bar_global)),
        QPointF(bar_global),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(submenu, press)
    app.processEvents()
    assert popup.submenu is None

    popup.close()
    host.close()
    host.deleteLater()


def test_model_picker_cascade_guard_survives_popup_destruction(app):
    from codepulse.desktop.chat.desktop_model_picker import ModelSettingsPopup, _ModelCascadeGuard

    class FakeSelector(QWidget):
        items = [("Model A", "a", "openai", "")]
        popup = None

        def currentIndex(self):
            return 0

        def reasoning_info(self, index):
            return ("default", [("low", "低")], "low", True)

    selector = FakeSelector()
    popup = ModelSettingsPopup(selector)
    # Reparent guard to selector so it outlives popup (simulating C++ ~QWidget invalidating popup first).
    guard = _ModelCascadeGuard(popup)
    guard.setParent(selector)
    guard.attach()
    popup.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()
    assert not isValid(popup)
    # Must detach cleanly without raising RuntimeError.
    assert guard.eventFilter(app, QEvent(QEvent.Type.MouseMove)) is False
    assert guard._installed is False
    selector.deleteLater()


def test_large_model_picker_clears_hover_on_leave(app):
    from codepulse.desktop.chat.desktop_model_picker import ModelSettingsPopup

    class FakeSelector(QWidget):
        items = [(f"Model {i}", f"m-{i}", "openai", "") for i in range(90)]
        popup = None

        def currentIndex(self):
            return 0

        def reasoning_info(self, index):
            return ("", [], "", False)

    selector = FakeSelector()
    popup = ModelSettingsPopup(selector)
    assert popup.choice_page.view is not None
    popup.set_hovered(3)
    assert popup.hovered_index == 3
    QApplication.sendEvent(popup, QEvent(QEvent.Type.Leave))
    assert popup.hovered_index is None
    popup.close()
    popup.deleteLater()
    selector.deleteLater()


def test_native_tooltip_paints_only_once_per_paint_event(app, monkeypatch):
    from PySide6.QtWidgets import QLabel
    from codepulse.desktop.theme import desktop_tooltip

    desktop_tooltip.configure_tooltips()
    style = app._codepulse_tooltips
    paint_calls = 0
    orig_paint = style._paint_tip

    def counted_paint(widget):
        nonlocal paint_calls
        paint_calls += 1
        return orig_paint(widget)

    monkeypatch.setattr(style, "_paint_tip", counted_paint)

    tip = QLabel("测试提示")
    tip.setWindowFlags(Qt.WindowType.ToolTip)
    tip.show()
    app.processEvents()
    paint_calls = 0
    tip.repaint()
    app.processEvents()
    assert paint_calls == 1
    tip.close()
    tip.deleteLater()


def test_overflowing_workbench_tabs_wheel_scrolls_strip_instead_of_switching_tab(app):
    from codepulse.desktop.workspace.desktop_workspace_panes import WorkbenchTabs, _TabStripViewport

    host = QWidget()
    host.resize(260, 60)
    tabs = WorkbenchTabs()
    vp = _TabStripViewport(tabs, host)
    vp.setGeometry(0, 0, 220, 32)
    for i in range(8):
        tabs.addTab(f"very-long-tab-name-{i}.py")
    tabs.setCurrentIndex(0)
    host.show()
    vp.sync_layout(ensure_current=True)
    app.processEvents()

    assert vp._max_scroll > 0
    wheel = QWheelEvent(
        QPointF(20, 12),
        QPointF(tabs.mapToGlobal(QPoint(20, 12))),
        QPoint(0, 0),
        QPoint(0, -120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(tabs, wheel)
    assert tabs.currentIndex() == 0
    assert vp._scroll_x > 0
    host.close()
    host.deleteLater()


def test_workspace_browser_menu_zoom_uses_pinned_zoom(app, monkeypatch):
    from codepulse.desktop.workspace.desktop_workspace_browser import WorkspaceBrowser, _PinnedWebZoom

    class FakePage:
        def __init__(self):
            self.cb = None

        class _Sig:
            def __init__(self, page):
                self._p = page

            def connect(self, fn):
                self._p.cb = fn

        @property
        def zoomFactorChanged(self):
            return self._Sig(self)

    class FakeView:
        def __init__(self):
            self._z = 1.0
            self._page = FakePage()

        def page(self):
            return self._page

        def zoomFactor(self):
            return self._z

        def setZoomFactor(self, z):
            self._z = float(z)
            if self._page.cb is not None:
                self._page.cb(self._z)

    fake_view = FakeView()
    zoom = _PinnedWebZoom(fake_view)
    browser = SimpleNamespace(
        view=fake_view,
        _zoom=zoom,
        url=SimpleNamespace(text=lambda: ""),
        menu_button=SimpleNamespace(
            rect=lambda: QRect(0, 0, 10, 10),
            mapToGlobal=lambda p: p,
        ),
        _open_external=lambda: None,
        choose_file=lambda: None,
    )
    browser.zoom_web = lambda delta: WorkspaceBrowser.zoom_web(browser, delta)

    actions = {}

    class FakeMenu:
        def addAction(self, title, cb):
            actions[title] = cb

        def addSeparator(self):
            pass

        def exec(self, _pos):
            pass

    monkeypatch.setattr(
        "codepulse.desktop.workspace.desktop_workspace_browser.rounded_menu",
        lambda _parent: FakeMenu(),
    )
    WorkspaceBrowser.show_menu(browser)
    actions["放大"]()
    assert zoom.target == pytest.approx(1.1)
    assert fake_view.zoomFactor() == pytest.approx(1.1)
    actions["重置缩放"]()
    assert zoom.target == pytest.approx(1.0)
    assert fake_view.zoomFactor() == pytest.approx(1.0)


def test_workspace_browser_reload_on_empty_view_preserves_empty_or_opens_url(app):
    from codepulse.desktop.workspace.desktop_workspace_browser import WorkspaceBrowser

    empty = object()
    reloaded = []
    opened = []
    switched = []

    class FakePages:
        def __init__(self, current):
            self._cur = current

        def currentWidget(self):
            return self._cur

        def setCurrentWidget(self, w):
            self._cur = w
            switched.append(w)

    view = SimpleNamespace(
        url=lambda: QUrl("about:blank"),
        reload=lambda: reloaded.append(True),
    )
    url_box = SimpleNamespace(_t="", text=lambda: url_box._t)
    browser = SimpleNamespace(
        view=view,
        empty=empty,
        pages=FakePages(empty),
        url=url_box,
        _loading=False,
        _cancel_preview=lambda *_a: None,
        open_location=lambda: opened.append(url_box._t),
        sender=lambda: None,
    )

    # Empty URL + empty page: back/forward/reload must stay on empty state and not touch about:blank.
    browser.view.history = lambda: SimpleNamespace(canGoBack=lambda: False, canGoForward=lambda: False)
    WorkspaceBrowser.back(browser)
    WorkspaceBrowser.forward(browser)
    WorkspaceBrowser.reload(browser)
    assert browser.pages.currentWidget() is empty
    assert not reloaded and not switched and not opened

    # Typed URL on empty page: refresh opens the typed URL.
    url_box._t = "https://example.com"
    WorkspaceBrowser.reload(browser)
    assert opened == ["https://example.com"]
    assert not reloaded


def test_deferred_web_resize_begin_drag_clears_expand_freeze_and_paint_watch(app):
    from codepulse.desktop.workspace.desktop_workspace_browser import _DeferredWebResize

    watched = []

    class FakeGuard:
        paint_seq = 1

        def watch_paint(self, cb):
            watched.append(cb)

    class FakeFreeze:
        def __init__(self):
            self._active = False
            self.end_calls = 0

        def begin(self, pinned=False):
            self._active = True
            return True

        def end(self):
            self._active = False
            self.end_calls += 1

    owner = QWidget()
    owner.resize(400, 300)
    view = QWidget(owner)
    view.resize(400, 300)
    view._backdrop_guard = FakeGuard()
    owner.show()
    freeze = FakeFreeze()

    ctrl = _DeferredWebResize(owner, freeze, lambda: view, lambda _h: None, lambda: None)
    ctrl._awaiting_ready = True
    ctrl._freeze._active = True
    ctrl._watch_qqw_paint(ctrl._check_ready)

    assert ctrl.begin_drag() is True
    assert freeze._active is False
    assert watched[-1] is None

    ctrl.end_drag()
    assert watched[-1] is None
    owner.close()
    owner.deleteLater()


def test_window_resize_frame_ungrab_mouse_ends_drag_and_thaws_targets(app):
    from codepulse.desktop.shell.desktop_window_resize import WindowResizeFrame

    host = QWidget()
    host.resize(500, 400)
    ended = []
    host.transcript = SimpleNamespace(
        begin_live_resize=lambda: True,
        end_live_resize=lambda: ended.append("transcript"),
    )
    frame = WindowResizeFrame(host)
    frame._edges = Qt.Edge.RightEdge
    frame._begin_live_resize()
    assert frame._live_targets == [host.transcript]

    QApplication.sendEvent(frame, QEvent(QEvent.Type.UngrabMouse))
    assert frame._edges == Qt.Edge(0)
    assert ended == ["transcript"]
    host.deleteLater()


def test_edit_first_message_preserves_attached_files(app):
    import json
    from codepulse.desktop.chat.desktop_edit_rewind import EditRewindController

    attached_ctx = json.dumps([{"path": "notes.txt", "content": "hello"}])
    fake_app = SimpleNamespace(
        _editing_message=None,
        _edit_draft="",
        _edit_attachments=None,
        _attached_files={},
        _attached_images={},
        conversation=SimpleNamespace(
            history=[SimpleNamespace(role="user", content="first", images=[], attachment_context=attached_ctx)]
        ),
        input=MagicMock(),
        edit_notice=MagicMock(),
        _refresh_attachments=MagicMock(),
        _sync_retry_notice=MagicMock(),
        _layout_stage=MagicMock(),
    )
    ctrl = EditRewindController(fake_app)
    ctrl._edit_view_from_top = MagicMock()
    msg = SimpleNamespace(history_index=0)
    ctrl._enter_message_edit(msg, "first", [], target_files=None)
    assert "notes.txt" in fake_app._attached_files


def test_markdown_preview_list_markers_use_theme_ink_in_dark_mode(app):
    from codepulse.desktop.chat.desktop_markdown import style_markdown

    before = theme.current()
    try:
        theme.set_theme("dark")
        doc = QTextDocument()
        doc.setMarkdown("- item one\n- item two\n")
        style_markdown(doc)
        block = doc.firstBlock()
        while block.isValid() and block.textList() is None:
            block = block.next()
        assert block.isValid()
        color = block.charFormat().foreground().color()
        assert color == QColor(typography.DARK_INK)
        assert color != QColor("#000000")
    finally:
        theme.set_theme(before)


def test_code_copy_button_reveals_on_tab_focus_and_hides_on_focus_out(app):
    from codepulse.desktop.chat.desktop_chat import ChatMessage

    from PySide6.QtTest import QTest
    import time

    msg = ChatMessage("assistant", "")
    msg.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    msg.set_width(600)
    msg.show()
    msg.append("示例：\n\n```python\ndef foo():\n    return 42\n```\n")
    msg.stream.finish()
    deadline = time.monotonic() + 1.0
    while msg.stream.pending() and time.monotonic() < deadline:
        QTest.qWait(5)
    for _ in range(5):
        app.processEvents()
    msg._refresh_code_overlays()
    app.processEvents()

    assert msg._code_buttons
    btn = msg._code_buttons[0]
    msg._hovered_code = -1
    btn.set_revealed(False)

    btn.setFocus(Qt.FocusReason.TabFocusReason)
    QApplication.sendEvent(btn, QEvent(QEvent.Type.FocusIn))
    assert btn.revealed is True

    btn.clearFocus()
    QApplication.sendEvent(btn, QEvent(QEvent.Type.FocusOut))
    assert btn.revealed is False

    msg.close()
    msg.deleteLater()


def test_image_attachment_thumb_ignores_cross_region_press_release(app):
    from codepulse.desktop.chat.desktop_attachments import ImageAttachmentThumb

    pix = QPixmap(64, 64)
    pix.fill(QColor("#336699"))
    thumb = ImageAttachmentThumb(pix)
    thumb.show()
    app.processEvents()

    removed = []
    clicked = []
    thumb.remove_requested.connect(lambda: removed.append(True))
    thumb.clicked.connect(lambda: clicked.append(True))

    body_pt = QPointF(10, thumb.height() - 10)
    badge_pt = thumb._badge_rect().center()

    # 1. Press on image body, release on `×` -> neither delete nor open.
    QApplication.sendEvent(
        thumb,
        QMouseEvent(QEvent.Type.MouseButtonPress, body_pt, body_pt, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier),
    )
    QApplication.sendEvent(
        thumb,
        QMouseEvent(QEvent.Type.MouseButtonRelease, badge_pt, badge_pt, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier),
    )
    assert not removed and not clicked

    # 2. Press on `×`, slide off to image body -> neither delete nor open.
    QApplication.sendEvent(
        thumb,
        QMouseEvent(QEvent.Type.MouseButtonPress, badge_pt, badge_pt, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier),
    )
    QApplication.sendEvent(
        thumb,
        QMouseEvent(QEvent.Type.MouseButtonRelease, body_pt, body_pt, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier),
    )
    assert not removed and not clicked

    # 3. Press on `×`, release on `×` -> emits remove_requested.
    QApplication.sendEvent(
        thumb,
        QMouseEvent(QEvent.Type.MouseButtonPress, badge_pt, badge_pt, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier),
    )
    QApplication.sendEvent(
        thumb,
        QMouseEvent(QEvent.Type.MouseButtonRelease, badge_pt, badge_pt, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier),
    )
    assert removed == [True] and not clicked

    thumb.close()
    thumb.deleteLater()


def test_message_navigator_clears_pinned_active_on_refresh(app):
    from codepulse.desktop.chat.desktop_chat_navigator import MessageNavigator
    from codepulse.desktop.chat.desktop_transcript import ChatTranscript

    host = QWidget()
    host.resize(600, 500)
    tr = ChatTranscript(host)
    tr.setGeometry(0, 0, 600, 500)
    tr.start_message("user", "turn 1")
    tr.start_message("user", "turn 2")
    nav = MessageNavigator(host, tr)
    nav.refresh()
    nav._pinned_active = (1, 0)

    # New turn changes signature -> stale pin must be cleared.
    tr.start_message("user", "turn 3")
    nav.refresh()
    assert nav._pinned_active is None
    host.close()
    host.deleteLater()


def test_reveal_scrollbar_paint_preserves_pending_thumb_debounce(app):
    from codepulse.desktop.theme.desktop_scrollbars import RevealScrollBar

    bar = RevealScrollBar(thumb_length_scale=1.1, always_visible=True)
    bar.resize(14, 240)
    bar.setRange(0, 1000)
    bar.setPageStep(200)
    bar.show()
    app.processEvents()

    bar._thumb_pending = True
    bar._thumb_sync_timer.start()
    bar.repaint()
    app.processEvents()
    assert bar._thumb_pending is True
    assert bar._thumb_sync_timer.isActive() is True
    bar.close()
    bar.deleteLater()


def test_chat_transcript_scroll_clears_stale_link_hover_and_cursor(app):
    from codepulse.desktop.chat.desktop_transcript import ChatTranscript

    host = QWidget()
    host.resize(600, 300)
    tr = ChatTranscript(host)
    tr.setGeometry(0, 0, 600, 300)
    host.show()
    msg = tr.start_message("assistant")
    msg.append("请看 [链接示例](https://example.com) 。\n\n" + ("普通正文段落。\n\n" * 20))
    msg.stream.finish()
    for _ in range(5):
        app.processEvents()

    body = msg.body
    # Simulate an active hover link and PointingHandCursor, then scroll transcript away.
    pos = body.toPlainText().index("链接示例")
    span = body._link_span_at(pos)
    assert span is not None
    body._set_hover_link(span)
    body.viewport().setCursor(Qt.CursorShape.PointingHandCursor)
    assert body._hover_link is not None

    bar = tr.verticalScrollBar()
    if bar.maximum() > 0:
        bar.setValue(min(bar.maximum(), 180))
    else:
        tr._scroll_changed(10)
    app.processEvents()
    assert body._hover_link is None
    assert body.viewport().cursor().shape() == Qt.CursorShape.IBeamCursor
    host.close()
    host.deleteLater()


def test_chat_transcript_scroll_clears_stale_code_block_hover(app):
    from PySide6.QtTest import QTest
    import time
    from codepulse.desktop.chat.desktop_transcript import ChatTranscript

    host = QWidget()
    host.resize(600, 300)
    tr = ChatTranscript(host)
    tr.setGeometry(0, 0, 600, 300)
    host.show()
    msg = tr.start_message("assistant")
    msg.append("示例：\n\n```python\ndef foo():\n    return 42\n```\n\n" + ("普通正文段落。\n\n" * 20))
    msg.stream.finish()
    deadline = time.monotonic() + 1.0
    while msg.stream.pending() and time.monotonic() < deadline:
        QTest.qWait(5)
    for _ in range(5):
        app.processEvents()
    msg._refresh_code_overlays()
    app.processEvents()

    assert msg._code_buttons
    msg._set_hovered_code(0)
    assert msg._hovered_code == 0
    assert msg._code_buttons[0].revealed is True

    bar = tr.verticalScrollBar()
    if bar.maximum() > 0:
        bar.setValue(min(bar.maximum(), 200))
    else:
        tr._scroll_changed(10)
    app.processEvents()
    assert msg._hovered_code == -1
    assert msg._code_buttons[0].revealed is False
    host.close()
    host.deleteLater()
