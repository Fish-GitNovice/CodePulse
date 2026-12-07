"""Message clocks and copy actions remain below content in both themes."""

from datetime import datetime
from types import SimpleNamespace
import time

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QContextMenuEvent, QEnterEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from codepulse.desktop import desktop_glass
from codepulse.desktop.theme import desktop_theme as theme
from codepulse import sessions as session_store
from codepulse.agent import ToolPhase, ToolEvent
from codepulse.conversation import Conversation
from codepulse.desktop.chat.desktop_chat import ChatMessage, ChatTranscript
from codepulse.llm import Message, ThinkingBlock
from codepulse.preferences import Preferences
from codepulse.sessions import save_session


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def make_message(qapp):
    original_theme = theme.current()
    windows = []

    def create(role="assistant", chosen=theme.LIGHT, text="简短消息", **options):
        theme.set_theme(chosen)
        host = QWidget()
        host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        layout = QVBoxLayout(host)
        layout.setContentsMargins(0, 0, 0, 0)
        message = ChatMessage(role, "", **options)
        message.apply_appearance(Preferences(theme=chosen, chat_font_size=14))
        message.append(text, role)
        message.set_width(620)
        layout.addWidget(message)
        layout.addStretch()
        host.resize(620, 500)
        host.show()
        qapp.processEvents()
        message.body.clearFocus()
        message.copy_button.clearFocus()
        QApplication.sendEvent(message.column, QEvent(QEvent.Type.Leave))
        qapp.processEvents()
        windows.append(host)
        return message

    yield create
    for host in windows:
        host.close()
        host.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
    theme.set_theme(original_theme)


def bounds(widget, ancestor):
    return widget.rect().translated(widget.mapTo(ancestor, QPoint()))


def settle_layout(qapp):
    # The renderer now owns a catch-up clock; allow its scheduled commits and
    # 250 ms cursor retirement before comparing completed layout/actions.
    QTest.qWait(300)
    # Resizing a QTextBrowser posts another nested layout request after the
    # first pass; wait for those requests before comparing painted geometry.
    for _ in range(5):
        qapp.processEvents()


def hover_event(event_type):
    return (QEnterEvent(QPointF(), QPointF(), QPointF())
            if event_type == QEvent.Type.Enter else QEvent(event_type))


@pytest.mark.parametrize("chosen", [theme.LIGHT, theme.DARK])
@pytest.mark.parametrize("role", ["user", "assistant"])
def test_clock_and_copy_are_always_visible_and_align_by_role(make_message, role, chosen, qapp):
    stamp = datetime(2025, 7, 16, 12, 24).timestamp()
    message = make_message(role, chosen, created_at=stamp)
    assert message.footer.isVisible()
    assert message.copy_button.isVisible() and message.copy_button.isEnabled()
    assert message.time_label.isVisible()
    assert message.copy_button.revealed
    assert not hasattr(message, "more_button") and not hasattr(message, "model_label")
    QApplication.sendEvent(message.column, hover_event(QEvent.Type.Enter))
    qapp.processEvents()
    assert message.time_label.isVisible() and message.copy_button.revealed
    assert message.time_label.text() == "7月16日 12:24"
    assert message.column_layout.indexOf(message.footer_slot) >= 0
    content = message.user_bubble if role == "user" else message.body
    assert bounds(message.footer_slot, message).top() > bounds(content, message).bottom()
    icon = bounds(message.copy_button, message.column)
    if role == "user":
        # 撤回/编辑常驻最右（时间 → 复制 → 撤回 → 编辑）。
        recall = bounds(message.recall_button, message.column)
        edit = bounds(message.edit_button, message.column)
        assert message.column.width() - 1 - edit.right() <= 1
        assert icon.right() <= recall.left()
        assert recall.right() < edit.left()
        assert icon.left() >= bounds(message.time_label, message.column).right()
        assert message.recall_button.toolTip() == "撤回消息"
        assert message.edit_button.toolTip() == "编辑消息"
    else:
        assert icon.left() <= 1
        assert bounds(message.time_label, message.column).left() > icon.right()
        assert message.recall_button is None and message.edit_button is None


@pytest.mark.parametrize("chosen", [theme.LIGHT, theme.DARK])
def test_narrow_user_column_keeps_the_full_date_and_actions(make_message, qapp, chosen):
    message = make_message("user", chosen, text="你好", created_at=datetime(2026, 10, 20, 19, 5).timestamp())
    message.set_width(180)
    settle_layout(qapp)
    assert message.column.width() <= 180
    assert message.user_bubble.width() < message.column.width()
    assert message.time_label.width() >= message.time_label.sizeHint().width()
    clock, copy, recall, edit = [bounds(widget, message.column) for widget in
                                 (message.time_label, message.copy_button,
                                  message.recall_button, message.edit_button)]
    assert 0 <= clock.left() < clock.right() < copy.left() < copy.right() < recall.left()
    assert recall.right() < edit.left()
    assert edit.right() < message.column.width()


@pytest.mark.parametrize("chosen", [theme.LIGHT, theme.DARK])
@pytest.mark.parametrize("role", ["user", "assistant"])
def test_pointer_enter_leave_keeps_footer_visible_without_repositioning(make_message, qapp, chosen, role):
    message = make_message(role, chosen, text="稍长一些的内容。" * 12)
    before = (message.height(), message.column.geometry(), bounds(message.footer_slot, message))
    for _ in range(3):
        for event_type in (QEvent.Type.Enter, QEvent.Type.Leave):
            QApplication.sendEvent(message.column, hover_event(event_type))
            qapp.processEvents()
            assert message.footer.isVisible()
            assert message.time_label.isVisible()
            assert message.copy_button.isVisible()
            assert message.copy_button.revealed
            assert (message.height(), message.column.geometry(), bounds(message.footer_slot, message)) == before


@pytest.mark.parametrize("role", ["user", "assistant"])
def test_keyboard_focus_keeps_timestamp_and_copy_visible(make_message, qapp, role):
    message = make_message(role)
    QApplication.setActiveWindow(message.window())
    qapp.processEvents()
    assert message.time_label.isVisible()
    message.copy_button.setFocus(Qt.FocusReason.TabFocusReason)
    qapp.processEvents()
    assert message.copy_button.hasFocus()
    assert message.time_label.isVisible() and message.copy_button.revealed
    QTest.keyClick(message.copy_button, Qt.Key.Key_Space)
    assert QApplication.clipboard().text() == message.copy_text()
    message.copy_button.clearFocus()
    qapp.processEvents()
    assert message.time_label.isVisible()
    assert message.copy_button.revealed


def test_mouse_copy_keeps_user_footer_visible_after_pointer_leaves(make_message, qapp):
    message = make_message('user')
    QTest.mouseClick(message.copy_button, Qt.MouseButton.LeftButton)
    QApplication.sendEvent(message.column, hover_event(QEvent.Type.Leave))
    qapp.processEvents()
    assert message.copy_button.copied
    assert message.time_label.isVisible() and message.copy_button.revealed


def test_copy_preserves_rendered_markdown_newlines_code_and_confirmation(make_message, qapp):
    message = make_message(text="**说明**\n\n第一行\n\n第二行\n\n```python\na = 1\nb = 2\nc = 3\nprint(a + b + c)\n```")
    expected = message.body.toPlainText()
    assert "**" not in expected and "```" not in expected
    assert "说明" in expected and "第一行\n" in expected and "\n第二行" in expected
    assert "a = 1\nb = 2\nc = 3\nprint(a + b + c)" in expected
    QApplication.clipboard().setText("previous clipboard contents")
    message.copy_button.click()
    assert QApplication.clipboard().text() == expected
    assert message.copy_button.copied
    assert message.copy_button.toolTip() == "已复制"
    QApplication.sendEvent(message, QEvent(QEvent.Type.Leave))
    qapp.processEvents()
    assert message.footer.isVisible()
    assert message.copy_button.copied


def test_clock_stays_separate_from_live_and_finished_elapsed_time(make_message):
    stamp = datetime(2025, 7, 16, 9, 5).timestamp()
    message = make_message(created_at=stamp)
    activity = message.add_activity(time.monotonic() - 90)
    activity.tool_event(ToolEvent('execute', 'read', {'path': 'a'}, ToolPhase.START))
    message.stream.flush()
    activity.tick()
    assert activity.elapsed_label.text() == "已处理 1m 30s"
    assert message.time_label.text() == "7月16日 09:05"
    activity.finish(elapsed_seconds=90)
    message._refresh_footer()
    assert activity.summary_toggle.isVisible() and activity.elapsed >= 90
    assert activity.summary_toggle.text() == "已完成，用时 1m 30s"
    assert activity.summary_toggle.isEnabled()  # 工具任务可以展开执行记录。
    assert message.time_label.text() == "7月16日 09:05"
    assert message.time_label.isVisible()


@pytest.mark.parametrize("chosen", [theme.LIGHT, theme.DARK])
@pytest.mark.parametrize("historical", [False, True])
def test_process_precedes_answer_without_owning_its_content(make_message, qapp, chosen, historical):
    message = make_message(chosen=chosen, text="", historical=historical)
    activity = message.add_activity(None if historical else time.monotonic())
    activity.add_reasoning("先收到的思考过程")
    for chunk in ("## 回答\n\n", "正文第一段。\n\n", "正文第二段。"):
        message.append(chunk)
        settle_layout(qapp)
        assert message.column_layout.indexOf(activity) < message.column_layout.indexOf(message.body)
        if activity.isVisible():
            assert bounds(activity, message).bottom() < bounds(message.body, message).top()
    if historical:
        message.set_body_preview("完整历史正文。\n\n" * 10)
        settle_layout(qapp)
        button = message.body_expand_button
        assert bounds(message.body, message).bottom() < bounds(button, message).top()
        assert message.column_layout.indexOf(activity) < message.column_layout.indexOf(button)
        button.click()
    activity.finish()
    settle_layout(qapp)
    assert activity.summary_toggle.isVisible() and message.body.isVisible()
    activity.summary_toggle.click()
    assert activity.activities_toggle.isVisible() and activity.process_content.isHidden()
    activity.activities_toggle.click()
    settle_layout(qapp)
    assert next(iter(activity._thought_rows.values())).isVisible()
    assert bounds(activity, message).bottom() < bounds(message.body, message).top()
    assert bounds(message.body, message).bottom() < bounds(message.footer_slot, message).top()


def test_elapsed_header_stays_above_reply_through_theme_changes_and_collapse(make_message, qapp):
    message = make_message(text="")
    activity = message.add_activity(time.monotonic())
    activity.tool_event(ToolEvent('execute', 'read', {'path': 'a'}, ToolPhase.START))
    activity.add_reasoning("思考过程。")
    message.append("回答正文。")
    assert activity.summary_toggle.isHidden()
    activity.finish(elapsed_seconds=15)
    activity.summary_toggle.click()
    for chosen in (theme.DARK, theme.LIGHT):
        theme.set_theme(chosen)
        message.apply_appearance(Preferences(theme=chosen, chat_font_size=14))
        for _ in range(2):
            activity.activities_toggle.click()
            settle_layout(qapp)
            assert activity.activities_toggle.isVisible()
            assert activity.elapsed >= 15
            if activity.isVisible():
                assert bounds(activity, message).bottom() < bounds(message.body, message).top()
            assert message.body.isVisible() and '回答正文' in message.body.toPlainText()
    activity.set_show_elapsed(False)
    settle_layout(qapp)
    assert activity.activities_toggle.isVisible() and '用时' not in activity.activities_toggle.toolTip()
    # 收尾行在开关关闭时只留结果词；摘要行 tooltip 同样不带用时。
    assert activity.process_content.isHidden()
    assert bounds(activity, message).bottom() < bounds(message.body, message).top()


@pytest.mark.parametrize('historical', [False, True])
@pytest.mark.parametrize('chosen', [theme.LIGHT, theme.DARK])
def test_completion_arrow_never_hides_answer_or_its_actions(make_message, qapp, historical, chosen):
    message = make_message(chosen=chosen, text='保留这段 **模型回复**。', historical=historical)
    activity = message.add_activity()
    activity.add_reasoning('只应随完成箭头收起的思考过程。')
    if historical:
        message.set_body_preview('完整历史回复。' * 100)
    card = message.add_change_summary([('example.py', 1, 0)])
    activity.finish(elapsed_seconds=15)
    expected = message.body.toPlainText()
    for expanded in (False, True, False, True, False):
        if activity._history_expanded != expanded:
            activity.summary_toggle.click()
        qapp.processEvents()
        assert activity.isVisible() == expanded
        assert activity.summary_toggle.isVisible()
        assert message.body.isVisible() and message.body.toPlainText() == expected
        assert message.footer.isVisible() and message.time_label.isVisible()
        assert message.copy_button.isVisible() and message.copy_button.isEnabled()
        assert card.isVisible()
        if historical:
            assert message.body_expand_button.isVisible()
    message.copy_button.click()
    expected_copy = '完整历史回复。' * 100 if historical else '保留这段 模型回复。'
    assert QApplication.clipboard().text() == expected_copy


@pytest.mark.parametrize('ending, title', [({}, '已完成'), ({'error': 'offline'}, '请求失败'),
                                        ({'stopped': True}, '已停止')])
def test_completion_disclosure_reports_actual_outcome(make_message, qapp, ending, title):
    message = make_message(text='')
    activity = message.add_activity(time.monotonic())
    activity.tool_event(ToolEvent('execute', 'read', {'path': 'a'}, ToolPhase.START))
    activity.add_reasoning('已有的思考记录。')
    message.append('保留已生成的正文。')
    activity.finish(elapsed_seconds=2709, **ending)
    settle_layout(qapp)
    assert activity.summary_toggle.isVisible()
    assert activity.summary_toggle.text() == title + '，用时 45m 9s'
    assert message.body.isVisible()
    QTest.keyClick(activity.summary_toggle, Qt.Key.Key_Space)
    assert activity.activities_toggle.isVisible()
    assert '用时' not in activity.activities_toggle.toolTip()
    assert activity.process_content.isHidden()
    QTest.keyClick(activity.activities_toggle, Qt.Key.Key_Space)
    settle_layout(qapp)
    thought = next(iter(activity._thought_rows.values()))
    assert thought.isVisible() and activity.summary_toggle.expanded
    assert thought.toggle.text() == '深度思考'
    # Completed reasoning stays collapsed until the user explicitly opens it.
    assert not thought.toggle.isChecked() and thought.browser.isHidden()
    QTest.keyClick(thought.toggle, Qt.Key.Key_Space)
    assert thought.browser is not None and thought.browser.isVisible()
    assert '已有的思考记录。' in thought.browser.toPlainText()
    assert '保留已生成的正文' in message.body.toPlainText()


def test_long_completed_process_opens_at_header_without_bottom_jump(qapp):
    view = ChatTranscript()
    view.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    view.resize(640, 420)
    message = view.start_message('assistant')
    activity = message.add_activity(time.monotonic())
    activity.add_reasoning('逐项检查入口、依赖和测试结果。\n\n' * 50)
    message.append('最终回答始终保留。')
    activity.finish(elapsed_seconds=286)
    view.show()
    try:
        settle_layout(qapp)
        before = activity.header.mapTo(view.viewport(), QPoint()).y()
        assert view.follow_bottom
        QTest.mouseClick(activity.summary_toggle, Qt.MouseButton.LeftButton)
        QTest.mouseClick(activity.activities_toggle, Qt.MouseButton.LeftButton,
                         pos=activity.activities_toggle.interactive_rect().center())
        thought = next(iter(activity._thought_rows.values()))
        # Opening the completed process exposes its rows; expanding the long
        # thought is a separate user action and must keep the header anchored.
        assert not thought.toggle.isChecked()
        QTest.mouseClick(thought.toggle, Qt.MouseButton.LeftButton,
                         pos=thought.toggle.interactive_rect().center())
        assert thought.toggle.isChecked()
        settle_layout(qapp)
        assert not view.follow_bottom and activity.process_content.isVisible()
        assert abs(activity.header.mapTo(view.viewport(), QPoint()).y()-before) <= 1
        assert thought.browser.height() > 200
        # 已完成的长推理也留在同一块有界视口里（ActivityThought.LIVE_HEIGHT），
        # 超出部分在块内滚动，而不是把整段时间线撑长。
        assert thought.browser.height() <= thought.LIVE_HEIGHT
        assert thought.browser.verticalScrollBar().maximum() > 0
        assert view.verticalScrollBar().maximum() > 0
        assert message.body.isVisible()
        activity.activities_toggle.click()
        settle_layout(qapp)
        assert not activity.process_content.isVisible() and message.body.isVisible()
    finally:
        view.close()
        view.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize("ending", [{}, {"error": "offline"}, {"stopped": True}])
def test_reply_footer_waits_for_turn_end_through_theme_and_timestamp_changes(make_message, qapp, ending):
    message = make_message(text="")
    message.set_generating(True)
    activity = message.add_activity(time.monotonic())
    assert message.footer.isHidden() and not message.copy_button.isEnabled()
    activity.add_reasoning("正在分析")
    message.append("逐步生成的正文。")
    message.set_timestamp(datetime(2025, 7, 16, 12, 24).timestamp())
    for chosen in (theme.DARK, theme.LIGHT):
        theme.set_theme(chosen)
        message.apply_appearance(Preferences(theme=chosen, chat_font_size=14))
        settle_layout(qapp)
        assert message.footer.isHidden()
        assert not message.time_label.isVisible() and not message.copy_button.isVisible()
        assert not message.copy_button.isEnabled()
        assert message.footer_slot.isVisible() and message.footer_slot.height() == 28
    # Activity finishes before the turn's busy flag is cleared. Timestamp sync
    # or this signal must not expose actions in the intervening state.
    activity.finish(**ending)
    settle_layout(qapp)
    assert message.footer.isHidden()
    before = (message.height(), message.column.geometry(), bounds(message.footer_slot, message))
    message.set_generating(False)
    settle_layout(qapp)
    assert message.footer_slot.isVisible() and message.body.isVisible()
    assert (message.height(), message.column.geometry(), bounds(message.footer_slot, message)) == before
    activity.summary_toggle.click()
    settle_layout(qapp)
    assert message.footer.isVisible() and message.time_label.text() == "7月16日 12:24"
    assert message.copy_button.isVisible() and message.copy_button.isEnabled()


def test_theme_round_trip_keeps_footer_in_layout_and_visible(make_message, qapp):
    message = make_message("user")
    for chosen in (theme.DARK, theme.LIGHT, theme.DARK):
        theme.set_theme(chosen)
        message.apply_appearance(Preferences(theme=chosen, chat_font_size=14))
        qapp.processEvents()
        assert message.footer_slot.parentWidget() is message.column
        assert message.column_layout.indexOf(message.footer_slot) >= 0
        assert message.footer.isVisible()
        assert message.time_label.isVisible()
        assert message.copy_button.revealed
        assert bounds(message.footer_slot, message).top() > bounds(message.user_bubble, message).bottom()


def test_change_summary_card_is_before_final_footer(make_message, qapp):
    message = make_message()
    card = message.add_change_summary([("app.py", 7, 2)])
    qapp.processEvents()
    assert message.column_layout.indexOf(card) < message.column_layout.indexOf(message.footer_slot)
    assert bounds(message.footer_slot, message).top() > bounds(card, message).bottom()
    assert message.footer.isVisible()


def test_restored_history_retains_clock_and_first_aggregated_assistant_timestamp(qapp, monkeypatch, tmp_path):
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(
        providers=[SimpleNamespace(name="offline", model="test-model")]))
    base = datetime(2025, 7, 16, 12, 24).timestamp()
    conversation = Conversation.from_messages([
        Message("user", "历史问题", created_at=base),
        Message("assistant", "第一段回答", created_at=base + 60,
                thinking_blocks=[ThinkingBlock("历史思考过程")]),
        Message("assistant", "第二段回答", created_at=base + 180),
    ])
    # 预置档案归桌面端作用域：会话记录按客户端分域后，按默认（终端）作用域写下的
    # 会话不会出现在桌面端窗口里。
    session_store.set_client(session_store.CLIENT_DESKTOP)
    save_session(str(tmp_path), "clock-history", conversation, title="历史时间")
    window = desktop_glass.SilverDesktopApp(tmp_path)
    window.user_config_path = tmp_path / "unused-config.yaml"
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.show()
    try:
        for _ in range(2):
            window._open_session_by_id("clock-history")
            qapp.processEvents()
            user, assistant = window.transcript.messages
            assert user.time_label.text() == "7月16日 12:24"
            assert assistant.time_label.text() == "7月16日 12:25"
            assert "第一段回答" in assistant.body.toPlainText()
            assert "第二段回答" in assistant.body.toPlainText()
            assert assistant.activity.summary_toggle.isVisible()
            if not assistant.activity._history_expanded:
                assert assistant.body.isVisible()
                assistant.activity.summary_toggle.click()
            assert user.footer.isVisible() and assistant.footer.isVisible()
            if assistant.activity.process_content.isHidden():
                assistant.activity.activities_toggle.click()
            settle_layout(qapp)
            assert assistant.activity.summary_toggle.isVisible()
            assert assistant.activity.activities_toggle.isVisible()
            assert bounds(assistant.activity, assistant).bottom() < bounds(assistant.body, assistant).top()
    finally:
        window.close()
        window.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()


def test_legacy_history_without_timestamp_does_not_claim_current_clock(make_message):
    message = make_message(historical=True, created_at=None)
    assert message.clock == message.time_label.text() == "--:--"
    assert message.time_label.isVisible()
    assert message.time_label.toolTip() == "时间未记录"
    assert message.copy_button.isVisible()
    assert message.footer.isVisible()


def test_live_reply_clock_matches_the_first_stored_reply(make_message):
    from codepulse.desktop.chat.desktop_conversations import DesktopConversationView
    base = datetime(2025, 7, 16, 12, 24).timestamp()
    message = make_message(created_at=base)
    conversation = Conversation.from_messages([
        Message("user", "问题", created_at=base),
        Message("assistant", "第一段", created_at=base+60),
        Message("assistant", "第二段", created_at=base+180),
    ])
    window = SimpleNamespace(transcript=SimpleNamespace(current=message), conversation=conversation)
    adapter = DesktopConversationView(window, dialog_factory=None, session_popup_factory=None,
                                      button_factory=None, label_factory=None)
    adapter._sync_reply_timestamp()
    assert message.time_label.text() == "7月16日 12:25"
    assert [record.created_at for record in conversation.history] == [base, base+60, base+180]


def test_malformed_old_timestamp_stays_visible_without_inventing_a_clock(make_message):
    message = make_message(created_at="invalid old timestamp", historical=True)
    assert message.time_label.text() == "--:--"
    assert message.time_label.isVisible()
    assert message.copy_button.isVisible()


def test_user_message_body_has_no_context_menu(make_message, qapp):
    """用户消息的复制/编辑都在页脚常驻，右键不再弹那层菜单。"""
    message = make_message("user", theme.LIGHT, text="为什么要这样")
    assert message.body.suppress_context_menu
    position = message.body.viewport().rect().center()
    QApplication.sendEvent(message.body.viewport(), QContextMenuEvent(
        QContextMenuEvent.Reason.Mouse, position,
        message.body.viewport().mapToGlobal(position)))
    qapp.processEvents()
    assert QApplication.activePopupWidget() is None
    # 助手正文仍保留复制/全选/链接这些纯文本操作。
    assert not make_message("assistant", theme.LIGHT, text="助手回复").body.suppress_context_menu


def test_staged_session_pages_wire_recall_to_the_window(qapp):
    """侧栏点开的会话页也要接上撤回：_connect_session_actions 漏接就是死按钮。"""
    from codepulse.desktop.chat.desktop_conversations import DesktopConversationView
    recalls = []
    window = SimpleNamespace(transcript=SimpleNamespace(current=None), conversation=None,
                             _edit_message=lambda _message: None, _recall_message=recalls.append,
                             _undo_turn_changes=lambda: None, _show_turn_diff=lambda *_args, **_kwargs: None,
                             _retry_failed_reply=lambda _message: None)
    view = DesktopConversationView(window, dialog_factory=None, session_popup_factory=None,
                                   button_factory=None, label_factory=None)
    transcript = ChatTranscript()
    view._connect_session_actions(transcript)
    user = transcript.start_message('user', historical=True, history_index=0)
    user.recall_button.click()
    assert recalls == [user]
    view._connect_session_actions(transcript)  # 标记生效：重复接线不叠加。
    user.recall_button.click()
    assert recalls == [user, user]


def test_automation_task_rows_can_opt_out_of_the_recall_button(qapp):
    """自动化任务卡的说明行没有可回退的对话轮，撤回按钮应当直接不存在。"""
    message = ChatMessage('user', '', historical=True, history_index=0, with_recall=False)
    assert message.recall_button is None
    assert message.edit_button is not None


@pytest.mark.parametrize("chosen", [theme.LIGHT, theme.DARK])
def test_footer_action_icons_render_muted_at_rest_and_brighten_on_copy(make_message, chosen):
    from codepulse.desktop.chat.desktop_chat_widgets import _render_action_icon_pixmap
    from PySide6.QtGui import QColor

    message = make_message("user", chosen, historical=True, history_index=0)
    expected_muted = QColor(theme.token("muted")).getRgb()[:3]
    expected_ink = QColor(theme.token("ink")).getRgb()[:3]
    for button in (message.copy_button, message.recall_button, message.edit_button):
        assert button.ink == "muted"
        pix = _render_action_icon_pixmap(button.action, button.ink, False, False, True, 1.5, 26, 26)
        img = pix.toImage()
        opaque = [img.pixelColor(x, y) for y in range(img.height()) for x in range(img.width())
                  if img.pixelColor(x, y).alpha() > 0]
        assert opaque
        assert any(c.getRgb()[:3] == expected_muted for c in opaque)
    # 确认态（已复制对勾）与悬停态一样切到主墨色。
    copied_pix = _render_action_icon_pixmap("copy", "ink", True, False, True, 1.5, 26, 26)
    copied_img = copied_pix.toImage()
    assert any(copied_img.pixelColor(x, y).alpha() > 0 and copied_img.pixelColor(x, y).getRgb()[:3] == expected_ink
               for y in range(copied_img.height()) for x in range(copied_img.width()))
