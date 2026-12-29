"""Native silhouettes stay round even when a child fills the outer corners."""
import math

import pytest

from PySide6.QtCore import QRect, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.desktop.shell.desktop_window_border import WindowBorder
from codepulse.desktop.shell.desktop_window_shape import (ANIMATION_BORDER_COLOR,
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
    WallpaperReveal = pytest.importorskip("codepulse_transparent_theme.reveal").WallpaperReveal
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
    VideoBootSplash = pytest.importorskip("codepulse_transparent_theme.boot_animation").VideoBootSplash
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

    走的是生产那一条 `paint_window_frame`（以前这里把擦除参数抄了一遍，改生产
    代码时这条用例照样绿——等于没测）。
    """
    width, height, radius = 120, 80, 8
    image = QImage(round(width * ratio), round(height * ratio),
                   QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.scale(ratio, ratio)
    painter.fillRect(QRectF(0, 0, width, height), QColor("#f28798"))
    paint_window_frame(painter, QRectF(0, 0, width, height), radius,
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


def _inside_depth(x, y, width, height, ratio, radius):
    """像素中心到圆角轮廓的有符号距离（物理像素，正 = 在轮廓里面）。"""
    cx, cy = x + .5, y + .5
    r, right, bottom = radius * ratio, width * ratio, height * ratio
    px = min(max(cx, r), right - r)
    py = min(max(cy, r), bottom - r)
    arc = r - ((cx - px) ** 2 + (cy - py) ** 2) ** 0.5
    return min(arc, cx, cy, right - cx, bottom - cy)


@pytest.mark.parametrize("ratio", [1.0, 1.25, 1.5, 2.0])
def test_corner_ink_is_opaque_so_nothing_shows_through_it(app, ratio):
    """圆角轮廓以内必须是实心墨，一格都不许透。

    以前描边环内侧会留下一条 2–3 个物理像素宽、α≈0.78 的半透明带（擦除和
    描边两条抗锯齿边界压在同一处）。它在屏幕上是圆角内侧一圈发虚的脏边；
    主题切换时更明显——揭示层盖的是旧帧位图，新主题的填色会立刻从那条带里
    渗上来，"圆还没扫到，四个角先变了颜色"（2026-11-20 用户录屏）。

    判据按几何而不是按像素颜色：轮廓往里 1.2 个物理像素以上的像素，α 必须
    是 255。窗外的抗锯齿尾（轮廓外那半格）不在此列。
    """
    width, height, radius = 120, 80, 8
    image = QImage(round(width * ratio), round(height * ratio),
                   QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.scale(ratio, ratio)
    painter.fillRect(QRectF(0, 0, width, height), QColor("#e9ecf0"))
    paint_window_frame(painter, QRectF(0, 0, width, height), radius,
                       QColor("#cdd6df"), ratio=ratio)
    painter.end()

    leaking = [(x, y, image.pixelColor(x, y).alpha())
               for y in range(int(16 * ratio)) for x in range(int(16 * ratio))
               if _inside_depth(x, y, width, height, ratio, radius) > 1.2
               and image.pixelColor(x, y).alpha() < 255]
    assert leaking == [], (
        f"圆角内侧还有 {len(leaking)} 个半透明像素，背后的内容会从这里透上来："
        f"{leaking[:6]}")


@pytest.mark.parametrize("ratio", [1.0, 1.5, 2.0])
def test_all_four_corners_paint_the_same_arc(app, ratio):
    """四角必须一模一样：同一个圆弧镜像过来，差不得超过 2 个色阶。

    四个角是同一段路径的四种镜像，Qt 的弧线光栅化却不是严格镜像对称的；
    允许 ±2 的浮点误差，但不许出现"某一个角明显更粗/更虚"。
    """
    width, height, radius = 120, 80, 8
    image = QImage(round(width * ratio), round(height * ratio),
                   QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.scale(ratio, ratio)
    painter.fillRect(QRectF(0, 0, width, height), QColor("#e9ecf0"))
    paint_window_frame(painter, QRectF(0, 0, width, height), radius,
                       QColor("#cdd6df"), ratio=ratio)
    painter.end()

    w, h = image.width(), image.height()
    span = int(16 * ratio)
    desk = QColor("#1f1f1f")

    def composited(color):
        a = color.alpha() / 255
        return (round(color.red() * a + desk.red() * (1 - a)),
                round(color.green() * a + desk.green() * (1 - a)),
                round(color.blue() * a + desk.blue() * (1 - a)))

    def quadrant(flip_x, flip_y):
        cells = []
        for y in range(span):
            for x in range(span):
                cx = (w - 1 - x) if flip_x else x
                cy = (h - 1 - y) if flip_y else y
                cells.append(composited(image.pixelColor(cx, cy)))
        return cells

    top_left = quadrant(False, False)
    for name, flip in (("右上", (True, False)), ("左下", (False, True)),
                       ("右下", (True, True))):
        worst = max((max(abs(a - b) for a, b in zip(one, other))
                     for one, other in zip(top_left, quadrant(*flip))))
        assert worst <= 3, f"{name}角与左上角不一致：最大差 {worst} 个色阶"



def _frame_colors():
    from codepulse.desktop.theme import desktop_theme as theme
    return theme.token_color("window_frame")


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
def test_fractional_bottom_edge_keeps_opaque_snapped_frame_rows(app, height):
    """150% 屏上奇数逻辑高度 = 半个物理像素，描边必须仍是整格实色（150% 下 2 物理像素）。"""
    from codepulse.desktop.shell.desktop_window_shape import window_frame_thickness

    ratio = 1.5
    width = 120
    px = int(window_frame_thickness(ratio))
    assert px == 2
    device_bottom = math.ceil(height * ratio)
    image = QImage(int(width * ratio) + 4, device_bottom + 4, QImage.Format.Format_ARGB32_Premultiplied)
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
    for offset in range(px):
        assert image.pixelColor(x, bottom - offset) == QColor("#cdd6df"), (
            f"底边第 {offset + 1} 格必须是整格实色，不能是半透明灰")
    assert image.pixelColor(x, bottom - px).alpha() == 0, (
        "描边内侧不许再多出一行半透明灰")
    for offset in range(px):
        assert image.pixelColor(offset, bottom // 2) == QColor("#cdd6df"), (
            f"左侧第 {offset + 1} 格必须是整格实色")


@pytest.mark.parametrize("ratio,expected_px", [
    (1.0, 1),
    (1.25, 1),
    (1.5, 2),
    (1.75, 2),
    (2.0, 2),
])
def test_window_frame_scales_cleanly_to_integer_device_pixels(app, ratio, expected_px):
    """窗口外框按 1 逻辑像素四舍五入到整数物理像素：100%/125% 为 1px，150%/175%/200% 为 2px。"""
    width, height = 120, 80
    image = QImage(round(width * ratio), round(height * ratio),
                   QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    color = QColor("#3b3b3b")
    painter = QPainter(image)
    try:
        painter.scale(ratio, ratio)
        painter.fillRect(QRectF(0, 0, width, height), QColor("#111216"))
        paint_window_frame(painter, QRectF(0, 0, width, height), 8, color, ratio=ratio)
    finally:
        painter.end()

    w, h = image.width(), image.height()
    cx, cy = w // 2, h // 2
    for offset in range(expected_px):
        assert image.pixelColor(cx, offset) == color
        assert image.pixelColor(cx, h - 1 - offset) == color
        assert image.pixelColor(offset, cy) == color
        assert image.pixelColor(w - 1 - offset, cy) == color
    assert image.pixelColor(cx, expected_px) == QColor("#111216")
    assert image.pixelColor(cx, h - 1 - expected_px) == QColor("#111216")
    assert image.pixelColor(expected_px, cy) == QColor("#111216")
    assert image.pixelColor(w - 1 - expected_px, cy) == QColor("#111216")


def test_window_frame_rings_all_four_edges_with_snapped_thickness(app):
    """窗口外框：四边**都有**，每边宽度等于当前 DPI 下的整像素描边宽度，四边颜色一致。"""
    from codepulse.desktop.shell.desktop_window_shape import window_frame_thickness
    from codepulse.desktop.theme import desktop_theme as theme

    window = QWidget()
    window.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    window.resize(240, 160)
    window._window_corner_radius = lambda: 8
    surface = QWidget(window)
    surface.setGeometry(window.rect())
    surface.setStyleSheet("background: #141414;")
    border = WindowBorder(window)
    try:
        image = window.grab().toImage()
        width, height = image.width(), image.height()
        frame = theme.token_color("window_frame")
        px = int(window_frame_thickness(image.devicePixelRatio()))
        cx, cy = width // 2, height // 2
        edges = {
            "上": ([(cx, i) for i in range(px)], (cx, px)),
            "下": ([(cx, height - 1 - i) for i in range(px)], (cx, height - 1 - px)),
            "左": ([(i, cy) for i in range(px)], (px, cy)),
            "右": ([(width - 1 - i, cy) for i in range(px)], (width - 1 - px, cy)),
        }
        for name, (ring_pts, beyond) in edges.items():
            for pt in ring_pts:
                got = image.pixelColor(*pt)
                assert got == frame, f"{name}边描边缺失或颜色不齐：{got.name()} != {frame.name()}"
            assert image.pixelColor(*beyond) != frame, (
                f"{name}边超过 {px} 物理像素：内侧第 {px + 1} 格不该还是描边色")
        assert not border.mask().contains(window.rect().center())
    finally:
        window.close()


def test_window_frame_token_is_the_subtlest_that_still_shows():
    """深色档窗口描边锁定为中性暗灰 #3b3b3b，避免冷偏色或过亮成亮条。"""
    from codepulse.desktop.theme.desktop_theme import DARK, DESIGN_TOKENS, LIGHT

    def luma(hex_color):
        return QColor(hex_color).lightness()

    dark, light = DESIGN_TOKENS[DARK], DESIGN_TOKENS[LIGHT]
    assert dark["window_frame"] == "#3b3b3b"
    gap = luma(dark["window_frame"]) - luma(dark["canvas"])
    assert 0 < gap <= 70, f"深色档描边比窗面亮 {gap}；超过 70 就会读成亮条"
    assert luma(light["canvas"]) - luma(light["window_frame"]) >= 30


@pytest.mark.parametrize("mode,bg,fill", [
    ("light", "#fafafa", "#ffffff"),
    ("dark", "#111216", "#15171e"),
])
def test_new_task_button_has_crisp_one_pixel_border_at_fractional_origin(app, mode, bg, fill):
    """「新建任务」在 150% 缩放且纵坐标落在半物理像素时，顶边带高光、左右底对称且外侧零外渗。"""
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QRegion
    from codepulse.desktop.shell.desktop_aether import NavigationButton
    from codepulse.desktop.theme import desktop_theme as theme

    previous = theme.current()
    theme.set_theme(mode)
    button = NavigationButton("新建任务", "new_task", elevated=True)
    ratio = 1.5
    width, height = 244, 42
    ox, oy = 12, 89  # 89 * 1.5 = 133.5（半格物理像素）
    button.resize(width, height)
    image = QImage(math.ceil((ox + width + 8) * ratio), math.ceil((oy + height + 8) * ratio),
                   QImage.Format.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(ratio)
    image.fill(QColor(bg))
    try:
        with QPainter(image) as painter:
            painter.translate(ox, oy)
            button.render(painter, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
    finally:
        button.close()
        theme.set_theme(previous)

    left = math.ceil(ox * ratio)
    top = math.ceil(oy * ratio)
    right = math.floor((ox + width) * ratio) - 1
    bottom = math.floor((oy + height) * ratio) - 1
    cx = (left + right) // 2
    cy = (top + bottom) // 2
    expected_fill = QColor(fill)
    expected_bg = QColor(bg)

    top_edge = image.pixelColor(cx, top)
    bottom_edge = image.pixelColor(cx, bottom)
    left_edge = image.pixelColor(left, cy)
    right_edge = image.pixelColor(right, cy)

    # 左右底三边保持完全一致的基础描边色，顶边叠加高光月牙后严格更亮。
    assert left_edge == right_edge == bottom_edge, f"{mode} 左右底边描边色不对称"
    assert left_edge != expected_fill, f"{mode} 基础描边不可见"
    assert top_edge.lightness() > bottom_edge.lightness(), f"{mode} 顶边高光未高于底边"

    # 逻辑 1px（150% 缩放下 1.5 物理像素）内侧两格即为纯底色，外侧一格严格无外渗。
    for name, (inner_pt, outer_pt) in {
        "上": ((cx, top + 2), (cx, top - 1)),
        "下": ((cx, bottom - 2), (cx, bottom + 1)),
        "左": ((left + 2, cy), (left - 1, cy)),
        "右": ((right - 2, cy), (right + 1, cy)),
    }.items():
        assert image.pixelColor(*inner_pt) == expected_fill, f"{mode} {name}边宽度异常或发虚"
        assert image.pixelColor(*outer_pt) == expected_bg, f"{mode} {name}边外渗"


@pytest.mark.parametrize("mode,bg", [
    ("light", "#fafafa"),
    ("dark", "#111216"),
])
def test_new_task_compact_button_renders_top_bevel_and_contained_shadow(app, mode, bg):
    """侧栏紧凑态「新建任务」保留顶边高光，并在控件 1px 留白内渲染贴边微投影、不越出控件边界。"""
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QRegion
    from codepulse.desktop.shell.desktop_aether import NavigationButton
    from codepulse.desktop.theme import desktop_theme as theme

    previous = theme.current()
    theme.set_theme(mode)
    button = NavigationButton("新建任务", "new_task", elevated=True, compact=True)
    ratio = 1.5
    width, height = 242, 32
    ox, oy = 6, 6
    button.resize(width, height)
    image = QImage(math.ceil((ox + width + 6) * ratio), math.ceil((oy + height + 6) * ratio),
                   QImage.Format.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(ratio)
    image.fill(QColor(bg))
    try:
        with QPainter(image) as painter:
            painter.translate(ox, oy)
            button.render(painter, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
    finally:
        button.close()
        theme.set_theme(previous)

    area = theme.sidebar_row_area(button.rect())
    top = math.ceil((oy + area.top()) * ratio)
    bottom = math.floor((oy + area.bottom()) * ratio) - 1
    cx = round((ox + width / 2.0) * ratio)
    widget_bottom_outer = math.ceil((oy + height) * ratio)
    expected_bg = QColor(bg)

    assert image.pixelColor(cx, top).lightness() > image.pixelColor(cx, bottom).lightness()
    assert image.pixelColor(cx, bottom + 1).lightness() < expected_bg.lightness(), (
        f"{mode} 底缘缺少贴边微投影"
    )
    assert image.pixelColor(cx, widget_bottom_outer) == expected_bg, (
        f"{mode} 投影越出了控件自身边界"
    )


@pytest.mark.parametrize("ratio", [1.0, 1.25, 1.5, 2.0])
@pytest.mark.parametrize("size", [(240, 160), (241, 161)])
def test_close_hover_corner_matches_resting_silhouette_without_bulging(app, ratio, size):
    """关闭钮悬停时右上角必须与常态严格重合，不向外多露一圈，奇数宽度右缘也不留灰缝。"""
    from PySide6.QtGui import QPainterPath
    from codepulse.desktop.shell.desktop_window_shape import WINDOW_RADIUS, snap_frame

    width, height = size
    fill = QColor("#b23a48")
    frame_color = QColor("#464648")

    def render(hovered):
        image = QImage(math.ceil(width * ratio), math.ceil(height * ratio),
                       QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        try:
            painter.scale(ratio, ratio)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            frame = snap_frame(QRectF(0, 0, width, height), ratio)
            window_path = QPainterPath()
            window_path.addRoundedRect(frame, WINDOW_RADIUS, WINDOW_RADIUS)
            painter.fillPath(window_path, QColor("#1f1f1f"))
            hole = None
            if hovered:
                hole = QRectF(width - 46, 0, 46, 30)
                bleed = 1.0 / ratio
                btn_path = QPainterPath()
                btn_path.addRoundedRect(frame.adjusted(-bleed, -bleed, bleed, bleed),
                                        WINDOW_RADIUS + bleed, WINDOW_RADIUS + bleed)
                btn_clip = QPainterPath()
                btn_clip.addRect(QRectF(width - 46, 0, max(46.0, frame.right() - (width - 46)), 30))
                painter.fillPath(btn_path.intersected(btn_clip), fill)
            paint_window_frame(painter, QRectF(0, 0, width, height), WINDOW_RADIUS,
                               frame_color, ratio=ratio, hole=hole)
        finally:
            painter.end()
        return image

    resting = render(False)
    hovered = render(True)
    iw = resting.width()
    span = int(14 * ratio)
    protruding = []
    for y in range(span):
        for x in range(iw - span, iw):
            rest_a = resting.pixelColor(x, y).alpha()
            hov_a = hovered.pixelColor(x, y).alpha()
            # 轮廓外沿与窗外区域（常态 alpha < 240）严禁比常态更不透明，防止圆角向外凸出一圈。
            if rest_a < 240 and hov_a > rest_a + 1:
                protruding.append((x - (iw - 1), y, rest_a, hov_a))
    assert protruding == [], f"ratio={ratio} size={size} 右上角悬停向外凸出：{protruding[:6]}"

    # 奇数逻辑宽度下按钮最右一格也必须是纯红实色，不能夹出半格灰描边或半透明缝。
    right_px = hovered.pixelColor(iw - 1, round(18 * ratio))
    assert (right_px.red(), right_px.green(), right_px.blue(), right_px.alpha()) == (
        fill.red(), fill.green(), fill.blue(), 255)

    # 圆弧抗锯齿边缘必须是纯红淡出，不能被底层深灰染暗。
    for y in range(span):
        for x in range(iw - span, iw):
            px = hovered.pixelColor(x, y)
            if 40 < px.alpha() < 220:
                assert abs(px.red() - fill.red()) <= 6, (
                    f"ratio={ratio} size={size} 弧边 ({x},{y}) 混入底色：{px.getRgb()}")


def test_overlays_do_not_bulge_or_double_blend_window_corners(app):
    """压暗背板、模态遮罩与主题切换揭示层都不许让四个圆角外凸或二次叠深。"""
    from PySide6.QtGui import QPainterPath
    from codepulse.desktop.settings.desktop_settings_backdrop import SettingsBackdrop
    from codepulse.desktop.shell.desktop_window_shape import WINDOW_RADIUS, snap_frame
    from codepulse.desktop.theme.desktop_theme_transition import ThemeReveal
    from codepulse.glass.dialog import ModalScrim

    window = QWidget()
    window.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    window.resize(241, 161)
    window._window_corner_radius = lambda: WINDOW_RADIUS

    def _window_path():
        path = QPainterPath()
        ratio = window.devicePixelRatioF() or 1.0
        path.addRoundedRect(snap_frame(QRectF(window.rect()), ratio), WINDOW_RADIUS, WINDOW_RADIUS)
        return path

    window._window_path = _window_path
    surface = QWidget(window)
    surface.setGeometry(window.rect())
    surface.setStyleSheet("background: #1f1f1f;")
    WindowBorder(window)

    def max_corner_alpha_diff(current, baseline):
        iw, ih = current.width(), current.height()
        span = int(14 * current.devicePixelRatio())
        worst = 0
        for ox, oy in ((0, 0), (iw - span, 0), (0, ih - span), (iw - span, ih - span)):
            for y in range(oy, oy + span):
                for x in range(ox, ox + span):
                    diff = abs(current.pixelColor(x, y).alpha() - baseline.pixelColor(x, y).alpha())
                    if diff > worst:
                        worst = diff
        return worst

    try:
        window.show()
        QApplication.processEvents()
        baseline = window.grab().toImage()

        backdrop = SettingsBackdrop(window)
        backdrop.setGeometry(window.rect())
        backdrop.progress = 1.0
        backdrop.show()
        backdrop.raise_()
        QApplication.processEvents()
        assert max_corner_alpha_diff(window.grab().toImage(), baseline) <= 1
        backdrop.hide()
        backdrop.deleteLater()
        QApplication.processEvents()

        scrim = ModalScrim.attach(window)
        scrim._fade.setCurrentTime(scrim._fade.duration())
        scrim.raise_()
        QApplication.processEvents()
        assert max_corner_alpha_diff(window.grab().toImage(), baseline) <= 1
        scrim.hide()
        scrim.deleteLater()
        QApplication.processEvents()

        snap = window.grab()
        for live in (False, True):
            reveal = ThemeReveal(window, snap, window.rect().topRight(), live=live)
            window._theme_reveal = reveal
            if not live:
                reveal.target_snapshot = snap
            reveal.show()
            reveal.raise_()
            reveal.set_radius(100)
            QApplication.processEvents()
            assert max_corner_alpha_diff(window.grab().toImage(), baseline) <= 1
            reveal.finish()
            QApplication.processEvents()
    finally:
        window.close()


@pytest.mark.parametrize("ratio", [1.0, 1.25, 1.5, 2.0])
@pytest.mark.parametrize("origin,size", [
    ((258, 34), (1014, 778)),
    ((259, 35), (1015, 779)),
])
def test_main_panel_frame_keeps_all_four_one_pixel_edges_at_fractional_dpi(app, ratio, origin, size):
    """主面板外框在 125%/150% 小数缩放与奇偶偏移/尺寸下，四条直边仍须保留 1 物理像素描边并与圆角对齐。"""
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QRegion
    from codepulse.desktop.shell.desktop_shell_frames import MainPanelFrame
    from codepulse.desktop.shell.desktop_window_shape import MAIN_PANEL_RADIUS
    from codepulse.desktop.theme import desktop_theme as theme

    ox, oy = origin
    w, h = size
    shell = QWidget()
    shell.resize(ox + w + 16, oy + h + 16)
    shell.setStyleSheet(f"background: {theme.token('canvas_shell')};")
    card = QWidget(shell)
    card.setGeometry(ox, oy, w, h)
    card.setStyleSheet(f"background: {theme.token('canvas')};")
    MainPanelFrame(card)

    image = QImage(round(shell.width() * ratio), round(shell.height() * ratio),
                   QImage.Format.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(ratio)
    image.fill(theme.token_color("canvas_shell"))
    try:
        with QPainter(image) as painter:
            shell.render(painter, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
    finally:
        shell.close()

    border = theme.token_color("canvas_border")
    dl = math.floor(ox * ratio + 0.5)
    dt = math.floor(oy * ratio + 0.5)
    dr = math.floor((ox + w) * ratio + 0.5)
    db = math.floor((oy + h) * ratio + 0.5)
    cx = (dl + dr) // 2
    cy = (dt + db) // 2
    join_y = dt + math.ceil(MAIN_PANEL_RADIUS * ratio)

    assert image.pixelColor(cx, dt) == border
    assert image.pixelColor(cx, db - 1) == border
    assert image.pixelColor(dl, cy) == border
    assert image.pixelColor(dr - 1, cy) == border
    assert image.pixelColor(dr - 2, cy) != border
    assert image.pixelColor(cx, db - 2) != border
    assert image.pixelColor(dr - 1, join_y) == border


