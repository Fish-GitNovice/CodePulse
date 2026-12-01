"""面上选中态保持中性，文字选区是实心蓝（浏览器式，底色 + 白字）。

`selected` / `session_selected` 这些"面上的选中态"不许带蓝；
`text_selection` 则是用户点名的蓝色高亮，两者不能互相顶替。
"""
import pytest

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QImage, QPainter, QPalette, QRegion
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QLineEdit, QListWidget,
    QPlainTextEdit, QTabBar, QVBoxLayout, QWidget,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.shell.desktop_aether import NavigationButton, ProjectRow, ThemePreview
from codepulse.desktop.settings.desktop_settings_style import ROOT_PROPERTY
from codepulse.desktop.settings.desktop_settings_widgets import SettingsSwitch
from codepulse.glass.controls import MenuRow


@pytest.fixture(scope='module')
def qapp():
    application = QApplication.instance() or QApplication([])
    application.setStyle('Fusion')
    application.setQuitOnLastWindowClosed(False)
    return application


@pytest.fixture(autouse=True)
def restore_theme(qapp):
    previous = theme.current()
    yield
    theme.set_theme(previous)


def render(widget):
    image = QImage(widget.size(), QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    with QPainter(image) as painter:
        widget.render(painter, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
    return image


def assert_no_blue_selection(image):
    """面上的选中态不许带蓝。

    文字选区是实心蓝（`text_selection`），那是另一回事——这个断言只量列表行、
    开关、勾选这类"面上的选中态"，别把带选区的文本框塞进来。
    """
    for y in range(image.height()):
        for x in range(image.width()):
            color = image.pixelColor(x, y)
            assert not (color.alpha() > 200 and color.blue() - color.red() > 25
                        and color.blue() - color.green() > 8), (x, y, color.name())


def test_selected_transcript_is_blue_with_white_text(qapp):
    """整段选中的正文：底色是实心蓝，字翻白（2026-11-30 用户给的参考图）。

    光改 palette 不够——正文是 `QTextBrowser` 里的富文本，选区底和选区字色都得
    真的落到那一帧上：底色必须是 `text_selection` 本身（不是某档中性灰），蓝底
    上也不许再出现墨色字。
    """
    from PySide6.QtGui import QColor, QTextCursor

    from codepulse.desktop.chat.desktop_chat import ChatMessage

    theme.set_theme(theme.LIGHT)
    row = ChatMessage('assistant', '')
    row.append('里写的是 `context_window: 300000`；\n\n阈值是按比例算出来的，不是固定的。')
    row.stream.finish()
    row.resize(560, 160)
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        row.show()
        qapp.processEvents()
        cursor = QTextCursor(row.body.document())
        cursor.select(QTextCursor.SelectionType.Document)
        row.body.setTextCursor(cursor)
        qapp.processEvents()

        image = QImage(row.body.viewport().size(), QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(QColor(theme.token('canvas')))
        with QPainter(image) as painter:
            row.body.viewport().render(painter, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)

        highlight = theme.token_color('text_selection')
        bands: dict[int, list[int]] = {}
        dark_inside = 0
        for y in range(image.height()):
            for x in range(image.width()):
                color = image.pixelColor(x, y)
                if color == highlight:
                    bands.setdefault(y, []).append(x)
        assert sum(len(xs) for xs in bands.values()) > 1500, '正文没有被选区照亮'
        for y, xs in bands.items():
            for x in range(min(xs), max(xs) + 1):
                color = image.pixelColor(x, y)
                if color.red() * 0.2126 + color.green() * 0.7152 + color.blue() * 0.0722 < 60:
                    dark_inside += 1
        assert dark_inside == 0, '蓝底上还有墨色字，选中后读不清'
    finally:
        row.close()


def test_selected_list_keeps_ink_markers(qapp):
    """整段选中列表：项目符号要留在正文底色上画成墨色。

    Qt 的 `drawListItem` 在块命中选区时会把 marker 也刷成"选区底 + 选区字色"
    （小蓝块上的一枚白点），整段拖选后圆点就看不见了。正文补画过一遍之后，
    符号列里既不许有选区蓝，也必须还有墨色像素。
    """
    from PySide6.QtGui import QColor, QTextCursor

    from codepulse.desktop.chat.desktop_chat import ChatMessage

    theme.set_theme(theme.LIGHT)
    row = ChatMessage('assistant', '')
    row.append('- 第一项：护栏与断言都补齐了\n- 第二项：离屏截图两套主题都看过')
    row.stream.finish()
    row.resize(520, 140)
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        row.show()
        qapp.processEvents()
        cursor = QTextCursor(row.body.document())
        cursor.select(QTextCursor.SelectionType.Document)
        row.body.setTextCursor(cursor)
        qapp.processEvents()

        body = row.body
        image = QImage(body.viewport().size(), QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(QColor(theme.token('canvas')))
        with QPainter(image) as painter:
            body.viewport().render(painter, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)

        # 第二块起才会被 Qt 刷成"选区底 + 白点"（首块的 marker 沿用正文墨色笔），
        # 所以护栏盯最后一块。
        block = body.document().begin()
        while block.next().isValid():
            block = block.next()
        top = int(block.layout().position().y())
        bottom = top + int(block.layout().lineAt(0).height()) + 4
        tinted = ink = 0
        for y in range(top, bottom):
            for x in range(0, 28):
                color = image.pixelColor(x, y)
                # 符号列里本该只有正文底色和一枚墨点：任何偏蓝的像素都是
                # Qt 那圈"选区底 + 白点"的残留。
                if color.blue() - color.red() > 8 and color.blue() > 140:
                    tinted += 1
                elif color.red() < 140 and color.green() < 140 and color.blue() < 140:
                    ink += 1
        assert tinted == 0, '项目符号上还留着选区块'
        assert ink >= 3, '项目符号被选区吃掉，符号列里没有墨色了'
    finally:
        row.close()


@pytest.mark.parametrize('mode', [theme.LIGHT, theme.DARK])
@pytest.mark.parametrize('compact', [False, True])
def test_checked_navigation_matches_space_background(qapp, mode, compact):
    theme.set_theme(mode)
    space = ProjectRow('默认工作区', 0)
    button = NavigationButton('设置', 'settings', compact=compact)
    try:
        space.resize(300, space.height())
        space.underMouse = lambda: True
        button.resize(300, button.height())
        button.setCheckable(True)
        button.underMouse = lambda: False
        button.setChecked(True)
        qapp.processEvents()
        space_image, button_image = render(space), render(button)
        expected = space_image.pixelColor(200, space.height() // 2)
        # 侧栏的选中面是它自己那一档（`session_selected`），比通用的 `selected`
        # 深一级——侧栏底色本身已经是 #f2f2f2，用通用档会淡到看不见。
        assert expected == theme.token_color('session_selected')
        assert button_image.pixelColor(200, button.height() // 2) == expected
        assert_no_blue_selection(button_image)
    finally:
        button.close()
        space.close()


@pytest.mark.parametrize('mode', [theme.LIGHT, theme.DARK])
def test_checked_menu_mark_stays_neutral(qapp, mode):
    theme.set_theme(mode)
    button = MenuRow('选项')
    try:
        button.resize(220, 32)
        button.setCheckable(True)
        button.setChecked(True)
        assert_no_blue_selection(render(button))
    finally:
        button.close()


@pytest.mark.parametrize('mode', [theme.LIGHT, theme.DARK])
def test_selected_theme_preview_has_neutral_border_icon_and_check(qapp, mode):
    theme.set_theme(mode)
    tile = ThemePreview('浅色', theme.LIGHT)
    try:
        tile.resize(140, tile.height())
        tile.setChecked(True)
        assert_no_blue_selection(render(tile))
    finally:
        tile.close()


@pytest.mark.parametrize('initial', [theme.LIGHT, theme.DARK])
def test_cached_settings_selection_survives_theme_round_trip(qapp, initial):
    root = QWidget()
    root.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    root.setProperty(ROOT_PROPERTY, True)
    layout = QVBoxLayout(root)
    listing = QListWidget()
    listing.setObjectName('settingsCategories')
    listing.addItems(['常规', '显示'])
    listing.setCurrentRow(0)
    listing.setFixedHeight(100)
    tabs = QTabBar()
    tabs.setObjectName('appearanceTabs')
    tabs.addTab('浅色')
    tabs.addTab('深色')
    switch = SettingsSwitch()
    switch.setChecked(True)
    checkbox = QCheckBox('启用')
    checkbox.setChecked(True)
    for widget in (listing, tabs, switch, checkbox):
        layout.addWidget(widget)
    root.resize(340, 240)
    try:
        root.show()
        for mode in (initial, theme.DARK if initial == theme.LIGHT else theme.LIGHT, initial):
            theme.set_theme(mode)
            theme.refresh_widgets(root)
            qapp.processEvents()
            for widget in (listing, tabs, switch, checkbox):
                assert_no_blue_selection(render(widget))
    finally:
        root.close()


@pytest.mark.parametrize('initial', [theme.LIGHT, theme.DARK])
def test_native_selection_covers_existing_and_new_controls(qapp, initial):
    root = QWidget()
    fields = [QLineEdit(root), QPlainTextEdit(root), QListWidget(root), QComboBox(root)]
    try:
        for mode in (initial, theme.DARK if initial == theme.LIGHT else theme.LIGHT, initial):
            theme.set_theme(mode)
            qapp.processEvents()
            fresh = QLineEdit(root)
            for widget in (*fields, fresh):
                for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive,
                              QPalette.ColorGroup.Disabled):
                    palette = widget.palette()
                    # 文字选区走 `text_selection`：`selected` 是"面上的选中态"，
                    # 深色档与输入卡 #2c2c2e 只差 1 个灰阶，拿它画选区等于没画。
                    # 底色是实心蓝，字必须跟着 `text_selection_ink` 翻白。
                    assert palette.color(group, QPalette.ColorRole.Highlight) == theme.token_color('text_selection')
                    assert palette.color(group, QPalette.ColorRole.HighlightedText) == theme.token_color('text_selection_ink')
            fresh.deleteLater()
    finally:
        root.close()
