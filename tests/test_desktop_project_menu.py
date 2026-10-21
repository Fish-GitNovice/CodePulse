"""Project menu actions operate on the right path and preserve project contents."""
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QContextMenuEvent, QColor
from PySide6.QtWidgets import QApplication, QLabel

from codepulse import desktop_glass
from codepulse.conversation import Conversation
from codepulse.sessions import get_session_file_path, save_session


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="local", model="offline", context_window=200_000)]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    client = desktop_glass.SilverDesktopApp(tmp_path)
    client.user_config_path = tmp_path / "user-config.yaml"
    client.show()
    qapp.processEvents()
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def open_menu(window, project=None):
    project = project or window.project
    button = window.project_buttons[project]
    position = QPoint(20, 16)
    QApplication.sendEvent(button, QContextMenuEvent(QContextMenuEvent.Reason.Mouse,
                                                    position, button.mapToGlobal(position)))
    QApplication.processEvents()
    return window._project_menu


def action(menu, title):
    return next(item for item in menu.actions() if item.text() == title)


def project_order(window):
    """侧栏空间树的显示顺序（「空间总览」页删除后只剩这一处空间列表）。"""
    from codepulse.desktop_aether import ProjectRow
    rows = []
    for index in range(window.project_tree_layout.count()):
        widget = window.project_tree_layout.itemAt(index).widget()
        if isinstance(widget, ProjectRow):
            rows.append(widget.text())
    return rows


def add_history(root, identity, text):
    conversation = Conversation()
    conversation.add_user(text)
    save_session(str(root), identity, conversation)
    path = get_session_file_path(root, identity)
    return path, path.read_bytes()


@pytest.mark.parametrize("appearance", ["light", "dark"])
def test_right_click_opens_the_project_menu_in_both_themes(window, appearance):
    window.apply_theme(appearance)
    menu = open_menu(window)
    assert menu.isVisible()
    assert [item.text() for item in menu.actions() if not item.isSeparator()] == [
        "置顶", "编辑", "分区", "在资源管理器中打开", "归档聊天", "移除项目"]
    assert action(menu, "分区").menu() is not None
    from codepulse import desktop_theme as theme
    assert menu.palette().window().color() == QColor(theme.token("sheet"))


def test_pin_reorders_projects_and_persists(window):
    second = window.project / "second"
    second.mkdir()
    window.project_registry.add(second)
    window._refresh_projects()
    action(open_menu(window, second), "置顶").trigger()
    assert project_order(window)[0] == "second"
    assert window.project_buttons[second].property("projectPinned")
    assert action(open_menu(window, second), "取消置顶")
    restored = desktop_glass.SilverDesktopApp(window.project)
    try:
        assert restored.project_registry.is_pinned(second)
        assert project_order(restored)[0] == "second"
    finally:
        restored.close()
        restored.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_edit_targets_the_clicked_project_and_never_renames_its_folder(window, monkeypatch):
    original = window.project
    second = original / "second"
    second.mkdir()
    file = second / "keep.txt"
    file.write_text("keep", encoding="utf-8")
    window.project_registry.add(second)
    window._refresh_projects()
    menu = open_menu(window, second)
    edit = action(menu, "编辑")
    window._refresh_projects()  # Replacing the row must not retarget the open menu.
    monkeypatch.setattr(window, "_ask_text", lambda *args: "后端项目")
    edit.trigger()
    assert window.project == original
    assert window.project_buttons[second].text() == "后端项目"
    assert second.is_dir() and file.read_text(encoding="utf-8") == "keep"
    window._set_project(second, opened=True)


def test_sections_create_move_and_clear_persisted_membership(window, monkeypatch):
    root = window.project
    monkeypatch.setattr(window, "_ask_text", lambda *args: "工作")
    submenu = action(open_menu(window), "分区").menu()
    action(submenu, "新建分区…").trigger()
    assert window.project_registry.section(root) == "工作"
    assert "工作" in window.project_registry.sections()
    assert any(label.text() == "工作"
               for label in window.project_tree_scroll.findChildren(QLabel, "treeSectionHeading"))
    submenu = action(open_menu(window), "分区").menu()
    assert action(submenu, "工作").isChecked()
    action(submenu, "未分区").trigger()
    assert window.project_registry.section(root) == ""


def test_reveal_opens_the_right_clicked_folder(window, monkeypatch):
    second = window.project / "second"
    second.mkdir()
    window.project_registry.add(second)
    window._refresh_projects()
    seen = []
    monkeypatch.setattr(window, "_reveal_folder", lambda path: seen.append(path))
    action(open_menu(window, second), "在资源管理器中打开").trigger()
    assert seen == [second]
    assert window.project != second


def test_archive_hides_only_this_projects_chats_and_restore_keeps_bytes(window):
    root = window.project
    second = root / "second"
    second.mkdir()
    window.project_registry.add(second)
    files = [add_history(root, "one", "first"), add_history(root, "two", "second"),
             add_history(second, "one", "other project")]
    window._refresh_sessions()
    action(open_menu(window, root), "归档聊天").trigger()
    assert window.project_registry.archived_sessions(root) == {"one", "two"}
    assert all(owner == second for _, owner in window._iter_recent_sessions())
    assert root in window.project_buttons
    for path, data in files:
        assert path.read_bytes() == data
    action(open_menu(window, root), "恢复归档聊天（2）").trigger()
    assert not window.project_registry.archived_sessions(root)
    assert len(window._iter_recent_sessions()) == 3
    for path, data in files:
        assert path.read_bytes() == data


def test_archive_state_survives_reopen_and_new_chats_stay_visible(window):
    root = window.project
    add_history(root, "old", "old chat")
    window._refresh_sessions()
    action(open_menu(window), "归档聊天").trigger()
    add_history(root, "new", "new chat")
    restored = desktop_glass.SilverDesktopApp(root)
    try:
        assert restored.project_registry.is_archived(root, "old")
        assert [session.session_id for session, _ in restored._iter_recent_sessions()] == ["new"]
    finally:
        restored.close()
        restored.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_remove_active_project_keeps_files_and_history_and_stays_removed_on_restart(window):
    root = window.project
    path, data = add_history(root, "preserved", "do not delete")
    window._refresh_sessions()
    action(open_menu(window), "移除项目").trigger()
    assert window.selected_project is None
    assert root not in window.project_paths and root not in window.project_buttons
    assert path.read_bytes() == data
    restored = desktop_glass.SilverDesktopApp(root)
    try:
        assert root not in restored.project_paths
        assert restored.selected_project is None
        restored._set_project(root, opened=True)
        assert root in restored.project_paths
        assert not restored.project_registry.is_removed(root)
        assert path.read_bytes() == data
    finally:
        restored.close()
        restored.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_remove_aborts_when_the_current_chat_cannot_be_saved(window, monkeypatch):
    root = window.project
    def fail():
        raise PermissionError("disk unavailable")
    monkeypatch.setattr(window.session_controller, "save", fail)
    action(open_menu(window), "移除项目").trigger()
    assert window.project == root and root in window.project_paths
    assert not window.project_registry.is_removed(root)


def test_running_chat_disables_its_project_archive_and_removal(window):
    window.busy = True
    menu = open_menu(window)
    assert not action(menu, "移除项目").isEnabled()
    assert not action(menu, "归档聊天").isEnabled()
    assert action(menu, "在资源管理器中打开").isEnabled()
    window.busy = False
