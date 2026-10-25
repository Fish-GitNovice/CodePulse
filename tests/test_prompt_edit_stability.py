"""Continuous typing must not repeatedly resize the visible composer."""
from __future__ import annotations

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QFont, QInputMethodEvent, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from codepulse.glass import PromptEdit
from test_desktop_glass import qapp, window  # noqa: F401


def settle():
    # Include deferred measurements and the host's deferred composer layout.
    QTest.qWait(30)
    QApplication.processEvents()


@pytest.fixture
def editor(qapp):
    host = QWidget()
    host.resize(640, 800)
    layout = QVBoxLayout(host)
    box = PromptEdit()
    font = QFont(box.font())
    font.setPixelSize(18)
    box.setFont(font)
    layout.addWidget(box)
    layout.addStretch(1)
    host.show()
    settle()
    yield host, box
    host.close()
    host.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_a_burst_of_insertions_publishes_one_height_change(editor):
    _, box = editor
    initial = box.height()
    changes = []
    box.heightChanged.connect(lambda: changes.append(box.height()))

    # A single UI turn can include several document changes (paste, completion,
    # or an IME commit). Intermediate sizes must never reach the visible card.
    for part in ("first\n", "second\n", "third\n", "fourth"):
        box.insertPlainText(part)
    assert changes == []
    settle()

    assert box.toPlainText() == "first\nsecond\nthird\nfourth"
    assert box.height() > initial
    assert changes == [box.height()]


@pytest.mark.parametrize("text", ["one\ntwo\nthree", "soft wrapped input " * 12])
def test_short_draft_grows_then_returns_to_its_empty_height(editor, text):
    _, box = editor
    empty_height = box.height()
    box.insertPlainText(text)
    settle()
    assert box.height() > empty_height
    assert box.verticalScrollBar().maximum() == 0

    box.selectAll()
    QTest.keyClick(box, Qt.Key.Key_Backspace)
    settle()
    assert box.toPlainText() == ""
    assert box.height() == empty_height
    assert box.minimumHeight() == box.maximumHeight() == empty_height


@pytest.mark.parametrize("paragraphs", [False, True])
def test_overflow_typing_and_ime_keep_the_real_composer_stable(window, paragraphs):
    box = window.input
    window._set_chat_mode(True)
    line = "Long input with automatic wrapping. "
    text = (line * 24 + "\n") * 20 if paragraphs else line * 200
    box.setPlainText(text)
    box.moveCursor(QTextCursor.MoveOperation.End)
    box.setFocus()
    settle()
    assert box.verticalScrollBar().maximum() > 0
    height = box.height()
    composer = window.compose_group.geometry()
    changes = []
    box.heightChanged.connect(lambda: changes.append(box.height()))

    # Flush each key separately, as a user typing slowly would. A final-height
    # assertion alone would miss repeated shrinking and regrowing per key.
    for key in "continue typing without a jump":
        QTest.keyClicks(box, key)
        QApplication.processEvents()
        assert box.height() == height

    for preedit in ("n", "ni", "nin", "ning", "ningh", "ninghao"):
        QApplication.sendEvent(box, QInputMethodEvent(preedit, []))
        QApplication.processEvents()
        assert box.height() == height
    commit = QInputMethodEvent()
    commit.setCommitString("继续输入")
    QApplication.sendEvent(box, commit)
    settle()

    assert box.toPlainText().endswith("continue typing without a jump继续输入")
    assert changes == []
    assert window.compose_group.geometry() == composer
    assert box.viewport().rect().contains(box.cursorRect().center())
    assert box.verticalScrollBar().value() > 0


def test_overflow_height_reacts_to_a_shorter_window_without_more_typing(editor):
    host, box = editor
    box.setPlainText("A long line that needs scrolling.\n" * 60)
    box.moveCursor(QTextCursor.MoveOperation.End)
    box.setFocus()
    settle()
    taller = box.height()
    host.resize(host.width(), 360)
    settle()

    assert box.height() < taller
    assert box.height() <= int(host.height() * .45)
    assert box.verticalScrollBar().maximum() > 0
    assert box.viewport().rect().contains(box.cursorRect().center())


def test_narrow_editor_does_not_bounce_when_typing_starts_the_scrollbar(editor):
    host, box = editor
    host.resize(280, host.height())
    # Start just below the twelve-line limit and type across it by naturally
    # wrapping the last paragraph. Showing a scrollbar also changes its width.
    box.setPlainText("line\n" * 10)
    box.moveCursor(QTextCursor.MoveOperation.End)
    box.setFocus()
    settle()
    assert box.verticalScrollBar().maximum() == 0
    initial = box.height()
    changes = []
    frames = []
    box.heightChanged.connect(lambda: changes.append(box.height()))

    for letter in "type across the scrollbar threshold " * 4:
        QTest.keyClicks(box, letter)
        QApplication.processEvents()
        frames.append(box.height())
    settle()

    assert box.verticalScrollBar().maximum() > 0
    assert box.height() > initial
    assert frames == sorted(frames)
    assert changes == sorted(changes)
    assert len(changes) == 1
    assert box.viewport().rect().contains(box.cursorRect().center())
