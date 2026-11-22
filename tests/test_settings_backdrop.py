"""The settings shade tracks theme/lifecycle without blocking live replies."""
from dataclasses import replace

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton
import pytest

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.settings.desktop_settings_backdrop import SettingsBackdrop
from test_settings_window import isolate_automation, open_settings, qapp, window  # noqa: F401


def complete_animation(backdrop):
    backdrop.animation.setCurrentTime(backdrop.animation.duration())
    QApplication.processEvents()


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_account_footer_has_no_gradient_or_seam_with_or_without_settings(window, mode):
    window._apply_settings(replace(window.preferences, theme=mode), changed_fields={'theme'}, announce=False)
    QApplication.processEvents()
    sidebar = window.navigation_sidebar
    footer = sidebar.account_footer
    image = footer.grab().toImage()
    ratio = image.devicePixelRatio()
    # The right padding is outside the account chip, its label and hover fill.
    x = round((footer.width() - 6) * ratio)
    expected = theme.token_color('sidebar')
    assert all(image.pixelColor(x, y) == expected for y in range(0, image.height() - 2))
    page = open_settings(window)
    complete_animation(page.backdrop)
    image = window.grab().toImage()
    origin = footer.mapTo(window, QPoint())
    x = round((origin.x() + footer.width() - 6) * ratio)
    colors = [image.pixelColor(x, round((origin.y() + y) * ratio))
              for y in range(0, footer.height() - 2)]
    assert colors and all(color == colors[0] for color in colors)
    assert colors[0].lightness() < expected.lightness()


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_shade_dims_the_live_host_but_not_the_floating_settings(window, mode):
    window._apply_settings(replace(window.preferences, theme=mode), changed_fields={'theme'}, announce=False)
    QApplication.processEvents()
    probe = QPoint(15, window.height() // 2)
    before = window.grab().toImage()
    ratio = before.devicePixelRatio()
    original = before.pixelColor(round(probe.x() * ratio), round(probe.y() * ratio))
    page = open_settings(window)
    backdrop = page.backdrop
    complete_animation(backdrop)
    assert backdrop.parentWidget() is window
    assert backdrop.isVisible() and backdrop.geometry() == window.rect()
    assert window.childAt(probe) is backdrop
    image = window.grab().toImage()
    shaded = image.pixelColor(round(probe.x() * ratio), round(probe.y() * ratio))
    assert shaded.lightness() < original.lightness()
    # The separate settings surface remains fully opaque above the host shade.
    # The shell uses the canvas surface; the raised cards provide contrast.
    popup = page.grab().toImage()
    pixel = popup.pixelColor(30, 10)
    assert pixel == theme.token_color('canvas') and pixel.alpha() == 255


def test_theme_change_repaints_the_existing_shade_without_reopening(window):
    page = open_settings(window)
    backdrop = page.backdrop
    complete_animation(backdrop)
    lightness = []
    for mode in ['light', 'dark', 'light']:
        # 走应用真实的切档路径（偏好保存 → apply_theme），和设置页里的主题
        # 开关同一条路；直接调 apply_theme 会和已保存的偏好互相改写。
        window._apply_settings(replace(window.preferences, theme=mode),
                               changed_fields={'theme'}, announce=False)
        QApplication.processEvents()
        image = window.grab().toImage()
        ratio = image.devicePixelRatio()
        lightness.append(image.pixelColor(round(15 * ratio), round(window.height() / 2 * ratio)).lightness())
        # 浮窗开着换主题必须当场翻档：样式表要按当前档重新解析（refresh_widgets
        # 从主窗口向下遍历，挂在这棵树上的浮窗也在内）。深浅两档的 sheet 色值
        # 不同，样式表里出现哪一档的 hex，就说明解析自哪一档的调色板。
        expected = theme.token_color('sheet').name()
        assert expected in page.styleSheet(), f"{mode} 档下浮窗样式表没有跟随主题重取色"
        assert window._settings_dialog is page and page.backdrop is backdrop
    assert lightness[0] == lightness[2] and lightness[1] < lightness[0]


def test_backdrop_blocks_host_input_and_outside_click_closes(window):
    """背板挡住宿主输入；点击设置外面的部分等同按 ×（2026-11-03 用户要求）。

    点击与滚轮都落在背板上：不漏给宿主控件、滚轮也不因此关设置；而点击本身
    就是「点在设置外面」，走与 × 相同的 reject 路径关闭——待保存编辑先冲刷，
    背板随后淡出销毁。
    """
    button = QPushButton('background', window)
    button.setGeometry(5, 150, 80, 30)
    button.show()
    hits = []
    button.clicked.connect(lambda: hits.append(True))
    page = open_settings(window)
    complete_animation(page.backdrop)
    point = button.geometry().center()
    assert window.childAt(point) is page.backdrop
    wheel = QWheelEvent(QPointF(point), QPointF(button.mapToGlobal(point)),
                        QPoint(0, 0), QPoint(0, 120), Qt.MouseButton.NoButton,
                        Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(page.backdrop, wheel)
    assert not hits and page.isVisible(), "滚轮被背板吞掉：不穿透宿主，也不触发关闭"
    QTest.mouseClick(page.backdrop, Qt.MouseButton.LeftButton, pos=point)
    assert not hits, "宿主控件收不到落在背板上的点击"
    assert not page.isVisible(), "点击设置外面关闭设置窗口"
    complete_animation(page.backdrop)
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert window._settings_backdrop is None and not window.findChildren(SettingsBackdrop)


def test_close_fades_out_and_removes_the_entire_backdrop(window):
    page = open_settings(window)
    backdrop = page.backdrop
    complete_animation(backdrop)
    page.reject()
    assert window._settings_dialog is None and backdrop.isVisible()
    complete_animation(backdrop)
    assert window._settings_backdrop is None
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not window.findChildren(SettingsBackdrop)


def test_rapid_reopen_reuses_the_shade_and_ignores_old_window_destruction(window):
    first = open_settings(window)
    backdrop = first.backdrop
    complete_animation(backdrop)
    first.reject()
    second = open_settings(window)
    assert second is not first and second.backdrop is backdrop
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    complete_animation(backdrop)
    assert window._settings_backdrop is backdrop and backdrop.isVisible()
    assert len(window.findChildren(SettingsBackdrop)) == 1


def test_shade_follows_host_resize_and_stays_when_pending_save_fails(window):
    page = open_settings(window)
    window.resize(940, 640)
    QApplication.processEvents()
    assert page.backdrop.geometry() == window.rect()
    page.flush_pending_edits = lambda: False
    page.reject()
    complete_animation(page.backdrop)
    assert window._settings_dialog is page and page.backdrop.isVisible()
    page.flush_pending_edits = lambda: True
