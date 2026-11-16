"""输入框左键拖选：选区生成、边界、框外自动滚动与高亮可见性。

QPlainTextEdit 原生就有"按下-拖动-释放"的连续选区，但要防两类回归：
1. 选区高亮不可见（曾用 `@selected` 当选区底，深色档与输入卡 #2c2c2e 只差
   1 个灰阶——用户看到的是"拖了没反应"）；
2. `PromptEdit` 补的"拖到框外自动滚动"（Qt 只给 QTextEdit 实现）不能破坏
   原生的单击定位、双击选词、右键复制和"点外面清选区"。
"""
from __future__ import annotations

import pytest
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QContextMenuEvent, QCursor, QImage, QPainter, QRegion, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.desktop.chat.desktop_chat import TextContextPopup
from codepulse.desktop.theme import desktop_theme as theme
from test_desktop_glass import qapp, wait_until, window  # noqa: F401


def settle():
    QTest.qWait(30)
    QApplication.processEvents()


def drag_select(box, start, end, steps=8, release=True):
    """模拟按住左键从 start 拖到 end（视口坐标，允许越界）。"""
    viewport = box.viewport()
    QTest.mousePress(viewport, Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.NoModifier, start)
    for step in range(1, steps + 1):
        point = QPoint(start.x() + round((end.x() - start.x()) * step / steps),
                       start.y() + round((end.y() - start.y()) * step / steps))
        QTest.mouseMove(viewport, point)
        QApplication.processEvents()
    if release:
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton,
                           Qt.KeyboardModifier.NoModifier, end)
    settle()


def point_at(box, position):
    cursor = QTextCursor(box.document())
    cursor.setPosition(position)
    return box.cursorRect(cursor).center()


def test_drag_across_lines_selects_and_survives_release(window):
    box = window.input
    box.setPlainText("第一行文字 abcdefg\n第二行文字 hijklmn")
    settle()
    # 拖过第二行的右缘：选区应连续覆盖两行并夹到文档末尾。
    end_row = point_at(box, len(box.toPlainText()) - 1).y()
    drag_select(box, point_at(box, 0),
                QPoint(box.viewport().width() + 60, end_row))
    assert (box.textCursor().selectedText().replace("\u2029", "\n")
            == "第一行文字 abcdefg\n第二行文字 hijklmn")
    # 释放后选区保持：右键复制、Ctrl+C 都要能用它。
    assert box.textCursor().hasSelection()
    assert box._drag_anchor is None and not box._drag_timer.isActive()


def test_drag_past_right_edge_clamps_to_line_end(window):
    box = window.input
    box.setPlainText("第一行文字 abcdefg\n第二行文字 hijklmn")
    settle()
    row = point_at(box, 0).y()
    drag_select(box, point_at(box, 0), QPoint(box.viewport().width() + 60, row))
    assert box.textCursor().selectedText() == "第一行文字 abcdefg"


def test_drag_beyond_top_reaches_document_start(window):
    box = window.input
    box.setPlainText("\n".join(f"第{i}行内容 abcdefghij" for i in range(3)))
    settle()
    mid = point_at(box, len(box.toPlainText()) // 2)
    drag_select(box, mid, QPoint(mid.x(), -40))
    assert box.textCursor().selectionStart() == 0


def test_drag_beyond_bottom_reaches_document_end(window):
    box = window.input
    box.setPlainText("\n".join(f"第{i}行内容 abcdefghij" for i in range(3)))
    settle()
    row = point_at(box, 0).y()
    drag_select(box, point_at(box, 0),
                QPoint(point_at(box, 0).x(), box.viewport().height() + 60))
    assert box.textCursor().selectionEnd() == len(box.toPlainText())


def test_drag_beyond_bottom_autoscrolls_an_overflowing_draft(window):
    box = window.input
    box.setPlainText("\n".join(f"第 {i} 行，内容足够长会自动换行 wrap wrap wrap" for i in range(30)))
    settle()
    bar = box.verticalScrollBar()
    start = point_at(box, 0)
    viewport = box.viewport()
    # 指针按在框外右下角：横向要夹到行尾，选区才能一路够到文档末尾。
    corner = QPoint(viewport.rect().width() + 30, viewport.rect().height() + 30)
    previous_cursor = QCursor.pos()
    QTest.mousePress(viewport, Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.NoModifier, start)
    try:
        if QApplication.instance().platformName() in {"offscreen", "minimal"}:
            # 离屏平台 QTest.mouseMove 不动真实光标，而控件几何变化补发的合成
            # 移动报告的恰恰是真实光标位置——不把它摆到框外角落，拖动期间
            # 补发事件会把拖点拉回 (10,10)，自动滚动就被"拖回框内"打断。
            QCursor.setPos(viewport.mapToGlobal(corner))
        QTest.mouseMove(viewport, corner)
        QApplication.processEvents()
        assert wait_until(lambda: bar.value() > 0, timeout=2.0)
        # 按住不放：拍子要持续推进，滚到头并够到最后一个字符。
        assert wait_until(lambda: bar.value() == bar.maximum() and bar.maximum() > 0,
                          timeout=6.0)
        assert wait_until(lambda: box.textCursor().selectionEnd() == len(box.toPlainText()),
                          timeout=2.0)
    finally:
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton,
                           Qt.KeyboardModifier.NoModifier, corner)
        QCursor.setPos(previous_cursor)
    settle()
    assert box.textCursor().selectedText().replace("\u2029", "\n").startswith("第 0 行")
    assert not box._drag_timer.isActive()


def test_double_click_still_selects_a_word_and_a_fresh_drag_extends(window):
    """双击选词的原生路径不能被拖选逻辑破坏。

    注意：按在已有选区**里面**再拖是 Qt 的"点击选区"语义（释放时收拢光标，
    纯 QPlainTextEdit 同样如此），扩展选区要从选区外重新按下拖动。
    """
    box = window.input
    box.setPlainText("开头一个词组 middle 尾部文字")
    settle()
    word_start = box.toPlainText().index("middle")
    QTest.mouseDClick(box.viewport(), Qt.MouseButton.LeftButton,
                      Qt.KeyboardModifier.NoModifier, point_at(box, word_start + 2))
    QApplication.processEvents()
    assert box.textCursor().selectedText() == "middle"
    # 双击之后再从选区外的"尾部"重新按下拖到行尾：普通拖选照常工作。
    tail = box.toPlainText().index("尾部")
    end_row = point_at(box, len(box.toPlainText()) - 1).y()
    drag_select(box, point_at(box, tail),
                QPoint(box.viewport().width() + 60, end_row))
    cursor = box.textCursor()
    assert cursor.selectionStart() == tail
    assert cursor.selectionEnd() == len(box.toPlainText())


def test_right_click_inside_selection_keeps_it_and_copy_takes_the_selection(window):
    box = window.input
    box.setPlainText("选中这一段 文本内容 复制用")
    settle()
    begin = box.toPlainText().index("文本内容")
    drag_select(box, point_at(box, begin), point_at(box, begin + 4))
    selected = box.textCursor().selectedText()
    assert selected
    position = point_at(box, begin + 2)
    QApplication.sendEvent(box.viewport(), QContextMenuEvent(
        QContextMenuEvent.Reason.Mouse, position, box.viewport().mapToGlobal(position)))
    menu = QApplication.activePopupWidget()
    assert isinstance(menu, TextContextPopup)
    copy_row = next(row for row in menu.rows if row.title == "复制")
    assert copy_row.isEnabled()
    copy_row.click()
    assert QApplication.clipboard().text() == selected
    # 弹层关掉之后选区仍在，接着按 Ctrl+C 复制的还是同一段。
    assert box.textCursor().selectedText() == selected
    QApplication.clipboard().setText("")
    QTest.keyClick(box, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    QApplication.processEvents()
    assert QApplication.clipboard().text() == selected


def test_clicking_outside_still_clears_the_selection(window):
    box = window.input
    box.setPlainText("拖出来的选区要能被点外面的左键清掉")
    settle()
    drag_select(box, point_at(box, 0), point_at(box, 6))
    assert box.textCursor().hasSelection()
    QTest.mousePress(window.stage, Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.NoModifier, QPoint(10, 10))
    QTest.mouseRelease(window.stage, Qt.MouseButton.LeftButton,
                       Qt.KeyboardModifier.NoModifier, QPoint(10, 10))
    settle()
    assert not box.textCursor().hasSelection()
    assert not box.hasFocus()


def render_viewport(widget):
    image = QImage(widget.size(), QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)
    with QPainter(image) as painter:
        widget.render(painter, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
    return image


@pytest.mark.parametrize("mode", [theme.LIGHT, theme.DARK])
def test_selection_highlight_is_visible_on_the_composer_card(window, mode):
    """选区底必须明显区别于输入卡底色，且真被画出来（不依赖玻璃合成）。"""
    window.apply_theme(mode)
    settle()
    box = window.input
    box.setPlainText("高亮必须看得见")
    settle()
    box.selectAll()
    settle()
    expected = theme.token_color("text_selection")
    card = theme.token_color("sheet")
    # 设计口径：选区与卡面的灰阶差要大到一眼能看出边界。
    assert abs(expected.lightness() - card.lightness()) >= 20
    image = render_viewport(box.viewport())
    inside = point_at(box, 1).y()
    hits = sum(1 for x in range(image.width())
               if image.pixelColor(x, inside).name() == expected.name())
    assert hits > 10  # 选区带里整行都应是这个颜色，不是零星几个像素
