"""Message clocks and copy actions remain below content in both themes."""

from datetime import datetime
from types import SimpleNamespace
import time

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QEnterEvent
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from codepulse import desktop_glass, desktop_theme as theme
from codepulse.conversation import Conversation
from codepulse.desktop_chat import ChatMessage
from codepulse.llm import Message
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


def hover_event(event_type):
    return (QEnterEvent(QPointF(), QPointF(), QPointF())
            if event_type == QEvent.Type.Enter else QEvent(event_type))


@pytest.mark.parametrize("chosen", [theme.LIGHT, theme.DARK])
@pytest.mark.parametrize("role", ["user", "assistant"])
def test_clock_and_copy_are_visible_below_message_and_align_by_role(make_message, role, chosen):
    stamp = datetime(2025, 7, 16, 12, 24).timestamp()
    message = make_message(role, chosen, created_at=stamp)
    assert message.footer.isVisible()
    assert message.copy_button.isVisible() and message.copy_button.isEnabled()
    assert message.time_label.isVisible()
    assert message.time_label.text() == "12:24"
    assert message.column_layout.indexOf(message.footer_slot) >= 0
    content = message.user_bubble if role == "user" else message.body
    assert bounds(message.footer_slot, message).top() > bounds(content, message).bottom()
    icon = bounds(message.copy_button, message.column)
    if role == "user":
        assert message.column.width() - 1 - icon.right() <= 1
    else:
        assert bounds(message.time_label, message.column).left() <= 1
    assert message.edit_button is None or message.edit_button.isHidden()


@pytest.mark.parametrize("chosen", [theme.LIGHT, theme.DARK])
def test_pointer_enter_leave_never_hides_or_repositions_footer(make_message, qapp, chosen):
    message = make_message("user", chosen, text="稍长一些的内容。" * 12)
    before = (message.height(), message.column.geometry(), bounds(message.footer_slot, message))
    for watched in (message, message.column, message.body, message.copy_button):
        for event_type in (QEvent.Type.Enter, QEvent.Type.Leave):
            QApplication.sendEvent(watched, hover_event(event_type))
            qapp.processEvents()
            assert message.footer.isVisible()
            assert message.time_label.isVisible()
            assert message.copy_button.isVisible()
            assert (message.height(), message.column.geometry(), bounds(message.footer_slot, message)) == before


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
    activity.tick()
    assert "正在处理" in activity.elapsed_label.text()
    assert message.time_label.text() == "09:05"
    activity.finish(elapsed_seconds=90)
    message._refresh_footer()
    assert "用时" in activity.summary_toggle.text()
    assert message.time_label.text() == "09:05"
    assert message.time_label.isVisible()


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
        assert message.copy_button.isVisible()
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
        Message("assistant", "第一段回答", created_at=base + 60),
        Message("assistant", "第二段回答", created_at=base + 180),
    ])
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
            assert user.time_label.text() == "12:24"
            assert assistant.time_label.text() == "12:25"
            assert "第一段回答" in assistant.body.toPlainText()
            assert "第二段回答" in assistant.body.toPlainText()
            assert user.footer.isVisible() and assistant.footer.isVisible()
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
    from codepulse.desktop_conversations import DesktopConversationView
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
    assert message.time_label.text() == "12:25"
    assert [record.created_at for record in conversation.history] == [base, base+60, base+180]


def test_malformed_old_timestamp_stays_visible_without_inventing_a_clock(make_message):
    message = make_message(created_at="invalid old timestamp", historical=True)
    assert message.time_label.text() == "--:--"
    assert message.time_label.isVisible()
    assert message.copy_button.isVisible()
