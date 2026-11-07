"""Native silhouettes stay round even when a child fills the outer corners."""
import pytest

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.desktop.shell.desktop_boot_animation import VideoBootSplash
from codepulse.desktop.theme.desktop_wallpaper_reveal import WallpaperReveal
from codepulse.desktop.shell.desktop_window_border import WindowBorder
from codepulse.desktop.shell.desktop_window_shape import ANIMATION_BORDER_COLOR, clear_window_corners, paint_window_edge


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

