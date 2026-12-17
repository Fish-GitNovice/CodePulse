"""Continuous typing must not repeatedly resize the visible composer."""
from __future__ import annotations

import pytest
from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtGui import QFont, QImage, QInputMethodEvent, QTextCursor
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


def test_growing_paste_never_paints_the_editor_outside_its_card(window, qapp):
    """粘一大段时，画出来的第一帧就必须是最终几何。

    重排若是延后一拍，Qt 会先画一帧"285px 的输入框塞在 110px 的卡片里"——
    文字溢出卡片、工具条被压掉——下一拍才跳到位。用户看到的正是那一下闪烁。
    不变量：任何一帧里输入框都不能比它所在的卡片高。
    """
    window._set_chat_mode(True)
    box = window.input
    box.setPlainText("")
    settle()
    card_height = window.composer.height()
    assert card_height == window.compose_group.height()

    frames = []

    class Watch(QObject):
        def eventFilter(self, obj, event):
            if event.type() == QEvent.Type.Paint and obj is window.stage:
                frames.append((box.height(), window.composer.height()))
            return False

    watch = Watch()
    qapp.installEventFilter(watch)
    try:
        box.setFocus()
        box.insertPlainText("\n".join(f"第 {i} 行内容，七十个字符左右的一段话。" for i in range(1, 16)))
        qapp.processEvents()
        QTest.qWait(40)
        qapp.processEvents()
    finally:
        qapp.removeEventFilter(watch)

    assert frames, "粘贴期间舞台一帧都没画"
    assert all(editor <= card for editor, card in frames), frames
    assert frames[-1][0] == box.height() > box.BASE_HEIGHT

    # 反方向同样要同一拍：换成一行短文本，卡片不能在"还很矮的一行字"下面
    # 多留一帧空位。
    frames.clear()
    qapp.installEventFilter(watch)
    try:
        box.selectAll()
        box.insertPlainText("一行短文本")
        qapp.processEvents()
        QTest.qWait(40)
        qapp.processEvents()
    finally:
        qapp.removeEventFilter(watch)
    assert frames
    assert frames[-1][0] == box.height() == box.BASE_HEIGHT, frames
    assert all(card == card_height for _editor, card in frames), frames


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


def _placeholder_ink_center(box) -> float:
    """占位文字在输入框坐标里的墨迹中线——离屏渲染后扫像素，不套公式。"""
    viewport = box.viewport()
    image = QImage(viewport.size(), QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.white)
    box._caret_on = False          # 只量文字，别把光标条算进墨迹
    viewport.render(image)
    box._caret_on = True
    rows = [y for y in range(image.height())
            if any(image.pixelColor(x, y).lightness() < 240 for x in range(image.width()))]
    assert rows, "占位文字没画出来"
    # 行号是像素下标，墨迹占的是 [首, 尾+1)，中线按这个取才和光标条的连续坐标对得上。
    return box.viewport().geometry().top() + (rows[0] + rows[-1] + 1) / 2


def test_single_line_caret_sits_centered_in_the_input(editor):
    """空输入时内容与光标条都要落在输入框垂直中线（用户反馈「光标条不在中间」）。

    2026-12-07 追加：用户对着截图要求「光标条和文字中心对着中心」——只把整块
    内容压到中线还不够，原生光标画的是整行行盒，比 CJK 字形高出一截、看着顶在
    上沿。所以这里量的是真画出来的像素：光标条中线要压在占位文字墨迹的中线上。
    """
    _, box = editor
    box.setPlaceholderText("有什么我可以帮你的吗？")
    box.setFocus()
    settle()

    # 单行内容不再顶在上沿：视口上边距必须把首行压下去。
    assert box.viewport().geometry().top() > 0
    assert box.verticalScrollBar().maximum() == 0

    rect = box._caret_rect()
    assert rect is not None
    # 高度沿用所在行盒，多行时不与相邻行交叠。
    assert rect.height() == box.cursorRect().height()
    # 中线是量控件自己画出来的像素得到的，不是拿字体度量推的（两者会差一两像素）。
    assert box._ink_center is not None

    caret_center = box.viewport().geometry().top() + rect.top() + rect.height() / 2
    # 光标条中线压在占位文字墨迹的中线上（±1px 是像素取整的余量）。
    assert abs(caret_center - _placeholder_ink_center(box)) <= 1.0
    # 整块内容仍然落在输入框中线附近。留 3px 余量：`_sync_content_inset` 居中的是
    # 「文档边距 + 行盒」这一整块，而 CJK 字形的墨迹落在行盒偏下的位置，所以墨迹
    # 中线会比行盒中线低一两像素——光标条跟的是墨迹，不是行盒。
    assert abs(caret_center - box.height() / 2) <= 3


def test_ime_cursor_rectangle_tracks_editor_instead_of_window_origin(window, qapp):
    """输入法查询的光标矩形必须非空且映射到输入框内，避免系统候选框跑到窗口左上角。"""
    from PySide6.QtGui import QGuiApplication

    window._set_chat_mode(False)
    box = window.input
    box.setPlainText("")
    box.setFocus()
    settle()

    im = QGuiApplication.inputMethod()
    expected = box.viewport().mapTo(window, box.cursorRect().topLeft())
    cursor_rect = im.cursorRectangle()
    assert not cursor_rect.isEmpty()
    assert cursor_rect.width() >= 1.0 and cursor_rect.height() > 0.0
    assert abs(cursor_rect.left() - expected.x()) <= 1.0
    assert abs(cursor_rect.top() - expected.y()) <= 1.0

    QApplication.sendEvent(box, QInputMethodEvent("s'f'd'f's", []))
    settle()
    preedit_expected = box.viewport().mapTo(window, box.cursorRect().topLeft())
    preedit_rect = im.cursorRectangle()
    assert not preedit_rect.isEmpty()
    assert abs(preedit_rect.left() - preedit_expected.x()) <= 1.0
    assert abs(preedit_rect.top() - preedit_expected.y()) <= 1.0
    assert preedit_rect.left() > cursor_rect.left()


def test_caret_stays_locked_to_native_blink_after_double_click_and_keys(editor):
    """单击、双击或按键不能让自绘光标与 Qt 原生光标错相（否则灭半拍会露出 1px 原生细线）。"""
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QGuiApplication, QMouseEvent

    _, box = editor
    box.setPlaceholderText("有什么我可以帮你的吗？")
    box.setFocus()
    settle()

    vp = box.viewport()
    pos = QPointF(vp.width() / 2.0, vp.height() / 2.0)

    def send_double_click():
        gpos = vp.mapToGlobal(pos)
        for etype, buttons in (
            (QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton),
            (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton),
            (QEvent.Type.MouseButtonDblClick, Qt.MouseButton.LeftButton),
            (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton),
        ):
            QApplication.sendEvent(
                vp,
                QMouseEvent(etype, pos, gpos, Qt.MouseButton.LeftButton, buttons, Qt.KeyboardModifier.NoModifier),
            )
        QApplication.processEvents()

    # 亮半拍中途双击并按键：两者仍须严格同相。
    QTest.qWait(150)
    send_double_click()
    QTest.keyClick(box, Qt.Key.Key_Left)
    QApplication.processEvents()

    hints = QGuiApplication.styleHints()
    flash_ms = hints.cursorFlashTime() if hints is not None else 0
    seen_states = set()
    clicked_during_off = False
    deadline_steps = max(8, (flash_ms + 300) // 40) if flash_ms > 0 else 4
    for _ in range(deadline_steps):
        native_on = box.getPaintContext().cursorPosition >= 0
        assert box._caret_should_show() is native_on
        seen_states.add(native_on)
        if not native_on and not clicked_during_off:
            # 灭半拍双击也不能把自绘光标单独拨亮。
            send_double_click()
            assert box._caret_should_show() is (box.getPaintContext().cursorPosition >= 0)
            clicked_during_off = True
        QTest.qWait(40)
        QApplication.processEvents()

    if flash_ms > 0:
        assert seen_states == {True, False}
        assert clicked_during_off

