"""Project rows stay stable while opening and refreshing conversations."""
from types import SimpleNamespace
from time import monotonic

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QMouseEvent, QWheelEvent
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication

from codepulse import desktop_glass
from codepulse import desktop_navigation as navigation
from codepulse import sessions as session_store
from codepulse.conversation import Conversation
from codepulse.desktop_popup import CARD_GAP
from codepulse.desktop_navigation_animation import HeightDisclosure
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
    deadline = monotonic() + 1
    while listing.isVisible() and monotonic() < deadline:
        QTest.qWait(20)
    assert not listing.isVisible() and not button.property('expanded')
    button.click()
    assert listing.isVisible() and button.property('expanded')
    navigation.toggle_all(general)
    assert navigation.project_lists[general].count() == 11
    rename_session(general, 'general-09', '更新后的默认会话')
    client._refresh_sessions()
    QTest.qWait(HeightDisclosure.DURATION + 80)
    deadline = monotonic() + 1
    while navigation._project_refresh_timer.isActive() and monotonic() < deadline:
        QTest.qWait(20)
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
    bar = client.navigation_scroll.verticalScrollBar()
    assert bar.maximum() > 80
    bar.setValue(80)
    listing = navigation.project_lists[client.project]
    target = listing.item(12)
    client._open_selected_session(target)
    qapp.processEvents()

    assert navigation.project_lists[client.project] is listing
    assert bar.value() == 80
    assert listing.currentItem() is target


def test_spaces_and_recent_share_edge_scrollbar_and_fixed_footer(client, qapp):
    client.resize(1200, 720)
    client.projects_heading.setChecked(True)
    client.recent_heading.setChecked(True)
    QTest.qWait(HeightDisclosure.DURATION + 40)
    scroll = client.navigation_scroll
    bar = scroll.verticalScrollBar()
    sidebar = client.navigation_sidebar
    settings = client.sidebar_navigation.settings_destination
    assert bar.isVisible() and bar.maximum() > 80
    assert sidebar.width()-1-bar.mapTo(sidebar, bar.rect().topRight()).x() <= 2
    assert scroll.widget().isAncestorOf(client.spaces_heading_row)
    assert scroll.widget().isAncestorOf(client.recent_box)
    assert client.project_tree_scroll.verticalScrollBar().maximum() == 0
    assert client.recent_box.verticalScrollBar().maximum() == 0
    assert client.project_tree_scroll.widget().width() == client.project_tree_scroll.viewport().width()
    bar.setValue(0)
    spaces_y = client.spaces_heading_row.mapTo(sidebar, QPoint()).y()
    recent_y = client.recent_row.mapTo(sidebar, QPoint()).y()
    footer_y = settings.mapTo(sidebar, QPoint()).y()
    new_y = client.new_button.mapTo(sidebar, QPoint()).y()
    bar.setValue(80)
    qapp.processEvents()
    assert client.spaces_heading_row.mapTo(sidebar, QPoint()).y() == spaces_y-80
    assert client.recent_row.mapTo(sidebar, QPoint()).y() == recent_y-80
    assert settings.mapTo(sidebar, QPoint()).y() == footer_y
    assert client.new_button.mapTo(sidebar, QPoint()).y() == new_y
    # A wheel event over either nested list must reach the shared viewport.
    for listing in (client.sidebar_navigation.project_lists[client.project], client.recent_box):
        bar.setValue(0)
        viewport = listing.viewport()
        point = viewport.rect().center()
        event = QWheelEvent(QPointF(point), QPointF(viewport.mapToGlobal(point)),
                            QPoint(), QPoint(0, -120), Qt.MouseButton.NoButton,
                            Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
        qapp.sendEvent(viewport, event)
        qapp.processEvents()
        assert bar.value() > 0


def test_recent_heading_follows_space_contents_when_groups_toggle(client, qapp):
    client.resize(1200, 1100)
    client.projects_heading.setChecked(True)
    client.recent_heading.setChecked(False)
    nav = client.sidebar_navigation
    for project in tuple(nav.expanded):
        if project in client.project_buttons:
            client.project_buttons[project].click()

    def check_gap():
        QTest.qWait(HeightDisclosure.DURATION + 40)
        qapp.processEvents()
        qapp.processEvents()
        tree = client.project_tree_scroll
        assert tree.height() == tree.widget().minimumHeight()
        assert 0 <= client.recent_row.y() - (tree.y() + tree.height()) <= 8
        return client.recent_row.y()

    collapsed_y = check_gap()
    client.project_buttons[client.project].click()
    assert check_gap() > collapsed_y
    client.project_buttons[client.project].click()
    assert check_gap() == collapsed_y
    client._refresh_sessions()
    assert check_gap() == collapsed_y
    client.resize(1200, 850)
    assert check_gap() == collapsed_y


@pytest.mark.parametrize('height', [720, 900, 1100])
def test_expanding_recent_keeps_project_tree_and_heading_in_place(client, qapp, height):
    client.resize(1200, height)
    client.projects_heading.setChecked(True)
    client.recent_heading.setChecked(False)
    for _ in range(5):
        qapp.processEvents()
    tree = client.project_tree_scroll
    before = tree.geometry()
    heading_y = client.recent_row.y()
    settings = client.sidebar_navigation.settings_destination
    settings_geometry = settings.geometry()
    bar = client.navigation_scroll.verticalScrollBar()
    position = bar.value()
    for _ in range(2):
        client.recent_heading.setChecked(True)
        QTest.qWait(HeightDisclosure.DURATION + 40)
        for _ in range(5):
            qapp.processEvents()
        assert tree.geometry().topLeft() == before.topLeft() and tree.height() == before.height()
        assert client.recent_row.y() == heading_y
        assert bar.value() == position
        recent = client.recent_box
        assert recent.isVisible() and recent.count() == 15
        assert settings.geometry() == settings_geometry
        margins = settings.parentWidget().layout().contentsMargins()
        assert settings.width() == client.navigation_sidebar.width() - margins.left() - margins.right()
        assert recent.height() == recent.maximumHeight()
        assert recent.verticalScrollBar().maximum() == 0
        client.navigation_scroll.ensureWidgetVisible(recent)
        qapp.processEvents()
        assert recent.viewport().rect().intersects(recent.visualItemRect(recent.item(recent.count() - 1)))
        bar.setValue(position)
        client.recent_heading.setChecked(False)
        QTest.qWait(HeightDisclosure.DURATION + 40)
        for _ in range(5):
            qapp.processEvents()
        assert tree.geometry().topLeft() == before.topLeft() and tree.height() == before.height()
        assert client.recent_row.y() == heading_y


@pytest.mark.parametrize('section', ['spaces', 'recent', 'project'])
def test_sidebar_disclosures_animate_reverse_and_keep_rows_separate(client, qapp, section):
    client.resize(1200, 900)
    client.projects_heading.setChecked(True)
    client.recent_heading.setChecked(True)
    QTest.qWait(HeightDisclosure.DURATION + 40)
    nav = client.sidebar_navigation
    if section == 'spaces':
        toggle, body, reveal = client.projects_heading, client.project_tree_scroll, client.spaces_reveal
    elif section == 'recent':
        toggle, body, reveal = client.recent_heading, client.recent_box, client.recent_reveal
    else:
        toggle = client.project_buttons[client.project]
        body = nav.project_groups[client.project]
        reveal = body.reveal
    full_height = body.height()
    settings = nav.settings_destination.geometry()
    tree_geometry = client.project_tree_scroll.geometry()
    toggle.click()
    QTest.qWait(75)
    assert reveal.animation.state() == reveal.animation.State.Running
    assert 0 < body.height() < full_height
    assert body.isVisible()
    if section in {'spaces', 'recent'}:
        assert 0 < toggle.chevron.angle < 180
    partial_height = body.height()
    partial_limit = body.maximumHeight()
    clock = reveal.animation.currentTime()
    toggle.click()
    assert body.maximumHeight() == partial_limit
    assert reveal.animation.currentTime() == clock
    qapp.processEvents()
    assert body.height() >= partial_height
    QTest.qWait(HeightDisclosure.DURATION + 40)
    assert body.isVisible() and body.height() == full_height
    assert nav.settings_destination.geometry() == settings
    if section == 'recent':
        assert client.project_tree_scroll.geometry().topLeft() == tree_geometry.topLeft()
        assert client.project_tree_scroll.height() == tree_geometry.height()
    toggle.click()
    for _ in range(HeightDisclosure.DURATION // 25 + 3):
        QTest.qWait(25)
        rows = [client.project_tree_layout.itemAt(index).widget()
                for index in range(client.project_tree_layout.count())]
        rows = [row for row in rows if row is not None and not row.isHidden()]
        assert all(first.geometry().bottom() < second.y() for first, second in zip(rows, rows[1:]))
        if section == 'project' and body.isVisible():
            listing = nav.project_lists[client.project]
            assert listing.y() == 0
    assert body.isHidden()
    assert reveal.animation.state() == reveal.animation.State.Stopped
    client._refresh_sessions()
    assert body.isHidden()
    # Reverse again before the first animation frame has advanced.
    toggle.click()
    toggle.click()
    QTest.qWait(HeightDisclosure.DURATION + 40)
    assert body.isHidden()
    if section in {'spaces', 'recent'}:
        assert toggle.chevron.angle == 0


@pytest.mark.parametrize('default_workspace', [False, True])
def test_show_all_conversations_animates_in_place_and_reverses(client, qapp, monkeypatch, default_workspace):
    project = _seed_default_workspace(client) if default_workspace else client.project
    client.resize(1200, 1100)
    client.projects_heading.setChecked(True)
    QTest.qWait(HeightDisclosure.DURATION + 40)
    nav = client.sidebar_navigation
    group = nav.project_groups[project]
    listing = nav.project_lists[project]
    body = group.session_body
    toggle = group.more_button
    first_items = [listing.item(index) for index in range(5)]
    other_rows = dict(client.project_buttons)
    small_height = body.height()
    row_height = navigation.ConversationDelegate.COMPACT_ROW_HEIGHT
    total = sum(owner == project for _, owner in nav.entries)
    full_height = total * row_height + 2

    def forbidden(*args, **kwargs):
        pytest.fail('展开全部／收起应复用会话列表，不得重建空间树或读取档案')

    monkeypatch.setattr(nav, '_rebuild_projects', forbidden)
    monkeypatch.setattr(client, '_iter_recent_sessions', forbidden)
    toggle.click()
    QTest.qWait(100)
    assert body.reveal.animation.state() == body.reveal.animation.State.Running
    assert small_height < body.height() < full_height
    assert toggle.text() == '收起' and toggle.isVisible()
    assert toggle.y() >= body.y() + body.height()
    assert group.height() >= toggle.y() + toggle.height()
    partial = body.height()
    partial_limit = body.maximumHeight()
    clock = body.reveal.animation.currentTime()
    toggle.click()
    assert body.maximumHeight() == partial_limit
    assert body.reveal.animation.currentTime() == clock
    qapp.processEvents()
    assert body.height() <= partial
    QTest.qWait(HeightDisclosure.DURATION + 40)
    assert body.height() == small_height and listing.count() == 5
    assert toggle.text() == '展开全部'

    toggle.click()
    nav.refresh_projects()
    QTest.qWait(HeightDisclosure.DURATION + 40)
    assert body.height() == full_height and listing.count() == total
    assert group.height() >= toggle.y() + toggle.height()
    toggle.click()
    for _ in range(HeightDisclosure.DURATION // 25 + 3):
        QTest.qWait(25)
        assert listing.y() == 0
        assert toggle.y() >= body.y() + body.height()
        assert group.height() >= toggle.y() + toggle.height()
    assert body.height() == small_height and listing.count() == 5
    assert nav.project_groups[project] is group
    assert nav.project_lists[project] is listing
    assert [listing.item(index) for index in range(5)] == first_items
    assert client.project_buttons == other_rows
    toggle.click()
    toggle.click()
    QTest.qWait(HeightDisclosure.DURATION + 40)
    assert body.height() == small_height and listing.count() == 5


@pytest.mark.parametrize('section', ['spaces', 'project'])
def test_nested_collapses_do_not_restart_the_parent_animation(client, qapp, section):
    nav = client.sidebar_navigation
    nav.show_all.add(client.project)
    nav.refresh_projects()
    client.projects_heading.setChecked(True)
    QTest.qWait(HeightDisclosure.DURATION + 100)
    group = nav.project_groups[client.project]
    group.more_button.click()
    toggle = client.projects_heading if section == 'spaces' else client.project_buttons[client.project]
    outer = client.spaces_reveal if section == 'spaces' else group.reveal
    toggle.click()
    outer.animation.setCurrentTime(120)
    states = QSignalSpy(outer.animation.stateChanged)
    for clock in (100, 150, 220, 300):
        group.session_body.reveal.animation.setCurrentTime(clock)
        assert outer.animation.currentTime() == 120
    assert states.count() == 0
    group.session_body.reveal.animation.setCurrentTime(HeightDisclosure.DURATION)
    outer.animation.setCurrentTime(HeightDisclosure.DURATION)
    assert outer.widget.isHidden()


def test_recent_disclosure_does_not_refresh_sessions_or_layout_the_chat(client, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('折叠最近列表不应扫描会话、同步设置或重排聊天区')

    monkeypatch.setattr(client, '_refresh_sessions', forbidden)
    monkeypatch.setattr(client, '_iter_recent_sessions', forbidden)
    monkeypatch.setattr(client, '_layout_stage', forbidden)
    monkeypatch.setattr(client._settings, 'sync', forbidden)
    client.recent_heading.click()
    client.recent_heading.click()


def test_metadata_refresh_waits_for_the_disclosure_then_applies_latest_entries(client, qapp):
    nav = client.sidebar_navigation
    group = nav.project_groups[client.project]
    listing = nav.project_lists[client.project]
    client.project_buttons[client.project].click()
    group.reveal.animation.setCurrentTime(120)
    states = QSignalSpy(group.reveal.animation.stateChanged)
    session_id = listing.item(0).data(Qt.ItemDataRole.UserRole)
    for title in ('更新中的标题', '最终标题'):
        rename_session(client.project, session_id, title)
        client._refresh_sessions()
        assert nav.project_groups[client.project] is group
        assert group.reveal.animation.currentTime() == 120
    assert states.count() == 0
    group.reveal.animation.setCurrentTime(HeightDisclosure.DURATION)
    deadline = monotonic() + 1
    while nav._project_refresh_timer.isActive() and monotonic() < deadline:
        QTest.qWait(20)
    assert not nav._project_refresh_timer.isActive()
    client.project_buttons[client.project].click()
    listing = nav.project_lists[client.project]
    assert listing.item(0).text() == '最终标题'


def test_changed_project_rows_rebuild_atomically_and_keep_scroll(client, qapp):
    navigation = client.sidebar_navigation
    navigation.show_all.add(client.project)
    navigation.refresh_projects()
    qapp.processEvents()
    bar = client.navigation_scroll.verticalScrollBar()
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
    container = navigation.project_groups[client.project]

    assert row.property("expanded") is True
    assert row.count == 24
    assert listing.count() == 5, "默认只展开最近 5 条，更多靠「展开全部」"
    assert layout.indexOf(row) >= 0
    assert layout.indexOf(container) == layout.indexOf(row) + 1, "会话没有紧跟在项目行下面"
    assert container.isAncestorOf(listing)
    # Only the title is indented. The task surface spans the same width as its
    # project, so its selection background has a complete left rounded edge.
    assert listing.mapTo(client.project_tree_scroll.widget(), QPoint()).x() == row.x()
    assert listing.width() == row.width()


def test_clicking_the_current_project_row_collapses_and_reopens_it(client, qapp):
    navigation = client.sidebar_navigation
    listing = navigation.project_lists[client.project]
    client.project_buttons[client.project].click()
    QTest.qWait(HeightDisclosure.DURATION + 40)
    qapp.processEvents()

    assert client.project not in navigation.expanded
    assert not listing.isVisible()
    assert client.project_buttons[client.project].property("expanded") is False

    client.project_buttons[client.project].click()
    QTest.qWait(HeightDisclosure.DURATION + 40)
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
                QTest.qWait(HeightDisclosure.DURATION + 40)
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
    QTest.qWait(HeightDisclosure.DURATION + 40)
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
    # 折叠箭头由 SectionHeading 现画，不进文本；计数仍只写空间数量。
    assert client.projects_heading.text() == "空间 (1)"


def test_a_space_row_shows_an_open_or_closed_folder_instead_of_a_chevron(client, qapp):
    """开合状态由文件夹本身表达，左侧不再画折叠箭头。"""
    row = client.project_buttons[client.project]

    assert not hasattr(row, "ARROW_LEFT"), "折叠箭头已按用户要求删除"
    assert row._icon_name() == "folder_open", "展开的空间用打开的文件夹"

    row.click()
    qapp.processEvents()
    assert client.project_buttons[client.project]._icon_name() == "folder_closed"
