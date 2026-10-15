"""Restored conversations must be at their final position before the first paint."""

import pytest
from PySide6.QtCore import QEvent, QObject
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.desktop_chat import ChatTranscript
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

