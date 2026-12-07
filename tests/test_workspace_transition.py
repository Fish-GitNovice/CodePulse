"""Observe painted frames while the real workspace changes conversation width."""
import pytest
from PySide6.QtCore import QObject, QEvent, QPoint
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest

from test_desktop_redesign import app, window, settle  # noqa: F401
from test_desktop_redesign import settle


def seed(window):
    window.resize(1600, 960)
    window._set_chat_mode(True)
    transcript = window.transcript
    with transcript.restore_batch():
        for index in range(18):
            window._start_message('user', f'第 {index} 轮：请检查项目中的边界情况。')
            window._start_message('assistant', ('已检查相关模块，保留原有功能与操作逻辑，并补齐边界情况。' * 5
                                               + '\n\n' + '这是一段需要随窗口宽度重新换行的说明。' * 5))
    settle(window)
    QTest.qWait(80)
    transcript._scroll_bottom()
    assert transcript.follow_bottom
    return transcript


class PaintTrace(QObject):
    def __init__(self, transcript):
        super().__init__(transcript)
        self.transcript = transcript
        self.frames = []
        transcript.viewport().installEventFilter(self)
        transcript.messages[-1].body.viewport().installEventFilter(self)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Paint:
            t = self.transcript
            bar = t.verticalScrollBar()
            self.frames.append((t.viewport().width(), bar.value(), bar.maximum(), t.follow_bottom,
                                t.content.height(), t.rows.minimumSize().height()))
        return False


@pytest.mark.parametrize('mode', ['light', 'dark'])
@pytest.mark.parametrize('width', [940, 1600])
def test_first_painted_frames_are_already_reflowed_and_at_bottom(window, mode, width):
    window.apply_theme(mode)
    transcript = seed(window)
    window.resize(width, 960)
    settle(window)
    trace = PaintTrace(transcript)
    identities = tuple(transcript.messages)
    preferred = window.workspace_splitter.preferred_width
    for opened in (True, False, True, False):
        trace.frames.clear()
        window.file_workspace.toggle_button.click()
        assert window.file_workspace.requested_open == opened
        immediate = (window.stage.width(), transcript.viewport().width(), transcript.content.height(),
                     transcript.rows.minimumSize().height(), transcript.verticalScrollBar().value(),
                     transcript.verticalScrollBar().maximum())
        for _ in range(6):
            QApplication.processEvents()
            QTest.qWait(5)
        assert trace.frames
        bad = [frame for frame in trace.frames if frame[2]-frame[1] > 2 or not frame[3]
               or abs(frame[4]-max(transcript.viewport().height(), frame[5])) > 2]
        assert not bad, f'Immediate={immediate}; painted (width, scroll, max, follow, height, hint): {trace.frames}'
        assert tuple(transcript.messages) == identities
        assert window.workspace_splitter.preferred_width == preferred


def test_reader_keeps_the_same_text_when_panel_reflows(window):
    transcript = seed(window)
    message = transcript.messages[18]
    browser = message.body
    bar = transcript.verticalScrollBar()
    bar.setValue(browser.mapTo(transcript.content, QPoint()).y()+5)
    settle(window)
    before = browser.mapTo(transcript.viewport(), QPoint()).y()
    assert not transcript.follow_bottom
    for opened in (True, False):
        window.file_workspace.set_open(opened)
        settle(window)
        assert not transcript.follow_bottom
        assert abs(browser.mapTo(transcript.viewport(), QPoint()).y()-before) <= 2


def test_reflow_preserves_the_visible_line_inside_a_long_reply(window):
    transcript = seed(window)
    browser = transcript.messages[19].body
    bar = transcript.verticalScrollBar()
    intra_offset = min(65, max(20, browser.viewport().height() // 2))
    bar.setValue(browser.viewport().mapTo(transcript.content, QPoint()).y() + intra_offset)
    settle(window)
    origin = browser.viewport().mapTo(transcript.viewport(), QPoint()).y()
    cursor = browser.cursorForPosition(QPoint(0, -origin))
    position = cursor.position()
    offset = origin + browser.cursorRect(cursor).y()
    for opened in (True, False, True):
        window.file_workspace.set_open(opened)
        settle(window)
        cursor = QTextCursor(browser.document())
        cursor.setPosition(position)
        actual = browser.viewport().mapTo(transcript.viewport(), QPoint()).y()+browser.cursorRect(cursor).y()
        assert abs(actual-offset) <= 2
        assert not transcript.follow_bottom


def test_opening_panel_keeps_stream_state_and_wrapped_draft(window):
    transcript = seed(window)
    window.input.setPlainText('尚未发送的多行草稿。' * 35 + '\n第二行。')
    draft = window.input.toPlainText()
    transcript.set_busy(True)
    reply = window._start_message('assistant', '正在逐步输出的正文，**标记尚未闭合')
    reply.stream.flush()
    settle(window)
    state = reply.stream.state
    source = reply._md_text
    for opened in (True, False, True):
        window.file_workspace.set_open(opened)
        settle(window)
        assert reply.stream.state is state
        assert reply._md_text == source
        assert reply._generating
        assert window.input.toPlainText() == draft
        assert transcript.follow_bottom
        assert transcript.verticalScrollBar().value() == transcript.verticalScrollBar().maximum()
    reply.append('**，继续输出。')
    reply.stream.flush()
    transcript.set_busy(False)
    assert '继续输出' in reply.copy_text()
