"""原生菜单必须是圆角卡片。

Qt 在 Windows 上给 `QMenu` 建的是直角方窗：样式表里的 `border-radius` 只改面板
绘制，窗口自己那层不透明的底仍会把四个角切回方形（用户 2026-11-02 截图报的项目
右键菜单）。所以断言不能停在"样式表里有 radius"，必须看**窗口自己的像素**：
`grab()` 出来的四个角必须是透明的，中间必须是实心卡片。
"""
import pytest
from PySide6.QtCore import QPoint
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_menu import MENU_PAD, MENU_SHADOW_RING, menu_style, rounded_menu


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


def corner_alphas(widget):
    image = widget.grab().toImage().convertToFormat(QImage.Format.Format_ARGB32)
    width, height = image.width(), image.height()
    return [image.pixelColor(x, y).alpha()
            for x, y in ((0, 0), (width - 1, 0), (0, height - 1), (width - 1, height - 1))], image


def popped(menu, qapp):
    menu.popup(QPoint(60, 60))
    qapp.processEvents()
    return menu


@pytest.mark.parametrize("appearance", ["light", "dark"])
def test_plain_menu_corners_are_rounded_in_both_themes(qapp, appearance):
    previous = theme.current()
    theme.set_theme(appearance, app=qapp)
    menu = rounded_menu(None)
    try:
        menu.addAction("复制")
        menu.addAction("粘贴")
        popped(menu, qapp)
        alphas, image = corner_alphas(menu)
        assert alphas == [0, 0, 0, 0], f"{appearance} 档四角没有透出来：{alphas}"
        # 卡片本体在投影环内侧：底缘再往里 1px 必须是实色卡片。
        # 这里的像素坐标是**物理**像素，投影环要按 devicePixelRatio 折算
        # （150% 缩放下环宽 8 逻辑像素 = 12 物理像素）。
        ratio = image.devicePixelRatio()
        card = image.pixelColor(image.width() // 2,
                                image.height() - round(MENU_SHADOW_RING * ratio) - 2)
        assert card.alpha() == 255
        # 环里必须真的有影子（半透明）：没有它，菜单贴在纸面上就没有分层。
        shadow = image.pixelColor(image.width() // 2, image.height() - 3)
        assert 0 < shadow.alpha() < 255, f"{appearance} 档菜单投影没画出来：{shadow.alpha()}"
    finally:
        menu.close()
        menu.deleteLater()
        theme.set_theme(previous, app=qapp)


def test_menu_style_reserves_the_shadow_ring(qapp):
    """带投影环时面板透明，卡片与影子由 RoundedMenu 自绘；行内容垫 ring+pad。"""
    sheet = menu_style("QMenu::item { padding:8px; }")
    assert "background: transparent" in sheet
    assert f"padding: {MENU_SHADOW_RING + MENU_PAD}px" in sheet
    assert "QMenu::item { padding:8px; }" in sheet


@pytest.mark.parametrize("appearance", ["light", "dark"])
def test_quota_login_menu_corners_are_rounded_and_stay_dark(qapp, appearance):
    """控制台额度窗口的「更多」菜单在深浅主题下都必须是透明圆角暗色卡片，不能露出方角。"""
    from codepulse.desktop.settings.desktop_quota_login import _QuotaMenu

    previous = theme.current()
    theme.set_theme(appearance, app=qapp)
    menu = _QuotaMenu(None)
    pad = MENU_SHADOW_RING + 5
    menu.setStyleSheet(
        f"QMenu{{background:transparent;color:#e5eaf3;border:none;padding:{pad}px;}}"
        "QMenu::item{font-size:13px;padding:8px 20px;border-radius:6px;}"
        "QMenu::item:selected{background:#2c3c57;color:white;}"
        "QMenu::separator{height:1px;background:#343946;margin:4px 8px;}"
    )
    try:
        menu.addAction("手动录入额度")
        menu.addAction("复制诊断结构")
        menu.addSeparator()
        menu.addAction("清除登录")
        popped(menu, qapp)
        alphas, image = corner_alphas(menu)
        assert alphas == [0, 0, 0, 0], f"{appearance} 档额度菜单四角未透出：{alphas}"
        ratio = image.devicePixelRatio()
        card = image.pixelColor(image.width() // 2, image.height() - round(MENU_SHADOW_RING * ratio) - 3)
        assert card.alpha() == 255
        assert max(card.red(), card.green(), card.blue()) < 64, f"应保持暗色卡面，实际 {card}"
        shadow = image.pixelColor(image.width() // 2, image.height() - 3)
        assert 0 < shadow.alpha() < 255, f"{appearance} 档额度菜单投影缺失：{shadow.alpha()}"
    finally:
        menu.close()
        menu.deleteLater()
        theme.set_theme(previous, app=qapp)
