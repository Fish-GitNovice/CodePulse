"""Project rows stay stable while opening and refreshing conversations."""
from types import SimpleNamespace
from time import monotonic

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication

from codepulse import desktop_glass
from codepulse import desktop_navigation as navigation
from codepulse import sessions as session_store
from codepulse.conversation import Conversation
from codepulse.desktop_popup import CARD_GAP
from codepulse.sessions import rename_session, save_session


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def client(qapp, monkeypatch, tmp_path):
    monkeypatch.setattr(desktop_glass, "load", lambda _: SimpleNamespace(
        providers=[SimpleNamespace(name="local", model="test-model")]))
    # 预置档案要写进桌面端的作用域（`sessions/desktop/`）：会话记录按客户端分域后，
    # 按默认（终端）作用域写下的会话，桌面端列表里不会出现。
    session_store.set_client(session_store.CLIENT_DESKTOP)
    for index in range(24):
        conversation = Conversation()
        conversation.add_user(f"问题 {index}")
        conversation.add_assistant(f"回答 {index}")
        save_session(str(tmp_path), f"chat-{index:02}", conversation, title=f"对话 {index}")
    window = desktop_glass.SilverDesktopApp(tmp_path)
    window.user_config_path = tmp_path / "absent-config.yaml"
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.show()
    qapp.processEvents()
    window._refresh_sessions()
    qapp.processEvents()
    yield window
    window.close()
    window.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def test_opening_project_conversation_keeps_its_list_and_buttons(client, qapp):
    navigation = client.sidebar_navigation
    listing = navigation.project_lists[client.project]
    button = client.project_buttons[client.project]
    target = listing.item(2)
    identity = target.data(Qt.ItemDataRole.UserRole)

    client._open_selected_session(target)
    qapp.processEvents()

    assert navigation.project_lists[client.project] is listing
    assert client.project_buttons[client.project] is button
    assert listing.currentItem() is target
    assert target.isSelected()
    assert client.session_id == identity
    assert identity in {listing.item(i).data(Qt.ItemDataRole.UserRole) for i in range(listing.count())}


def test_repeated_refresh_keeps_rows_and_does_not_duplicate_click_signals(client, qapp):
    navigation = client.sidebar_navigation
    listing = navigation.project_lists[client.project]
    item = listing.item(1)
    spy = QSignalSpy(listing.itemClicked)
    for _ in range(3):
        client._refresh_sessions()
    qapp.processEvents()

    assert navigation.project_lists[client.project] is listing
    assert listing.item(1) is item
    QTest.mouseClick(listing.viewport(), Qt.MouseButton.LeftButton,
                     pos=listing.visualItemRect(item).center())
    deadline = monotonic() + 3
    while client.session_id != item.data(Qt.ItemDataRole.UserRole) and monotonic() < deadline:
        QTest.qWait(5)
    assert spy.count() == 1
    assert client.session_id == item.data(Qt.ItemDataRole.UserRole)


def _seed_default_workspace(client):
    general = client._general_project
    general.mkdir(parents=True, exist_ok=True)
    for index in range(11):
        conversation = Conversation()
        conversation.add_user(f"默认工作区的会话 {index}")
        save_session(str(general), f"general-{index:02}", conversation)
    client._settings.setValue(client._project_session_key(general), 'general-10')
    client._refresh_sessions()
    client.sidebar_navigation.select_project(general)
    return general


def test_default_workspace_uses_workspace_icon_and_refreshes_its_own_sessions(client, monkeypatch):
    def no_git_probe(*args):
        pytest.fail('默认工作区不需要在界面线程探测 Git 仓库')
    monkeypatch.setattr(desktop_glass, 'open_manager', no_git_probe)
    general = _seed_default_workspace(client)
    navigation = client.sidebar_navigation
    button = client.project_buttons[general]
    assert button.text() == '默认工作区' and button.count == 11
    assert client.project_tree_layout.itemAt(0).widget() is button
    assert button._icon_name() == 'project'
    assert client.project_registry.display_name(general) == '默认工作区'
    assert client.selected_project is None and client.session_id == 'general-10'
    assert client.worktree_manager is None
    listing = navigation.project_lists[general]
    assert listing.isVisible() and listing.count() == 5
    button.click()
    assert not listing.isVisible() and not button.property('expanded')
    button.click()
    assert listing.isVisible() and button.property('expanded')
    navigation.toggle_all(general)
    assert navigation.project_lists[general].count() == 11
    rename_session(general, 'general-09', '更新后的默认会话')
    client._refresh_sessions()
    assert any(navigation.project_lists[general].item(i).text() == '更新后的默认会话'
               for i in range(navigation.project_lists[general].count()))
    project = client.project_registry.paths[0]
    client.project_registry.toggle_pin(project)
    client._refresh_sessions()
    assert client.project_tree_layout.itemAt(0).widget() is client.project_buttons[general]


def test_default_workspace_toggle_reuses_widgets_without_disk_or_whole_tree_refresh(client, monkeypatch, record_property):
    general = _seed_default_workspace(client)
    navigation = client.sidebar_navigation
    button = client.project_buttons[general]
    listing = navigation.project_lists[general]
    item = listing.item(0)
    other = next(row for project, row in client.project_buttons.items() if project != general)

    def forbidden(*args, **kwargs):
        pytest.fail('展开/收起工作区不得重扫会话、重建其他分组或同步写设置')

    samples = []
    with monkeypatch.context() as guard:
        guard.setattr(navigation, '_rebuild_projects', forbidden)
        guard.setattr(client, '_iter_recent_sessions', forbidden)
        guard.setattr(client._settings, 'sync', forbidden)
        guard.setattr(client.file_workspace, 'sync_context', forbidden)
        for _ in range(20):
            started = monotonic()
            button.click()
            samples.append(monotonic()-started)
        assert navigation.project_lists[general] is listing and listing.item(0) is item
        assert other in client.project_buttons.values()
        assert button.property('expanded') and listing.isVisible()
        record_property('default_workspace_toggle_max_ms', round(max(samples)*1000, 2))
        assert max(samples) < .1
        # An unchanged sidebar refresh must also retain the same cached groups.
        navigation.refresh_projects()
        assert navigation.project_lists[general] is listing


def test_switching_selection_does_not_reset_project_scroll(client, qapp):
    navigation = client.sidebar_navigation
    navigation.show_all.add(client.project)
    navigation.refresh_projects()
    qapp.processEvents()
    bar = client.project_tree_scroll.verticalScrollBar()
    assert bar.maximum() > 80
    bar.setValue(80)
    listing = navigation.project_lists[client.project]
    target = listing.item(12)
    client._open_selected_session(target)
    qapp.processEvents()

    assert navigation.project_lists[client.project] is listing
    assert bar.value() == 80
    assert listing.currentItem() is target


def test_changed_project_rows_rebuild_atomically_and_keep_scroll(client, qapp):
    navigation = client.sidebar_navigation
    navigation.show_all.add(client.project)
    navigation.refresh_projects()
    qapp.processEvents()
    bar = client.project_tree_scroll.verticalScrollBar()
    bar.setValue(80)
    listing = navigation.project_lists[client.project]
    item = listing.item(0)
    rename_session(client.project, item.data(Qt.ItemDataRole.UserRole), "新的标题")

    client._refresh_sessions()
    # Geometry and scroll position must be ready before the next paint.
    assert client.project_tree_scroll.updatesEnabled()
    assert bar.value() == 80
    assert navigation.project_lists[client.project] is not listing
    assert navigation.project_lists[client.project].item(0).text() == "新的标题"
    qapp.processEvents()
    assert bar.value() == 80


def test_project_refresh_preserves_an_outer_update_lock(client):
    navigation = client.sidebar_navigation
    client.setUpdatesEnabled(False)
    try:
        navigation.show_all.add(client.project)
        navigation.refresh_projects()
        assert not client.project_tree_scroll.updatesEnabled()
    finally:
        client.setUpdatesEnabled(True)
    assert client.project_tree_scroll.updatesEnabled()


def test_project_refresh_restores_updates_when_rebuilding_fails(client, monkeypatch):
    navigation = client.sidebar_navigation
    navigation.show_all.add(client.project)

    def fail(_):
        raise RuntimeError("模拟更新失败")

    monkeypatch.setattr(navigation, "_rebuild_projects", fail)
    with pytest.raises(RuntimeError, match="模拟更新失败"):
        navigation.refresh_projects()
    assert client.project_tree_scroll.updatesEnabled()


def test_recent_refresh_reuses_rows_and_preserves_scroll(client, qapp):
    listing = client.sessions_box
    listing.doItemsLayout()
    bar = listing.verticalScrollBar()
    assert bar.maximum() > 6
    bar.setValue(6)
    rows = [listing.item(index) for index in range(listing.count())]
    client._refresh_sessions()
    qapp.processEvents()
    assert [listing.item(index) for index in range(listing.count())] == rows
    assert all(listing.item(index) is item for index, item in enumerate(rows))
    assert bar.value() == 6


def test_opening_recent_chat_moves_existing_row_instead_of_replacing_it(client, qapp):
    listing = client.sessions_box
    rows = {listing.item(index).data(Qt.ItemDataRole.UserRole): listing.item(index)
            for index in range(listing.count())}
    target = listing.item(8)
    identity = target.data(Qt.ItemDataRole.UserRole)
    client._open_selected_session(target)
    qapp.processEvents()
    assert listing.item(0) is target
    assert client.session_id == identity
    assert listing.currentItem() is target
    assert all(listing.item(index) is rows[listing.item(index).data(Qt.ItemDataRole.UserRole)]
               for index in range(listing.count()))


def test_clicking_current_chat_keeps_history_rows_and_selection(client, qapp):
    listing = client.sessions_box
    client._open_selected_session(listing.item(2))
    qapp.processEvents()
    current = listing.currentItem()
    history = list(client.transcript.messages)
    projects = dict(client.sidebar_navigation.project_lists)
    for _ in range(4):
        client._open_selected_session(current)
        qapp.processEvents()
        assert listing.currentItem() is current
        assert current.isSelected()
        assert client.transcript.messages == history
        assert client.sidebar_navigation.project_lists == projects



# ── 会话行的悬停信息卡 ────────────────────────────────────────
#
# 这三条守的是用户提的那句"不要随内容滚动或布局变化而移动"。卡片的坐标由会话行的
# 矩形算出来，一旦列表滚动、内容刷新、或者指针离开，锚点就失效了——卡片必须收起来，
# 而不是留在原地（旧的原生提示会跟着飘，还会盖住下面那条记录）。


def _row_anchor(client, listing, index):
    """第 index 行在**窗口坐标**里的矩形——跟 `SessionList` 报给卡片的是同一个。"""
    item = listing.item(index)
    row = listing.visualItemRect(item)
    return item, QRect(listing.viewport().mapTo(client, row.topLeft()), row.size())


def test_hovering_a_session_row_puts_the_card_on_the_right(client, qapp):
    listing = client.sessions_box
    navigation = client.sidebar_navigation
    item, anchor = _row_anchor(client, listing, 1)

    listing.rowHovered.emit(item, anchor)
    qapp.processEvents()

    card = navigation.hover_card
    assert card.isVisible()
    # 图五的版式：整张卡贴在行的右侧，不压住这一行、也不盖住下一行
    assert card.x() == anchor.left() + anchor.width() + CARD_GAP
    assert card.y() == anchor.top()
    assert card.geometry().left() > anchor.right()
    # 内容来自这一行，且是**短名**而不是完整项目路径
    assert card.title.text() == item.text()
    assert card.project.text() == client.project.name
    assert "\\" not in card.project.text() and "/" not in card.project.text()
    assert card.preview.isVisible()
    assert card.preview.text().startswith("回答 ")


def test_clicking_the_hover_card_opens_and_follows_the_session(client, qapp, monkeypatch):
    listing = client.sessions_box
    navigation = client.sidebar_navigation
    item, anchor = _row_anchor(client, listing, 1)
    session_id = item.data(Qt.ItemDataRole.UserRole)
    if session_id == client.session_id:
        item, anchor = _row_anchor(client, listing, 2)
        session_id = item.data(Qt.ItemDataRole.UserRole)
    listing.rowHovered.emit(item, anchor)
    qapp.processEvents()

    opened = {}
    def fake_open(project, target, **kwargs):
        opened.update(project=project, session_id=target, kwargs=kwargs)
        callback = kwargs.get("on_opened")
        if callback is not None:
            callback()
        return True
    monkeypatch.setattr(client.conversation_view, "_request_session_open", fake_open)

    navigation.hover_card.activated.emit()
    qapp.processEvents()
    assert opened["session_id"] == session_id
    assert opened["project"] == client.project
    assert opened["kwargs"]["from_sidebar"] is True
    assert client.transcript.follow_bottom is True


def test_the_session_card_hides_when_the_pointer_leaves_the_list(client, qapp):
    listing = client.sessions_box
    navigation = client.sidebar_navigation
    item, anchor = _row_anchor(client, listing, 1)

    listing.rowHovered.emit(item, anchor)
    qapp.processEvents()
    assert navigation.hover_card.isVisible()

    listing.hoverCleared.emit()
    qapp.processEvents()
    assert not navigation.hover_card.isVisible()


def test_the_session_card_hides_when_the_list_scrolls(client, qapp):
    listing = client.sessions_box
    navigation = client.sidebar_navigation
    bar = listing.verticalScrollBar()
    assert bar.maximum() > bar.minimum(), "这个夹具得有足够多的会话才滚得动"
    item, anchor = _row_anchor(client, listing, 1)

    listing.rowHovered.emit(item, anchor)
    qapp.processEvents()
    assert navigation.hover_card.isVisible()

    bar.setValue(bar.minimum() + 1)
    qapp.processEvents()
    assert not navigation.hover_card.isVisible(), "滚动后锚点已经挪了，卡片不能留在旧位置"


def test_the_session_card_hides_when_the_list_is_rebuilt(client, qapp):
    listing = client.sessions_box
    navigation = client.sidebar_navigation
    item, anchor = _row_anchor(client, listing, 1)

    listing.rowHovered.emit(item, anchor)
    qapp.processEvents()
    assert navigation.hover_card.isVisible()

    client._refresh_sessions()
    qapp.processEvents()
    assert not navigation.hover_card.isVisible(), "行会被原地改写，卡片上的内容可能已经过期"


def test_a_mouse_move_over_a_row_raises_the_card_without_a_click(client, qapp):
    """端到端：走 `viewportEvent` 这条真路，而不是直接 emit 信号。"""
    listing = client.sessions_box
    navigation = client.sidebar_navigation
    item = listing.item(1)
    row = listing.visualItemRect(item)
    centre = row.center()
    event = QMouseEvent(QEvent.Type.MouseMove, QPointF(centre), QPointF(listing.viewport().mapToGlobal(centre)),
                        Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(listing.viewport(), event)
    qapp.processEvents()

    assert navigation.hover_card.isVisible()
    assert navigation.hover_card.title.text() == item.text()


# ── 侧栏项目树：项目行 + 缩进在下面的会话 ──────────────────────
#
# 侧栏不再是平铺的「最近会话」清单：一行一个项目，点开展开该项目下的会话。
# 这几条守的是树的结构（会话确实挂在项目下面）、展开/收起，以及搜索只筛会话、
# 不会把项目行整块弄丢。


def test_sessions_are_nested_under_their_project_row(client, qapp):
    navigation = client.sidebar_navigation
    layout = client.project_tree_layout
    row = client.project_buttons[client.project]
    listing = navigation.project_lists[client.project]
    container = listing.parentWidget()

    assert row.property("expanded") is True
    assert row.count == 24
    assert listing.count() == 5, "默认只展开最近 5 条，更多靠「展开全部」"
    assert layout.indexOf(row) >= 0
    assert layout.indexOf(container) == layout.indexOf(row) + 1, "会话没有紧跟在项目行下面"
    # Only the title is indented. The task surface spans the same width as its
    # project, so its selection background has a complete left rounded edge.
    assert listing.mapTo(client.project_tree_scroll.widget(), QPoint()).x() == row.x()
    assert listing.width() == row.width()


def test_clicking_the_current_project_row_collapses_and_reopens_it(client, qapp):
    navigation = client.sidebar_navigation
    listing = navigation.project_lists[client.project]
    client.project_buttons[client.project].click()
    qapp.processEvents()

    assert client.project not in navigation.expanded
    assert not listing.isVisible()
    assert client.project_buttons[client.project].property("expanded") is False

    client.project_buttons[client.project].click()
    qapp.processEvents()

    assert client.project in navigation.expanded
    assert navigation.project_lists[client.project] is listing
    assert navigation.project_lists[client.project].count() == 5


@pytest.mark.parametrize('target_kind', ['default', 'peer', 'empty'])
@pytest.mark.parametrize('busy', [False, True])
def test_other_workspace_rows_only_disclose_sessions_and_keep_current_chat(client, qapp, monkeypatch, target_kind, busy):
    navigation = client.sidebar_navigation
    client._open_selected_session(navigation.project_lists[client.project].item(2))
    qapp.processEvents()
    original_project, session_id = client.project, client.session_id
    original_conversation, original_page = client.conversation, client.transcript
    original_rows = tuple(client.transcript.messages)
    original_text = client.transcript.toPlainText()
    client.input.setPlainText('当前会话尚未发送的草稿')
    if target_kind == 'default':
        target = client._general_project
    else:
        target = client.project / target_kind
        target.mkdir()
        client.project_registry.add(target)
    if target_kind != 'empty':
        history = Conversation()
        history.add_user('其他工作区的问题')
        history.add_assistant('其他工作区的回答')
        save_session(str(target), 'other-chat', history, title='其他会话')
    client._refresh_sessions()
    qapp.processEvents()
    row = client.project_buttons[target]
    assert not row.property('expanded')
    client.busy = busy

    def forbidden(*args, **kwargs):
        pytest.fail('展开/收起其他工作区不应切换项目、读取档案或改变当前会话')

    try:
        with monkeypatch.context() as guard:
            for name in ('_set_project', 'clear_project_selection', '_iter_recent_sessions', '_open_selected_session'):
                guard.setattr(client, name, forbidden)
            guard.setattr(navigation, 'new_chat', forbidden)
            guard.setattr(client._settings, 'sync', forbidden)
            guard.setattr(client.file_workspace, 'sync_context', forbidden)
            for expected in (True, False, True):
                QTest.mouseClick(row, Qt.MouseButton.LeftButton)
                qapp.processEvents()
                assert row.property('expanded') is expected
                if target_kind != 'empty':
                    assert navigation.project_lists[target].isVisible() is expected
                assert client.project == original_project
                assert client.session_id == session_id
                assert client.conversation is original_conversation
                assert client.transcript is original_page
                assert tuple(client.transcript.messages) == original_rows
                assert client.transcript.toPlainText() == original_text
                assert client.input.toPlainText() == '当前会话尚未发送的草稿'
                assert client.project_buttons[original_project].property('projectActive')
                assert not row.property('projectActive')
    finally:
        client.busy = False


def test_only_clicking_a_session_in_another_workspace_switches_context(client, qapp):
    navigation = client.sidebar_navigation
    original_project = client.project
    client._open_selected_session(navigation.project_lists[original_project].item(2))
    original_session = client.session_id
    client.input.setPlainText('原会话的草稿')
    other = client._general_project
    history = Conversation()
    history.add_user('默认工作区的会话内容')
    history.add_assistant('默认工作区的回答')
    save_session(str(other), 'explicit-target', history, title='目标会话')
    client._refresh_sessions()
    client.project_buttons[other].click()
    assert client.project == original_project and client.session_id == original_session
    listing = navigation.project_lists[other]
    item = next(listing.item(index) for index in range(listing.count())
                if listing.item(index).data(Qt.ItemDataRole.UserRole) == 'explicit-target')
    QTest.mouseClick(listing.viewport(), Qt.MouseButton.LeftButton,
                     pos=listing.visualItemRect(item).center())
    deadline = monotonic() + 3
    while client.session_id != 'explicit-target' and monotonic() < deadline:
        QTest.qWait(5)
    assert client.project == other and client.session_id == 'explicit-target'
    assert '默认工作区的会话内容' in client.transcript.toPlainText()
    assert client.selected_project is None
    client.project_buttons[original_project].click()
    if original_project not in navigation.expanded:
        client.project_buttons[original_project].click()
    client._refresh_sessions()
    navigation.toggle_all(original_project)
    listing = navigation.project_lists[original_project]
    original = next(listing.item(index) for index in range(listing.count())
                    if listing.item(index).data(Qt.ItemDataRole.UserRole) == original_session)
    client._open_selected_session(original)
    qapp.processEvents()
    assert client.project == original_project and client.session_id == original_session
    assert client.input.toPlainText() == '原会话的草稿'


def test_sidebar_has_no_session_search_field(client, qapp):
    assert not hasattr(client, "session_search")
    assert not hasattr(client.sidebar_navigation, "header_search")
    assert client.project_tree_scroll.isVisible()
    assert not client.sidebar_navigation.empty.isVisible()


def test_the_space_heading_counts_spaces_not_conversations(client, qapp):
    """标题写「空间 (N)」：N 是空间数量，会话数只出现在每行末尾。

    这里夹具里只有一个空间、24 条会话——标题必须写 (1) 而不是 (24)。
    """
    assert len(client.project_buttons) == 1
    assert client.projects_heading.text() == "空间 (1)"


def test_a_space_row_shows_an_open_or_closed_folder_instead_of_a_chevron(client, qapp):
    """开合状态由文件夹本身表达，左侧不再画折叠箭头。"""
    row = client.project_buttons[client.project]

    assert not hasattr(row, "ARROW_LEFT"), "折叠箭头已按用户要求删除"
    assert row._icon_name() == "folder_open", "展开的空间用打开的文件夹"

    row.click()
    qapp.processEvents()
    assert client.project_buttons[client.project]._icon_name() == "folder_closed"
