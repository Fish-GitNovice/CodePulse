"""New Task reuses unfinished tasks without losing drafts or project history."""
import time

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from codepulse.conversation import Conversation
from codepulse.desktop.shell.desktop_navigation import is_empty_task
from codepulse.session.controller import SessionController
from codepulse.sessions import get_session_file_path, list_sessions, load_session, rename_session, save_session
from test_desktop_redesign import app, window  # noqa: F401 (fixtures)


def _wait_for_sidebar(window, count):
    # Cold previews can miss the 16 ms frame budget. Wait for the actual
    # background refresh, without manually rebuilding the sidebar.
    deadline = time.monotonic() + 5
    while window.sidebar_navigation.project_lists[window.project].count() != count:
        assert time.monotonic() < deadline, "sidebar did not settle after loading previews"
        QTest.qWait(10)


def test_repeated_new_task_keeps_identity_page_and_unsent_draft(window):
    window.input.setPlainText("还没有发送的内容")
    window._attached_files["notes.txt"] = "未发送的附件"
    conversation, transcript = window.conversation, window.transcript
    window.new_button.click()
    identity = window.session_controller.identity
    writer = window.writer

    for _ in range(8):
        window.new_button.click()

    assert window.session_controller.identity == identity
    assert window.conversation is conversation and window.transcript is transcript
    assert window.writer is writer
    assert window.input.toPlainText() == "还没有发送的内容"
    assert window._attached_files == {"notes.txt": "未发送的附件"}
    assert [session.session_id for session in list_sessions(str(window.project))] == [identity.session_id]
    assert window.sidebar_navigation.project_lists[window.project].count() == 1


def test_file_menu_and_sidebar_reuse_the_same_unstarted_task(window):
    action = next(action for action in window.window_bar.file_menu.actions()
                  if action.text().split("\t", 1)[0] == "新任务")
    action.trigger()
    identity = window.session_id
    window.input.setPlainText("菜单入口也保留草稿")

    window.new_button.click()
    action.trigger()

    assert window.session_id == identity
    assert window.input.toPlainText() == "菜单入口也保留草稿"
    assert len(list_sessions(str(window.project))) == 1


def test_new_task_after_a_message_creates_one_fresh_task_and_preserves_history(window):
    window.new_button.click()
    started = window.session_id
    window.conversation.add_user("已经开始的对话")
    window.new_button.click()
    empty = window.session_id
    window.new_button.click()

    assert window.session_id == empty != started
    assert not window.conversation.history
    assert load_session(str(window.project), started)[1].history[0].content == "已经开始的对话"
    assert {session.session_id for session in list_sessions(str(window.project))} == {started, empty}


def test_an_unsaved_draft_is_preserved_when_older_empty_archives_exist(window):
    controller = SessionController(window.project)
    controller.create_empty()
    controller.close()
    window.input.setPlainText("正在编写的初始草稿")

    window.new_button.click()
    identity = window.session_id
    window.new_button.click()

    assert window.session_id == identity
    assert window.input.toPlainText() == "正在编写的初始草稿"
    _wait_for_sidebar(window, 1)


def test_new_task_returns_to_existing_empty_task_and_restores_its_draft(window):
    window.new_button.click()
    empty = window.session_id
    window.input.setPlainText("空任务的草稿")
    window._attached_files["draft.txt"] = "原来的附件"
    conversation = Conversation()
    conversation.add_user("已有对话")
    save_session(str(window.project), "started", conversation)
    assert window.conversation_view._request_session_open(
        window.project, "started", title="已有对话", from_sidebar=True)
    assert window.session_id == "started"

    window.new_button.click()

    assert window.session_id == empty
    assert window.input.toPlainText() == "空任务的草稿"
    assert window._attached_files == {"draft.txt": "原来的附件"}
    assert len(list_sessions(str(window.project))) == 2


def test_switching_spaces_does_not_leave_blank_tasks_behind(window, tmp_path):
    """换空间时没开始对话的「新任务」不留档案，切回来也不会被"接上"。"""
    original = window.project
    window.new_button.click()
    original_id = window.session_id
    peer = tmp_path / "peer"
    peer.mkdir()
    window.sidebar_navigation.select_project(peer)
    peer_id = window.session_id
    assert peer_id and peer_id != original_id

    window.sidebar_navigation.select_project(original)
    window.new_button.click()

    assert window.session_id != original_id, "上次那条空任务已经随切空间清掉了"
    assert not get_session_file_path(original, original_id).exists()
    assert not get_session_file_path(peer, peer_id).exists()
    assert list_sessions(str(peer)) == []
    assert len(list_sessions(str(original))) == 1


def test_legacy_empty_tasks_share_one_sidebar_entry_without_deleting_archives(window):
    identities = []
    for _ in range(3):
        controller = SessionController(window.project)
        identities.append(controller.create_empty())
        controller.close()
    rename_session(window.project, identities[0], "命名的草稿")
    before = {identity: get_session_file_path(window.project, identity).read_bytes() for identity in identities}
    window._refresh_sessions()
    _wait_for_sidebar(window, 2)

    entries = [session for session, project in window._iter_recent_sessions() if project == window.project]
    assert sum(is_empty_task(session) for session in entries) == 1
    assert any(session.title == "命名的草稿" for session in entries)
    assert window.sidebar_navigation.project_lists[window.project].count() == 2
    window.new_button.click()

    assert window.session_id in identities[1:]
    assert len(list_sessions(str(window.project))) == 3
    assert all(get_session_file_path(window.project, identity).read_bytes() == contents
               for identity, contents in before.items())


def test_new_task_cancels_a_queued_sidebar_switch(window):
    window.new_button.click()
    empty = window.session_id
    conversation = Conversation()
    conversation.add_user("另一个会话")
    save_session(str(window.project), "queued", conversation)
    window._refresh_sessions()
    item = next(window.sessions_box.item(index) for index in range(window.sessions_box.count())
                if window.sessions_box.item(index).data(Qt.ItemDataRole.UserRole) == "queued")
    window._queue_selected_session(item)

    window.new_button.click()
    QTest.qWait(100)

    assert window.session_id == empty
    assert window.conversation_view._pending_selection is None
    assert not window.conversation_view._navigation_timer.isActive()


def test_an_existing_message_named_new_task_is_not_an_empty_task(window):
    conversation = Conversation()
    conversation.add_user("新任务")
    save_session(str(window.project), "named-message", conversation)
    window.new_button.click()
    empty = window.session_id
    entries = [session for session, project in window._iter_recent_sessions() if project == window.project]

    assert {session.session_id for session in entries} == {empty, "named-message"}
    assert sum(is_empty_task(session) for session in entries) == 1


def test_restart_starts_clean_without_the_blank_task(window, monkeypatch, tmp_path):
    """空任务退出即清：重启后不该有一条空会话等着被"接上"。"""
    from types import SimpleNamespace

    from codepulse.desktop import desktop_glass

    window.new_button.click()
    first = window.session_id
    window.close()
    QTest.qWait(30)

    assert not get_session_file_path(tmp_path, first).exists()
    assert list_sessions(str(tmp_path)) == []

    monkeypatch.setattr(desktop_glass, "load", lambda _: SimpleNamespace(providers=[
        SimpleNamespace(name="local", model="a-model")]))
    reopened = desktop_glass.SilverDesktopApp(tmp_path)
    reopened.show()
    QTest.qWait(50)
    try:
        reopened.new_button.click()
        assert reopened.session_id and reopened.session_id != first
        assert len(list_sessions(str(tmp_path))) == 1
    finally:
        reopened.close()


def test_switching_back_to_a_space_restores_its_chat_instead_of_a_new_task(window, tmp_path):
    """切空间回来要恢复该空间的会话和草稿，不能顺手再建一条空任务。"""
    conversation = Conversation()
    conversation.add_user("空间里已有对话")
    save_session(str(window.project), "kept", conversation)
    original = window.project
    assert window.conversation_view._request_session_open(
        original, "kept", title="空间里已有对话", from_sidebar=True)
    window.input.setPlainText("未发送的草稿")
    peer = tmp_path / "peer"
    peer.mkdir()

    window.sidebar_navigation.select_project(peer)
    window.sidebar_navigation.select_project(original)

    assert window.project == original
    assert window.session_id == "kept"
    assert window.input.toPlainText() == "未发送的草稿"
    assert [session.session_id for session in list_sessions(str(original))] == ["kept"]


def test_new_task_pill_matches_recent_session_pill_size_and_alignment(window):
    """「新任务」胶囊与下方「最近」会话行胶囊左右对齐、宽高完全一致。"""
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QListWidgetItem
    from codepulse.desktop.theme import desktop_theme as theme

    window.recent_box.clear()
    item = QListWidgetItem("你知道一人之下吗？")
    window.recent_box.addItem(item)
    window.recent_heading.show()
    window.recent_box.show()
    row_h = max(34, window.recent_box.sizeHintForRow(0) + 2)
    window.recent_box.setFixedHeight(row_h)
    window.recent_reveal.set_expanded(True, row_h)
    QTest.qWait(40)

    sidebar = window.navigation_sidebar
    button_area = theme.sidebar_row_area(window.new_button.rect()).translated(
        window.new_button.mapTo(sidebar, QPoint(0, 0)))
    item_rect = window.recent_box.visualItemRect(item)
    session_area = theme.sidebar_row_area(item_rect).translated(
        window.recent_box.viewport().mapTo(sidebar, QPoint(0, 0)))
    # Left margin matches rail card right edge (4 + 4 + 1 = 9px), equal to right edge (8 + 1 = 9px).
    assert button_area.left() == window.left_rail.width() + 5
    assert button_area.left() == session_area.left()
    settings_btn = window.sidebar_navigation.settings_destination
    assert settings_btn.mapTo(sidebar, QPoint(0, 0)).x() + settings_btn.width() == sidebar.width() - 8
    assert button_area.right() == session_area.right()
    assert button_area.width() == session_area.width()
    assert button_area.height() == session_area.height()


def test_sidebar_header_nav_pills_gap(window):
    """「新任务」与「搜索会话」在侧栏头部垂直对齐，定时任务与插件归入最左侧导航栏。"""
    from PySide6.QtCore import QPoint

    QTest.qWait(40)
    rail = window.left_rail
    new_rect = window.new_button.geometry()
    search_rect = window.session_search.geometry()
    assert search_rect.top() >= new_rect.bottom()
    assert rail.isAncestorOf(window.schedules_button)
    assert rail.isAncestorOf(window.plugins_button)
    assert window.plugins_button.mapTo(rail, QPoint()).y() > window.schedules_button.mapTo(rail, QPoint()).y()


