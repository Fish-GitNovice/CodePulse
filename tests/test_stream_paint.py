"""Pixel regressions for white strokes visible only during incremental output."""
import time

import pytest

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QTextCursor, QTextFormat
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.chat.desktop_chat import ChatMessage


@pytest.fixture(scope='module')
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture(params=[theme.LIGHT, theme.DARK])
def row(app, request):
    original = theme.current()
    theme.set_theme(request.param)
    host = QWidget()
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    host.setStyleSheet('background:#18476c;')
    layout = QVBoxLayout(host)
    message = ChatMessage('assistant', '', created_at=1)
    layout.addWidget(message)
    layout.addStretch()
    host.resize(700, 500)
    host.show()
    message.set_width(640)
    message.set_generating(True)
    app.processEvents()
    yield message
    host.close()
    host.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()
    theme.set_theme(original)


def test_streaming_newline_has_no_painted_caret(row, app):
    row.append('正文仍在逐段显示。\n')
    row.stream.flush()
    app.processEvents()
    row.body.setFocus()
    cursor = QTextCursor(row.body.document())
    cursor.movePosition(QTextCursor.MoveOperation.End)
    assert cursor.block().text() == ''
    rect = row.body.cursorRect(cursor)
    for _ in range(2):
        image = row.body.viewport().grab().toImage()
        scale = image.devicePixelRatio()
        blank = image.copy(round(max(0, rect.left()-2)*scale), round(rect.top()*scale),
                           round(6*scale), round(rect.height()*scale))
        background = image.pixelColor(image.width()-4, round((rect.top()+2)*scale))
        assert all(blank.pixelColor(x, y) == background
                   for y in range(blank.height()) for x in range(blank.width()))
        QTest.qWait(550)


def test_markdown_separator_has_no_full_width_stroke_and_keeps_later_text(row, app):
    for part in ('第一段。\n\n', '---\n\n', '第二段仍正常出现。'):
        row.append(part)
        row.stream.flush()
        app.processEvents()
        document = row.body.document()
        block = document.firstBlock()
        while block.isValid():
            assert not block.blockFormat().hasProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth)
            block = block.next()
        image = row.body.viewport().grab().toImage()
        # Short text stays at the left; a native <hr> would paint thicker chrome here,
        # while the custom major divider draws at most a single 1px hairline in divider ink.
        x = image.width()-10
        background = image.pixelColor(x, 0)
        divider_color = theme.token_color('divider')
        non_bg = [image.pixelColor(x, y) for y in range(image.height()) if image.pixelColor(x, y) != background]
        assert len(non_bg) <= 1 and all(color == divider_color for color in non_bg)
    row.set_generating(False)
    QTest.qWait(300)
    assert '第一段。' in row.body.toPlainText()
    assert '第二段仍正常出现。' in row.body.toPlainText()
    assert row.body.isVisible()


def test_real_frame_timer_reveals_both_parts_and_keeps_completed_answer(row):
    first = ('第一批内容正在逐段显示。\n\n'*12).rstrip()
    second = ('第二批内容也应完整保留。\n\n'*12).rstrip()
    row.append(first)
    deadline = time.monotonic()+2
    while not row.body.toPlainText() and time.monotonic() < deadline:
        QTest.qWait(2)
    initial_length = len(row.body.toPlainText())
    assert 0 < initial_length < len(first)
    row.append('\n\n'+second)
    row.set_generating(False)  # Finish arrives while the reveal still has a backlog.
    lengths = {initial_length}
    deadline = time.monotonic()+3
    while (row.stream.pending() or row.stream.timer.isActive()) and time.monotonic() < deadline:
        lengths.add(len(row.body.toPlainText()))
        QTest.qWait(5)
    assert not row.stream.pending()
    assert len(lengths) > 2
    expected = (first+'\n\n'+second).replace('\n\n', '\n')
    assert row.body.toPlainText() == expected
    QTest.qWait(600)
    assert row.body.toPlainText() == expected and row.body.isVisible()
    block = row.body.document().firstBlock()
    while block.isValid():
        assert block.layout().lineCount() > 0
        block = block.next()
