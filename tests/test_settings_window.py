"""Floating settings retain their pages and save behavior while moving safely."""
from dataclasses import replace

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit, QListWidget, QPushButton, QStackedWidget
import pytest

from codepulse.desktop.settings.desktop_preferences_ui import CATEGORY_DEFS, category_row
from codepulse.desktop.shell.desktop_panels import SettingsPage
from codepulse.desktop.settings.desktop_settings_widgets import SettingRow
from codepulse.glass.dialog import visible_dialog_area
from test_desktop_model_settings import qapp, window  # noqa: F401


@pytest.fixture(autouse=True)
def isolate_automation(monkeypatch, tmp_path):
    monkeypatch.setenv('CODEPULSE_AUTOMATION_HOME', str(tmp_path / 'automation'))


def open_settings(window):
    window._open_settings_now()
    QApplication.processEvents()
    return window._settings_dialog


def pin_visible_area(monkeypatch, window, size=None):
    """把"可视区域"钉成主窗矩形（或一块更小的矩形），摆脱离屏环境那块
    固定 800x800 的假屏幕。

    真机上可视区域是「屏幕可用区域 ∩ 主窗矩形」，离屏平台下主窗永远被那块
    800x800 兜住；主窗自己又有 940x640 的硬下限，所以"小窗"只能靠钉区域
    来模拟——这和把主窗拖到小屏幕上、或拖得只露一部分是同一回事。
    """
    from PySide6.QtCore import QRect, QSize
    from codepulse.desktop.settings import desktop_settings_window
    from codepulse.glass import dialog as glass_dialog

    rect = window.frameGeometry() if size is None else QRect(window.pos(), QSize(*size))
    area = lambda _dialog: rect
    monkeypatch.setattr(glass_dialog, "visible_dialog_area", area)
    monkeypatch.setattr(desktop_settings_window, "visible_dialog_area", area)
    return rect


def current_page(page):
    return page.findChild(QStackedWidget, "settingsContents").currentWidget()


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
    from codepulse.desktop.settings import desktop_settings_window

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
    from codepulse.desktop.automation.desktop_automation import AutomationPage, open_automation
    # This is a window-navigation check; do not start a scheduler service.
    monkeypatch.setattr(AutomationPage, 'refresh', lambda _: None)
    open_automation(window)
    before = window.main_stack.currentWidget()
    page = open_settings(window)
    assert window._automation_active and window.main_stack.currentWidget() is before
    page.reject()
    assert window._automation_active and window.main_stack.currentWidget() is before


@pytest.mark.parametrize('size', [(940, 640), (700, 560), (560, 520)])
def test_settings_panel_never_grows_past_the_visible_area(window, monkeypatch, size):
    """小窗口里设置面板必须整体落在可视区域内，而不是被切掉底边/右边。

    面板是无边框顶层窗，不受窗口管理器的边界约束：只要 `minimumSize` 比可用
    区域大，Qt 就会无视 resize 把窗口顶出去，用户看到的是滚动条、关闭按钮和
    内容一起跑到屏幕外。
    """
    area = pin_visible_area(monkeypatch, window, size)
    page = open_settings(window)
    assert area.contains(page.frameGeometry()), (area.getRect(), page.frameGeometry().getRect())
    close = page.findChild(QPushButton, 'settingsClose')
    assert close.isVisible() and page.rect().contains(close.geometry().center())


@pytest.mark.parametrize('size', [(560, 520), (472, 560)])
def test_settings_content_scrolls_inside_the_panel_instead_of_running_past_it(window, monkeypatch, size):
    """内容比面板高时靠内部滚动，滚到底每一条都能看到。"""
    pin_visible_area(monkeypatch, window, size)
    page = open_settings(window)
    scroll = current_page(page)
    bar = scroll.verticalScrollBar()
    assert bar.maximum() > 0, '通用设置页在小窗里应当可以内部滚动'
    rows = [row for row in scroll.content.findChildren(SettingRow) if row.isVisible()]
    assert rows
    last = rows[-1]
    bar.setValue(bar.maximum())
    QApplication.processEvents()
    bottom = last.mapTo(scroll.viewport(), QPoint(last.width() // 2, last.height() - 1))
    assert scroll.viewport().rect().contains(bottom), '滚到底后最后一条设置仍被切在视口外'


def test_scroll_edge_fade_appears_only_while_more_content_is_below(window, monkeypatch):
    """底部渐隐是"下面还有内容"的提示：滚到底就该消失。"""
    pin_visible_area(monkeypatch, window, (940, 640))
    page = open_settings(window)
    scroll = current_page(page)
    bar = scroll.verticalScrollBar()
    assert bar.maximum() > 0
    assert scroll._edge_fade.isVisible()
    assert scroll._edge_fade.geometry().bottom() == scroll.viewport().rect().bottom()
    bar.setValue(bar.maximum())
    QApplication.processEvents()
    assert not scroll._edge_fade.isVisible()


@pytest.mark.parametrize('size', [(700, 560), (620, 540)])
def test_narrow_panel_moves_the_category_strip_to_the_top(window, monkeypatch, size):
    """窄面板把 204px 的左侧分类条折成顶部横排，内容列才不至于被挤成一条缝。"""
    from PySide6.QtWidgets import QListView
    from codepulse.desktop.theme.desktop_typography import ui_px

    pin_visible_area(monkeypatch, window, size)
    page = open_settings(window)
    nav = page.findChild(QListWidget, 'settingsCategories')
    strip = nav.parentWidget()
    search = page.findChild(QLineEdit, 'settingsSearch')
    assert strip.property('settingsNavCompact') is True
    assert strip.width() > strip.height()
    assert nav.flow() == QListView.Flow.LeftToRight
    assert nav.textElideMode() == Qt.TextElideMode.ElideNone
    # 每个分类标签都要点得到：一行排不下时会出横向滚动条，而不是把标签切掉。
    total = sum(nav.item(i).sizeHint().width() for i in range(nav.count()))
    available = nav.viewport().width() + nav.horizontalScrollBar().maximum()
    assert total <= available + 2 * ui_px(10), (total, available)
    if search.isVisible():
        assert strip.width() - search.width() >= total


def test_widening_the_panel_restores_the_sidebar_navigation(window, monkeypatch):
    """放大回来必须还原左侧竖排：形态是响应式的，不是一次性降级。"""
    from PySide6.QtWidgets import QListView
    from codepulse.desktop.settings.desktop_preferences_ui import NAV_COMPACT_WIDTH

    pin_visible_area(monkeypatch, window, (620, 540))
    page = open_settings(window)
    nav = page.findChild(QListWidget, 'settingsCategories')
    assert nav.parentWidget().property('settingsNavCompact') is True

    # 换成一块大区域重新摆一次（真机上就是窗口被放大 / 拖到更大的屏幕）。
    pin_visible_area(monkeypatch, window, (1200, 900))
    page._fit_to_host()
    page.apply_responsive_nav()
    assert page.width() > NAV_COMPACT_WIDTH
    QApplication.processEvents()
    assert nav.parentWidget().property('settingsNavCompact') is False
    assert nav.flow() == QListView.Flow.TopToBottom
    assert nav.parentWidget().width() == 204
    search = page.findChild(QLineEdit, 'settingsSearch')
    assert search.isVisible()
    # 搜索框跟着回到竖排口径：铺满分类条（204 减去左右各 16 的内边距），
    # 而不是留着横排时的那条窄宽度。
    assert search.width() == nav.parentWidget().width() - 32


def test_hiding_the_compact_search_never_strands_an_active_filter(window, monkeypatch):
    """窄面板可以把搜索框让给分类标签，但不能把"正在用"的那个也藏了。"""
    pin_visible_area(monkeypatch, window, (460, 520))
    page = open_settings(window)
    search = page.findChild(QLineEdit, 'settingsSearch')
    assert not search.isVisible()
    search.setText('字体')
    page.apply_responsive_nav()
    assert search.isVisible(), '带着关键字的搜索框被藏掉，过滤结果就没法清空了'
    search.clear()
    page.apply_responsive_nav()
    assert not search.isVisible()


def test_page_intro_header_aligns_with_content_cards_and_clear_search_button_works(window):
    """标题列必须与下方卡片左右齐平；无搜索结果页点「清空筛选」可一键还原。"""
    page = open_settings(window)
    scroll = current_page(page)
    assert scroll.intro_container.width() == scroll.content.width()
    intro_left = scroll.intro_container.mapTo(scroll.viewport(), QPoint()).x()
    content_left = scroll.content.mapTo(scroll.viewport(), QPoint()).x()
    assert abs(intro_left - content_left) <= 1

    search = page.findChild(QLineEdit, 'settingsSearch')
    search.setText('definitely-no-such-option-xyz')
    QApplication.processEvents()
    clear_btn = page.findChild(QPushButton, 'settingsClearSearch')
    assert clear_btn is not None and clear_btn.isVisible()
    clear_btn.click()
    QApplication.processEvents()
    assert search.text() == ''
    assert current_page(page) is scroll
