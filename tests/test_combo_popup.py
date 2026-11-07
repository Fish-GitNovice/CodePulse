"""Custom choice menus keep native combo selection and dismissal behavior."""
import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QComboBox, QVBoxLayout, QWidget

from codepulse.desktop.theme.desktop_ui import AnimatedComboBox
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
    assert choice.currentData() == 'bypassPermissions'
    assert window.preferences.permission_mode == 'bypassPermissions'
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

    * 两次点击都投给**承载设置的顶层窗口**——弹层抓着鼠标时 Qt 会把这次按下改投到弹层窗口，
      于是走"收起 + 重放"那条真实路径（实测顺序：按下→hide→release→重放按下）；
    * 两次点击之间要**等弹层的 grab 建立**。紧接着点，按下还落在主窗口上，走的是
      `PopupToggle` 那条路，掩盖掉重放问题。
    """
    window._open_settings_now()
    app.processEvents()
    dialog = window._settings_dialog
    choice = dialog.findChild(QComboBox, 'settingsPermission')
    assert choice is not None and choice.isVisible()
    host = choice.window()

    def click_trigger():
        point = choice.mapTo(host, choice.rect().center())
        QTest.mouseClick(host.windowHandle(), Qt.MouseButton.LeftButton, pos=point)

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


# ── 可编辑下拉：搜索式定位 ─────────────────────────────────
#
# 模型 ID 列表动辄上百条（百炼 `/v1/models` 就有 178 个），用户记不住完整名字。
# 原生 `QCompleter` 是前缀匹配，等于"必须从头输入"——所以弹层改成子串过滤。

MODELS = ['MiniMax/MiniMax-M3', 'qwen3.6-flash', 'qwen3.7-flash', 'qwen3.7-max']


@pytest.fixture
def searchable(app):
    root = QWidget()
    layout = QVBoxLayout(root)
    choice = AnimatedComboBox()
    choice.setEditable(True)
    choice.setCompleter(None)   # 与编辑器一致：搜索交给弹层
    choice.addItems(MODELS)
    layout.addWidget(choice)
    root.show()
    app.processEvents()
    yield choice
    choice.hidePopup()
    root.close()
    root.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def listed(popup):
    """弹层当前显示的行文本（过滤后的顺序）。"""
    model, root = popup.view.model(), popup.view.rootIndex()
    return [model.index(row, 0, root).data() for row in range(model.rowCount(root))]


def open_search(combo, app):
    combo.showPopup()
    app.processEvents()
    return combo._choice_popup


def test_typing_filters_by_any_substring_not_just_the_prefix(searchable, app):
    """输入 `3.7` 也要命中 `qwen3.7-flash`——前缀匹配做不到这件事。"""
    searchable.setCurrentIndex(1)
    popup = open_search(searchable, app)
    QTest.keyClicks(searchable.lineEdit(), '3.7')
    app.processEvents()
    assert listed(popup) == ['qwen3.7-flash', 'qwen3.7-max']
    QTest.keyClick(searchable.lineEdit(), Qt.Key.Key_Escape)


def test_typing_a_middle_fragment_narrows_the_list(searchable, app):
    popup = open_search(searchable, app)
    QTest.keyClicks(searchable.lineEdit(), 'flash')
    app.processEvents()
    assert listed(popup) == ['qwen3.6-flash', 'qwen3.7-flash']
    QTest.keyClick(searchable.lineEdit(), Qt.Key.Key_Escape)


def test_space_separated_words_must_all_match(searchable, app):
    popup = open_search(searchable, app)
    QTest.keyClicks(searchable.lineEdit(), 'qwen max')
    app.processEvents()
    assert listed(popup) == ['qwen3.7-max']
    QTest.keyClick(searchable.lineEdit(), Qt.Key.Key_Escape)


def test_enter_commits_the_highlighted_match(searchable, app):
    searchable.setCurrentIndex(1)
    open_search(searchable, app)
    QTest.keyClicks(searchable.lineEdit(), '3.7')
    app.processEvents()
    QTest.keyClick(searchable.lineEdit(), Qt.Key.Key_Return)
    assert searchable.currentText() == 'qwen3.7-flash'
    assert searchable.currentIndex() == 2
    assert searchable._choice_popup is None


def test_clicking_a_filtered_row_selects_the_source_model(searchable, app):
    """过滤后行号变了，落定必须映射回源模型，否则会选到隔壁那个。"""
    popup = open_search(searchable, app)
    # 注意别用 `max`：它是 `MiniMax` 的子串，会同时命中两条。
    QTest.keyClicks(searchable.lineEdit(), 'qwen3.7-m')
    app.processEvents()
    assert listed(popup) == ['qwen3.7-max']
    target = popup.view.visualRect(popup.view.model().index(0, 0)).center()
    QTest.mouseClick(popup.view.viewport(), Qt.MouseButton.LeftButton, pos=target)
    assert searchable.currentText() == 'qwen3.7-max'
    assert searchable.currentIndex() == 3


def test_escape_restores_the_previous_model(searchable, app):
    """半截搜索词不能被当成模型 ID 留下来。"""
    searchable.setCurrentIndex(2)
    open_search(searchable, app)
    QTest.keyClicks(searchable.lineEdit(), 'max')
    app.processEvents()
    QTest.keyClick(searchable.lineEdit(), Qt.Key.Key_Escape)
    assert searchable.currentText() == 'qwen3.7-flash'
    assert searchable.currentIndex() == 2


def test_arrow_keys_walk_the_filtered_rows(searchable, app):
    popup = open_search(searchable, app)
    QTest.keyClicks(searchable.lineEdit(), 'qwen')
    app.processEvents()
    assert popup.view.currentIndex().row() == 0
    QTest.keyClick(searchable.lineEdit(), Qt.Key.Key_Down)
    assert popup.view.currentIndex().row() == 1
    QTest.keyClick(searchable.lineEdit(), Qt.Key.Key_Up)
    assert popup.view.currentIndex().row() == 0
    QTest.keyClick(searchable.lineEdit(), Qt.Key.Key_Escape)


def test_a_pending_query_narrows_the_list_as_soon_as_it_opens(searchable, app):
    """用户实际的操作顺序：先在框里打 `qwen`，再点开列表。"""
    searchable.setCurrentIndex(0)
    searchable.setEditText('qwen')
    popup = open_search(searchable, app)
    assert listed(popup) == ['qwen3.6-flash', 'qwen3.7-flash', 'qwen3.7-max']
    QTest.keyClick(searchable.lineEdit(), Qt.Key.Key_Escape)


def test_a_committed_model_name_still_shows_every_choice(searchable, app):
    """字段里就是当前模型名时不能过滤，否则"换个模型"没得选。"""
    searchable.setCurrentIndex(1)
    popup = open_search(searchable, app)
    assert listed(popup) == MODELS
    QTest.keyClick(searchable.lineEdit(), Qt.Key.Key_Escape)


def test_no_match_shows_a_hint_instead_of_an_empty_card(searchable, app):
    popup = open_search(searchable, app)
    QTest.keyClicks(searchable.lineEdit(), 'zzz')
    app.processEvents()
    assert listed(popup) == []
    assert popup._empty.isVisible()
    assert popup.view.isHidden()
    QTest.keyClick(searchable.lineEdit(), Qt.Key.Key_Escape)


CATALOGUE = [
    'cmaas-qwen3.8-flash', 'deepseek-r1-distill-qwen-1.5b', 'qwen-1.8b-chat',
    'qwen-14b-chat', 'qwen-72b-chat', 'qwen-7b-chat', 'qwen3.8-flash', 'qwen3.10-flash',
    'other-model',
]


@pytest.fixture
def catalogue(searchable):
    searchable.setProperty('modelCatalogue', True)
    searchable.clear()
    searchable.addItems(CATALOGUE)
    searchable.setEditText('qwen')
    return searchable


def test_model_catalogue_ranks_direct_matches_and_versions_without_mutating_source(catalogue, app):
    popup = open_search(catalogue, app)
    assert listed(popup) == [
        'qwen3.10-flash', 'qwen3.8-flash', 'qwen-72b-chat', 'qwen-14b-chat',
        'qwen-7b-chat', 'qwen-1.8b-chat', 'cmaas-qwen3.8-flash', 'deepseek-r1-distill-qwen-1.5b',
    ]
    assert [catalogue.itemText(i) for i in range(catalogue.count())] == CATALOGUE
    assert popup.view.currentIndex().row() == 0
    assert popup._summary.text() == '找到 8 个模型'
    assert popup._summary.isVisible()
    assert not catalogue.lineEdit().hasSelectedText()


def test_model_catalogue_enter_commits_the_ranked_source_and_fires_once(catalogue, app):
    activated = []
    catalogue.activated.connect(activated.append)
    open_search(catalogue, app)
    QTest.keyClick(catalogue.lineEdit(), Qt.Key.Key_Return)
    assert catalogue.currentText() == 'qwen3.10-flash'
    assert catalogue.currentIndex() == 7
    assert activated == [7]
    assert catalogue._choice_popup is None


def test_model_catalogue_query_changes_relevance_without_losing_caret(catalogue, app):
    popup = open_search(catalogue, app)
    QTest.keyClicks(catalogue.lineEdit(), ' flash')
    app.processEvents()
    assert catalogue.currentText() == 'qwen flash'
    assert listed(popup) == ['qwen3.10-flash', 'qwen3.8-flash', 'cmaas-qwen3.8-flash']
    assert popup._summary.text() == '找到 3 个模型'
    catalogue.lineEdit().selectAll()
    QTest.keyClicks(catalogue.lineEdit(), 'cmaas')
    assert listed(popup) == ['cmaas-qwen3.8-flash']
    QTest.keyClick(catalogue.lineEdit(), Qt.Key.Key_Return)
    assert catalogue.currentIndex() == 0
    assert catalogue.currentText() == CATALOGUE[0]


def test_model_catalogue_initial_empty_filter_shows_empty_state(catalogue, app):
    catalogue.setEditText('missing-model')
    popup = open_search(catalogue, app)
    assert listed(popup) == []
    assert popup._empty.isVisible() and popup.view.isHidden()
    assert popup._summary.text() == '找到 0 个模型'
    assert catalogue.screen().availableGeometry().contains(popup.geometry())


def test_model_catalogue_keyboard_pages_through_large_list(catalogue, app):
    catalogue.clear()
    catalogue.addItems([f'qwen3.{i}-flash' for i in range(1500)])
    catalogue.setEditText('qwen')
    popup = open_search(catalogue, app)
    assert popup.view.model().rowCount() == 1500
    assert popup.view.uniformItemSizes()
    assert popup.view.currentIndex().row() == 0
    QTest.keyClick(catalogue.lineEdit(), Qt.Key.Key_PageDown)
    assert popup.view.currentIndex().row() >= 5
    assert popup.view.viewport().rect().contains(popup.view.visualRect(popup.view.currentIndex()))
    QTest.keyClick(catalogue.lineEdit(), Qt.Key.Key_PageUp)
    assert popup.view.currentIndex().row() == 0
    assert catalogue.screen().availableGeometry().contains(popup.geometry())
