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
        # 悬停出现 × 时也仍保留首字（「变」）可见并渐隐尾端，不会整段消失只剩两个图标。
        workspace.tabs.setTabText(current, '变更')
        QApplication.processEvents()
        changes_rect = workspace.tabs.tabRect(current)
        assert changes_rect.width() < workspace.tabs.tabRect(0).width()
        changes_center = QPointF(changes_rect.center())
        QApplication.sendEvent(workspace.tabs, QHoverEvent(QEvent.Type.HoverMove, changes_center, changes_center))
        QApplication.processEvents()
        hover_img, hover_ratio = _image(workspace)
        pill_bg = hover_img.pixelColor(QPoint(round((changes_rect.left() + 4) * hover_ratio),
                                              round((changes_rect.top() + 3) * hover_ratio)))
        # Sample the title region (x = left + 27 .. left + 39) between the icon and the close button.
        ink_pixels = sum(
            1
            for x in range(round((changes_rect.left() + 27) * hover_ratio),
                           round((changes_rect.left() + 39) * hover_ratio))
            for y in range(round((changes_rect.top() + 7) * hover_ratio),
                           round((changes_rect.bottom() - 7) * hover_ratio))
            if abs(_luma(hover_img.pixelColor(QPoint(x, y))) - _luma(pill_bg)) > 25
        )
        assert ink_pixels >= 12, '悬停短标题页签时至少应保留首字可见'
        QApplication.sendEvent(workspace.tabs, QHoverEvent(QEvent.Type.HoverLeave, QPointF(), QPointF()))
        QApplication.processEvents()
        for btn in (workspace.open_button, workspace.expand_button, workspace.close_panel):
            assert btn.property('circleTool') is True
            cx, cy = btn.width() / 2.0, btn.height() / 2.0
            btn.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)
            QApplication.sendEvent(btn, QHoverEvent(QEvent.Type.HoverEnter, QPointF(cx, cy), QPointF(cx, cy)))
            btn.setDown(True)
            QApplication.processEvents()
            btn_img = btn.grab().toImage()
            assert btn_img.pixelColor(1, 1).alpha() == 0, f'{btn.objectName()} 四角必须是透明的整圆，不能是方圆角'
            assert btn_img.pixelColor(round(cx * btn_img.devicePixelRatio()),
                                      round(4 * btn_img.devicePixelRatio())).alpha() > 0
            btn.setDown(False)
            btn.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, False)
            QApplication.sendEvent(btn, QEvent(QEvent.Type.HoverLeave))
        workspace.show_turn_changes([('demo.py', 1, 0, '--- /dev/null\n+++ b/demo.py\n@@ -0,0 +1 @@\n+x = 1\n')], title='变更')
        QApplication.processEvents()
        for flt in (workspace.change_filter_button, workspace.change_refresh_button):
            assert flt.property('circleTool') is True
            assert flt.isVisible() and flt.isEnabled()
            cx, cy = flt.width() / 2.0, flt.height() / 2.0
            flt.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)
            QApplication.sendEvent(flt, QHoverEvent(QEvent.Type.HoverEnter, QPointF(cx, cy), QPointF(cx, cy)))
            flt.setDown(True)
            QApplication.processEvents()
            flt_img = flt.grab().toImage()
            assert flt_img.pixelColor(1, 1).alpha() == 0, '26px 工具按钮四角也必须是透明的整圆'
            assert flt_img.pixelColor(round(cx * flt_img.devicePixelRatio()),
                                      round(4 * flt_img.devicePixelRatio())).alpha() > 0
            flt.setDown(False)
            flt.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, False)
            QApplication.sendEvent(flt, QEvent(QEvent.Type.HoverLeave))
    finally:
        theme.set_theme(previous)
        QApplication.processEvents()


def test_tab_strip_scrolls_without_squishing_tabs_or_overlapping_close(window):
    """窄栏或页签过多时保持各页签完整可读宽度并横向滚动，显示 ⋮ 列表且 × 永不压住图标。"""
    from PySide6.QtGui import QWheelEvent

    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.tabs.setTabText(0, '文件')
    for title in ('shot_migrate_test.py', '新标签页', 'monkey-eating-banana.png'):
        workspace.new_tab()
        workspace.tabs.setTabText(workspace.tabs.currentIndex(), title)
    QApplication.processEvents()

    # 宽栏：所有页签不溢出、不显示 ⋮、每张页签保持自然宽度。
    workspace.setFixedWidth(700)
    QApplication.processEvents()
    assert not workspace.tabs_overflow_button.isVisible()
    assert workspace.tab_strip._scroll_x == 0
    natural_widths = [workspace.tabs.tabRect(i).width() for i in range(workspace.tabs.count())]
    assert all(w >= 64 for w in natural_widths)

    # 收窄至溢出：页签宽度保持不变（不压缩、不截断「文件」/「新标签页」、× 不压图标），
    # 激活页签始终留在视口内，左侧滚动并显出 ⋮ 入口。
    workspace.setFixedWidth(380)
    QApplication.processEvents()
    assert [workspace.tabs.tabRect(i).width() for i in range(workspace.tabs.count())] == natural_widths
    assert workspace.tabs_overflow_button.isVisible()
    assert workspace.tab_strip._scroll_x > 0
    active_rect = workspace.tabs.tabRect(workspace.tabs.currentIndex())
    visible_right = workspace.tab_strip._scroll_x + workspace.tab_strip.width()
    assert active_rect.right() + 1 <= visible_right + 1

    # 滚轮横向滚动可把左侧页签滚回视野，且悬停短页签「文件」时 × 位于图标右侧无重叠。
    before_scroll = workspace.tab_strip._scroll_x
    wheel = QWheelEvent(
        QPointF(workspace.tab_strip.rect().center()),
        QPointF(workspace.tab_strip.mapToGlobal(workspace.tab_strip.rect().center())),
        QPoint(0, 0), QPoint(0, 240),
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase, False,
    )
    QApplication.sendEvent(workspace.tab_strip, wheel)
    QApplication.processEvents()
    assert workspace.tab_strip._scroll_x < before_scroll

    workspace._select_tab_from_menu(0)
    QApplication.processEvents()
    assert workspace.tabs.currentIndex() == 0
    assert workspace.tab_strip._scroll_x == 0
    tab0_rect = workspace.tabs.tabRect(0)
    close0 = workspace.tabs.tabButton(0, QTabBar.ButtonPosition.RightSide)
    assert close0 is not None
    assert close0.x() >= tab0_rect.left() + 24, '关闭按钮绝不能与左侧图标重叠'

    # 拉宽恢复：滚回原点并隐藏 ⋮。
    workspace.setFixedWidth(700)
    QApplication.processEvents()
    assert workspace.tab_strip._scroll_x == 0
    assert not workspace.tabs_overflow_button.isVisible()
    workspace.setMinimumWidth(0)
    workspace.setMaximumWidth(16777215)
