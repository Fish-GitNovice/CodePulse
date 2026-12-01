"""Right-edge message outline: rich turn preview card, chain sync, and click-to-jump."""

from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, QSettings, Qt
from PySide6.QtGui import QEnterEvent, QImage, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.agent import Message
from codepulse.desktop import desktop_events as events
from codepulse.desktop.chat import desktop_attachments, desktop_chat
from codepulse.desktop import desktop_glass
from codepulse.desktop.settings import desktop_settings
from codepulse.desktop.theme import desktop_scaling, desktop_theme as theme


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="local", model="test-model")]
    monkeypatch.setattr(desktop_glass, "load", lambda _path, **_kw: SimpleNamespace(providers=providers))
    settings_path = tmp_path / "settings.ini"
    monkeypatch.setattr(
        desktop_settings,
        "open_desktop_settings",
        lambda **_kw: QSettings(str(settings_path), QSettings.Format.IniFormat),
    )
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
    assert nav._card.prompt_text == "现在的项目这么样"
    assert nav._card.position_text == "2 / 5"
    assert nav._card.time_text == "14:20"
    assert "第 1 项检查" in nav._card.summary_text
    width = nav._card.width()
    active = nav._active
    scroll_value = window.transcript.verticalScrollBar().value()
    hover_dash(nav, 2)
    settle(qapp)
    assert nav._card.prompt_text == nav._entries[2][1]
    assert nav._card.position_text == "3 / 5"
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
    assert card.prompt_text == "你好"
    assert card.position_text == "1 / 5"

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
    assert card.prompt_text == "你好"
    width = card.width()
    assert width == desktop_chat.NAV_CARD_WIDTH
    hover_dash(nav, 2)
    settle(qapp)
    # 短提示和长提示共用同一宽度，切换悬停项时卡片不跳。
    assert card.width() == width
    assert card.prompt_text == nav._entries[2][1]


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


def test_hover_card_displays_prompt_summary_count_and_full_timestamp(window, qapp):
    ts1 = datetime(2026, 11, 21, 21, 50).timestamp()
    ts2 = datetime(2026, 11, 21, 22, 3).timestamp()
    ts3 = datetime(2026, 11, 21, 22, 10).timestamp()

    window._start_message("user", "第一轮问题", created_at=ts1)
    a1 = window._start_message("assistant", created_at=ts1)
    a1.append("第一轮简短回复。")
    a1.stream.finish()

    window._start_message("user", "帮我彻底实现好", created_at=ts2)
    a2 = window._start_message("assistant", created_at=ts2)
    a2.append(
        "### 完成总结\n\n"
        "已彻底完成 **全项目**（桌面端、弹层、设置页、技能、连接器、子 Agent、"
        "斜杠命令与终端设置）的悬浮提示与文案精简。本次彻底收口的全项目改动已经"
        "验证完毕并补齐端到端测试链路。"
    )
    a2.stream.finish()

    window._start_message("user", "第三轮确认", created_at=ts3)
    a3 = window._start_message("assistant", created_at=ts3)
    a3.append("收到。")
    a3.stream.finish()
    settle(qapp)

    nav = window.message_navigator
    hover_dash(nav, 1)
    QTest.qWait(120)
    settle(qapp)
    card = nav._card
    assert card.isVisible()
    assert card.prompt_text == "帮我彻底实现好"
    assert card.title_lines == ["帮我彻底实现好"]
    assert len(card.summary_lines) == desktop_chat.NAV_SUMMARY_MAX_LINES
    assert card.summary_lines[-1].endswith("…")
    assert "**" not in card.summary_text
    assert "#" not in card.summary_text
    assert card.position_text == "2 / 3"
    assert card.time_text == "2026年11月21日 22:03"
    assert not card._summary_muted


def test_hover_card_tracks_earlier_turns_across_tail_restore_and_prepend(window, qapp):
    total_turns = 28
    messages = []
    base = datetime(2026, 11, 21, 20, 0).timestamp()
    for index in range(total_turns):
        ts = base + index * 60
        messages.append(Message(role="user", content=f"第 {index + 1} 轮问题", created_at=ts))
        messages.append(Message(role="assistant", content=f"第 {index + 1} 轮回复。\n\n" * 16, created_at=ts + 10))
    window.conversation.replace_messages(messages)
    window.conversation_view._render_conversation()
    window._set_chat_mode(True)
    settle(qapp)

    nav = window.message_navigator
    assert nav.isVisible()
    assert window.transcript._earlier_count > 0
    assert window.transcript._earlier_turn_count > 0
    earlier = window.transcript._earlier_turn_count
    first_loaded_msg = nav._entries[0][0]
    expected_turn = earlier + 1

    hover_dash(nav, 0)
    QTest.qWait(120)
    settle(qapp)
    assert nav._card.isVisible()
    assert nav._card.prompt_text == f"第 {expected_turn} 轮问题"
    assert nav._card.position_text == f"{expected_turn} / {total_turns}"

    window.conversation_view._load_earlier_messages()
    for _ in range(2000):
        if window.conversation_view._earlier_restore is None:
            break
        window.conversation_view._advance_earlier_restore()
    settle(qapp)

    new_index = [msg for msg, _text in nav._entries].index(first_loaded_msg)
    assert new_index > 0
    hover_dash(nav, new_index)
    settle(qapp)
    assert nav._card.prompt_text == f"第 {expected_turn} 轮问题"
    assert nav._card.position_text == f"{expected_turn} / {total_turns}"


def test_hover_card_handles_pending_streaming_sealed_deferred_and_failed_turns(window, qapp, monkeypatch):
    ts = datetime(2026, 11, 21, 22, 15).timestamp()
    window.transcript.set_busy(True)

    # 1. Generating turn: shows live phase, then live-updates to streamed body, then settles.
    window._start_message("user", "流式测试问题", created_at=ts)
    live_assistant = window._start_message("assistant", created_at=ts)
    window.transcript.start_activity(0.0)
    # 2. Failed turn with no body text.
    window._start_message("user", "失败测试问题", created_at=ts + 60)
    failed_assistant = window._start_message("assistant", created_at=ts + 60)
    failed_assistant.show_failure({"code": "network", "message": "连接超时"})
    failed_assistant.set_generating(False)
    # 3. Deferred sealed prose turn (must not hydrate heavy process widgets).
    window._start_message("user", "延迟过程测试", created_at=ts + 120)
    deferred_assistant = window._start_message("assistant", created_at=ts + 120, historical=True)
    deferred_activity = deferred_assistant.add_activity()
    deferred_activity._deferred_stream = SimpleNamespace(
        adapter=SimpleNamespace(notices={}),
        state=SimpleNamespace(blocks=[
            SimpleNamespace(id="t1", kind="text", name="assistant", buf="已检查 **关键链路** 并完成准备工作。"),
        ]),
    )
    monkeypatch.setattr(
        deferred_activity,
        "ensure_history_details",
        lambda: (_ for _ in ()).throw(AssertionError("hover must not hydrate deferred history")),
    )
    # 4. Pending steering user row.
    pending_obj = SimpleNamespace(text="等待排队引导")
    window.transcript.start_pending_message("等待排队引导", created_at=ts + 180, pending=pending_obj)
    settle(qapp)

    nav = window.message_navigator
    hover_dash(nav, 0)
    QTest.qWait(120)
    settle(qapp)
    assert nav._card.isVisible()
    assert nav._card._summary_muted
    assert any(word in nav._card.summary_text for word in ("准备", "连接", "回复"))

    # Streaming text arrives while the card is open.
    live_assistant.stream_animation = False
    window.transcript.current = live_assistant
    window.transcript.append_text("这是实时流式输出的回复内容。")
    live_assistant.stream.flush()
    QTest.qWait(180)
    settle(qapp)
    assert "这是实时流式输出的回复内容。" in nav._card.summary_text
    assert not nav._card._summary_muted

    hover_dash(nav, 1)
    settle(qapp)
    assert nav._card.summary_text == "请求超时，请稍后重试。"
    assert nav._card._summary_muted

    hover_dash(nav, 2)
    settle(qapp)
    assert "已检查 关键链路 并完成准备工作。" == nav._card.summary_text
    assert not nav._card._summary_muted

    hover_dash(nav, 3)
    settle(qapp)
    assert nav._card.summary_text == "等待模型响应…"
    assert nav._card._summary_muted
    window.transcript.set_busy(False)


def test_hover_card_renders_visibly_in_dark_and_light_themes(window, qapp):
    previous = window.preferences
    try:
        ts = datetime(2026, 11, 21, 22, 3).timestamp()
        window._start_message("user", "视觉验证标题", created_at=ts)
        a1 = window._start_message("assistant", created_at=ts)
        a1.append("这是第一段用来验证卡片渲染效果的助手回复正文内容。")
        a1.stream.finish()
        window._start_message("user", "第二条问题", created_at=ts + 60)
        a2 = window._start_message("assistant", created_at=ts + 60)
        a2.append("第二条回复正文内容。")
        a2.stream.finish()
        settle(qapp)

        nav = window.message_navigator
        for mode in (theme.DARK, theme.LIGHT):
            window._apply_settings(
                replace(window.preferences, theme=mode, wallpaper_effects_enabled=False),
                changed_fields={"theme", "wallpaper_effects_enabled"},
            )
            settle(qapp)
            hover_dash(nav, 0)
            QTest.qWait(120)
            settle(qapp)
            card = nav._card
            assert card.isVisible()
            image = card.grab().toImage()
            dpr = image.devicePixelRatioF()
            from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN
            inset = round((POPUP_MARGIN + 6) * dpr)
            centre_bg = image.pixelColor(image.width() // 2, round((POPUP_MARGIN + 4) * dpr))
            assert centre_bg == theme.token_color("sheet")
            unique_colors = {
                image.pixelColor(x, y).rgb()
                for y in range(inset, image.height() - inset, 3)
                for x in range(inset, image.width() - inset, 4)
            }
            assert len(unique_colors) > 3, f"{mode} mode hover card painted flat/blank"
            assert any(c != centre_bg.rgb() for c in unique_colors)
    finally:
        window._apply_settings(previous, changed_fields={"theme", "wallpaper_effects_enabled"})
        settle(qapp)


def test_hover_card_syncs_steered_timestamp_image_prompt_and_font_scale(window, qapp):
    ts1 = datetime(2026, 11, 21, 22, 10).timestamp()
    ts2 = datetime(2026, 11, 21, 22, 12).timestamp()

    img = QImage(16, 16, QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.white)
    block = desktop_attachments.encode_image(img, "sample.png")

    window.conversation.replace_messages([
        Message(role="user", content="", created_at=ts1),
        Message(role="assistant", content="已查看图片并完成分析。", created_at=ts1 + 5),
        Message(role="user", content="补充一条插话消息", created_at=ts2),
    ])
    u1 = window._start_message("user", "", created_at=ts1, history_index=0)
    u1.set_images([block])
    a1 = window._start_message("assistant", created_at=ts1 + 5)
    a1.append("已查看图片并完成分析。")
    a1.stream.finish()

    # Simulate ModelEvent adopting a steered user message without a pre-existing row.
    model_event = SimpleNamespace(
        scope=None,
        event=SimpleNamespace(
            user_message="补充一条插话消息",
            user_history_index=2,
            steering_id="steer-1",
            outcome="",
            plan=None,
            input_tokens=0,
            output_tokens=0,
            cache_read=0,
            cache_write=0,
            compact=None,
            iteration=0,
            reset_text=False,
            thinking="",
            text="已收到你的补充并处理完成。",
            text_done=False,
            tool=None,
            notice="",
            retry=None,
            err=None,
            stop_reason=None,
            done=False,
        ),
    )
    window.messages.put(events.ModelEvent(model_event.event))
    window.conversation_view._drain()
    if window.transcript.current is not None:
        window.transcript.current.stream.flush()
    settle(qapp)

    nav = window.message_navigator
    hover_dash(nav, 0)
    QTest.qWait(120)
    settle(qapp)
    assert nav._card.isVisible()
    assert nav._card.prompt_text == "[图片]"
    assert nav._card.position_text == "1 / 2"
    assert nav._card.time_text == "2026年11月21日 22:10"

    hover_dash(nav, 1)
    settle(qapp)
    assert nav._card.prompt_text == "补充一条插话消息"
    assert nav._card.summary_text == "已收到你的补充并处理完成。"
    assert nav._card.position_text == "2 / 2"
    assert nav._card.time_text == "2026年11月21日 22:12"

    # Font scale change hides stale card and next hover sizes to the new scale.
    base_width = nav._card.width()
    previous_size = window.preferences.chat_font_size
    try:
        assert desktop_scaling.apply_font_size(window, 18)
        assert not nav._card.isVisible()
        hover_dash(nav, 1)
        QTest.qWait(120)
        settle(qapp)
        assert nav._card.isVisible()
        assert nav._card.width() > base_width
    finally:
        desktop_scaling.apply_font_size(window, previous_size)
        window.transcript.set_busy(False)
        settle(qapp)


def test_clarification_replies_are_excluded_from_navigator_entries_and_paginated_counts(window, qapp):
    from codepulse.conversation import Conversation
    from codepulse.desktop.chat.desktop_conversations import count_user_turns

    history = [
        Message(role="user", content="帮我打开头歌系统完成作业", created_at=100.0),
        Message(role="assistant", content="请先登录", turn_status="needs_input", created_at=101.0),
        Message(role="user", content="我已完成登录，继续", created_at=102.0),
        Message(role="assistant", content="选择哪个课堂？", turn_status="needs_input", created_at=103.0),
        Message(role="user", content="跳过此问题，请按推荐默认值继续。", created_at=104.0),
        Message(role="assistant", content="已进入课堂开始查找作业。", created_at=105.0),
    ]
    assert count_user_turns(history, len(history)) == 1

    history.extend([
        Message(role="user", content="第二轮独立问题", created_at=106.0),
        Message(role="assistant", content="第二轮已完成。", created_at=107.0),
    ])
    assert count_user_turns(history, len(history)) == 2
    assert count_user_turns(history, 6) == 1

    window.conversation.replace_messages(history)
    window.conversation_view._render_conversation(start_index=0)
    window._set_chat_mode(True)
    settle(qapp)

    nav = window.message_navigator
    assert [text for _msg, text in nav._entries] == ["帮我打开头歌系统完成作业", "第二轮独立问题"]
    assert nav.isVisible()

    # Hovering the first dash should summarize across the clarification turns up to the final reply.
    hover_dash(nav, 0)
    QTest.qWait(120)
    settle(qapp)
    assert nav._card.isVisible()
    assert nav._card.prompt_text == "帮我打开头歌系统完成作业"
    assert nav._card.summary_text == "已进入课堂开始查找作业。"
    assert nav._card.position_text == "1 / 2"


def test_docked_overview_keeps_scrollbar_and_navigator_on_far_right(window, qapp):
    """概览面板停靠右侧时，滚动条与消息纲要条（图二）必须在概览面板右侧、紧贴窗口右缘。"""
    window.resize(1360, 860)
    users = seed_turns(window, qapp, count=5)
    ctrl = window.overview_controller
    ctrl.topbar_button.click()
    settle(qapp)

    assert ctrl.is_docked_visible()
    nav = window.message_navigator
    bar = window.transcript.verticalScrollBar()
    card = ctrl.dock_frame.card
    assert nav.isVisible() and bar.isVisible()

    card_right = card.mapTo(window.chat_panel, QPoint(card.width(), 0)).x()
    nav_left = nav.mapTo(window.chat_panel, QPoint(0, 0)).x()
    nav_right = nav.mapTo(window.chat_panel, QPoint(nav.width(), 0)).x()
    bar_left = bar.mapTo(window.chat_panel, QPoint(0, 0)).x()
    bar_right = bar.mapTo(window.chat_panel, QPoint(bar.width(), 0)).x()

    # 纲要条最长横线（NAV_DASH_ACTIVE_W=18）与滚动条把手均位于概览卡面右侧，不重合也不越界
    from codepulse.desktop.chat.desktop_chat_navigator import NAV_DASH_ACTIVE_W
    dash_left = nav_right - NAV_DASH_ACTIVE_W
    assert dash_left > card_right - 8  # card host 包含 8px 投影留白，实际卡面右缘还要再左 8px
    assert nav_right <= bar_left + bar.width() - window.transcript.HANDLE_WIDTH - window.transcript.HANDLE_RIGHT_GAP
    assert abs(bar_right - window.chat_panel.width()) <= 1
    assert bar.height() == window.transcript.height()
    assert bar.geometry().bottom() <= window.compose_group.y() + 1

    # 在停靠状态下悬停、点击纲要条与滚动条均可正常联动
    hover_dash(nav, 1)
    QTest.qWait(120)
    settle(qapp)
    assert nav._card.isVisible()
    assert nav._card.position_text == "2 / 5"

    QTest.mouseClick(nav, Qt.MouseButton.LeftButton,
                     pos=QPoint(nav.width() // 2, 2 * nav._spacing + nav._spacing // 2))
    settle(qapp)
    target = users[2]
    top = target.mapTo(window.transcript.content, QPoint(0, 0)).y()
    assert abs(bar.value() - max(0, min(bar.maximum(), top - 10))) <= 2

    # 关闭/取消停靠概览后，滚动条应无缝还原回原 ChatTranscript 容器
    ctrl.close_panel()
    settle(qapp)
    assert not ctrl.is_docked_visible()
    assert bar.parentWidget() is not window.chat_panel
    assert bar.isVisible()
    assert abs(bar.mapTo(window.chat_panel, QPoint(bar.width(), 0)).x() - window.chat_panel.width()) <= 1
