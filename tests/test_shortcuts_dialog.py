"""帮助屏（键盘快捷键速查表）在整块窗口内都能滚动。

速查表比窗口高：四个分组、二十多行，默认字号下内容约 1000px，窗口只有 500px。
列表自己的滚轮只在"指针压在视口上"时生效；指针停在搜索框（打开时初始焦点就在
那儿）、卡片留白或行尾空白时，事件落在无可滚动内容的控件上，冒泡到对话框就被
丢掉——用户看到的是"这张表滚不动"。键盘同理：焦点在搜索框里，没有任何按键能
把列表滚起来。
"""
import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication


@pytest.fixture(scope="module")
def app():
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def dialog(app):
    from codepulse.desktop.shell.desktop_shortcuts import ShortcutsDialog

    window = ShortcutsDialog()
    # 窗口比内容矮，才需要滚动。
    window.resize(window.width(), 420)
    window.show()
    window.activateWindow()
    QApplication.processEvents()
    yield window
    window.close()
    window.deleteLater()
    QApplication.processEvents()


def wheel(widget, notches=-1):
    position = QPointF(widget.rect().center())
    event = QWheelEvent(position, widget.mapToGlobal(position), QPoint(0, 0),
                        QPoint(0, 120 * notches), Qt.MouseButton.NoButton,
                        Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(widget, event)
    QApplication.processEvents()
    return event


def test_the_list_is_taller_than_the_window_so_scrolling_is_required(dialog):
    bar = dialog.scroll.verticalScrollBar()
    assert bar.maximum() > 0, "速查表内容没有超出窗口，这个用例就失去意义了"
    assert dialog.scroll.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded


def test_wheel_anywhere_in_the_window_scrolls_the_list(dialog):
    """滚轮落在卡片留白 / 对话框边距上也要滚动列表。"""
    bar = dialog.scroll.verticalScrollBar()
    before = bar.value()
    event = wheel(dialog, -1)
    assert event.isAccepted()
    assert bar.value() > before, "窗口级别的滚轮没有转给列表"
    after_down = bar.value()
    wheel(dialog, +1)
    assert bar.value() < after_down, "反向滚轮必须把列表滚回去"


def test_the_search_box_does_not_swallow_the_wheel(dialog):
    """搜索框不处理滚轮，事件得冒泡到对话框（而不是被吃掉）。

    打开速查表时指针常常正压在搜索框上（初始焦点也在那里）。Qt 会把未接受的
    滚轮事件交给父控件，所以这里断言"不接受"，再断言对话框那一层真的滚了列表。
    """
    bar = dialog.scroll.verticalScrollBar()
    before = bar.value()
    assert not wheel(dialog.search, -1).isAccepted()
    wheel(dialog, -1)
    assert bar.value() > before


def test_keyboard_can_reach_the_list_and_scroll_it(dialog):
    """Tab 把焦点交给列表，PageDown / PageUp 走 Qt 原生按键滚动。"""
    bar = dialog.scroll.verticalScrollBar()
    assert dialog.search.hasFocus()
    QTest.keyClick(dialog.search, Qt.Key.Key_Tab)
    QApplication.processEvents()
    assert dialog.scroll.hasFocus(), "搜索框之后必须有一个能用键盘滚动的落点"
    before = bar.value()
    QTest.keyClick(dialog.scroll, Qt.Key.Key_PageDown)
    QApplication.processEvents()
    assert bar.value() > before
    QTest.keyClick(dialog.scroll, Qt.Key.Key_PageUp)
    QApplication.processEvents()
    assert bar.value() == before


def test_filtering_resets_the_list_to_the_top(dialog):
    bar = dialog.scroll.verticalScrollBar()
    bar.setValue(bar.maximum())
    dialog.search.setText("Ctrl")
    QApplication.processEvents()
    assert bar.value() == 0
    assert any(section.isVisible() for section in dialog.sections)
    dialog.search.clear()
    QApplication.processEvents()
    assert all(section.isVisible() for section in dialog.sections)
