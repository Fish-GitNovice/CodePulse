"""Floating settings retain their pages and save behavior while moving safely."""
from dataclasses import replace

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit, QListWidget, QPushButton, QStackedWidget
import pytest

from codepulse.desktop_preferences_ui import CATEGORY_DEFS, category_row
from codepulse.desktop_panels import SettingsPage
from codepulse.glass.dialog import visible_dialog_area
from test_desktop_model_settings import qapp, window  # noqa: F401


@pytest.fixture(autouse=True)
def isolate_automation(monkeypatch, tmp_path):
    monkeypatch.setenv('CODEPULSE_AUTOMATION_HOME', str(tmp_path / 'automation'))


def open_settings(window):
    window._open_settings_now()
    QApplication.processEvents()
    return window._settings_dialog


def drag(bar, delta):
    # Global coordinates matter after the window starts moving. Send realistic
    # held-button events rather than QTest.mouseMove's unpressed hover event.
    start = QPoint(bar.width() // 2, bar.height() // 2)
    global_start = bar.mapToGlobal(start)
    QTest.mousePress(bar, Qt.MouseButton.LeftButton, pos=start)
    event = QMouseEvent(QEvent.Type.MouseMove, QPointF(start + delta),
                        QPointF(global_start + delta), Qt.MouseButton.NoButton,
                        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(bar, event)
    QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, pos=start)
    QApplication.processEvents()


def test_settings_keeps_the_original_navigation_and_content_in_a_modeless_window(window):
    before = window.main_stack.currentWidget()
    page = open_settings(window)
    assert page.isWindow() and not page.isModal()
    assert window.main_stack.currentWidget() is before and before.isVisible()
    window.reference_chrome.sync()
    assert window.conversation_header.isVisible()
    assert not window.destination_title.isVisible()
    assert window.main_stack.indexOf(page) == -1
    nav = page.findChild(QListWidget, 'settingsCategories')
    assert [nav.item(i).text() for i in range(nav.count())] == [title for _, title, _ in CATEGORY_DEFS]
    assert nav.parentWidget().width() == 204
    content = page.findChild(QStackedWidget, 'settingsContents')
    for index in range(nav.count()):
        nav.setCurrentRow(index)
        assert content.currentIndex() == index


def test_drag_moves_the_shell_without_resizing_or_rebuilding_the_current_page(window):
    page = open_settings(window)
    # Leave space to test a real move even on the offscreen 800px display.
    page.resize(640, 500)
    area = visible_dialog_area(page)
    page.move(area.topLeft() + QPoint(30, 30))
    search = page.findChild(QLineEdit, 'settingsSearch')
    search.setText('模型')
    QApplication.processEvents()
    old_size, old_pos = page.size(), page.pos()
    drag(page.title_bar, QPoint(45, 35))
    assert page.pos() == old_pos + QPoint(45, 35)
    assert page.size() == old_size
    assert window._settings_dialog is page and search.text() == '模型'


@pytest.mark.parametrize('delta', [QPoint(-10000, -10000), QPoint(10000, 10000)])
def test_drag_cannot_lose_the_close_button_outside_the_app(window, delta):
    page = open_settings(window)
    drag(page.title_bar, delta)
    assert visible_dialog_area(page).contains(page.frameGeometry())
    assert page.findChild(QPushButton, 'settingsClose').isVisible()


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_drag_never_moves_through_an_offscreen_position(window, mode):
    window._apply_settings(replace(window.preferences, theme=mode), changed_fields={'theme'})
    page = open_settings(window)
    page.resize(640, 500)
    QApplication.processEvents()
    frames = []

    class Moves(QObject):
        def eventFilter(self, watched, event):
            if event.type() == QEvent.Type.Move:
                frames.append((visible_dialog_area(page), page.frameGeometry()))
            return False

    observer = Moves(page)
    page.installEventFilter(observer)
    size = page.size()
    bar = page.title_bar
    start = QPoint(bar.width() // 2, bar.height() // 2)
    origin = bar.mapToGlobal(start)
    QTest.mousePress(bar, Qt.MouseButton.LeftButton, pos=start)
    for delta in (QPoint(10000, 10000), QPoint(-10000, -10000), QPoint(0, 0)):
        global_pos = origin + delta
        event = QMouseEvent(QEvent.Type.MouseMove, QPointF(bar.mapFromGlobal(global_pos)),
                            QPointF(global_pos), Qt.MouseButton.NoButton,
                            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(bar, event)
    QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, pos=start)
    QApplication.processEvents()
    assert frames
    assert all(area.contains(frame) for area, frame in frames), frames
    assert page.size() == size


def test_resizing_the_main_window_keeps_settings_accessible(window):
    window.resize(1400, 1000)
    page = open_settings(window)
    window.resize(940, 640)
    QApplication.processEvents()
    assert visible_dialog_area(page).contains(page.frameGeometry())


@pytest.mark.parametrize('initially_small', [False, True])
def test_settings_adapts_to_host_size_without_scaling_text_or_losing_edits(window, monkeypatch, initially_small):
    from codepulse.glass import dialog as glass_dialog
    from codepulse import desktop_settings_window

    # Exercise large and restored app windows independently of the headless
    # display's default 800x800 work area.
    area = lambda _: window.frameGeometry()
    monkeypatch.setattr(glass_dialog, 'visible_dialog_area', area)
    monkeypatch.setattr(desktop_settings_window, 'visible_dialog_area', area)
    window.resize(940, 640) if initially_small else window.resize(1400, 1000)
    page = open_settings(window)
    search = page.findChild(QLineEdit, 'settingsSearch')
    nav = page.findChild(QListWidget, 'settingsCategories')
    nav.setCurrentRow(category_row('models'))
    search.setText('模型')
    font = search.font()
    sizes = []
    for width, height in [(1400, 1000), (1100, 800), (940, 640), (1400, 1000)]:
        window.resize(width, height)
        QApplication.processEvents()
        assert window.frameGeometry().contains(page.frameGeometry())
        # 面板是浮在主窗上的一扇窗：四周要真的露出应用背景，不能是「按比例
        # 缩放到 86%」——那样任何窗口下都读作铺满。
        assert page.width() <= min(desktop_settings_window.PANEL_MAX_WIDTH,
                                   width - 2 * desktop_settings_window.PANEL_GUTTER_X)
        assert page.height() <= min(desktop_settings_window.PANEL_MAX_HEIGHT,
                                    height - 2 * desktop_settings_window.PANEL_GUTTER_Y)
        assert page.width() >= desktop_settings_window.PANEL_MIN_WIDTH
        assert page.height() >= desktop_settings_window.PANEL_MIN_HEIGHT
        assert search.font() == font and search.text() == '模型'
        assert nav.currentRow() == category_row('models')
        assert window._settings_dialog is page
        sizes.append(page.size())
    assert sizes[0].width() > sizes[1].width() > sizes[2].width()
    assert sizes[0].height() > sizes[1].height() > sizes[2].height()
    assert sizes[0] == sizes[3]


def test_category_entry_reuses_and_raises_the_existing_window_without_losing_search(window):
    page = open_settings(window)
    search = page.findChild(QLineEdit, 'settingsSearch')
    search.setText('模型')
    window.open_settings(category='models')
    QApplication.processEvents()
    assert window._settings_dialog is page
    assert search.text() == '模型'
    assert page.findChild(QListWidget, 'settingsCategories').currentRow() == category_row('models')
    assert len(window.findChildren(SettingsPage)) == 1


def test_close_button_flushes_changes_and_reopening_does_not_leak_windows(window):
    for _ in range(3):
        page = open_settings(window)
        page.findChild(QListWidget, 'settingsCategories').setCurrentRow(category_row('models'))
        calls = []
        original = page.flush_pending_edits
        page.flush_pending_edits = lambda: (calls.append(True), original())[1]
        QTest.mouseClick(page.findChild(QPushButton, 'settingsClose'), Qt.MouseButton.LeftButton)
        assert window._settings_dialog is None and calls == [True]
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not window.findChildren(SettingsPage)
    assert window.chat_panel.isVisible()


def test_failed_pending_save_keeps_the_window_open(window):
    page = open_settings(window)
    page.flush_pending_edits = lambda: False
    QTest.mouseClick(page.findChild(QPushButton, 'settingsClose'), Qt.MouseButton.LeftButton)
    assert window._settings_dialog is page and page.isVisible()
    page.flush_pending_edits = lambda: True


@pytest.mark.parametrize('key,modifiers', [
    (Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier),
    (Qt.Key.Key_Comma, Qt.KeyboardModifier.ControlModifier),
])
def test_keyboard_can_close_settings_from_its_search_field(window, key, modifiers):
    page = open_settings(window)
    field = page.findChild(QLineEdit, 'settingsSearch')
    field.setFocus()
    QApplication.processEvents()
    QTest.keyClick(field, key, modifiers)
    QApplication.processEvents()
    assert window._settings_dialog is None


def test_opening_settings_preserves_the_underlying_automation_page(window, monkeypatch):
    from codepulse.desktop_automation import AutomationPage, open_automation
    # This is a window-navigation check; do not start a scheduler service.
    monkeypatch.setattr(AutomationPage, 'refresh', lambda _: None)
    open_automation(window)
    before = window.main_stack.currentWidget()
    page = open_settings(window)
    assert window._automation_active and window.main_stack.currentWidget() is before
    page.reject()
    assert window._automation_active and window.main_stack.currentWidget() is before
