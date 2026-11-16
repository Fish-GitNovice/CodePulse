"""Selection stays neutral across custom paint, QSS and native controls."""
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
    for y in range(image.height()):
        for x in range(image.width()):
            color = image.pixelColor(x, y)
            assert not (color.alpha() > 200 and color.blue() - color.red() > 25
                        and color.blue() - color.green() > 8), (x, y, color.name())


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
                    assert palette.color(group, QPalette.ColorRole.Highlight) == theme.token_color('text_selection')
                    assert palette.color(group, QPalette.ColorRole.HighlightedText) == theme.token_color('ink')
            fresh.deleteLater()
    finally:
        root.close()
