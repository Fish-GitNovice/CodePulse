"""页签关闭按钮的底色：静止与页签同底，悬停才落一块更深的圆角块。

用户口径（2026-11-14）：关闭页签的 × 不许常驻一块底色，平时跟页签一个色，
鼠标压上去才「由浅色变成深色」。
"""
import pytest
from PySide6.QtCore import QEvent, QPoint
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication, QTabBar

from codepulse.desktop.theme import desktop_theme as theme
from test_desktop_workspace import qapp, window  # noqa: F401 (fixtures)

CORNERS = ((-7, -7), (7, -7), (-7, 7), (7, 7))
OUTSIDE = ((-22, 0), (-22, -8), (-22, 8), (-26, 0))


def _luma(color: QColor) -> float:
    return (color.red() * 299 + color.green() * 587 + color.blue() * 114) / 1000


def _sample(workspace, button, offsets):
    pixmap = workspace.tabs.grab()
    image = pixmap.toImage()
    ratio = pixmap.devicePixelRatio()
    center = button.mapTo(workspace.tabs, button.rect().center())
    return [image.pixelColor(QPoint(round((center.x() + dx) * ratio),
                                    round((center.y() + dy) * ratio)))
            for dx, dy in offsets]


@pytest.mark.parametrize("palette", [theme.DARK, theme.LIGHT])
def test_tab_close_button_has_no_block_until_hovered(window, palette):
    previous = theme.current()
    theme.set_theme(palette)
    QApplication.processEvents()
    try:
        workspace = window.file_workspace
        workspace.set_open(True)
        workspace.new_tab()
        QApplication.processEvents()
        button = workspace.tabs.tabButton(workspace.tabs.currentIndex(),
                                          QTabBar.ButtonPosition.RightSide)
        assert button is not None and not button.isHidden()
        assert button.property('tabCloseHover') is False

        # 静止态：按钮四角与页签胶囊同底。之前这里压着一块 native 按钮底 /
        # focus 底，看上去就是那个多余的 × 号方块。
        resting = _sample(workspace, button, CORNERS)
        pill = min(_sample(workspace, button, OUTSIDE), key=_luma)
        assert all(abs(_luma(color) - _luma(pill)) <= 4 for color in resting), (
            [tuple(c.getRgb()) for c in resting], tuple(pill.getRgb()))

        # 悬停态：指针压进按钮，同一块位置明显变深（不是 token 那几级的微差）。
        QApplication.sendEvent(button, QEvent(QEvent.Type.Enter))
        QApplication.processEvents()
        assert button.property('tabCloseHover') is True
        hovered = _sample(workspace, button, CORNERS)
        assert all(_luma(color) + 10 < _luma(pill) for color in hovered), (
            [tuple(c.getRgb()) for c in hovered], tuple(pill.getRgb()))

        # 指针离开后回到与页签同底。
        QApplication.sendEvent(button, QEvent(QEvent.Type.Leave))
        QApplication.processEvents()
        assert button.property('tabCloseHover') is False
        after = _sample(workspace, button, CORNERS)
        assert all(abs(_luma(color) - _luma(pill)) <= 4 for color in after), (
            [tuple(c.getRgb()) for c in after], tuple(pill.getRgb()))
    finally:
        theme.set_theme(previous)
        QApplication.processEvents()
