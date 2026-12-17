"""Floating WebEngine settings window lifecycle, geometry bounds, and reuse."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
import pytest

from codepulse.desktop.shell.desktop_panels import SettingsPage
from codepulse.glass.dialog import visible_dialog_area
from test_desktop_model_settings import qapp, window  # noqa: F401


@pytest.fixture(autouse=True)
def isolate_automation(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEPULSE_AUTOMATION_HOME", str(tmp_path / "automation"))


def open_settings(window):
    window._open_settings_now()
    QApplication.processEvents()
    return window._settings_dialog


def pin_visible_area(monkeypatch, window, size=None):
    """Pin visible_dialog_area to the host window (or a smaller rect) under offscreen Qt."""
    from PySide6.QtCore import QRect, QSize
    from codepulse.desktop.settings import desktop_settings_window
    from codepulse.glass import dialog as glass_dialog

    rect = window.frameGeometry() if size is None else QRect(window.pos(), QSize(*size))
    area = lambda _dialog: rect
    monkeypatch.setattr(glass_dialog, "visible_dialog_area", area)
    monkeypatch.setattr(desktop_settings_window, "visible_dialog_area", area)
    return rect


def drag(bar, delta):
    start = QPoint(bar.width() // 2, bar.height() // 2)
    global_start = bar.mapToGlobal(start)
    QTest.mousePress(bar, Qt.MouseButton.LeftButton, pos=start)
    event = QMouseEvent(
        QEvent.Type.MouseMove,
        QPointF(start + delta),
        QPointF(global_start + delta),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(bar, event)
    QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, pos=start)
    QApplication.processEvents()


def test_settings_opens_in_a_modeless_floating_window(window):
    before = window.main_stack.currentWidget()
    page = open_settings(window)
    assert page.isWindow() and not page.isModal()
    assert window.main_stack.currentWidget() is before and before.isVisible()
    window.reference_chrome.sync()
    assert window.conversation_header.isVisible()
    assert not window.destination_title.isVisible()
    assert window.main_stack.indexOf(page) == -1
    for cat in ("general", "appearance", "models", "mcp", "permissions", "memory", "tools"):
        assert window._settings_builder.show_named_category(cat) is True
    page.reject()


def test_dragging_title_bar_does_not_move_settings_panel(window):
    page = open_settings(window)
    page.resize(640, 500)
    area = visible_dialog_area(page)
    page.move(area.topLeft() + QPoint(30, 30))
    QApplication.processEvents()
    old_size, old_pos = page.size(), page.pos()
    drag(page.title_bar, QPoint(45, 35))
    assert page.pos() == old_pos
    assert page.size() == old_size
    assert page.title_bar.cursor().shape() != Qt.CursorShape.OpenHandCursor
    page.reject()


def test_resizing_the_main_window_keeps_settings_accessible(window):
    window.resize(1400, 1000)
    page = open_settings(window)
    window.resize(940, 640)
    QApplication.processEvents()
    assert visible_dialog_area(page).contains(page.frameGeometry())
    page.reject()


def test_category_entry_reuses_and_raises_the_existing_window(window):
    page = open_settings(window)
    window.open_settings(category="models")
    QApplication.processEvents()
    assert window._settings_dialog is page
    assert len(window.findChildren(SettingsPage)) == 1
    page.reject()


def test_closing_and_reopening_reuses_cached_window_without_leaking(window):
    first = open_settings(window)
    for _ in range(3):
        first.web_bridge.closeWindow()
        QApplication.processEvents()
        assert window._settings_dialog is None
        reopened = open_settings(window)
        assert reopened is first
        assert len(window.findChildren(SettingsPage)) == 1
    first.reject()
    assert window.chat_panel.isVisible()


def test_close_shortcut_closes_settings_window(window):
    page = open_settings(window)
    assert page._close_shortcut is not None
    page._close_shortcut.activated.emit()
    QApplication.processEvents()
    assert window._settings_dialog is None


def test_opening_settings_preserves_the_underlying_automation_page(window, monkeypatch):
    from codepulse.desktop.automation.desktop_automation import AutomationPage, open_automation

    monkeypatch.setattr(AutomationPage, "refresh", lambda _: None)
    open_automation(window)
    before = window.main_stack.currentWidget()
    page = open_settings(window)
    assert window._automation_active and window.main_stack.currentWidget() is before
    page.reject()
    assert window._automation_active and window.main_stack.currentWidget() is before


@pytest.mark.parametrize("size", [(940, 640), (700, 560), (560, 520)])
def test_settings_panel_never_grows_past_the_visible_area(window, monkeypatch, size):
    area = pin_visible_area(monkeypatch, window, size)
    page = open_settings(window)
    assert area.contains(page.frameGeometry()), (area.getRect(), page.frameGeometry().getRect())
    page.reject()


def test_fullscreen_to_shrunken_window_recenters_settings_panel(window, monkeypatch):
    from codepulse.desktop.settings import desktop_settings_window

    pin_visible_area(monkeypatch, window, (1440, 900))
    page = open_settings(window)
    assert page.width() <= desktop_settings_window.PANEL_MAX_WIDTH
    assert page.height() <= desktop_settings_window.PANEL_MAX_HEIGHT

    area = pin_visible_area(monkeypatch, window, (940, 640))
    QApplication.sendEvent(window, QEvent(QEvent.Type.WindowStateChange))
    page._fit_to_host(force=True)
    QApplication.processEvents()
    assert area.contains(page.frameGeometry())
    assert abs(page.frameGeometry().center().x() - area.center().x()) <= 2
    assert abs(page.frameGeometry().center().y() - area.center().y()) <= 2
    page.reject()
