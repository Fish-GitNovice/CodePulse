"""Composer and action button geometry, colors and drawing primitives."""
from __future__ import annotations

import math

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath

from codepulse.desktop.theme import desktop_theme as theme


# 发送按钮色阶：纯圆形精工表冠主钮，摒弃旧版顶部发白塑料高光弧，改用工作室丝缎径向光影
# 与 1 物理像素精密内倒角切边：浅色就绪为缎面钢琴曜石黑 / 深色就绪为温润铂金瓷白，
# 空输入态走与输入卡同源的沉静微凹曜石 / 柔雾白圆盘，运行中补充/排队发送用液态宝石钴蓝，
# 停止态为纯圆基座内嵌迷你超椭圆珊瑚红内核，悬停绽放宝石绯红。
SEND_FILL = QColor("#212633")
SEND_FILL_HOVER = QColor("#333a4c")
SEND_FILL_PRESSED = QColor("#0d0f16")
SEND_FILL_DARK = QColor("#edf0f8")
SEND_FILL_DARK_HOVER = QColor("#fafcff")
SEND_FILL_DARK_PRESSED = QColor("#c1c9db")
SEND_QUEUE_LIGHT = QColor("#356df0")
SEND_QUEUE_LIGHT_HOVER = QColor("#4e83fb")
SEND_QUEUE_LIGHT_PRESSED = QColor("#183fad")
SEND_QUEUE_DARK = QColor("#5271f6")
SEND_QUEUE_DARK_HOVER = QColor("#6d8bfd")
SEND_QUEUE_DARK_PRESSED = QColor("#324bc4")
# 空输入时发送钮与冷黑曜石 / 纸白输入卡同色系收口，保留精工微凹层次与微雕箭矢。
SEND_IDLE_DARK = QColor("#1b1e27")
SEND_IDLE_LIGHT = QColor("#edeff4")

# composerFlat 胶囊的设计高，GlassSelector._sync_selector_height 与发送圆钮共用
# 这一个数：圆钮要跟胶囊同高，两处必须同源。
FLAT_PILL_HEIGHT = 28
# 发送/停止圆钮的盒子边长：圆面绘制时四周各内缩 1.5×档位（按下 2×档位）留抗锯齿
# 余量，所以盒子按「胶囊设计高 + 3」登记，圆面直径才正好等于胶囊高度——
# 默认档 27 盒 → 24 圆面 vs 24 胶囊；18 号档 35 盒 → 31 圆面 vs 31 胶囊。
SEND_ROUND_BUTTON = FLAT_PILL_HEIGHT + 3

# composer 卡片那一圈 1px 细线。深色档统一对齐左侧面板边框 #20222a（冷黑曜石色系），四边一致；
# 浅色档取轻盈清晰的中性冷灰，勾出细腻的浮层轮廓。
COMPOSER_OUTLINE_DARK = QColor("#20222a")
COMPOSER_OUTLINE_DARK_BOTTOM = QColor("#20222a")
COMPOSER_OUTLINE_LIGHT = QColor("#dcdce1")
COMPOSER_OUTLINE_LIGHT_BOTTOM = QColor("#d0d0d6")


def composer_outline() -> QColor:
    """composer 卡片描边主色：跟着当前档位走。"""
    return theme.token_color("sidebar_border") if theme.is_dark() else COMPOSER_OUTLINE_LIGHT


def composer_outline_brush(rect: QRectF) -> QColor | QLinearGradient:
    """composer 1px 轮廓画刷：深色档对齐左侧面板边框色，浅色档保留柔和微光。"""
    if theme.is_dark():
        return theme.token_color("sidebar_border")
    grad = QLinearGradient(0.0, rect.top(), 0.0, rect.bottom())
    grad.setColorAt(0.0, COMPOSER_OUTLINE_LIGHT)
    grad.setColorAt(0.5, QColor("#d6d6dc"))
    grad.setColorAt(1.0, COMPOSER_OUTLINE_LIGHT_BOTTOM)
    return grad


def _widget_device_bounds(painter: QPainter, rect: QRectF) -> tuple[QRectF, float]:
    """把控件矩形对齐到设备像素网格**内侧**，避免 125%/150% 缩放下四边被剪掉半格。"""
    from codepulse.desktop.theme.desktop_ui import paint_device_ratio

    ratio = paint_device_ratio(painter)
    # 必须优先读 deviceTransform：paintEvent 中 combinedTransform 不含控件相对后备缓冲的偏移，
    # 150% 缩放下控件落在 .5 物理像素时会导致顶边被半剪、边线发暗且拐角跳变。
    xform = painter.deviceTransform()
    if xform.isRotating() or xform.m11() <= 0 or xform.m22() <= 0:
        xform = painter.combinedTransform()
    sx = float(xform.m11()) or ratio
    sy = float(xform.m22()) or ratio
    tl = xform.map(rect.topLeft())
    br = xform.map(rect.bottomRight())
    eps = 1e-4
    left = rect.left() + (math.ceil(tl.x() - eps) - tl.x()) / sx
    top = rect.top() + (math.ceil(tl.y() - eps) - tl.y()) / sy
    right = rect.right() - (br.x() - math.floor(br.x() + eps)) / sx
    bottom = rect.bottom() - (br.y() - math.floor(br.y() + eps)) / sy
    return QRectF(left, top, max(0.0, right - left), max(0.0, bottom - top)), ratio


def send_fill(hover: bool = False, *, pressed: bool = False, queue: bool = False) -> QColor:
    """发送圆底的填充色：正常就绪走高对比中性色，运行中补充发送走强调蓝。"""
    dark = theme.is_dark()
    if queue:
        if pressed:
            return SEND_QUEUE_DARK_PRESSED if dark else SEND_QUEUE_LIGHT_PRESSED
        if hover:
            return SEND_QUEUE_DARK_HOVER if dark else SEND_QUEUE_LIGHT_HOVER
        return SEND_QUEUE_DARK if dark else SEND_QUEUE_LIGHT
    if dark:
        if pressed:
            return SEND_FILL_DARK_PRESSED
        return SEND_FILL_DARK_HOVER if hover else SEND_FILL_DARK
    if pressed:
        return SEND_FILL_PRESSED
    return SEND_FILL_HOVER if hover else SEND_FILL


def _blend_color(a: QColor, b: QColor, t: float) -> QColor:
    """Linear RGBA interpolation between two QColors."""
    t = max(0.0, min(1.0, float(t)))
    if t <= 0.0:
        return QColor(a)
    if t >= 1.0:
        return QColor(b)
    return QColor(
        round(a.red() + (b.red() - a.red()) * t),
        round(a.green() + (b.green() - a.green()) * t),
        round(a.blue() + (b.blue() - a.blue()) * t),
        round(a.alpha() + (b.alpha() - a.alpha()) * t),
    )


def _unit_superellipse_points(exponent: float, samples: int = 64) -> tuple[tuple[float, float], ...]:
    """Precompute unit Lamé superellipse vertices (|x|^n + |y|^n = 1) once at import time."""
    inv_n = 2.0 / exponent
    pts: list[tuple[float, float]] = []
    for i in range(samples):
        theta = (2.0 * math.pi * i) / samples
        ct = math.cos(theta)
        st = math.sin(theta)
        ux = (abs(ct) ** inv_n) * (1.0 if ct >= 0.0 else -1.0)
        uy = (abs(st) ** inv_n) * (1.0 if st >= 0.0 else -1.0)
        pts.append((ux, uy))
    return tuple(pts)


# 停止态中心核使用微圆润的迷你超椭圆（指数 4.2），嵌入纯圆基座中更显精致温润。
_SQUIRCLE_UNIT_STOP_CORE = _unit_superellipse_points(4.2, 64)


def _superellipse_path(rect: QRectF, unit_pts: tuple[tuple[float, float], ...] = _SQUIRCLE_UNIT_STOP_CORE) -> QPainterPath:
    """Build a G2-continuous superellipse path fitting `rect` with zero per-paint trigonometry."""
    rx = rect.width() * 0.5
    ry = rect.height() * 0.5
    path = QPainterPath()
    if rx <= 0.0 or ry <= 0.0:
        return path
    cx = rect.center().x()
    cy = rect.center().y()
    ux0, uy0 = unit_pts[0]
    path.moveTo(cx + rx * ux0, cy + ry * uy0)
    for ux, uy in unit_pts[1:]:
        path.lineTo(cx + rx * ux, cy + ry * uy)
    path.closeSubpath()
    return path


def _concentric_circle_ring(outer: QRectF, thickness: float) -> QPainterPath:
    """Build an OddEvenFill concentric ring locked strictly inside `outer`."""
    inner = outer.adjusted(thickness, thickness, -thickness, -thickness)
    ring = QPainterPath()
    ring.setFillRule(Qt.FillRule.OddEvenFill)
    ring.addEllipse(outer)
    if inner.width() > 0.0 and inner.height() > 0.0:
        ring.addEllipse(inner)
    return ring


def _paint_circle_rim(painter: QPainter, outer: QRectF, dpr: float,
                      top_color: QColor, bottom_color: QColor | None = None,
                      *, mid_color: QColor | None = None, px_width: float = 1.0) -> None:
    """Paint a crisp physical-pixel inner hairline bevel strictly inside a circular edge."""
    thickness = px_width / max(1.0, dpr)
    ring = _concentric_circle_ring(outer, thickness)
    if mid_color is None and (bottom_color is None or bottom_color == top_color):
        brush = top_color
    else:
        grad = QLinearGradient(outer.center().x(), outer.top(), outer.center().x(), outer.bottom())
        grad.setColorAt(0.0, top_color)
        if mid_color is not None:
            grad.setColorAt(0.48, mid_color)
        grad.setColorAt(1.0, bottom_color if bottom_color is not None else top_color)
        brush = grad
    painter.fillPath(ring, brush)


def _paint_circle_ambient(painter: QPainter, disc: QRectF, color: QColor, *,
                          dy: float = 0.0, spread: float = 1.5) -> None:
    """Paint a layered soft circular contact shadow or studio halo strictly inside the button margin."""
    if color.alpha() <= 0 or spread <= 0.0:
        return
    steps = 5
    painter.setPen(Qt.PenStyle.NoPen)
    for i in range(steps, 0, -1):
        frac = i / steps
        pad = spread * frac
        halo = disc.adjusted(-pad, -pad + dy * frac, pad, pad + dy * frac)
        alpha = round(color.alpha() * ((1.0 - frac) ** 1.35) * 0.55)
        if alpha > 0:
            painter.setBrush(QColor(color.red(), color.green(), color.blue(), alpha))
            painter.drawEllipse(halo)


def _snap_stroke_center(coord: float, stroke: float, dpr: float) -> float:
    """Snap a vertical/horizontal stroke centerline onto the physical pixel grid."""
    phys_w = round(stroke * dpr)
    if phys_w % 2 == 1:
        return (round(coord * dpr - 0.5) + 0.5) / dpr
    return round(coord * dpr) / dpr


def _paint_send_arrow(painter: QPainter, cx: float, cy: float, unit: float, dpr: float,
                      color: QColor, *, stroke_w: float, scale: float = 1.0,
                      y_offset: float = 0.0) -> None:
    """Draw a single-path precision-sculpted upward arrow (zero stroke-cap bloat, crisp optical balance)."""
    s = unit * scale
    # Stem half-width tracks requested stroke weight so idle feels refined & ready feels authoritative.
    sw = max(0.72, stroke_w * 0.45) * s
    ax = _snap_stroke_center(cx, sw * 2.0, dpr)
    ay = cy + y_offset * unit - 0.12 * s

    p = QPainterPath()
    # Micro-rounded precision apex
    p.moveTo(ax, ay - 5.3 * s)
    # Slightly concave aerospace upper blade sweeping smoothly to right wingtip
    p.cubicTo(ax + 0.48 * s, ay - 5.3 * s, ax + 2.75 * s, ay - 2.5 * s, ax + 4.55 * s, ay - 0.72 * s)
    # Crisp rounded wingtip
    p.cubicTo(ax + 4.92 * s, ay - 0.34 * s, ax + 4.48 * s, ay + 0.38 * s, ax + 3.85 * s, ay + 0.24 * s)
    # Clean upward-swept under-wing meeting tapered stem
    p.cubicTo(ax + 2.95 * s, ay + 0.04 * s, ax + 1.8 * s, ay - 0.95 * s, ax + sw, ay - 1.82 * s)
    # Slender stem tapering subtly to rounded foot
    p.lineTo(ax + sw * 0.92, ay + 4.45 * s)
    p.cubicTo(ax + sw * 0.92, ay + 5.0 * s, ax + sw * 0.45, ay + 5.28 * s, ax, ay + 5.28 * s)
    p.cubicTo(ax - sw * 0.45, ay + 5.28 * s, ax - sw * 0.92, ay + 5.0 * s, ax - sw * 0.92, ay + 4.45 * s)
    # Mirror left stem & wing back to apex
    p.lineTo(ax - sw, ay - 1.82 * s)
    p.cubicTo(ax - 1.8 * s, ay - 0.95 * s, ax - 2.95 * s, ay + 0.04 * s, ax - 3.85 * s, ay + 0.24 * s)
    p.cubicTo(ax - 4.48 * s, ay + 0.38 * s, ax - 4.92 * s, ay - 0.34 * s, ax - 4.55 * s, ay - 0.72 * s)
    p.cubicTo(ax - 2.75 * s, ay - 2.5 * s, ax - 0.48 * s, ay - 5.3 * s, ax, ay - 5.3 * s)
    p.closeSubpath()

    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(color)
    painter.drawPath(p)

# composer 工具条上的裸选择器统一用同一套内边距。文字/图标作为一组在胶囊里
# 居中，避免「均匀」「完全访问」这类短标签贴着左边、看上去歪歪扭扭。
FLAT_SELECTOR_PAD = 8
FLAT_SELECTOR_ICON = 14
FLAT_SELECTOR_ICON_GAP = 5
FLAT_SELECTOR_ARROW = 13
# 字宽取整/字距会让「刚好等于 sizeHint」的文本被省略号截掉，留几像素余量。
FLAT_SELECTOR_SLACK = 3
