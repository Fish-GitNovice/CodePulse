"""Right-edge message outline: single-prompt preview and click-to-jump."""

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QEnterEvent, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.desktop.chat import desktop_chat
from codepulse.desktop import desktop_glass


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="local", model="test-model")]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    client = desktop_glass.SilverDesktopApp(tmp_path)
    client.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    client.resize(1180, 800)
    client.show()
    client._set_chat_mode(True)
    settle(qapp)
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def settle(qapp, wait=30):
    for _ in range(3):
        qapp.processEvents()
    QTest.qWait(wait)
    qapp.processEvents()


def hover_dash(nav, index=0):
    # WA_DontShowOnScreen windows don't receive native mouseMove on Windows.
    point = QPointF(nav.width() // 2, index * nav._spacing + nav._spacing // 2)
    global_point = QPointF(nav.mapToGlobal(point.toPoint()))
    QApplication.sendEvent(nav, QEnterEvent(point, point, global_point))
    QApplication.sendEvent(nav, QMouseEvent(QEvent.Type.MouseMove, point, global_point,
                          Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))


def seed_turns(window, qapp, count=5):
    prompts = [
        "你好",
        "现在的项目这么样",
        "你现在检查一下项目，我想提高一下效率能力，先看看有哪些可以优化的地方",
        "请继续执行任务",
        "帮我修复",
        "还存在什么问题吗",
    ]
    users = []
    for index in range(count):
        users.append(window._start_message("user", prompts[index], "14:20"))
        window._start_message("assistant")
        window._append("\n\n".join(
            f"第 {step} 项检查：状态同步、错误恢复与布局边界。"
            for step in range(1, 12)
        ))
    settle(qapp)
    return users


def test_rail_sits_beside_the_window_edge_scrollbar(window, qapp):
    seed_turns(window, qapp)
    nav = window.message_navigator
    assert nav.isVisible()
    assert nav.has_entries
    assert len(nav._entries) == 5
    bar = window.transcript.verticalScrollBar()
    scrollbar_left = bar.mapTo(window, QPoint(0, 0)).x()
    rail_right = nav.mapTo(window, QPoint(nav.width(), 0)).x()
    # The rail tucks into the transparent left gutter of the scrollbar so it
    # reads as flush with the window edge, but it must never cover the 5px
    # handle that fades in on hover.
    handle_left = (scrollbar_left + bar.width()
                   - window.transcript.HANDLE_WIDTH - window.transcript.HANDLE_RIGHT_GAP)
    assert rail_right <= handle_left
    # Anchor to the visible 5px handle, not the full (often transparent)
    # scrollbar slot, so the strip actually reads as flush with the right edge.
    from codepulse.desktop.shell.desktop_window_shape import MAIN_PANEL_MARGIN

    stage_right = window.stage.mapTo(window, QPoint(window.stage.width(), 0)).x()
    assert 0 < stage_right - rail_right <= 12
    assert abs(scrollbar_left + bar.width() - (window.width() - MAIN_PANEL_MARGIN)) <= 1


def test_hovering_a_dash_opens_the_prompt_card(window, qapp):
    seed_turns(window, qapp)
    nav = window.message_navigator
    nav.refresh()
    nav.place(window.transcript.height(),
              window.stage.width() - window.transcript.verticalScrollBar().width() - 8)
    settle(qapp)
    hover_dash(nav, 1)
    QTest.qWait(120)
    settle(qapp)
    assert nav._card.isVisible()
    assert [row.text for row in nav._card.rows] == ["现在的项目这么样"]
    width = nav._card.width()
    active = nav._active
    scroll_value = window.transcript.verticalScrollBar().value()
    hover_dash(nav, 2)
    settle(qapp)
    assert [row.text for row in nav._card.rows] == [nav._entries[2][1]]
    # 所有悬停卡保持同一长度，长提示只省略内容，不把卡片撑宽。
    assert nav._card.width() == width
    assert nav._card.width() <= desktop_chat.NAV_CARD_WIDTH
    assert abs(nav._card.geometry().center().y()
               - (nav.y() + 2 * nav._spacing + nav._spacing // 2)) <= 2
    assert nav._active == active
    assert window.transcript.verticalScrollBar().value() == scroll_value


def test_hover_card_shows_target_prompt_and_rail_click_jumps_to_turn(window, qapp):
    users = seed_turns(window, qapp)
    nav = window.message_navigator
    nav.bind(window.transcript)
    hover_dash(nav)
    QTest.qWait(120)
    settle(qapp)
    card = nav._card
    assert card.isVisible()
    assert [row.text for row in card.rows] == ["你好"]

    # The card is a passive preview; the matching rail dash performs the jump.
    assert card.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    QTest.mouseClick(nav, Qt.MouseButton.LeftButton,
                     pos=QPoint(nav.width() // 2, 2 * nav._spacing + nav._spacing // 2))
    settle(qapp)
    target = users[2]
    top = target.mapTo(window.transcript.content, QPoint(0, 0)).y()
    bar = window.transcript.verticalScrollBar()
    assert not window.transcript.follow_bottom
    assert abs(bar.value() - max(0, min(bar.maximum(), top - 10))) <= 2
    assert not card.isVisible()


def test_preview_cards_keep_a_uniform_width(window, qapp):
    seed_turns(window, qapp)
    nav = window.message_navigator
    nav.refresh()
    nav.place(window.transcript.height(),
              window.stage.width() - window.transcript.verticalScrollBar().width() - 8)
    settle(qapp)
    hover_dash(nav, 0)
    QTest.qWait(120)
    settle(qapp)
    card = nav._card
    assert card.isVisible()
    assert [row.text for row in card.rows] == ["你好"]
    width = card.width()
    assert width == desktop_chat.NAV_CARD_WIDTH
    hover_dash(nav, 2)
    settle(qapp)
    # 短提示和长提示共用同一宽度，切换悬停项时卡片不跳。
    assert card.width() == width
    assert [row.text for row in card.rows] == [nav._entries[2][1]]


def test_preview_stays_hidden_off_rail_and_pending_hover_is_cancelled(window, qapp):
    seed_turns(window, qapp)
    nav = window.message_navigator
    QApplication.sendEvent(nav, QEvent(QEvent.Type.Leave))
    QTest.mouseMove(window.transcript.viewport(), QPoint(30, 30))
    nav._show_card()
    settle(qapp, 120)
    assert not nav._card.isVisible()
    hover_dash(nav)
    QApplication.sendEvent(nav, QEvent(QEvent.Type.Leave))
    settle(qapp, 150)
    assert not nav._card.isVisible()


def test_preview_hides_immediately_on_leaving_rail(window, qapp):
    seed_turns(window, qapp)
    nav = window.message_navigator
    hover_dash(nav)
    settle(qapp, 120)
    assert nav._card.isVisible()
    QApplication.sendEvent(nav, QEvent(QEvent.Type.Leave))
    assert not nav._card.isVisible()
    settle(qapp, 150)
    assert not nav._card.isVisible()


def test_rail_click_jumps_without_opening_the_card(window, qapp):
    users = seed_turns(window, qapp)
    nav = window.message_navigator
    nav.refresh()
    nav.place(window.transcript.height(), window.stage.width() - 10 - 8)
    settle(qapp)
    point = QPoint(nav.width() // 2, nav._spacing + nav._spacing // 2)
    QTest.mouseClick(nav, Qt.MouseButton.LeftButton, pos=point)
    settle(qapp)
    target = users[1]
    top = target.mapTo(window.transcript.content, QPoint(0, 0)).y()
    bar = window.transcript.verticalScrollBar()
    assert nav._active == 1
    assert not window.transcript.follow_bottom
    assert abs(bar.value() - max(0, min(bar.maximum(), top - 10))) <= 2
