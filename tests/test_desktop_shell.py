"""Independent window chrome, project context and aligned pane headers."""
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
import pytest

from test_desktop_redesign import app, window, settle


def origin(widget, window):
    return widget.mapTo(window, QPoint())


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
    assert sidebar_header.height() == conversation.height() == files.height() == 48
    assert window.window_bar.height() == origin(files, window).y()
    assert window.window_controls.parentWidget() is window.window_bar
    assert window.file_workspace.tabs.parentWidget() is files
    assert window.file_workspace.view_modes.parentWidget() is window.file_workspace.viewer_bar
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
    assert window.navigation_sidebar.isHidden()
    assert window.file_workspace.isVisible()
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
    assert window.window_bar._shortcuts_box.isVisible()
    assert 'Ctrl + B' in window.window_bar._shortcuts_box.text()
    window.window_bar._shortcuts_box.close()
