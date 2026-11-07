"""Source links activate their shaped text, never the blank remainder of a row."""
import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QDesktopServices, QHelpEvent, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from codepulse.desktop.chat.desktop_chat import ResultLink, search_card


@pytest.fixture(scope='module')
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def link(app, monkeypatch):
    hosts, opened = [], []
    monkeypatch.setattr(QDesktopServices, 'openUrl', lambda url: opened.append(url.toString()) or True)
    def make(title='来源标题', width=600, url='https://example.com/source'):
        host = QWidget()
        host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        layout = QVBoxLayout(host)
        card = search_card({'results': [{'title': title, 'url': url}]})
        layout.addWidget(card)
        host.resize(width, 200)
        host.show()
        for _ in range(4):
            app.processEvents()
        hosts.append(host)
        return card.findChild(ResultLink), opened
    yield make
    for host in hosts:
        host.close()
        host.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def move(widget, point):
    QApplication.sendEvent(widget, QMouseEvent(QEvent.Type.MouseMove, QPointF(point),
                          QPointF(widget.mapToGlobal(point)), Qt.MouseButton.NoButton,
                          Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))


def test_empty_row_area_has_no_hand_tooltip_or_navigation(link):
    label, opened = link()
    text = QPoint(4, label.fontMetrics().height() // 2)
    blank = QPoint(label.width() - 4, text.y())
    move(label, text)
    assert label.cursor().shape() == Qt.CursorShape.PointingHandCursor
    move(label, blank)
    assert label.cursor().shape() == Qt.CursorShape.ArrowCursor
    event = QHelpEvent(QEvent.Type.ToolTip, blank, label.mapToGlobal(blank))
    QApplication.sendEvent(label, event)
    assert not event.isAccepted()
    QTest.mouseClick(label, Qt.MouseButton.LeftButton, pos=blank)
    QTest.mouseClick(label, Qt.MouseButton.RightButton, pos=text)
    assert not opened
    QTest.mouseClick(label, Qt.MouseButton.LeftButton, pos=text)
    assert opened == ['https://example.com/source']


def test_wrapped_title_only_responds_on_each_lines_text(link):
    label, opened = link('这是需要分行展示的来源标题，介绍项目结构和开发流程。', width=220)
    layout = label._text_layout()
    assert layout.lineCount() > 1
    assert label.height() >= layout.boundingRect().height()
    last = layout.lineAt(layout.lineCount() - 1).naturalTextRect()
    assert last.right() < label.width() - 5
    text = QPoint(round(last.left() + 3), round(last.center().y()))
    blank = QPoint(label.width() - 2, text.y())
    move(label, blank)
    assert label.cursor().shape() == Qt.CursorShape.ArrowCursor
    QTest.mouseClick(label, Qt.MouseButton.LeftButton, pos=blank)
    assert not opened
    move(label, text)
    assert label.cursor().shape() == Qt.CursorShape.PointingHandCursor
    QTest.mouseClick(label, Qt.MouseButton.LeftButton, pos=text)
    assert opened == ['https://example.com/source']


def test_press_and_release_must_both_be_on_title(link):
    label, opened = link()
    text = QPoint(4, label.fontMetrics().height() // 2)
    blank = QPoint(label.width() - 4, text.y())
    for start, end in [(blank, text), (text, blank)]:
        QTest.mousePress(label, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseRelease(label, Qt.MouseButton.LeftButton, pos=end)
    assert not opened


def test_source_without_url_is_plain_text(link):
    label, opened = link(url='')
    point = QPoint(4, label.fontMetrics().height() // 2)
    move(label, point)
    assert label.cursor().shape() == Qt.CursorShape.ArrowCursor
    QTest.mouseClick(label, Qt.MouseButton.LeftButton, pos=point)
    assert not opened
