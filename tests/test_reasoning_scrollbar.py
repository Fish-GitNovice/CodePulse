"""Reasoning scrollbar appearance and native pointer interactions."""
import pytest

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QStyle

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.chat.desktop_chat import ActivityThought
from codepulse.desktop.theme.desktop_scrollbars import ReasoningScrollBar


@pytest.fixture(scope='module')
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture(params=['light', 'dark'])
def thought(request, qapp):
    original = theme.current()
    theme.set_theme(request.param)
    widget = ActivityThought()
    widget.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    widget.append('\n\n'.join(f'第 {i} 段：**检查内容**，保留全部思考记录。' for i in range(100)))
    widget.set_completed()
    widget.resize(720, 1)
    widget.show()
    widget.toggle.click()
    for _ in range(5):
        qapp.processEvents()
    yield widget
    widget.close()
    widget.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    theme.set_theme(original)


def pointer_move(bar, pos, buttons=Qt.MouseButton.NoButton):
    event = QMouseEvent(QEvent.Type.MouseMove, QPointF(pos), QPointF(bar.mapToGlobal(pos)),
                        Qt.MouseButton.NoButton, buttons, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(bar, event)


def thumb_color(bar):
    pos = bar.handle_rect().center()
    pixmap = bar.grab()
    ratio = pixmap.devicePixelRatio()
    return pixmap.toImage().pixelColor(round(pos.x() * ratio), round(pos.y() * ratio))


def test_reasoning_arrows_drag_and_wheel_use_native_scrolling(thought):
    browser = thought.browser
    bar = browser.verticalScrollBar()
    assert isinstance(bar, ReasoningScrollBar)
    assert browser.height() == thought.LIVE_HEIGHT
    assert bar.isVisible() and bar.value() == 0
    up = bar.control_rect(QStyle.SubControl.SC_ScrollBarSubLine)
    down = bar.control_rect(QStyle.SubControl.SC_ScrollBarAddLine)
    assert up.height() == down.height() == ReasoningScrollBar.ARROW_EXTENT
    assert up.bottom() < bar.handle_rect().top()
    assert down.top() > bar.handle_rect().bottom()
    bar.setValue(bar.maximum() // 2)
    before = bar.value()
    QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=down.center())
    assert bar.value() == before + bar.singleStep()
    QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=up.center())
    assert bar.value() == before
    start = bar.handle_rect().center().toPoint()
    QTest.mousePress(bar, Qt.MouseButton.LeftButton, pos=start)
    assert bar.isSliderDown()
    pointer_move(bar, start + QPoint(0, 25), Qt.MouseButton.LeftButton)
    QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, pos=start + QPoint(0, 25))
    assert not bar.isSliderDown() and bar.value() > before
    before = bar.value()
    event = QWheelEvent(QPointF(30, 30), QPointF(30, 30), QPoint(), QPoint(0, 120),
                        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                        Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(browser.viewport(), event)
    assert bar.value() < before
    assert '第 99 段' in browser.toPlainText()
    assert browser.height() == thought.LIVE_HEIGHT


def test_reasoning_thumb_darkens_on_hover_and_while_dragging(thought):
    bar = thought.browser.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    QApplication.sendEvent(bar, QEvent(QEvent.Type.Leave))
    rest = thumb_color(bar)
    center = bar.handle_rect().center().toPoint()
    pointer_move(bar, center)
    hovered = thumb_color(bar)
    assert hovered.lightness() < rest.lightness()
    QApplication.sendEvent(bar, QEvent(QEvent.Type.Leave))
    assert thumb_color(bar) == rest
    QTest.mousePress(bar, Qt.MouseButton.LeftButton, pos=center)
    QApplication.sendEvent(bar, QEvent(QEvent.Type.Leave))
    assert bar.isSliderDown() and thumb_color(bar) == hovered
    QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, pos=QPoint(-20, -20))
    assert thumb_color(bar) == rest


def test_short_reasoning_needs_no_scrollbar(thought, qapp):
    thought.browser.setPlainText('一小段思考内容。')
    for _ in range(3):
        qapp.processEvents()
    assert not thought.browser.verticalScrollBar().isVisible()
    assert thought.browser.height() < thought.LIVE_HEIGHT
