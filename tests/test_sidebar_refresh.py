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


def test_switching_selection_does_not_reset_project_scroll(client, qapp):
    navigation = client.sidebar_navigation
    navigation.show_all.add(client.project)
    navigation.refresh_projects()
    qapp.processEvents()
    bar = client.projects_scroll.verticalScrollBar()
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
    bar = client.projects_scroll.verticalScrollBar()
    bar.setValue(80)
    listing = navigation.project_lists[client.project]
    item = listing.item(0)
    rename_session(client.project, item.data(Qt.ItemDataRole.UserRole), "新的标题")

    client._refresh_sessions()
    # Geometry and scroll position must be ready before the next paint.
    assert client.projects_scroll.updatesEnabled()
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
        assert not client.projects_scroll.updatesEnabled()
    finally:
        client.setUpdatesEnabled(True)
    assert client.projects_scroll.updatesEnabled()


def test_project_refresh_restores_updates_when_rebuilding_fails(client, monkeypatch):
    navigation = client.sidebar_navigation
    navigation.show_all.add(client.project)

    def fail(_):
        raise RuntimeError("模拟更新失败")

    monkeypatch.setattr(navigation, "_rebuild_projects", fail)
    with pytest.raises(RuntimeError, match="模拟更新失败"):
        navigation.refresh_projects()
    assert client.projects_scroll.updatesEnabled()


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


# ── composer 上方的上下文条：尺寸由内容决定 ──────────────────────
#
# 用户先反馈"上下有点宽了"，接着说"不用固定大小，要根据内容智能判断尺寸，自适应地
# 调整布局"。原来这里写死 `setFixedHeight(39)` + 按钮 30，文字只有 13px，上下各堆
# 出十来像素空白。这几条守的是"别再写死"。


def test_context_button_height_comes_from_the_font(qapp, monkeypatch):
    """按钮高 = 字号行高 + 内边距，不是常量。"""
    monkeypatch.setattr(navigation, "CONTEXT_BAR_TEXT_SIZE", 13)
    small = navigation.context_button_height()
    monkeypatch.setattr(navigation, "CONTEXT_BAR_TEXT_SIZE", 24)
    big = navigation.context_button_height()
    assert big > small, "字号调大了，按钮却没跟着长——说明高度还是写死的"
    # 再小的字号也不能低于可点下限
    monkeypatch.setattr(navigation, "CONTEXT_BAR_TEXT_SIZE", 4)
    assert navigation.context_button_height() == navigation.CONTEXT_BAR_MIN_BUTTON


def test_the_context_bar_is_not_a_fixed_height(client, qapp):
    """条高由布局按内容算：不设 `setFixedHeight`，且恰好等于按钮高 + 上下留白。"""
    context = client.sidebar_navigation.context
    assert context.maximumHeight() > context.minimumHeight(), \
        "条高被写死了（min == max），字号一变就会把文字挤住"

    buttons = [client.sidebar_navigation.context_project,
               client.sidebar_navigation.clear_project,
               client.sidebar_navigation.computer]
    tallest = max(b.height() for b in buttons)
    assert context.height() == tallest + navigation.CONTEXT_BAR_PAD_Y * 2, \
        (f"条高 {context.height()} 不等于按钮高 {tallest} + 上下留白 "
         f"{navigation.CONTEXT_BAR_PAD_Y * 2}")


def test_the_context_bar_radius_follows_its_height(client, qapp):
    """圆角按实际高度算，不写死——否则按钮一缩小，圆角就比控件还大。"""
    context = client.sidebar_navigation.context
    expected = max(6, min(navigation.CONTEXT_BAR_MAX_RADIUS, context.height() // 2))
    assert context._radius == expected
    assert f"border-top-left-radius:{expected}px" in context.styleSheet()


def test_the_context_bar_actually_paints_its_background(client, qapp):
    """QSS 的 `background` 对"自己接管绘制的 QWidget 子类"不生效，必须开
    `WA_StyledBackground`。

    把裸 `QWidget` 换成 `ContextBar` 子类（为了在 `resizeEvent` 里重算圆角）时
    踩过一次：整条变透明，直接透出壁纸。
    """
    context = client.sidebar_navigation.context
    assert context.testAttribute(Qt.WidgetAttribute.WA_StyledBackground), \
        "没开 WA_StyledBackground：QSS 的背景色不会被画出来"
    assert "background:rgba(245,245,247,238)" in context.styleSheet()


def test_the_context_chip_radius_follows_the_button_height(client, qapp):
    """芯片圆角 = 按钮高的一半，写死 15px 在缩小后会让芯片变成胶囊。"""
    navigation_ = client.sidebar_navigation
    expected = navigation_.context_project.height() // 2
    assert f"border-radius:{expected}px" in navigation_.project_chip.styleSheet()
