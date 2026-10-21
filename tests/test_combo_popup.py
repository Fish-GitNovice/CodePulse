"""Custom choice menus keep native combo selection and dismissal behavior."""
import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QComboBox, QVBoxLayout, QWidget

from codepulse.desktop_ui import AnimatedComboBox
from test_desktop_redesign import app, window  # noqa: F401


def send(widget, kind):
    """直接投递一次左键事件（不转事件循环，用来复现 Qt 的同步重放与双击合成）。"""
    position = widget.rect().center()
    buttons = (Qt.MouseButton.NoButton if kind == QEvent.Type.MouseButtonRelease
               else Qt.MouseButton.LeftButton)
    QApplication.sendEvent(widget, QMouseEvent(
        kind, position, widget.mapToGlobal(position),
        Qt.MouseButton.LeftButton, buttons, Qt.KeyboardModifier.NoModifier))


def press(widget):
    send(widget, QEvent.Type.MouseButtonPress)


def release(widget):
    send(widget, QEvent.Type.MouseButtonRelease)


def click(widget):
    press(widget)
    release(widget)


@pytest.fixture
def combo(app):
    root = QWidget()
    layout = QVBoxLayout(root)
    choice = AnimatedComboBox()
    choice.addItems(['请求批准', '允许编辑', '完全访问'])
    layout.addWidget(choice)
    root.show()
    app.processEvents()
    yield choice
    choice.hidePopup()
    root.close()
    root.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_click_applies_permission_and_reopens_on_saved_choice(window, app):
    window._open_settings_now()
    choice = window._settings_dialog.findChild(QComboBox, 'settingsPermission')
    choice.setCurrentIndex(0)
    activated = []
    choice.activated.connect(activated.append)
    choice.showPopup()
    app.processEvents()
    popup = choice._choice_popup
    target = popup.view.visualRect(popup.view.model().index(1, 0)).center()
    QTest.mouseClick(popup.view.viewport(), Qt.MouseButton.LeftButton, pos=target)
    assert choice._choice_popup is None
    assert choice.currentData() == 'acceptEdits'
    assert window.preferences.permission_mode == 'acceptEdits'
    assert activated == [1]
    choice.showPopup()
    app.processEvents()
    assert choice._choice_popup.view.currentIndex().row() == 1
    choice.hidePopup()


def test_settings_permission_combo_closes_when_clicked_again(window, app):
    """The remaining settings dropdown uses the same popup dismissal contract."""
    window._open_settings_now()
    choice = window._settings_dialog.findChild(QComboBox, 'settingsPermission')
    choice.showPopup()
    app.processEvents()
    assert choice._choice_popup is not None
    double_click(choice)
    assert choice._choice_popup is None


def test_keyboard_skips_disabled_rows_and_escape_does_not_commit(combo, app):
    combo.model().item(1).setEnabled(False)
    activated = []
    combo.activated.connect(activated.append)
    combo.showPopup()
    app.processEvents()
    view = combo._choice_popup.view
    QTest.keyClick(view, Qt.Key.Key_Down)
    assert view.currentIndex().row() == 2
    QTest.keyClick(view, Qt.Key.Key_Escape)
    assert combo.currentIndex() == 0
    assert activated == []
    assert combo._choice_popup is None
    combo.showPopup()
    app.processEvents()
    QTest.keyClick(combo._choice_popup.view, Qt.Key.Key_End)
    QTest.keyClick(combo._choice_popup.view, Qt.Key.Key_Return)
    assert combo.currentIndex() == 2
    assert activated == [2]


def double_click(widget):
    """第二下的真实形态：连点两下时系统只发 MouseButtonDblClick（没有普通 press）。"""
    send(widget, QEvent.Type.MouseButtonDblClick)
    send(widget, QEvent.Type.MouseButtonRelease)


def test_double_click_on_the_combo_closes_the_list(combo, app):
    """用户的实际节奏：点开 → 马上再点同一处。

    系统把第二下算作双击，只投递 `MouseButtonDblClick`；漏掉它的话，
    `QWidget::mouseDoubleClickEvent` 默认转调 `mousePressEvent`，弹层刚收起
    又被打开——看上去就是"点了没反应"。
    """
    combo.showPopup()
    app.processEvents()
    double_click(combo)
    assert combo._choice_popup is None
    QTest.qWait(30)
    click(combo)
    assert combo._choice_popup is not None


def test_second_click_on_the_combo_closes_the_list(combo, app):
    """点回下拉框本身要收起列表。

    用户实测报的就是这里：点开「浅色 / 深色」后，再点同一个位置毫无反应，
    只能去点别处才能收起。原因是 `showPopup` 里"已有弹层就 return"的守卫
    只挡重复打开、自己不会收起，而按下又没有落到弹层窗口上。
    """
    combo.showPopup()
    app.processEvents()
    assert combo._choice_popup is not None
    click(combo)
    assert combo._choice_popup is None
    # 第三下仍然能重新打开：作废标记只活一轮事件循环。
    QTest.qWait(30)
    click(combo)
    assert combo._choice_popup is not None


def test_press_on_the_trigger_arms_no_mouse_replay(combo, app):
    """按下落在触发器上时，弹层要设 `WA_NoMouseReplay`——这才是"再点一次能收起"的机制。

    Qt 收起弹层后会把这次按下**重放**给触发器，而触发器的打开逻辑（`showPopup`）
    正好挂在那次按下上：不掐掉重放，弹层刚收起又立刻打开，用户看到的就是"点了
    没反应"。开关必须在按下被处理时就设好——重放与否是紧跟着这次按下决定的。
    """
    combo.showPopup()
    app.processEvents()
    popup = combo._choice_popup
    assert not popup.testAttribute(Qt.WidgetAttribute.WA_NoMouseReplay)
    over_trigger = popup.mapFromGlobal(combo.mapToGlobal(combo.rect().center()))
    QApplication.sendEvent(popup, QMouseEvent(
        QEvent.Type.MouseButtonPress, over_trigger, combo.mapToGlobal(combo.rect().center()),
        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    assert popup.testAttribute(Qt.WidgetAttribute.WA_NoMouseReplay)


def test_press_elsewhere_keeps_mouse_replay(combo, app):
    """点在别处不设开关：点其它控件时，那一下仍应被重放过去（否则要点两次）。"""
    combo.showPopup()
    app.processEvents()
    popup = combo._choice_popup
    over_row = popup.view.viewport().mapTo(
        popup, popup.view.visualRect(popup.view.model().index(1, 0)).center())
    QApplication.sendEvent(popup, QMouseEvent(
        QEvent.Type.MouseButtonPress, over_row, popup.view.viewport().mapToGlobal(
            popup.view.visualRect(popup.view.model().index(1, 0)).center()),
        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    assert not popup.testAttribute(Qt.WidgetAttribute.WA_NoMouseReplay)


def test_long_editable_menu_scrolls_to_choice_and_stays_on_screen(combo, app):
    combo.setEditable(True)
    combo.clear()
    combo.addItems([f'model-{index}' for index in range(40)])
    combo.setCurrentIndex(39)
    combo.window().move(combo.screen().availableGeometry().bottomRight() - combo.window().rect().bottomRight())
    combo.showPopup()
    app.processEvents()
    popup = combo._choice_popup
    assert combo.screen().availableGeometry().contains(popup.geometry())
    assert popup.view.verticalScrollBar().maximum() > 0
    assert popup.view.viewport().rect().contains(popup.view.visualRect(popup.view.currentIndex()))
    QTest.keyClick(popup.view, Qt.Key.Key_Home)
    QTest.keyClick(popup.view, Qt.Key.Key_Return)
    assert combo.currentText() == 'model-0'
    combo.setEditText('custom-model')
    assert combo.currentText() == 'custom-model'


def test_settings_permission_combo_closes_on_second_click_through_the_window(window, app):
    """用户报的那条路，走**真实输入路由**（QWindowSystemInterface，和系统点击同一条）。

    两个细节缺一不可，否则用例会永远绿着、测不出问题：

    * 两次点击都投给**主窗口**——弹层抓着鼠标时 Qt 会把这次按下改投到弹层窗口，
      于是走"收起 + 重放"那条真实路径（实测顺序：按下→hide→release→重放按下）；
    * 两次点击之间要**等弹层的 grab 建立**。紧接着点，按下还落在主窗口上，走的是
      `PopupToggle` 那条路，掩盖掉重放问题。
    """
    window._open_settings_now()
    app.processEvents()
    dialog = window._settings_dialog
    choice = dialog.findChild(QComboBox, 'settingsPermission')
    assert choice is not None and choice.isVisibleTo(window)

    def click_trigger():
        point = choice.mapTo(window, choice.rect().center())
        QTest.mouseClick(window.windowHandle(), Qt.MouseButton.LeftButton, pos=point)

    click_trigger()
    app.processEvents()
    assert choice._choice_popup is not None

    QTest.qWait(600)
    click_trigger()
    app.processEvents()
    assert choice._choice_popup is None
    assert QApplication.activePopupWidget() is None

    # 再点一次仍然能打开：开关只掐掉"点触发器"那一下的重放。
    QTest.qWait(600)
    click_trigger()
    app.processEvents()
    assert choice._choice_popup is not None
    choice.hidePopup()
