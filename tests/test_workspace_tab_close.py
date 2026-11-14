"""页签关闭按钮的底色：静止、悬停、按下都不许出现那块方块。

用户口径（2026-11-14 18:12）：× 上不要底色。悬停只让 × 自己变色（灰 → 正文色），
不铺圆角块 —— 之前那块 rgba(0,0,0,.30) 已经被否掉两次，别再改回去。
"""
import pytest
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication, QTabBar

from codepulse.desktop.theme import desktop_theme as theme
from test_desktop_workspace import qapp, window  # noqa: F401 (fixtures)

CORNERS = ((-7, -7), (7, -7), (-7, 7), (7, 7))
OUTSIDE = ((-22, 0), (-22, -8), (-22, 8), (-26, 0))


def _luma(color: QColor) -> float:
    return (color.red() * 299 + color.green() * 587 + color.blue() * 114) / 1000


def _image(workspace):
    pixmap = workspace.tabs.grab()
    return pixmap.toImage(), pixmap.devicePixelRatio()


def _sample(workspace, button, offsets):
    image, ratio = _image(workspace)
    center = button.mapTo(workspace.tabs, button.rect().center())
    return [image.pixelColor(QPoint(round((center.x() + dx) * ratio),
                                    round((center.y() + dy) * ratio)))
            for dx, dy in offsets]


def _region(workspace, button):
    """按钮矩形内的所有像素，用来判断「整块底有没有变」。"""
    image, ratio = _image(workspace)
    top_left = button.mapTo(workspace.tabs, QPoint(0, 0))
    return [image.pixelColor(QPoint(round((top_left.x() + x) * ratio),
                                    round((top_left.y() + y) * ratio)))
            for x in range(button.width()) for y in range(button.height())]


def _same_plate(colors, pill, tolerance=4):
    return all(abs(_luma(color) - _luma(pill)) <= tolerance for color in colors)


@pytest.mark.parametrize("palette", [theme.DARK, theme.LIGHT])
def test_tab_close_button_never_draws_a_block(window, palette):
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

        # 静止态：按钮四角与页签胶囊同底。原生按钮底 / focus 底都会在这里露馅。
        pill = min(_sample(workspace, button, OUTSIDE), key=_luma)
        resting = _sample(workspace, button, CORNERS)
        assert _same_plate(resting, pill), ([tuple(c.getRgb()) for c in resting],
                                            tuple(pill.getRgb()))
        resting_region = _region(workspace, button)

        # 悬停态：只换 × 的颜色，绝不铺那块更深的圆角块。
        QApplication.sendEvent(button, QEvent(QEvent.Type.Enter))
        QApplication.processEvents()
        assert button.property('tabCloseHover') is True
        hovered = _sample(workspace, button, CORNERS)
        assert _same_plate(hovered, pill), ([tuple(c.getRgb()) for c in hovered],
                                            tuple(pill.getRgb()))
        hovered_region = _region(workspace, button)
        assert hovered_region != resting_region, '悬停时 × 本身要变色（灰 → 正文色）'

        # 按下时也不许出现一块选中色（setDown 走的是样式表 :pressed 那条状态，
        # 真发一个裸 MouseButtonPress 事件会因为不是 QMouseEvent 直接崩）。
        button.setDown(True)
        QApplication.processEvents()
        pressed = _sample(workspace, button, CORNERS)
        assert _same_plate(pressed, pill), ([tuple(c.getRgb()) for c in pressed],
                                            tuple(pill.getRgb()))
        button.setDown(False)
        QApplication.processEvents()

        # 指针离开后回到静止态。
        QApplication.sendEvent(button, QEvent(QEvent.Type.Leave))
        QApplication.processEvents()
        assert button.property('tabCloseHover') is False
        after = _sample(workspace, button, CORNERS)
        assert _same_plate(after, pill), ([tuple(c.getRgb()) for c in after],
                                          tuple(pill.getRgb()))
    finally:
        theme.set_theme(previous)
        QApplication.processEvents()
