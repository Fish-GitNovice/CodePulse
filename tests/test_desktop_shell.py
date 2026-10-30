"""Independent window chrome, project context and aligned pane headers."""
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
import pytest

from test_desktop_redesign import app, window, settle


def origin(widget, window):
    return widget.mapTo(window, QPoint())


def test_titlebar_menu_background_drags_without_intercepting_controls(window, monkeypatch):
    from unittest.mock import Mock

    window.showNormal()
    settle(window)
    bar = window.window_bar
    move = Mock(return_value=True)
    monkeypatch.setattr(type(window.windowHandle()), 'startSystemMove', move)
    blank = next(QPoint(x, y) for y in range(1, bar.menus.height())
                 for x in range(1, bar.menus.width()) if bar.menus.actionAt(QPoint(x, y)) is None)
    QTest.mouseClick(bar.menus, Qt.MouseButton.LeftButton, pos=blank)
    move.assert_called_once_with()
    move.reset_mock()
    QTest.mouseClick(bar.menus, Qt.MouseButton.RightButton, pos=blank)
    move.assert_not_called()
    QTest.mouseClick(bar.menus, Qt.MouseButton.LeftButton,
                     pos=bar.menus.actionGeometry(bar.file_menu.menuAction()).center())
    assert bar.file_menu.isVisible()
    move.assert_not_called()
    bar.file_menu.close()
    was_hidden = window.navigation_sidebar.isHidden()
    QTest.mouseClick(window.side_toggle, Qt.MouseButton.LeftButton)
    assert window.navigation_sidebar.isHidden() != was_hidden
    move.assert_not_called()
    QTest.mouseClick(bar, Qt.MouseButton.LeftButton,
                     pos=QPoint(bar.menus.geometry().right()+20, bar.height()//2))
    move.assert_called_once_with()


def test_titlebar_menu_background_double_click_toggles_maximize(window):
    window.showNormal()
    settle(window)
    menus = window.window_bar.menus
    blank = next(QPoint(x, y) for y in range(1, menus.height())
                 for x in range(1, menus.width()) if menus.actionAt(QPoint(x, y)) is None)
    QTest.mouseDClick(menus, Qt.MouseButton.LeftButton, pos=blank)
    settle(window)
    assert window.isMaximized()
    QTest.mouseDClick(menus, Qt.MouseButton.LeftButton, pos=blank)
    settle(window)
    assert not window.isMaximized()


def test_workspace_header_blank_area_does_not_drag_the_window(window, monkeypatch):
    """标题栏只有最上面那条 window_bar；内容区表头（标题行）不拖动窗口。

    曾经 TopBar 也挂了 `startSystemMove`，于是点标题行空白处会把最大化的
    窗口拽下来，看起来像"窗口莫名缩小"。
    """
    from unittest.mock import Mock

    window.showNormal()
    settle(window)
    bar = window.topbar
    move = Mock(return_value=True)
    monkeypatch.setattr(type(window.windowHandle()), 'startSystemMove', move)
    QTest.mouseClick(bar, Qt.MouseButton.LeftButton,
                     pos=QPoint(bar.width()//2, bar.height()//2))
    move.assert_not_called()
    QTest.mouseDClick(bar, Qt.MouseButton.LeftButton,
                      pos=QPoint(bar.width()//2, bar.height()//2))
    settle(window)
    move.assert_not_called()
    assert not window.isMaximized()


@pytest.mark.parametrize('mode', ['light', 'dark'])
@pytest.mark.parametrize('expanded_state', ['maximized', 'fullscreen'])
def test_expanded_window_has_complete_corners_and_restores_rounding(window, mode, expanded_state):
    window.apply_theme(mode)
    window.showNormal()
    settle(window)
    assert window._window_corner_radius() > 0
    assert not window._window_path().contains(QPointF(0, 0))
    if expanded_state == 'maximized':
        window.showMaximized()
    else:
        window.showFullScreen()
    settle(window)
    assert window._window_corner_radius() == 0
    image = window.grab().toImage()
    scale = image.devicePixelRatio()
    for x in (0, window.width()-1):
        for y in (0, window.height()-1):
            assert window._window_path().contains(QPointF(x, y))
            assert image.pixelColor(round(x*scale), round(y*scale)).alpha() == 255
    # The last physical pixel row must continue the panel background, with no
    # outer stroke or translucent gap along the bottom at any display scale.
    for x in (window.navigation_sidebar.width()//2, window.width()//2, window.width()-2):
        physical_x = round(x*scale)
        assert image.pixelColor(physical_x, image.height()-1) == image.pixelColor(
            physical_x, image.height()-4)
    window.toggle_maximized()
    settle(window)
    assert not window.isMaximized() and not window.isFullScreen()
    assert window._window_corner_radius() > 0
    assert not window._window_path().contains(QPointF(0, 0))


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_three_columns_have_independent_aligned_headers(window, mode):
    window.resize(1660, 960)
    window.apply_theme(mode)
    window.file_workspace.set_open(True)
    settle(window)
    side = window.navigation_sidebar
    conversation = window.topbar
    files = window.file_workspace.header
    sidebar_header = window.sidebar_navigation.sidebar_header
    assert side.isVisible() and files.isVisible()
    assert origin(side, window).x() == 0
    assert not hasattr(window, 'activity_rail')
    assert origin(side, window).x() + side.width() == origin(conversation, window).x()
    assert origin(files, window).x() > origin(conversation, window).x()
    assert origin(sidebar_header, window).y() == origin(conversation, window).y() == origin(files, window).y()
    assert sidebar_header.height() == conversation.height() == files.height() == 56
    assert window.window_bar.height() == origin(files, window).y()
    assert window.window_controls.parentWidget() is window.window_bar
    assert window.file_workspace.tabs.parentWidget() is files
    # view_modes 在重设计后住进 viewer_bar 内的 secondary_controls 子容器，
    # 这里锁"仍在查看栏内"这一语义，不锁中间容器。
    assert window.file_workspace.viewer_bar.isAncestorOf(window.file_workspace.view_modes)
    assert window.file_workspace.findChild(type(files), 'artifactHeader') is None


def test_settings_remains_reachable_with_sidebar_collapsed_and_preserves_draft(window):
    window.input.setPlainText('保留当前草稿')
    QTest.mouseClick(window.side_toggle, Qt.MouseButton.LeftButton)
    settle(window)
    assert window.navigation_sidebar.isHidden()
    next(action for action in window.window_bar.file_menu.actions() if action.text().startswith('设置')).trigger()
    settle(window)
    assert window._settings_dialog is not None
    assert window.sidebar_navigation.settings_destination.isChecked()
    # 设置页不再提供「返回对话」按钮；再次触发设置入口即可回到对话。
    window.open_settings()
    settle(window)
    assert window._settings_dialog is None
    assert window.input.toPlainText() == '保留当前草稿'
    assert not window.sidebar_navigation.settings_destination.isChecked()
    window._toggle_sidebar()
    settle(window)
    assert window.sidebar_navigation.settings_destination.isVisible()


def test_narrow_sidebar_toggle_keeps_open_files(window):
    path = window.project / 'sample.py'
    path.write_text('value = 1\n', encoding='utf-8')
    window.file_workspace.open_file(path)
    window.resize(940, 640)
    settle(window)
    # 导航栏不再随窗口宽度自动收起；显隐只归工具栏开关。
    assert window.navigation_sidebar.isVisible()
    QTest.mouseClick(window.side_toggle, Qt.MouseButton.LeftButton)
    settle(window)
    assert window.navigation_sidebar.isHidden()
    QTest.mouseClick(window.side_toggle, Qt.MouseButton.LeftButton)
    settle(window)
    assert window.navigation_sidebar.isVisible()
    assert not hasattr(window, "session_search")
    assert not hasattr(window.sidebar_navigation, "header_search")
    assert path in window.file_workspace.paths


def test_menu_commands_edit_the_actual_input_and_reach_shortcuts(window):
    window._set_chat_mode(True)
    window.input.setPlainText('第一行\n第二行')
    window.activateWindow()
    window.input.setFocus()
    window.input.selectAll()
    QApplication.processEvents()
    bar = window.window_bar
    QTest.mouseClick(bar.menus, Qt.MouseButton.LeftButton,
                     pos=bar.menus.actionGeometry(bar.edit_menu.menuAction()).center())
    QApplication.processEvents()
    assert bar.edit_menu.isVisible()
    assert bar.editor is window.input
    bar.edit_menu.close()
    assert all(action.isEnabled() for action, method in bar.edit_actions if method in {'cut', 'copy', 'selectAll'})
    assert all(not action.isEnabled() for action, method in bar.edit_actions if method in {'undo', 'redo'})
    commands = {method: action for action, method in bar.edit_actions}
    commands['selectAll'].trigger()
    commands['copy'].trigger()
    assert QApplication.clipboard().text() == '第一行\n第二行'
    commands['cut'].trigger()
    assert window.input.toPlainText() == ''
    bar.prepare_edit()
    assert commands['undo'].isEnabled()
    commands['undo'].trigger()
    assert window.input.toPlainText() == '第一行\n第二行'
    bar.shortcuts()
    settle(window)
    dialog = bar._shortcuts_dialog
    assert dialog.isVisible()
    caps = {cap.text() for section in dialog.sections for row in section.rows for cap in row.caps}
    assert 'Ctrl+B' in caps and 'Ctrl+\\' in caps
    dialog.search.setText('设置')
    shown = [row.title.text() for section in dialog.sections if section.isVisible()
             for row in section.rows if row.isVisible()]
    assert shown == ['打开设置']
    dialog.search.setText('ctrl b')
    assert any(row.title.text() == '显示 / 收起右侧栏' for section in dialog.sections
               for row in section.rows if row.isVisible())
    dialog.search.setText('不存在的快捷键')
    assert dialog.empty.isVisible()
    assert not any(section.isVisible() for section in dialog.sections)
    dialog.search.clear()
    assert not dialog.empty.isVisible()
    dialog.close()


def test_help_shortcut_opens_the_shortcut_window(window):
    window.showNormal()
    window.activateWindow()
    window.input.setFocus()
    settle(window)
    QTest.keyClick(window.input, Qt.Key.Key_Slash, Qt.KeyboardModifier.ControlModifier)
    settle(window)
    dialog = getattr(window.window_bar, '_shortcuts_dialog', None)
    assert dialog is not None and dialog.isVisible()
    dialog.close()
