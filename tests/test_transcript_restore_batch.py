"""Restored conversations must be at their final position before the first paint."""

from dataclasses import replace
from datetime import datetime
import math

import pytest
from PySide6.QtCore import QEvent, QObject, QPoint
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.desktop.chat.desktop_chat import ChatTranscript
from codepulse.preferences import Preferences


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def transcript(qapp):
    chat = ChatTranscript()
    chat.resize(680, 420)
    chat.apply_appearance(Preferences())
    chat.show()
    QTest.qWait(10)
    yield chat
    chat.close()
    chat.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def _history(chat, turns=12):
    chat.clear()
    for index in range(turns):
        chat.start_message("user", f"问题 {index}")
        chat.start_message("assistant", f"回答 {index}，正文应该稳定显示。" * 14)


class PaintPosition(QObject):
    def __init__(self, chat):
        super().__init__(chat)
        self.chat = chat
        self.positions = []

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Paint:
            bar = self.chat.verticalScrollBar()
            self.positions.append((bar.value(), bar.maximum(), len(self.chat.messages)))
        return super().eventFilter(watched, event)


def test_history_is_at_bottom_before_first_paint(transcript, qapp):
    chat = transcript
    probe = PaintPosition(chat)
    chat.viewport().installEventFilter(probe)
    with chat.restore_batch():
        _history(chat)
        assert not chat.updatesEnabled()
        assert not chat._scroll_timer.isActive()
        assert not probe.positions
    bar = chat.verticalScrollBar()
    assert bar.maximum() > 0
    assert bar.value() == bar.maximum()
    maximum = bar.maximum()
    assert not chat._scroll_timer.isActive()
    QTest.qWait(30)
    assert probe.positions
    assert all(value == limit and count == 24 for value, limit, count in probe.positions)
    assert bar.maximum() == maximum


def test_nested_restore_waits_for_final_viewport_size(transcript):
    chat = transcript
    with chat.restore_batch():
        with chat.restore_batch():
            _history(chat)
        assert not chat.updatesEnabled()
        chat.resize(500, 300)
    bar = chat.verticalScrollBar()
    assert chat.updatesEnabled()
    assert bar.value() == bar.maximum() > 0
    # The scrollbar sits outside the composer lane; no context-strip inset
    # belongs in the messages' available width.
    width = chat.viewport().width()
    assert all(message._available_width == width for message in chat.messages)


@pytest.mark.parametrize("enabled", [True, False])
def test_exception_restores_previous_update_state(transcript, enabled):
    chat = transcript
    chat.setUpdatesEnabled(enabled)
    with pytest.raises(ValueError, match="history failed"):
        with chat.restore_batch():
            chat.start_message("assistant", "部分恢复")
            raise ValueError("history failed")
    assert chat.updatesEnabled() is enabled
    assert chat._restore_depth == 0
    assert not chat._scroll_timer.isActive()


@pytest.mark.parametrize("fail", [False, True])
def test_parent_suspended_restore_does_not_permanently_disable_page(qapp, fail):
    parent = QWidget()
    chat = ChatTranscript(parent)
    parent.resize(680, 420)
    chat.resize(680, 420)
    parent.show()
    qapp.processEvents()
    try:
        parent.setUpdatesEnabled(False)
        assert not chat.updatesEnabled()
        try:
            with chat.restore_batch():
                chat.start_message("user", "短会话")
                chat.start_message("assistant", "这条回复应该正常显示。")
                if fail:
                    raise ValueError("history failed")
        except ValueError:
            assert fail
        assert not chat.updatesEnabled()
        parent.setUpdatesEnabled(True)
        assert chat.updatesEnabled()
        assert chat.viewport().updatesEnabled()
        assert all(row.updatesEnabled() for row in chat.messages)
    finally:
        parent.close()
        parent.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()


def test_streaming_still_follows_bottom_but_preserves_reader_position(transcript):
    chat = transcript
    with chat.restore_batch():
        _history(chat)
    bar = chat.verticalScrollBar()
    chat.append_text("\n\n新的流式内容。" * 30)
    QTest.qWait(25)
    assert chat.follow_bottom
    assert bar.value() == bar.maximum()
    bar.setValue(bar.maximum()//2)
    reading_position = bar.value()
    assert not chat.follow_bottom
    chat.append_text("\n\n继续回复。" * 30)
    QTest.qWait(25)
    assert not chat.follow_bottom
    assert bar.value() == reading_position
    assert not chat._scroll_timer.isActive()


def test_delayed_prepend_keeps_selected_turn_at_navigation_inset(transcript, qapp):
    """The first loaded turn gains a row gap when an older page arrives."""
    chat = transcript
    with chat.restore_batch():
        _history(chat, turns=5)
    selected = chat.messages[0]
    chat.scroll_to_message(selected)
    qapp.processEvents()  # Finish the posted jump before the older page arrives.
    assert chat._pending_scroll_message is None
    prefix = ChatTranscript()
    try:
        prefix.apply_appearance(Preferences())
        with prefix.restore_batch():
            _history(prefix, turns=2)
        chat.prepend_history(prefix)
        qapp.processEvents()
        assert abs(selected.mapTo(chat.viewport(), QPoint()).y() - 10) <= 2
        assert not chat.follow_bottom
    finally:
        prefix.close()
        prefix.deleteLater()


@pytest.mark.parametrize("source_width", [150, 1100])
def test_prepended_history_reflows_at_the_reading_width(transcript, qapp, source_width):
    chat = transcript
    with chat.restore_batch():
        _history(chat)
    bar = chat.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    anchor = chat.messages[8]
    before = anchor.mapTo(chat.viewport(), QPoint()).y()
    prefix = ChatTranscript()
    prefix.apply_appearance(Preferences())
    stamp = datetime(2026, 10, 20, 19, 5).timestamp()
    try:
        with prefix.restore_batch():
            user = prefix.start_message("user", "玉林明天的天气怎么样", historical=True,
                                        created_at=stamp, history_index=0)
            answer = prefix.start_message("assistant", "历史回复应按当前阅读栏宽度换行。" * 30,
                                          historical=True, created_at=stamp)
            answer.stream.finish()
        # A hidden staging page can retain an earlier viewport geometry.
        for message in prefix.messages:
            message.set_width(source_width)
        chat.prepend_history(prefix)
        QTest.qWait(30)
        assert not chat.follow_bottom
        assert abs(anchor.mapTo(chat.viewport(), QPoint()).y() - before) <= 1
        assert chat.messages[:2] == [user, answer]
        assert not prefix.messages
        assert user.clock == "10月20日 19:05"
        for width, size in [(680, 16), (420, 24), (900, 20), (680, 16)]:
            chat.resize(width, 420)
            chat.apply_appearance(replace(Preferences(), chat_font_size=size))
            QTest.qWait(20)
            for message in (user, answer):
                assert message._available_width == chat.viewport().width()
                assert message.body.horizontalScrollBar().maximum() == 0
                assert message.body.verticalScrollBar().maximum() == 0
                height = math.ceil(message.body.document().size().height())
                assert 0 <= message.body.height() - height <= 4
                content = message.user_bubble or message.body
                gap = (message.footer_slot.mapTo(message.column, QPoint()).y()
                       - content.mapTo(message.column, QPoint()).y() - content.height())
                assert 0 <= gap <= 6
                assert message.time_label.width() >= message.time_label.sizeHint().width()
            assert answer.column.width() == chat.viewport().width()
        assert "历史回复应按当前阅读栏宽度换行。" in answer.copy_text()
    finally:
        prefix.close()
        prefix.deleteLater()

