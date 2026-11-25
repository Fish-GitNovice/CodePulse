"""页签胶囊与关闭按钮：圆形胶囊、悬停才显 ×、悬停 × 出圆形底。"""
import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QEnterEvent, QHoverEvent
from PySide6.QtWidgets import QApplication, QTabBar

from codepulse.desktop.theme import desktop_theme as theme
from test_desktop_workspace import qapp, window  # noqa: F401 (fixtures)

CORNERS = ((-9, -9), (9, -9), (-9, 9), (9, 9))
INNER_RING = ((-6, 0), (6, 0), (0, -6), (0, 6))
OUTSIDE = ((0, -13), (0, 13), (-13, -12), (-13, 12))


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
def test_tab_capsule_shows_close_on_hover_with_circular_hover_fill(window, palette):
    previous = theme.current()
    theme.set_theme(palette)
    QApplication.processEvents()
    try:
        workspace = window.file_workspace
        workspace.set_open(True)
        workspace.new_tab()
        QApplication.processEvents()
        current = workspace.tabs.currentIndex()
        button = workspace.tabs.tabButton(current, QTabBar.ButtonPosition.RightSide)
        assert button is not None
        # 非悬停态不显示 ×，胶囊四角应当呈圆形（外角与页面底一致而非直角填充）。
        assert not button.isVisible()
        tab_rect = workspace.tabs.tabRect(current)
        img, ratio = _image(workspace)
        corner_px = img.pixelColor(QPoint(round((tab_rect.left() + 1) * ratio),
                                          round((tab_rect.top() + 1) * ratio)))
        mid_px = img.pixelColor(QPoint(round((tab_rect.left() + 20) * ratio),
                                       round((tab_rect.top() + 2) * ratio)))
        assert abs(_luma(corner_px) - _luma(mid_px)) > 4, '胶囊左右端应当是完整半圆，而非小圆角矩形'

        # 悬停在页签上：× 出现，此时尚未悬停在 × 上，× 四角与内环仍同胶囊底。
        tab_center = QPointF(tab_rect.center())
        QApplication.sendEvent(workspace.tabs, QHoverEvent(QEvent.Type.HoverMove, tab_center, tab_center))
        QApplication.processEvents()
        assert button.isVisible()
        assert button.property('tabCloseHover') is False
        pill = min(_sample(workspace, button, OUTSIDE), key=_luma)
        resting = _sample(workspace, button, CORNERS)
        assert _same_plate(resting, pill), ([tuple(c.getRgb()) for c in resting],
                                            tuple(pill.getRgb()))
        resting_region = _region(workspace, button)

        # 悬停到 × 本身：出现圆形底且 × 变色，但按钮外角（圆外）仍保持胶囊底色。
        QApplication.sendEvent(button, QEvent(QEvent.Type.Enter))
        QApplication.processEvents()
        assert button.property('tabCloseHover') is True
        outer_corners = _sample(workspace, button, CORNERS)
        assert _same_plate(outer_corners, pill), ([tuple(c.getRgb()) for c in outer_corners],
                                                  tuple(pill.getRgb()))
        inner_ring = _sample(workspace, button, INNER_RING)
        assert not _same_plate(inner_ring, pill, tolerance=2), '悬停 × 时应出现圆形底色'
        hovered_region = _region(workspace, button)
        assert hovered_region != resting_region

        # 离开 × 后恢复并隐藏 ×。
        QApplication.sendEvent(button, QEvent(QEvent.Type.Leave))
        QApplication.sendEvent(workspace.tabs, QEvent(QEvent.Type.HoverLeave))
        QApplication.processEvents()
        assert button.property('tabCloseHover') is False
        assert not button.isVisible()

        # 短标题页签（如「变更」）紧凑自适应宽度，不再固定撑到 144px 拖出大片空白；
        # 新建标签页「+」按钮为圆形（32×32 + 16px 圆角）。
        workspace.tabs.setTabText(current, '变更')
        QApplication.processEvents()
        assert workspace.tabs.tabRect(current).width() < workspace.tabs.tabRect(0).width()
        plus = workspace.open_button
        assert plus.width() == plus.height() == 32
        assert plus.property('circleTool') is True
        plus.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)
        QApplication.sendEvent(plus, QHoverEvent(QEvent.Type.HoverEnter, QPointF(16, 16), QPointF(16, 16)))
        plus.setDown(True)
        QApplication.processEvents()
        plus_img = plus.grab().toImage()
        assert plus_img.pixelColor(1, 1).alpha() == 0, '加号按钮四角必须是透明的整圆，不能是方圆角'
        assert plus_img.pixelColor(round(plus.width() / 2 * plus_img.devicePixelRatio()),
                                   round(4 * plus_img.devicePixelRatio())).alpha() > 0
        plus.setDown(False)
        plus.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, False)
        QApplication.sendEvent(plus, QEvent(QEvent.Type.HoverLeave))
    finally:
        theme.set_theme(previous)
        QApplication.processEvents()
