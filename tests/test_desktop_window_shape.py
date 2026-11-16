"""Native silhouettes stay round even when a child fills the outer corners."""
import math

import pytest

from PySide6.QtCore import QRect, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.desktop.shell.desktop_boot_animation import VideoBootSplash
from codepulse.desktop.theme.desktop_wallpaper_reveal import WallpaperReveal
from codepulse.desktop.shell.desktop_window_border import WindowBorder
from codepulse.desktop.shell.desktop_window_shape import (ANIMATION_BORDER_COLOR,
                                                          clear_window_corners,
                                                          paint_window_edge,
                                                          paint_window_frame)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def assert_round(image):
    width, height = image.width(), image.height()
    for x, y in ((0, 0), (width - 1, 0), (0, height - 1), (width - 1, height - 1)):
        assert image.pixelColor(x, y).alpha() == 0
    # The edge must retain fractional coverage rather than a stair-step mask.
    assert any(0 < image.pixelColor(x, y).alpha() < 255
               for x in range(12) for y in range(12))
    assert image.pixelColor(width // 2, height // 2).alpha() == 255


def assert_startup_frame(image):
    width, height = image.width(), image.height()
    for x, y in ((width // 2, 0), (width - 1, height // 2),
                 (width // 2, height - 1), (0, height // 2)):
        assert image.pixelColor(x, y) == QColor(ANIMATION_BORDER_COLOR)


def _is_fill(color):
    """The danger-red hover block: red channel clearly dominant."""
    return color.red() > 180 and color.red() - color.green() > 40


def assert_frame_is_outermost(image, fill="#f28798", rows=12, columns=12):
    """The 1px frame line must be the last ink before the transparent outside.

    Walking in from the top / right edge each row and column may show at most
    `outside → frame → fill`, in that order. A regression here looks like the
    reported bug: the fill reappearing *outside* the frame line at a rounded
    corner, i.e. `outside → frame → fill → frame → fill`, which reads as a
    doubled rim one pixel wide.
    """
    width, height = image.width(), image.height()

    def tag(color):
        if color.alpha() < 24:
            return "outside"
        return "fill" if _is_fill(color) else "frame"

    for y in range(rows):
        seen = [tag(image.pixelColor(x, y)) for x in range(width - 1, width - 1 - columns, -1)]
        order = [name for index, name in enumerate(seen)
                 if name != "outside" and (index == 0 or seen[index - 1] != name)]
        assert order == sorted(order, key=["outside", "frame", "fill"].index), (
            f"row {y} paints {order} from the outside in: the fill is bleeding "
            "past the frame line at the corner")
    for x in range(columns):
        seen = [tag(image.pixelColor(x, y)) for y in range(height - 1, height - 1 - rows, -1)]
        order = [name for index, name in enumerate(seen)
                 if name != "outside" and (index == 0 or seen[index - 1] != name)]
        assert order == sorted(order, key=["outside", "frame", "fill"].index), (
            f"column {x} paints {order} from the outside in: the fill is bleeding "
            "past the frame line at the corner")


@pytest.mark.parametrize("entrance", [0, .4, 1])
def test_startup_round_from_blank_through_color(app, entrance):
    splash = WallpaperReveal()
    try:
        splash.resize(240, 160)
        splash._entrance = entrance
        assert splash.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        image = splash.grab().toImage()
        assert_round(image)
        assert_startup_frame(image)
    finally:
        splash.close()


def test_legacy_video_uses_the_same_round_corners(app):
    splash = VideoBootSplash()
    try:
        splash.resize(240, 160)
        image = splash.grab().toImage()
        assert_round(image)
        assert_startup_frame(image)
    finally:
        splash.close()


def test_border_trims_child_hover_background_and_maximized_stays_square(app):
    window = QWidget()
    window.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    window.resize(240, 160)
    window._window_corner_radius = lambda: 8
    child = QWidget(window)
    child.setGeometry(window.rect())
    child.setStyleSheet("background: #f28798;")
    border = WindowBorder(window)
    try:
        image = window.grab().toImage()
        assert_round(image)
        # 圆角处只能有一条线：悬停红块不许从线外侧再露一圈（2026-11-05 截图）。
        assert_frame_is_outermost(image)
        assert border.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        assert not border.mask().contains(window.rect().center())
        window.setWindowState(Qt.WindowState.WindowMaximized)
        border.sync()
        assert border.isHidden()
        assert window.grab().toImage().pixelColor(0, 0).alpha() == 255
        window.setWindowState(Qt.WindowState.WindowNoState)
        border.sync()
        image = window.grab().toImage()
        assert_round(image)
        assert_frame_is_outermost(image)
    finally:
        window.close()


def test_hover_block_corner_is_a_single_frame_edge_at_150_percent(app, monkeypatch):
    """150% 缩放下面线只占 1 个物理像素，圆角弧线不许把红块露到线外面。"""
    monkeypatch.setenv("QT_SCALE_FACTOR", "1.5")
    window = QWidget()
    window.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    window.resize(240, 160)
    window._window_corner_radius = lambda: 8
    child = QWidget(window)
    child.setGeometry(window.rect())
    child.setStyleSheet("background: #f28798;")
    WindowBorder(window)
    try:
        image = window.grab().toImage()
        assert_round(image)
        assert_frame_is_outermost(image)
    finally:
        window.close()


@pytest.mark.parametrize("ratio", [1.0, 1.25, 1.5, 2.0])
def test_frame_ring_fills_the_erased_band_at_every_scale(app, ratio):
    """擦掉的边带必须被描边环刚好填满：外侧不漏填色，内侧不留空洞。

    `QPen` 画的 1 像素弧线在圆角处落不到形状边界上，于是弧线外侧永远多出
    一道填色；这条用例把「擦除边界」和「环的外沿」钉在同一个像素上。
    """
    width, height, radius = 120, 80, 8
    image = QImage(round(width * ratio), round(height * ratio),
                   QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.scale(ratio, ratio)
    painter.fillRect(QRectF(0, 0, width, height), QColor("#f28798"))
    clear_window_corners(painter, QRectF(0, 0, width, height), radius,
                         bleed=0.0, inset=1.0 / ratio)
    paint_window_edge(painter, QRectF(0, 0, width, height), radius,
                      QColor("#cdd6df"), ratio=ratio)
    painter.end()

    w, h = image.width(), image.height()
    inset = max(1, round(2 * ratio))
    for y in range(h):
        row = [image.pixelColor(x, y) for x in range(w)]
        visible = [x for x, color in enumerate(row) if color.alpha() > 8]
        if not visible:
            continue
        outermost = visible[-1]
        assert not _is_fill(row[outermost]), (
            f"row {y}: the hover fill is still visible outside the frame line")
        # No transparent hole between the frame line and the fill behind it.
        for x in range(outermost - inset, outermost + 1):
            assert row[x].alpha() > 8, f"row {y}: erased band at x={x} was not repainted"



def _frame_colors():
    from codepulse.desktop.theme import desktop_theme as theme
    return theme.token_color("border_strong")


def _is_frame(color):
    border = _frame_colors()
    return (color.alpha() > 200 and abs(color.red() - border.red()) < 8
            and abs(color.green() - border.green()) < 8
            and abs(color.blue() - border.blue()) < 8)


def test_close_hover_block_owns_the_window_corner(app):
    """关闭钮悬停时，红色块自己构成右上角，描边必须在它底下让开。

    2026-11-14 截图：方角红块铺到窗口最外一格，1px 描边再压上去，圆角处
    读成「红 → 深红 → 线 → 桌面」的两道边，另外三个角却没有这道线。
    """
    from codepulse.glass.controls import CaptionButton

    window = QWidget()
    window.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    window.resize(240, 160)
    window._window_corner_radius = lambda: 8
    background = QWidget(window)
    background.setGeometry(window.rect())
    background.setStyleSheet("background: #1f1f1f;")
    button = CaptionButton("×", window)
    button.setObjectName("closeButton")
    button.setGeometry(194, 0, 46, 32)
    window.close_button = button
    WindowBorder(window)

    def grab():
        window.update()
        QApplication.processEvents()
        return window.grab().toImage()

    try:
        # 让按钮真正可见：`WindowBorder._frame_hole` 只给可见按钮让位。
        window.show()
        QApplication.processEvents()
        image = grab()
        w = image.width()
        # 常态：关闭钮这一格仍是普通描边。
        assert _is_frame(image.pixelColor(w - 1, 14))

        button.setDown(True)
        image = grab()
        # 悬停：红块顶到窗口轮廓，圆弧自己收边——不再被描边横切。
        assert not any(_is_frame(image.pixelColor(w - 1, y)) for y in range(6, 28))
        assert image.pixelColor(w - 4, 14).red() > 120
        # 圆弧外侧照旧擦成透明，不会留下一个方角或深色尖角。
        assert image.pixelColor(w - 1, 0).alpha() < 60
        # 描边只在按钮下方恢复，说明让开的只是这一块。
        below = round(38 * image.devicePixelRatio())
        assert _is_frame(image.pixelColor(w - 1, below))

        button.setDown(False)
        assert _is_frame(grab().pixelColor(w - 1, 14))
    finally:
        window.close()


def test_interior_exposed_band_leaves_the_window_frame_alone(app, monkeypatch):
    """滚动暴露出来的中间带不该重建整条圆角描边（实测 5.5ms/步）。"""
    from PySide6.QtGui import QPaintEvent
    from codepulse.desktop.shell import desktop_window_border as module

    window = QWidget()
    window.resize(400, 300)
    window._window_corner_radius = lambda: 8
    border = WindowBorder(window)
    calls = []
    monkeypatch.setattr(module, "paint_window_frame", lambda *args, **kwargs: calls.append(args))
    try:
        # 正文滚动：整条带都在描边环以内。
        border.paintEvent(QPaintEvent(QRect(40, 40, 240, 120)))
        assert calls == []
        # 碰到窗口边缘（换壁纸、改窗口大小）仍然要画。
        border.paintEvent(QPaintEvent(QRect(0, 100, 400, 8)))
        assert len(calls) == 1
    finally:
        window.close()


@pytest.mark.parametrize("height", [60, 61, 63])
def test_fractional_bottom_edge_keeps_one_opaque_frame_row(app, height):
    """150% 屏上奇数逻辑高度 = 半个物理像素，描边必须仍是一整格实色。

    旧实现里环和擦除带都压在半个像素上，底边被劈成两行各 50%：白底从擦除
    边界渗回来，读成"两格、α≈0.75、颜色被壁纸稀释"的灰带（2026-11-16 用户
    两张截图）；圆角处环甚至断成白洞。
    """
    ratio = 1.5
    width = 120
    device_bottom = math.ceil(height * ratio)
    image = QImage(int(width * ratio) + 4, device_bottom + 4, QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    try:
        painter.scale(ratio, ratio)
        paint_window_frame(painter, QRectF(0, 0, width, height), 8,
                           QColor("#cdd6df"), ratio=ratio)
    finally:
        painter.end()

    x = int(width * ratio) // 2
    bottom = device_bottom - 1
    assert image.pixelColor(x, bottom) == QColor("#cdd6df"), (
        "底边那一格必须是整格实色，不能是半透明灰")
    assert image.pixelColor(x, bottom - 1).alpha() == 0, (
        "底边上面不许再有一行半透明的灰（环被劈成两行的特征）")
    assert image.pixelColor(0, bottom // 2) == QColor("#cdd6df"), (
        "左右两侧早就是整格实色，修底边不许把它们弄坏")
