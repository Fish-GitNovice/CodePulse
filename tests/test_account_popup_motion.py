"""账号菜单的卡片对齐、滑入帧和中途收起，均在隔离窗口里验证。"""

import pytest
from PySide6.QtCore import QAbstractAnimation, QEvent, QPoint, QRect, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QGraphicsOpacityEffect, QWidget
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.account import AuthAccount
from codepulse.desktop.shell.desktop_account import (
    AccountChip, MENU_GAP, MENU_REVEAL_MS, open_account_menu,
)
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN
from codepulse.desktop.theme.desktop_typography import set_ui_font_size, ui_px


@pytest.fixture
def host():
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    previous_theme = theme.current()
    window = QWidget()
    window.resize(900, 700)
    window.move(100, 80)
    account = AuthAccount(uid="popup-preview", nickname="fish", email="fish@example.com")
    window.current_account = lambda: account
    chip = AccountChip(account, window)
    chip.setGeometry(24, 620, 240, ui_px(42))
    window.show()
    window.activateWindow()
    QTest.qWait(80)
    QApplication.processEvents()
    yield window, chip
    if chip.popup is not None:
        chip.popup.close()
    window.close()
    window.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    theme.set_theme(previous_theme)


def surface(popup):
    return popup.geometry().adjusted(POPUP_MARGIN, POPUP_MARGIN, -POPUP_MARGIN, -POPUP_MARGIN)


@pytest.mark.parametrize("mode", [theme.LIGHT, theme.DARK])
@pytest.mark.parametrize("font_size,width", [(14, 220), (14, 390), (20, 340)])
def test_account_menu_slides_up_without_horizontal_or_size_jumps(host, mode, font_size, width):
    window, chip = host
    theme.set_theme(mode)
    set_ui_font_size(font_size)
    chip.setGeometry(24, 620, width, ui_px(42))
    open_account_menu(chip, None, window)
    popup = chip.popup
    start = QRect(popup.geometry())
    anchor = QRect(chip.mapToGlobal(QPoint()), chip.size())
    assert surface(popup).left() == anchor.left()
    assert popup.width() == ui_px(popup.WIDTH)
    effect = popup.graphicsEffect()
    assert isinstance(effect, QGraphicsOpacityEffect) and effect.opacity() < .1
    QApplication.processEvents()
    assert popup._reveal.state() == QAbstractAnimation.State.Running
    # 固定采样同一帧，避免 Windows 首次创建原生窗口时的调度延迟影响断言。
    popup._reveal.setCurrentTime(65)
    middle = QRect(popup.geometry())
    assert middle.x() == start.x()
    assert middle.size() == start.size()
    assert middle.y() < start.y()
    assert .1 < effect.opacity() < 1.
    QTest.qWait(MENU_REVEAL_MS + 30)
    final = QRect(popup.geometry())
    assert final.x() == start.x()
    assert final.size() == start.size()
    assert final.y() < middle.y()
    assert surface(popup).bottom() + 1 == anchor.top() - ui_px(MENU_GAP)
    # 淡入走内容重绘，收尾后效果器被摘掉：静止态必须是直接绘制的全亮卡片。
    assert popup.graphicsEffect() is None
    assert window.geometry().contains(final)


def test_open_account_menu_keeps_its_size_during_sidebar_resize_and_window_move(host):
    window, chip = host
    open_account_menu(chip, None, window)
    popup = chip.popup
    QTest.qWait(MENU_REVEAL_MS + 30)
    initial_size = popup.size()
    chip.setGeometry(24, 600, 360, chip.height())
    QApplication.processEvents()
    assert surface(popup).left() == chip.mapToGlobal(QPoint()).x()
    assert popup.size() == initial_size
    assert popup.width() == ui_px(popup.WIDTH)
    assert surface(popup).bottom() + 1 == chip.mapToGlobal(QPoint()).y() - ui_px(MENU_GAP)
    window.move(window.pos() + QPoint(40, 30))
    QApplication.processEvents()
    assert surface(popup).left() == chip.mapToGlobal(QPoint()).x()
    assert surface(popup).bottom() + 1 == chip.mapToGlobal(QPoint()).y() - ui_px(MENU_GAP)
    assert popup.size() == initial_size


def test_escape_or_hide_during_reveal_stops_motion_and_allows_reopening(host):
    window, chip = host
    for dismiss in (lambda popup: QTest.keyClick(popup, Qt.Key.Key_Escape), lambda popup: popup.hide()):
        open_account_menu(chip, None, window)
        popup = chip.popup
        assert popup._reveal.state() == QAbstractAnimation.State.Running
        dismiss(popup)
        assert chip.popup is None
        assert not isValid(popup) or popup._reveal.state() == QAbstractAnimation.State.Stopped
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QTest.qWait(MENU_REVEAL_MS + 30)
        assert chip.popup is None
    open_account_menu(chip, None, window)
    QTest.qWait(MENU_REVEAL_MS + 30)
    assert chip.popup.isVisible()
    assert chip.popup.graphicsEffect() is None

