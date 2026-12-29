"""液态玻璃控件：面板、按钮、权限/模型弹窗与下拉选择器。"""
from __future__ import annotations

from contextlib import nullcontext
import math
import time

from PySide6.QtCore import (
    QEasingCurve, QEvent, QPoint, QPointF, Property, QRect, QRectF,
    QSize, Qt, QTimer, QVariantAnimation, Signal,
)
from PySide6.QtGui import (
    QColor, QCursor, QFontMetricsF, QIcon, QLinearGradient, QPainter, QPainterPath, QPen, QPolygonF, QRadialGradient,
)
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLineEdit, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_typography import ui_px, set_ui_height
from codepulse.desktop.theme.desktop_popup import (
    POPUP_MARGIN, POPUP_MAX_WIDTH, POPUP_ROW_HEIGHT, PopupToggle, WhitePopup, popup_font, popup_open,
)
from codepulse.desktop.theme.desktop_spinner import PERIOD as SPIN_PERIOD, paint_spinner
from codepulse.desktop.theme.desktop_tooltip import TIP_SIDE_PROPERTY
from codepulse.desktop.theme.desktop_typography import control_font
from codepulse.desktop.theme.desktop_ui import (
    ChevronAnimator, HoverSuppressionMixin, KeyboardFocusMixin, elide, paint_device_ratio, snap_frame, ui_font,
)
from .surface import centered_label, label, paint_lens, paint_panel_surface, permission_icon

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


class LiquidPanel(QFrame):
    _STATIC_SURFACE_NAMES = frozenset({
        "composer", "fileAttachmentChip", "stage", "transcriptCard",
        "workspacePanel", "sideRail", "mainPanel",
    })

    def __init__(self, *, radius=25, strength=.8):
        super().__init__()
        self.radius, self.strength = radius, strength
        self._hovered = False
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def _uses_hover_lens(self) -> bool:
        return self.objectName() not in self._STATIC_SURFACE_NAMES

    def enterEvent(self, event):
        if self._uses_hover_lens():
            self._hovered = True
            self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        if self._hovered:
            self._hovered = False
            self.update()
        elif self._uses_hover_lens():
            self.update()
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._hovered = False
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            if not self._hovered and self._uses_hover_lens():
                self._hovered = True
                self.update()
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            if self._hovered:
                self._hovered = False
                self.update()
        return super().event(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            name = self.objectName()
            if name == "fileAttachmentChip":
                if theme.paint_animation_surface(self, painter, self.rect(), self.radius):
                    return
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                theme.paint_surface(painter, self.rect(), self.radius,
                                    fill=theme.token_color("field"),
                                    border=None)
                return
            if paint_panel_surface(self, painter, name):
                return
            if name == "composer":
                self._paint_composer(painter)
                return
            # 附件芯片 / 文件夹芯片是画在白色卡上的玻璃，取色也得按浅色档来。
            lens = theme.light_surface() if self.property("lightIsland") else nullcontext()
            with lens:
                paint_lens(painter, self.rect(), self.radius, strength=self.strength,
                           hover=(self._hovered or self.underMouse()))

    def _paint_composer(self, painter):
        """A uniform paper surface with a concentric 1-device-pixel hairline outline."""
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        frame = QRectF(self.rect())
        if theme.paint_animation_surface(self, painter, frame, self.radius, backdrop=True):
            if self.property("attachmentDropActive"):
                theme.paint_outline(painter, frame, self.radius, 'focus')
            return
        outer, ratio = _widget_device_bounds(painter, frame)
        r = min(float(self.radius), outer.width() / 2.0, outer.height() / 2.0)
        d = 1.0 / ratio
        inner = outer.adjusted(d, d, -d, -d)
        r_inner = max(0.0, r - d)

        fill_path = QPainterPath()
        fill_path.addRoundedRect(outer, r, r)
        drop_active = bool(self.property("attachmentDropActive"))
        fill = theme.token_color("selected" if drop_active else ("sidebar" if theme.is_dark() else "sheet"))
        painter.fillPath(fill_path, fill)

        ring = QPainterPath()
        ring.setFillRule(Qt.FillRule.OddEvenFill)
        ring.addRoundedRect(outer, r, r)
        if inner.width() > 0 and inner.height() > 0:
            ring.addRoundedRect(inner, r_inner, r_inner)
        brush = theme.token_color("focus") if drop_active else composer_outline_brush(outer)
        painter.fillPath(ring, brush)

    def paint_composer_glow(self, painter, bounds):
        """Paint outside the card on its stage, keeping text sharp and layout intact."""
        # 14 层极淡的同心辉光只跟卡片尺寸/圆角/主题有关：横向上中间直边处处相等，
        # 拆成「左圆角 + 拉伸中段 + 右圆角」三段贴图后，面板拖动改宽时不再每像素
        # 重算 24 层高斯模糊（零位图重建）。
        from codepulse.desktop.theme.desktop_ui import cached_overlay_pixmap, paint_device_ratio
        dark = theme.is_dark()
        card = theme.inside_stroke_rect(painter, bounds, 0).translated(0, 5 if dark else 2)
        pad = 18
        dpr = paint_device_ratio(painter)
        cap = pad + math.ceil(self.radius) + pad
        mid = 4
        if card.width() >= 2 * cap - 2 * pad + mid:
            tpl_w = 2 * cap + mid
            tpl_h = card.height() + 2 * pad
            image = cached_overlay_pixmap(
                ('composerGlow3', round(card.height()), self.radius,
                 dark, round(dpr, 3)),
                QSize(math.ceil(tpl_w), math.ceil(tpl_h)), dpr,
                lambda p: _paint_glow_layers(
                    p, QRectF(pad, pad, tpl_w - 2 * pad, card.height()),
                    self.radius, dark))
            left = card.left() - pad
            top = card.top() - pad
            total_w = card.width() + 2 * pad
            total_h = card.height() + 2 * pad
            src_h = image.height()
            cap_px = cap * dpr
            mid_px = mid * dpr
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.drawImage(
                QRectF(left, top, cap, total_h), image,
                QRectF(0, 0, cap_px, src_h))
            painter.drawImage(
                QRectF(left + cap, top, total_w - 2 * cap, total_h), image,
                QRectF(cap_px, 0, mid_px, src_h))
            painter.drawImage(
                QRectF(left + total_w - cap, top, cap, total_h), image,
                QRectF(cap_px + mid_px, 0, cap_px, src_h))
            painter.restore()
            return
        image = cached_overlay_pixmap(
            ('composerGlow', round(card.width()), round(card.height()), self.radius,
             theme.is_dark(), round(dpr, 3)),
            card.size() + QSize(2 * pad, 2 * pad), dpr,
            lambda p: _paint_glow_layers(p, QRectF(pad, pad, card.width(), card.height()),
                                         self.radius, theme.is_dark()))
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawImage(QPointF(card.left() - pad, card.top() - pad), image)
        painter.restore()


def _paint_glow_layers(painter, card, radius, dark):
    """输入卡外围的一圈柔和环境投影（深色档向右下微沉，顶边保持干净无暗晕）。"""
    theme.paint_gaussian_shadow_layers(
        painter, card, float(radius), 15.0 if dark else 7.0,
        88.0 if dark else 15.0, dy=3.7 if dark else 0.8,
        sigma=4.8 if dark else 2.4, steps=24,
    )


class LiquidButton(KeyboardFocusMixin, QPushButton):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self._clicked_hover = False
        self._hover_reset_timer = None
        # 「＋」↔「×」的当前角度（度）。0 = 加号，45 = 叉号，中间是过渡帧。
        self._glyph_angle = 0.0
        self._glyph_anim = None
        # 发送/停止主钮的平滑悬停、按压与唤醒微抬进度（0~1），以及解析态旋转光弧计时器。
        self._send_hover_t = 0.0
        self._send_press_t = 0.0
        self._send_wake_t = 1.0
        self._send_hover_anim = None
        self._send_press_anim = None
        self._send_wake_anim = None
        self._spin_timer = None
        self._spin_started = None
        self.pressed.connect(self._hold_clicked_hover)
        self.pressed.connect(self._on_action_pressed)
        self.released.connect(self._on_action_released)

    # ── 「＋」↔「×」旋转动画 ─────────────────────────────────────
    #
    # 「＋」绕中心转 45° 端点正好落在旧版「×」的位置（5.5/√2 ≈ 3.9），
    # 所以动画只转角度：不换笔画、不换大小，endOfTransition 不会跳变。
    # 触发点是 `menuOpen` 属性变化（`_sync_add_button_open` 唯一写入口），
    # Qt 的 setProperty 会同步派发 PropertyChange，在这里起动画就行。
    ADD_GLYPH_ANIM_MS = 240
    SEND_HOVER_ANIM_MS = 145
    SEND_PRESS_ANIM_MS = 85
    SEND_WAKE_ANIM_MS = 180
    SEND_SPIN_INTERVAL_MS = 33

    def _is_action_circle(self) -> bool:
        return self.objectName() in {"send", "stop"}

    def _animate_action_scalar(
        self,
        value_attr: str,
        anim_attr: str,
        target: float,
        duration_ms: int,
        *,
        easing: QEasingCurve.Type = QEasingCurve.Type.OutCubic,
    ) -> None:
        anim = getattr(self, anim_attr)
        setattr(self, anim_attr, None)
        if anim is not None:
            anim.stop()
        start = float(getattr(self, value_attr))
        if not self.isVisible() or abs(target - start) < 0.005:
            setattr(self, value_attr, target)
            self.update()
            return
        anim = QVariantAnimation(self)
        anim.setStartValue(start)
        anim.setEndValue(target)
        anim.setDuration(duration_ms)
        anim.setEasingCurve(easing)

        def _step(value):
            setattr(self, value_attr, float(value))
            self.update()

        def _finish():
            if getattr(self, anim_attr) is anim:
                setattr(self, anim_attr, None)
                setattr(self, value_attr, target)
                self.update()

        anim.valueChanged.connect(_step)
        anim.finished.connect(_finish)
        setattr(self, anim_attr, anim)
        anim.start()

    def _reset_action_feedback(self) -> None:
        for anim_attr in ("_send_hover_anim", "_send_press_anim", "_send_wake_anim"):
            anim = getattr(self, anim_attr)
            setattr(self, anim_attr, None)
            if anim is not None:
                anim.stop()
        self._send_hover_t = 0.0
        self._send_press_t = 0.0
        self._send_wake_t = 1.0

    def _sync_action_cursor(self) -> None:
        if not self._is_action_circle():
            return
        want = Qt.CursorShape.PointingHandCursor if self.isEnabled() else Qt.CursorShape.ArrowCursor
        if self.cursor().shape() != want:
            self.setCursor(want)

    def _needs_action_spinner(self) -> bool:
        if not self.isVisible():
            return False
        return (
            self.objectName() == "send"
            and not self.isEnabled()
            and str(self.property("sendState") or "") == "preparing"
        )

    def _stop_action_spinner(self) -> None:
        if self._spin_timer is not None and self._spin_timer.isActive():
            self._spin_timer.stop()
        self._spin_started = None

    def _sync_action_spinner(self) -> None:
        if self._needs_action_spinner():
            if self._spin_started is None:
                self._spin_started = time.monotonic()
            if self._spin_timer is None:
                self._spin_timer = QTimer(self)
                self._spin_timer.setInterval(self.SEND_SPIN_INTERVAL_MS)
                self._spin_timer.timeout.connect(self._on_action_spin_tick)
            if not self._spin_timer.isActive():
                self._spin_timer.start()
        else:
            self._stop_action_spinner()

    def _on_action_spin_tick(self) -> None:
        if not self._needs_action_spinner():
            self._stop_action_spinner()
            return
        self.update()

    def _on_action_pressed(self) -> None:
        if self._is_action_circle() and self.isEnabled():
            self._animate_action_scalar("_send_press_t", "_send_press_anim", 1.0, self.SEND_PRESS_ANIM_MS)

    def _on_action_released(self) -> None:
        if self._is_action_circle():
            self._animate_action_scalar("_send_press_t", "_send_press_anim", 0.0, self.SEND_PRESS_ANIM_MS)

    def event(self, event):
        kind = event.type()
        if kind == QEvent.Type.DynamicPropertyChange:
            prop = event.propertyName()
            if prop == "menuOpen":
                self._animate_add_glyph(45.0 if bool(self.property("menuOpen")) else 0.0)
            elif prop == "sendState" and self._is_action_circle():
                self._sync_action_spinner()
                self.update()
        elif kind == QEvent.Type.HoverEnter and self._is_action_circle() and self.isEnabled():
            self._animate_action_scalar("_send_hover_t", "_send_hover_anim", 1.0, self.SEND_HOVER_ANIM_MS)
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate) and self._is_action_circle():
            self._animate_action_scalar("_send_hover_t", "_send_hover_anim", 0.0, self.SEND_HOVER_ANIM_MS)
            if not self.isDown() and (self._send_press_t > 0.0 or self._send_press_anim is not None):
                self._animate_action_scalar("_send_press_t", "_send_press_anim", 0.0, self.SEND_PRESS_ANIM_MS)
        return super().event(event)

    def changeEvent(self, event):
        if event.type() == QEvent.Type.EnabledChange and self._is_action_circle():
            self._sync_action_cursor()
            if not self.isEnabled():
                self._reset_action_feedback()
            elif self.objectName() == "send" and self.isVisible():
                # 输入从空变为可发时触发箭矢微抬弹性动效（底色立即切换保证零延迟反馈）
                self._send_wake_t = 0.0
                self._animate_action_scalar(
                    "_send_wake_t", "_send_wake_anim", 1.0, self.SEND_WAKE_ANIM_MS,
                    easing=QEasingCurve.Type.OutBack,
                )
            self._sync_action_spinner()
            self.update()
        super().changeEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        if self._is_action_circle():
            self._sync_action_cursor()
            self._sync_action_spinner()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        if self._is_action_circle():
            self.update()

    def _animate_add_glyph(self, target):
        """把加号缓动到 `target` 角度；快速连点时从当前角度折返，不从头走。"""
        if self.objectName() != "addAttachment":
            self._glyph_angle = target
            return
        anim, self._glyph_anim = self._glyph_anim, None
        if anim is not None:
            # stop() 同样会发 finished：先摘引用，旧 target 就不会再被应用。
            anim.stop()
        start = self._glyph_angle
        if abs(target - start) < .01:
            self._glyph_angle = target
            self.update()
            return
        anim = QVariantAnimation(self)
        anim.setStartValue(start)
        anim.setEndValue(target)
        anim.setDuration(self.ADD_GLYPH_ANIM_MS)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.valueChanged.connect(
            lambda value: self._set_glyph_angle(float(value)))

        def _finish():
            if self._glyph_anim is anim:
                self._glyph_anim = None
                self._set_glyph_angle(target)

        anim.finished.connect(_finish)
        self._glyph_anim = anim
        anim.start()

    def _set_glyph_angle(self, angle):
        self._glyph_angle = angle
        self.update()

    def _hold_clicked_hover(self):
        if self.objectName() != "addAttachment" or not self.isEnabled() \
                or not self.rect().contains(self.mapFromGlobal(QCursor.pos())):
            return
        self._clicked_hover = True
        if self._hover_reset_timer is None:
            self._hover_reset_timer = QTimer(self)
            self._hover_reset_timer.setInterval(50)
            self._hover_reset_timer.timeout.connect(self._check_clicked_hover)
        self._hover_reset_timer.start()
        self.update()

    def _check_clicked_hover(self):
        # Popup grabs can emit Leave while the pointer is still over its button.
        # Track the actual pointer only while this click state is active.
        if not self.isVisible() or not self.isEnabled() \
                or not self.rect().contains(self.mapFromGlobal(QCursor.pos())):
            self._reset_clicked_hover()

    def _reset_clicked_hover(self):
        self._clicked_hover = False
        if self._hover_reset_timer is not None:
            self._hover_reset_timer.stop()
        self.update()

    def leaveEvent(self, event):
        if self._clicked_hover:
            self._check_clicked_hover()
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._reset_clicked_hover()
        self._reset_action_feedback()
        self._stop_action_spinner()
        super().hideEvent(event)

    def paintEvent(self, event):
        """`lightIsland` 属性的按钮画在 composer 白卡上，墨色按浅色档取。"""
        if self.property("lightIsland"):
            with theme.light_surface():
                self._paint_button(event)
            return
        self._paint_button(event)

    def _paint_button(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            name = self.objectName()
            if name in {"windowButton", "closeButton"}:
                # Clip full-height segments to the shared outer capsule. There
                # are no inset mini-capsules or spaces between the hit areas.
                panel = self.parentWidget()
                outline = QPainterPath()
                area = theme.inside_stroke_rect(
                    painter, QRectF(panel.rect()).translated(-self.x(), -self.y()), 2.0)
                outline.addRoundedRect(area, panel.radius, panel.radius)
                painter.setClipPath(outline)
                active = self.underMouse() or self.hasFocus()
                if active:
                    painter.fillRect(self.rect(), theme.color(198, 80, 90, 145) if name == "closeButton" else theme.color(255, 255, 255, 48))
                if self.x() > 0:
                    painter.setPen(QPen(theme.color(125, 144, 162, 38), .65))
                    painter.drawLine(QPointF(.5, 5), QPointF(.5, self.height()-5))
                painter.setPen(QPen(theme.color("white" if name == "closeButton" and active else typography.INK), 1.05))
                x, y = self.width()/2, self.height()/2
                if name == "closeButton":
                    painter.drawLine(QPointF(x-4, y-4), QPointF(x+4, y+4))
                    painter.drawLine(QPointF(x+4, y-4), QPointF(x-4, y+4))
                elif self.property("windowAction") == "minimize":
                    painter.drawLine(QPointF(x-5, y+2), QPointF(x+5, y+2))
                else:
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    if self.window().isMaximized():
                        painter.drawRect(QRectF(x-3, y-5, 8, 8))
                        painter.setBrush(theme.color(239, 244, 249, 95))
                        painter.drawRect(QRectF(x-5, y-3, 8, 8))
                    else:
                        painter.drawRect(QRectF(x-4.5, y-4.5, 9, 9))
                return
            if name in {"settingsPrimary", "settingsGhost"} or self.property("settingsControl"):
                colors = theme.settings_palette()
                area = theme.inside_stroke_rect(painter, self.rect(), 0.0)
                hover = self.underMouse() and self.isEnabled()
                painter.setFont(self.font())
                if name == "settingsPrimary":
                    fill = colors["accent_end"] if hover else colors["accent"]
                    if self.isDown():
                        fill = colors["accent_end"]
                    if not self.isEnabled():
                        fill = colors["disabled"]
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QColor(fill))
                    painter.drawRoundedRect(area, 6, 6)
                    painter.setPen(QColor(colors["primary_ink"]))
                else:
                    # 与 formOutline 同一条线脚：走 `paint_surface` 让面和线共用
                    # 设备像素网格，线整格压在边界里侧——直白的
                    # `outline_pen` + `drawRoundedRect` 会往形状外溢半像素，
                    # 圆角处就虚了。
                    theme.paint_surface(
                        painter, self.rect(), 8,
                        fill=QColor(colors["selected"] if self.isDown()
                                    else colors["hover"] if hover else colors["field"]),
                        border=QColor(colors["preview_border"] if hover else colors["line_strong"]))
                    painter.setPen(QColor(colors["sub"] if self.isEnabled() else colors["disabled"]))
                typography.draw_text_centred(painter, self.rect(), self.text(),
                                             Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
                return
            form_role = self.property("formActionRole") or name
            if form_role in {"formPrimary", "formGhost", "formDanger", "formDangerSolid",
                             "formOutline"}:
                # 紧凑表单窗的底部动作条（见 glass/form.py）：主按钮走墨色实心，
                # 取消是裸文字，危险动作是淡红底 + 红字，三档各司其职。
                area = theme.inside_stroke_rect(painter, self.rect(), 0.0)
                hover = self.underMouse() and self.isEnabled()
                painter.setFont(self.font())
                if not self.isEnabled():
                    # 禁用态不能继续沿用启用态（墨色实心 / 淡红底红字），否则按钮
                    # 看着还能点：权限确认框里「信任上述配置」在未变更时正是这个状态。
                    if form_role == "formPrimary":
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(theme.token_color("line_strong"))
                        painter.drawRoundedRect(area, 9, 9)
                    painter.setPen(theme.token_color("faint"))
                    typography.draw_text_centred(painter, self.rect(), self.text(),
                                                 Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
                    return
                if form_role == "formPrimary":
                    fill = theme.token_color("ink")
                    if self.isDown():
                        fill = fill.darker(114 if theme.is_dark() else 120)
                    elif hover:
                        fill = fill.darker(105 if theme.is_dark() else 112)
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(fill)
                    painter.drawRoundedRect(area, 9, 9)
                    painter.setPen(theme.token_color("sheet"))
                elif form_role == "formDangerSolid":
                    # 确认删除 / 清空这类不可逆动作：实心红 + 白字。
                    # 底色压到白字读得清的深度（浅色 #e5484d、深色 #bf3f4a）。
                    # 走 `paint_surface` 而不是自己 drawRoundedRect：面和线共用
                    # 同一张设备像素网格，线的圆角按 width/2 内缩，四角才不会
                    # 各露半个像素、整圈描边也不会糊成一团。
                    fill = QColor("#bf3f4a") if theme.is_dark() else QColor("#e5484d")
                    if self.isDown():
                        fill = fill.darker(112)
                    elif hover:
                        fill = fill.darker(106)
                    theme.paint_surface(painter, self.rect(), 10, fill=fill,
                                        border=fill.darker(114))
                    painter.setPen(QColor("#ffffff"))
                elif form_role == "formDanger":
                    painter.setPen(Qt.PenStyle.NoPen)
                    fill = theme.token_color("danger_soft")
                    if self.isDown() or hover:
                        fill = fill.lighter(103) if theme.is_dark() else fill.darker(103)
                    painter.setBrush(fill)
                    painter.drawRoundedRect(area, 9, 9)
                    painter.setPen(theme.token_color("danger"))
                elif form_role == "formOutline":
                    # 取消：白底 + 一圈细边。边色取 `border_strong` 而不是
                    # `line_strong`——后者压在纯白卡面上几乎看不见，按钮会读成
                    # "一行浮着的字"。字色用 ink_soft，和实心红并排时重量相当。
                    theme.paint_surface(
                        painter, self.rect(), 10,
                        fill=theme.token_color("hover" if (hover or self.isDown()) else "sheet"),
                        border=theme.token_color("border_strong"))
                    painter.setPen(theme.token_color("ink_soft"))
                else:
                    if hover or self.isDown():
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(theme.token_color("hover"))
                        painter.drawRoundedRect(area, 9, 9)
                    painter.setPen(theme.token_color("ink" if hover else "muted"))
                typography.draw_text_centred(painter, self.rect(), self.text(),
                                             Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
                return
            if name == "cancelEdit":
                hover = self.underMouse() and self.isEnabled()
                pressed = self.isDown() and self.isEnabled()
                dark = theme.is_dark()
                if pressed:
                    fill = theme.token_color("selected")
                    border = theme.token_color("border_strong")
                elif hover:
                    fill = theme.token_color("hover")
                    border = theme.token_color("border_strong")
                else:
                    fill = theme.token_color("sidebar_action_hover") if dark else theme.token_color("sheet")
                    border = theme.token_color("border_strong") if dark else theme.token_color("border")
                theme.paint_surface(painter, self.rect(), ui_px(8), fill=fill, border=border)
                painter.setFont(self.font())
                painter.setPen(theme.token_color("ink"))
                typography.draw_text_centred(
                    painter, QRectF(self.rect()), self.text(),
                    Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter,
                )
                return
            if name in {"send", "stop"}:
                self._paint_action_circle(painter, name)
                return
            elif name == "addAttachment":
                # 参考图里「＋」是裸图标：静止时没有灰色圆底，只保留点击/悬停反馈。
                # 2026-11-20 对齐原型：菜单开着时常亮一层底色、加号转「×」——
                # 这一下它是"收起"的入口，得和静止态区分开（原型 rotate-45 的同款）。
                menu_open = bool(self.property("menuOpen"))
                active = self._clicked_hover or self.underMouse() or menu_open
                if active:
                    # 悬停底与其它输入栏胶囊共用同一套 2.0 描边内缩与圆角绘制，保证高度严格一致。
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(theme.token_color("selected" if (self._clicked_hover or menu_open)
                                                       else "composer_hover", theme.token("hover")))
                    area = theme.inside_stroke_rect(painter, self.rect(), 2.0)
                    radius = min(area.width(), area.height()) / 2.0
                    painter.drawRoundedRect(area, radius, radius)
                pen = QPen(theme.token_color("ink" if self.isEnabled() else "faint"), 1.4)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                # ＋ 和 × 是同一对笔画：绕中心转 `_glyph_angle`（0°→45° 缓动）。
                # 转到位时端点落 4.8/√2 ≈ 3.4，与「×」完全重合，动画两端都没有跳变。
                painter.save()
                ratio = painter.device().devicePixelRatioF() or 1.0
                if abs(self._glyph_angle) < 0.01:
                    cx = (round(self.width() / 2 * ratio - 0.5) + 0.5) / ratio
                    cy = (round(self.height() / 2 * ratio - 0.5) + 0.5) / ratio
                else:
                    cx, cy = self.width() / 2, self.height() / 2
                painter.translate(cx, cy)
                painter.rotate(self._glyph_angle)
                painter.drawLine(QPointF(-4.8, 0), QPointF(4.8, 0))
                painter.drawLine(QPointF(0, -4.8), QPointF(0, 4.8))
                painter.restore()
                return
            elif name == "sidebarNewChat" or name == "sidebarUtility" \
                    or (name == "projectButton" and self.property("sidebarProject")):
                area = theme.inside_stroke_rect(painter, self.rect(), 0.0)
                center = area.center()
                ratio = painter.device().devicePixelRatioF() or 1.0
                if name == "sidebarNewChat":
                    fill = theme.token_color("accent_strong" if self.underMouse() or self.isDown() else "accent")
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(fill)
                    painter.drawRoundedRect(area, 7, 7)
                    ink = theme.token_color("accent_ink")
                    pen = QPen(ink, 1.7)
                    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                    painter.setPen(pen)
                    x = (round(15.0 * ratio - 0.5) + 0.5) / ratio
                    y = (round(center.y() * ratio - 0.5) + 0.5) / ratio
                    painter.drawLine(QPointF(x-4.5, y), QPointF(x+4.5, y))
                    painter.drawLine(QPointF(x, y-4.5), QPointF(x, y+4.5))
                    painter.setFont(self.font())
                    painter.setPen(ink)
                    text = painter.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight,
                                                           self.width()-40)
                    typography.draw_text_centred(painter, QRectF(29, 0, self.width()-37, self.height()), text)
                elif name == "sidebarUtility":
                    if self.underMouse() or self.isDown():
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(theme.token_color("hover"))
                        painter.drawRoundedRect(area, 6, 6)
                    pen = QPen(theme.token_color("muted" if not self.underMouse() else "ink"), 1.35)
                    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                    painter.setPen(pen)
                    cx = (round(center.x() * ratio - 0.5) + 0.5) / ratio
                    cy = (round(center.y() * ratio - 0.5) + 0.5) / ratio
                    painter.drawLine(QPointF(cx - 4.5, cy), QPointF(cx + 4.5, cy))
                    painter.drawLine(QPointF(cx, cy - 4.5), QPointF(cx, cy + 4.5))
                else:
                    if self.underMouse() or self.isDown():
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(theme.token_color("hover"))
                        painter.drawRoundedRect(area, 6, 6)
                    painter.setPen(QPen(theme.token_color("ink"), 1.6))
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    y = self.height()/2
                    painter.drawRoundedRect(QRectF(9, y-5, 16, 12), 2, 2)
                    painter.drawLine(QPointF(10, y-7), QPointF(16, y-7))
                    painter.drawLine(QPointF(16, y-7), QPointF(18, y-5))
                    painter.setFont(self.font())
                    text = painter.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight,
                                                           self.width()-35)
                    typography.draw_text_centred(painter, QRectF(35, 0, self.width()-39, self.height()), text)
                return
            elif name == "newChat":
                # 面与线分开：线走内侧一格，不再和填充共用同一条边界路径。
                theme.paint_surface(
                    painter, self.rect(), 10,
                    fill=theme.color(246, 251, 255, 188 if self.underMouse() else 115),
                    border=theme.color(126, 169, 214, 145 if self.underMouse() else 70))
            elif name not in {"projectButton", "attachmentRemove"}:
                radius = self.height()/2 if self.property("composerRounded") else 12
                paint_lens(painter, self.rect(), radius, strength=1.12 if self.underMouse() else .8)
            painter.setFont(self.font())
            painter.setPen(theme.token_color("faint") if not self.isEnabled()
                           else theme.token_color("ink"))
            if name == "projectButton":
                inset = 39 if self.property("sidebarProject") else 0
                text = painter.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, self.width()-inset-12)
                typography.draw_text_centred(painter, QRectF(inset, 0, self.width()-inset-12, self.height()),
                                             text)
            else:
                typography.draw_text_centred(painter, self.rect(), self.text(),
                                             Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)

    def _action_spin_phase(self, period: float) -> float:
        if self._spin_started is None:
            return 0.14
        return (0.14 + (time.monotonic() - self._spin_started) / period) % 1.0

    def _paint_action_circle(self, painter: QPainter, name: str) -> None:
        """绘制输入栏纯圆形精工发送 / 停止主钮。

        覆盖空输入微凹态、附件解析态、就绪丝缎态、运行中补充发送态、停止态与键盘焦点态：
        采用工作室丝缎径向光影 + 物理像素 OddEvenFill 精密内倒角切边 + 一体雕塑纤锐箭矢，
        彻底去除旧版顶部发白塑料圆弧与 125%/150% 缩放下的边缘发虚。
        """
        dark = theme.is_dark()
        enabled = self.isEnabled()
        hovered = enabled and self.underMouse()
        pressed = enabled and self.isDown()
        focused = enabled and self.paints_keyboard_focus()
        unit = typography.ui_scale()
        dpr = paint_device_ratio(painter)

        raw_hover = self._send_hover_t if self._send_hover_anim is not None else (1.0 if hovered else 0.0)
        press_t = self._send_press_t if self._send_press_anim is not None else (1.0 if pressed else 0.0)
        wake_t = self._send_wake_t if self._send_wake_anim is not None else 1.0
        if not enabled:
            raw_hover = 0.0
            press_t = 0.0
            wake_t = 1.0
        hover_t = raw_hover * (1.0 - 0.55 * press_t)

        box = min(self.width(), self.height())
        base_inset = 1.5 * unit
        base_side = max(4.0, box - base_inset * 2.0)
        cx, cy = self.width() / 2.0, self.height() / 2.0
        outer_ring_rect = QRectF(cx - base_side / 2.0, cy - base_side / 2.0, base_side, base_side)

        focus_shrink = 2.35 * unit if focused else 0.0
        inset = base_inset + focus_shrink + 0.6 * press_t * unit
        side = max(4.0, box - inset * 2.0)
        disc = QRectF(cx - side / 2.0, cy - side / 2.0, side, side)
        glyph_scale = (side / base_side) ** 0.85
        send_state = str(self.property("sendState") or "")

        if name == "stop":
            # 平时为与输入卡同源的精工纯圆基座 + 珊瑚红迷你超椭圆内核与静谧红边；
            # 悬停平滑绽放为宝石绯红圆盘 + 纯白内核，按下沉降收敛。
            active_t = max(hover_t, press_t)
            if dark:
                n_top, n_bot = QColor("#1e212b"), QColor("#14161f")
                h_top, h_bot = QColor("#f34766"), QColor("#c81d3e")
                p_top, p_bot = QColor("#ba1b39"), QColor("#8f1128")
                rim_nt = QColor(251, 95, 118, 88)
                rim_nm = QColor(251, 95, 118, 48)
                rim_nb = QColor(251, 95, 118, 30)
                rim_ht = QColor(255, 255, 255, 108)
                rim_hm = QColor(255, 255, 255, 24)
                rim_hb = QColor(88, 8, 22, 62)
                sq_n, sq_h, sq_p = QColor("#fb5f76"), QColor("#ffffff"), QColor("#ffffff")
                glow_c = _blend_color(QColor(251, 95, 118, 18), QColor(244, 63, 94, 92), hover_t)
                shadow_dy = 0.0
            else:
                n_top, n_bot = QColor("#ffffff"), QColor("#f2f4f8")
                h_top, h_bot = QColor("#f03c5b"), QColor("#c61a3a")
                p_top, p_bot = QColor("#b41734"), QColor("#8d0f26")
                rim_nt = QColor(225, 29, 72, 54)
                rim_nm = QColor(225, 29, 72, 64)
                rim_nb = QColor(225, 29, 72, 74)
                rim_ht = QColor(255, 255, 255, 108)
                rim_hm = QColor(255, 255, 255, 24)
                rim_hb = QColor(88, 8, 22, 52)
                sq_n, sq_h, sq_p = QColor("#e11d48"), QColor("#ffffff"), QColor("#ffffff")
                glow_c = _blend_color(QColor(15, 20, 35, 26), QColor(225, 29, 72, 68), hover_t)
                shadow_dy = (0.8 - 0.4 * press_t) * unit

            if not focused and press_t < 0.65:
                _paint_circle_ambient(painter, disc, glow_c, dy=shadow_dy, spread=1.55 * unit)

            top = _blend_color(_blend_color(n_top, h_top, hover_t), p_top, press_t)
            bot = _blend_color(_blend_color(n_bot, h_bot, hover_t), p_bot, press_t)
            rad = QRadialGradient(QPointF(cx, disc.top() + side * 0.28), side * 0.78)
            rad.setColorAt(0.0, top)
            rad.setColorAt(0.62, _blend_color(top, bot, 0.45))
            rad.setColorAt(1.0, bot)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(rad)
            painter.drawEllipse(disc)
            _paint_circle_rim(
                painter, disc, dpr,
                _blend_color(rim_nt, rim_ht, active_t),
                _blend_color(rim_nb, rim_hb, active_t),
                mid_color=_blend_color(rim_nm, rim_hm, active_t),
            )

            sq = 8.4 * unit * glyph_scale * (1.0 + 0.03 * hover_t)
            sq_c = _blend_color(_blend_color(sq_n, sq_h, hover_t), sq_p, press_t)
            painter.fillPath(
                _superellipse_path(QRectF(cx - sq / 2.0, cy - sq / 2.0, sq, sq), _SQUIRCLE_UNIT_STOP_CORE),
                sq_c,
            )
        elif not enabled and send_state == "preparing":
            if dark:
                top, bot = QColor("#1d2130"), QColor("#151824")
                rim_top, rim_mid, rim_bot = (
                    QColor(125, 155, 255, 56), QColor(125, 155, 255, 24), QColor(255, 255, 255, 10)
                )
                track, arc = QColor(148, 174, 255, 34), QColor("#8eaaff")
            else:
                top, bot = QColor("#eef2fb"), QColor("#e4eaf7")
                rim_top, rim_mid, rim_bot = (
                    QColor(56, 98, 224, 24), QColor(56, 98, 224, 30), QColor(36, 72, 184, 38)
                )
                track, arc = QColor(56, 98, 224, 28), QColor("#3668f0")
            rad = QRadialGradient(QPointF(cx, cy + side * 0.06), side * 0.58)
            rad.setColorAt(0.0, top)
            rad.setColorAt(1.0, bot)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(rad)
            painter.drawEllipse(disc)
            _paint_circle_rim(painter, disc, dpr, rim_top, rim_bot, mid_color=rim_mid)

            spin_d = 13.8 * unit
            spin_rect = QRectF(cx - spin_d / 2.0, cy - spin_d / 2.0, spin_d, spin_d)
            spin_thick = 1.85 * unit
            painter.fillPath(_concentric_circle_ring(spin_rect, spin_thick), track)
            paint_spinner(
                painter,
                spin_rect,
                arc,
                self._action_spin_phase(SPIN_PERIOD),
                thickness=spin_thick,
                head=True,
            )
        elif not enabled:
            if dark:
                # 阳极氧化哑光曜石微凹圆盘：圆心略温润微透、边缘收沉 + 均匀 CNC 细切边，彻底去除廉价顶弧亮斑。
                rad = QRadialGradient(QPointF(cx, cy + side * 0.08), side * 0.58)
                rad.setColorAt(0.0, QColor("#1f222d"))
                rad.setColorAt(0.75, QColor("#1a1d26"))
                rad.setColorAt(1.0, QColor("#151720"))
                rim_top, rim_mid, rim_bot = (
                    QColor(255, 255, 255, 26), QColor(255, 255, 255, 16), QColor(255, 255, 255, 10)
                )
                glyph_color = QColor("#717991")
            else:
                rad = QRadialGradient(QPointF(cx, cy + side * 0.08), side * 0.58)
                rad.setColorAt(0.0, QColor("#f4f5f8"))
                rad.setColorAt(0.78, QColor("#eceef3"))
                rad.setColorAt(1.0, QColor("#e5e8ef"))
                rim_top, rim_mid, rim_bot = (
                    QColor(15, 23, 42, 14), QColor(15, 23, 42, 20), QColor(15, 23, 42, 28)
                )
                glyph_color = QColor("#929aaa")
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(rad)
            painter.drawEllipse(disc)
            _paint_circle_rim(painter, disc, dpr, rim_top, rim_bot, mid_color=rim_mid)
            _paint_send_arrow(painter, cx, cy, unit, dpr, glyph_color, stroke_w=1.80, scale=glyph_scale)
        else:
            is_queue = send_state == "queue"
            if is_queue:
                if dark:
                    n_top, n_bot = QColor("#6483ff"), QColor("#3856e6")
                    h_top, h_bot = QColor("#819dff"), QColor("#4f6efa")
                    p_top, p_bot = QColor("#3a54d2"), QColor("#263cb0")
                    rim_top = QColor(255, 255, 255, round(92 + 44 * hover_t))
                    rim_mid = QColor(255, 255, 255, 24)
                    rim_bot = QColor(10, 20, 78, 62)
                    if not focused and press_t < 0.55:
                        _paint_circle_ambient(
                            painter, disc, QColor(92, 124, 255, round(66 + 48 * hover_t)),
                            dy=0.0, spread=1.55 * unit,
                        )
                else:
                    n_top, n_bot = QColor("#4780ff"), QColor("#1d4fd8")
                    h_top, h_bot = QColor("#6294ff"), QColor("#2f65ef")
                    p_top, p_bot = QColor("#1c47be"), QColor("#123292")
                    rim_top = QColor(255, 255, 255, round(92 + 40 * hover_t))
                    rim_mid = QColor(255, 255, 255, 20)
                    rim_bot = QColor(10, 24, 90, 54)
                    if not focused:
                        _paint_circle_ambient(
                            painter, disc,
                            QColor(34, 86, 220, max(0, round(54 + 24 * hover_t - 26 * press_t))),
                            dy=(0.85 - 0.45 * press_t) * unit, spread=1.35 * unit,
                        )
                glyph_color = QColor("#ffffff")
            elif dark:
                # 温润丝缎铂金瓷白圆盘：上中微亮过渡至冷银底缘，边缘锐利如切。
                n_top, n_bot = QColor("#f2f5fc"), QColor("#d8deed")
                h_top, h_bot = QColor("#ffffff"), QColor("#f0f4fd")
                p_top, p_bot = QColor("#c8d0e2"), QColor("#b3bcd1")
                rim_top = QColor(255, 255, 255, round(210 + 45 * hover_t))
                rim_mid = QColor(255, 255, 255, 62)
                rim_bot = QColor(14, 18, 34, 38)
                glyph_color = QColor("#0d0f17")
                if not focused and press_t < 0.55:
                    _paint_circle_ambient(
                        painter, disc, QColor(220, 232, 255, round(38 + 54 * hover_t)),
                        dy=0.0, spread=1.6 * unit,
                    )
            else:
                # 缎面钢琴曜石黑圆盘：天鹅绒般玄黑过渡配细银顶切边。
                n_top, n_bot = QColor("#262b38"), QColor("#11131b")
                h_top, h_bot = QColor("#3b4256"), QColor("#212635")
                p_top, p_bot = QColor("#0f1118"), QColor("#06070b")
                rim_top = QColor(255, 255, 255, round(46 + 24 * hover_t))
                rim_mid = QColor(255, 255, 255, 14)
                rim_bot = QColor(0, 0, 0, 52)
                glyph_color = QColor("#ffffff")
                if not focused:
                    _paint_circle_ambient(
                        painter, disc,
                        QColor(15, 20, 36, max(0, round(48 + 20 * hover_t - 24 * press_t))),
                        dy=(0.85 - 0.45 * press_t) * unit, spread=1.35 * unit,
                    )

            top = _blend_color(_blend_color(n_top, h_top, hover_t), p_top, press_t)
            bot = _blend_color(_blend_color(n_bot, h_bot, hover_t), p_bot, press_t)
            rad = QRadialGradient(QPointF(cx, disc.top() + side * 0.28), side * 0.78)
            rad.setColorAt(0.0, top)
            rad.setColorAt(0.62, _blend_color(top, bot, 0.45))
            rad.setColorAt(1.0, bot)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(rad)
            painter.drawEllipse(disc)
            _paint_circle_rim(painter, disc, dpr, rim_top, rim_bot, mid_color=rim_mid)

            wake_lift = (1.0 - wake_t) * 1.4
            wake_scale = 0.90 + 0.10 * wake_t
            y_off = -1.0 * hover_t + 0.4 * press_t + wake_lift
            _paint_send_arrow(
                painter, cx, cy, unit, dpr, glyph_color,
                stroke_w=2.04, scale=glyph_scale * wake_scale * (1.0 + 0.03 * hover_t),
                y_offset=y_off,
            )

        if focused:
            focus_color = QColor("#7b96ff") if dark else QColor("#2a63eb")
            _paint_circle_rim(painter, outer_ring_rect, dpr, focus_color, px_width=1.45 * dpr)


def button(text, callback, name="", width=None):
    item = LiquidButton(text)
    item.setCursor(Qt.CursorShape.PointingHandCursor)
    if name:
        item.setObjectName(name)
    if width:
        item.setFixedWidth(width)
    item.clicked.connect(callback)
    return item


class CaptionButton(QPushButton):
    """窗口控制按钮（− □ ×）：样式表只画底色，图标按矢量几何画。

    以前这三枚按钮是用**字符**画的（`drawText("−" / "□" / "×")`），两个问题
    都在 2026-11-03 的用户截图里露出来了：

    1. 深色档 `□` 的两条竖边只有 1 物理像素宽，落在亚像素网格上被 ClearType
       染成一边蓝一边橙（实测 `#2a74b7` / `#b5742c`），笔画还上实下虚；
    2. 最大化时 `setText("❐")` 只换了 Qt 内部文本，`super().paintEvent()`
       会先把 ❐ 排一遍，紧接着 `drawText` 又把 `_glyph` 的 □ 画一遍——两个
       字形叠成一团花框；而且 ❐（右下带阴影）的朝向跟 Windows 标准的还原
       图标正好相反。

    现在统一走 `QPainter` 画几何图形：线条不受字体和子像素渲染影响，还原态
    按 Windows 惯例画成「前框左下完整、后框右上只露顶边和右边」。坐标取整数
    中心 + 半像素落笔，1px 线才落在单个设备像素上，不会糊成两行灰。
    """

    def __init__(self, glyph, *args, **kwargs):
        # 内部字符串留空：图标由 paintEvent 自己画，样式表别再按行盒排一遍。
        super().__init__("", *args, **kwargs)
        self._glyph = glyph

    def text(self):
        # `text()` 不是虚函数，只影响 Python 侧读数；Qt 内部仍看到空串。
        return self._glyph

    def setText(self, text):
        """只更新语义标记，Qt 内部文本恒为空。

        `toggle_maximized` 之类的老调用点仍会 setText；图标改由 paintEvent
        按窗口真实状态自绘后，这里必须把 Qt 的文本抹掉，否则样式表会再排一遍
        字，和矢量图标叠在一起（就是那个「上小框 + 下大框」的花框）。
        """
        if text:
            self._glyph = text
        super().setText("")
        self.update()

    def _window_corner_fill_path(self):
        """关闭钮悬停红块的外形：与窗口轮廓**同一条**圆角。

        关闭钮顶死窗口右上角。QSS 的方角底色会一直铺到窗口最外一格，窗口那
        1px 描边再压上去，圆弧处就变成「红 → 深红 → 描边 → 桌面」的两道边；
        四个角里只有这一块是亮色，于是只有右上角看着多一条线（2026-11-14
        截图）。红块改成走窗口自己的圆角路径，同时 `WindowBorder` 在它底下
        让出描边（见 `WindowBorder._frame_hole`），红块本身就是窗口的那条边。
        """
        window = self.window()
        radius_of = getattr(window, "_window_corner_radius", None)
        radius = radius_of() if callable(radius_of) else 0
        if radius <= 0:                     # 最大化 / 全屏：直角，不需要裁
            return None
        origin = self.mapTo(window, QPoint(0, 0))
        # 只有真正压在窗口右上角的那枚按钮才走这条路径。
        if origin.y() > 1 or origin.x() + self.width() < window.width() - 1:
            return None
        scale = self.devicePixelRatioF() or 1.0
        frame = snap_frame(QRectF(window.rect()), scale)
        border = getattr(self, "_cached_window_border", None)
        if border is None or not isValid(border) or border.window() is not window:
            border = window.findChild(QWidget, "windowBorder")
            self._cached_window_border = border
        # 上方有可见 `WindowBorder` 按 `frame` 精裁时，红块向外多铺 1 个物理像素，
        # 让圆弧抗锯齿像素完全由纯红提供（不混入底下的深灰标题栏），外侧溢出由
        # `clear_window_corners` 精确擦除；无边框层时严格贴 `frame`，不外扩。
        bleed = 1.0 / scale if border is not None and not border.isHidden() else 0.0
        area = frame.adjusted(-bleed, -bleed, bleed, bleed) if bleed else frame
        path = QPainterPath()
        path.addRoundedRect(area, radius + bleed, radius + bleed)
        path.translate(-origin.x(), -origin.y())
        bounds = QPainterPath()
        right = max(float(self.width()), frame.right() - origin.x())
        top = min(0.0, frame.top() - origin.y())
        bounds.addRect(QRectF(0.0, top, right, float(self.height()) - top))
        return path.intersected(bounds)

    def paintEvent(self, event):
        super().paintEvent(event)  # 悬停块来自样式表；关闭钮红块自己画
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            if self.objectName() == "closeButton" and (self.underMouse() or self.isDown()):
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("danger_solid"))
                corner = self._window_corner_fill_path()
                if corner is None:
                    painter.drawRect(self.rect())
                else:
                    painter.drawPath(corner)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            # 平头端点 + 圆角接合，跟系统标题栏按钮的观感对齐。
            painter.setPen(QPen(self._glyph_color(), 1.0, Qt.PenStyle.SolidLine,
                                Qt.PenCapStyle.FlatCap, Qt.PenJoinStyle.RoundJoin))
            cx, cy = round(self.width() / 2), round(self.height() / 2)
            if self.objectName() == "closeButton":
                painter.drawLine(QPointF(cx - 5, cy - 5), QPointF(cx + 5, cy + 5))
                painter.drawLine(QPointF(cx + 5, cy - 5), QPointF(cx - 5, cy + 5))
            elif self._glyph in {"−", "-"}:
                painter.drawLine(QPointF(cx - 6, cy), QPointF(cx + 6, cy))
            elif self._window_maximized():
                self._paint_restore(painter, cx, cy)
            else:
                painter.drawRoundedRect(QRectF(cx - 5.5, cy - 5.5, 11, 11), 1.5, 1.5)

    def _window_maximized(self):
        window = self.window()
        return bool(window is not None and window.isMaximized())

    @staticmethod
    def _paint_restore(painter, cx, cy):
        """Windows 标准的「还原」：前框在左下完整，后框在右上只露顶边和右边。

        两个都是圆角框（2026-11-03 用户拿系统标题栏做参照：全屏态是「左下
        完整圆角框 + 右上圆角 L 形」，小屏态是单个圆角框）。后框只画 L 形的
        两条边，左边和下边被前框挡住；它在前框右沿之外，不会穿进前框内部。
        这跟 ❐ 字符的「方框 + 右下阴影块」是两回事：❐ 把阴影画在右下，方向
        整个反了，而且它和 □ 会叠在一起变成花框。

        前框 9px + 偏移 3px = 整体 12px，和最大化态那个 11px 单框基本等大——
        切换时图标不会忽大忽小（参照图里两种状态的墨迹盒也是等大的）。
        """
        radius = 1.5
        painter.drawRoundedRect(QRectF(cx - 5.5, cy - 3.5, 9, 9), radius, radius)
        left, top = cx - 2.5, cy - 6.5
        right, bottom = cx + 5.5, cy + 2.5
        path = QPainterPath()
        path.moveTo(left, top + radius)
        path.quadTo(left, top, left + radius, top)
        path.lineTo(right - radius, top)
        path.quadTo(right, top, right, top + radius)
        path.lineTo(right, bottom)
        painter.drawPath(path)

    def _glyph_color(self):
        # 与样式表同款语义色：常态 @muted，悬停 @ink，关闭钮悬停时白字压红底。
        active = self.underMouse() or self.isDown()
        if self.objectName() == "closeButton":
            return QColor("white") if active else theme.token_color("muted")
        return theme.token_color("ink") if active else theme.token_color("muted")


def flat_button(text, callback, name, *, size=None, focus_policy=Qt.FocusPolicy.NoFocus, radius=6):
    """顶栏和面板工具栏共用的扁平按钮（普通 QPushButton）。

    顶栏是不透明实体条：``LiquidButton`` 那套 paint_lens 玻璃透镜压上去会显脏，
    所以这里交给样式表画（描边胶囊 / 悬停块），主题切换由 ``style_widget`` 负责。
    """
    if name in {"windowButton", "closeButton"}:
        item = CaptionButton(text)
    else:
        item = QPushButton(text)
    item.setObjectName(name)
    item.setCursor(Qt.CursorShape.PointingHandCursor)
    item.setFocusPolicy(focus_policy)
    if name not in {"windowButton", "closeButton"}:
        # Toolbars share the ordinary button states. A checked action keeps
        # its behavior without leaving a selected tile behind the icon.
        theme.style_widget(item,
            f'QPushButton {{ background:transparent; border:0; border-radius:{radius}px; padding:0; color:@muted; }}'
            'QPushButton:hover, QPushButton:focus { background:@hover; color:@ink; }'
            'QPushButton:pressed { background:@selected; }'
            'QPushButton:disabled { background:transparent; color:@faint; }')
    if size is not None:
        item.setFixedSize(size, size)
    if callback is not None:
        item.clicked.connect(callback)
    return item


class GlassChoiceRow(QPushButton):
    def __init__(self, popup, index, title, description, icon=""):
        super().__init__(popup)
        self.popup, self.index = popup, index
        self.title, self.description = title, description
        self.icon = icon
        self._hovered = False
        self.title_font = popup_font(13, 500)
        self.selected_title_font = popup_font(13, 500)
        self.detail_font = popup_font(13)
        self.setFont(self.title_font)
        width = popup.choice_width - 2*(POPUP_MARGIN+4) - 20
        bounds = QFontMetricsF(self.detail_font).boundingRect(
            QRectF(0, 0, width, 1000), int(Qt.TextFlag.TextWordWrap), description)
        self.setFixedHeight(max(ui_px(48), ui_px(32) + round(bounds.height())) if description else ui_px(POPUP_ROW_HEIGHT))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setAccessibleName(title)
        self.setAccessibleDescription(description)
        self.clicked.connect(lambda: popup.choose(index))

    def _set_hovered(self, hovered: bool):
        want = bool(hovered) and self.isEnabled()
        if self._hovered != want:
            self._hovered = want
            self.update()

    def enterEvent(self, event):
        self._set_hovered(True)
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        if not self._hovered and self.rect().contains(event.position().toPoint()):
            self._set_hovered(True)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._set_hovered(False)
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._set_hovered(False)
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            self._set_hovered(True)
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            self._set_hovered(False)
        return super().event(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            selected = self.popup.selector.currentIndex() == self.index
            hovered = self._hovered or self.underMouse()
            if selected or hovered or self.hasFocus():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover" if hovered or self.hasFocus() else "selected"))
                painter.drawRoundedRect(theme.inside_stroke_rect(painter, self.rect(), 2.0), 7, 7)
            # 强调色只留给「完全访问权限」这一档（高风险提示）：选中它整行走橙色，
            # 其余档位无论是否选中一律普通黑，选中与否只靠右侧的勾选标记区分。
            selected = self.popup.selector.currentIndex() == self.index
            highlight = selected and self.popup.selector.itemData(self.index) == "bypassPermissions"
            accent = theme.token_color("warning" if highlight else "ink")
            title_color = accent
            left = 10
            if self.icon:
                painter.drawPixmap(left + 1, ui_px(4) + (ui_px(24)-18)//2 if self.description else (self.height()-18)//2,
                                   permission_icon(self.icon,
                                                   theme.accent() if highlight else typography.INK,
                                                   dpr=self.devicePixelRatioF()))
                left += 24
            painter.setFont(self.selected_title_font if selected else self.title_font)
            painter.setPen(title_color)
            typography.draw_text_centred(
                painter,
                QRectF(left, ui_px(4) if self.description else 0, self.width()-left-33,
                       ui_px(24) if self.description else self.height()),
                self.title)
            if self.description:
                painter.setFont(self.detail_font)
                painter.setPen(theme.token_color("muted"))
                # 说明与图标左缘对齐，不缩进到标题那一列（参考图就是这个排布），
                # 顺带把整行宽度都让给长句，避免「可不受限制地访问…」被截断。
                painter.drawText(QRectF(10, ui_px(28), self.width()-20, self.height()-ui_px(30)),
                                 int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop) | int(Qt.TextFlag.TextWordWrap),
                                 self.description)
            if selected:
                x, y = self.width()-22, ui_px(18) if self.description else self.height()/2
                painter.setPen(QPen(accent, 1.5))
                painter.drawLine(QPointF(x-4, y), QPointF(x-1, y+3))
                painter.drawLine(QPointF(x-1, y+3), QPointF(x+5, y-4))

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End, Qt.Key.Key_Escape}:
            self.popup.keyPressEvent(event)
        elif event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter}:
            self.popup.choose(self.index)
        else:
            super().keyPressEvent(event)


class GlassPopup(WhitePopup):
    """玻璃弹层基类。

    不再自己拦"再点触发器"的那一下：`WhitePopup.mousePressEvent` 统一按
    `trigger` 判断并设 `WA_NoMouseReplay`，对所有弹层生效（这里原先只认
    `QPushButton` 作触发器，选择器那种自绘控件就漏掉了）。
    """


class GlassChoicePopup(GlassPopup):
    corner_radius = 12

    def __init__(self, selector):
        super().__init__(selector, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.selector = selector
        detail_metrics = QFontMetricsF(popup_font(13))
        content_width = max((detail_metrics.horizontalAdvance(item[2]) for item in selector.items), default=0)
        minimum = 232 if selector.heading == "工具权限" else 212
        self.choice_width = min(ui_px(POPUP_MAX_WIDTH), max(ui_px(minimum), round(content_width)+2*(POPUP_MARGIN+4)+20))
        self.setFont(control_font(14))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(POPUP_MARGIN+4, POPUP_MARGIN+4, POPUP_MARGIN+4, POPUP_MARGIN+4)
        layout.setSpacing(3)
        heading = label(selector.heading, "muted")
        heading.setContentsMargins(8, 0, 0, 0)
        theme.style_widget(heading, "color:@muted; font-size:11px; font-weight:500;")
        layout.addWidget(heading)
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.viewport().setAutoFillBackground(False)
        content = QWidget()
        choices = QVBoxLayout(content)
        choices.setContentsMargins(0, 0, 0, 0)
        choices.setSpacing(2)
        self.rows = []
        for index, (title, _data, description, icon, _short) in enumerate(selector.items):
            row = GlassChoiceRow(self, index, title, description, icon)
            self.rows.append(row)
            choices.addWidget(row)
        self.scroll.setWidget(content)
        content.setAutoFillBackground(False)
        row_height = sum(row.height() for row in self.rows)+2*max(0, len(self.rows)-1)
        self.scroll.setFixedHeight(min(ui_px(300), row_height))
        layout.addWidget(self.scroll)
        self.setFixedWidth(self.choice_width)
        self.adjustSize()

    def showEvent(self, event):
        super().showEvent(event)
        if self.rows:
            self.rows[max(0, self.selector.currentIndex())].setFocus()

    def choose(self, index):
        self.selector.setCurrentIndex(index)
        self.close()
        self.selector.setFocus()

    def keyPressEvent(self, event):
        current = next((i for i, row in enumerate(self.rows) if row.hasFocus()), max(0, self.selector.currentIndex()))
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            self.selector.setFocus()
            return
        if event.key() in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End}:
            target = 0 if event.key() == Qt.Key.Key_Home else len(self.rows)-1 if event.key() == Qt.Key.Key_End else (current+(1 if event.key() == Qt.Key.Key_Down else -1)) % len(self.rows)
            self.rows[target].setFocus()
            self.scroll.ensureWidgetVisible(self.rows[target])
            event.accept()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event):
        if self.selector.popup is self:
            self.selector.popup = None
            self.selector._set_popup_open(False)
        super().closeEvent(event)


# ── 「添加」菜单 ────────────────────────────────────────────────
#
# 参考稿（2026-11-16）是一张**紧凑卡**：顶上只有一行 muted 的「添加」当分组
# 标签，下面几段「＋ 标题」。它不用分隔线与分组块，靠留白和色阶分段，强调色只
# 出现在段首那个「＋」上。
#
# 2026-11-20 晚之后行里是「图案 标题」：段首蓝色「＋」撤掉（用户对着录屏定的），
# 图案站到行首当标识。右侧那列灰色说明（「图片、PDF、Word、Excel」「进入或退出
# 计划模式」）用户更早明确不要——它们是每行都在重复同一件事的解释性文字，把一张
# 动作菜单读成了一页说明。原来的说明文本没有删，降级成 tooltip 与无障碍描述：
# 禁用行为什么禁用、连接器有几条，悬停时才说。
#
# 没有说明列以后宽度改成**贴内容**：卡宽 = 最长标题 + 图标列 + 两侧留白，只在
# [ADD_CARD_MIN_WIDTH, ADD_CARD_WIDTH] 之间夹一次。仍是浮层而不是输入区的延伸，
# 长文件名（引用列表）最多撑到上限后被省略。
ADD_CARD_WIDTH = 264
ADD_CARD_MIN_WIDTH = 148
ADD_ROW_HEIGHT = 28
# 行块（悬停/焦点底色）相对卡内沿的额外内缩：灰块要比卡片小一圈才读成"行"。
ADD_ROW_INSET = 4
ADD_ROW_RADIUS = 7
# 行首图案列的列宽，以及它到标题的间距。2026-11-20 晚定稿：段首加号整列撤掉
# ——图案自己就是"这行是什么"的标识（模板 menu-item 的 icon+gap 同款节奏），
# 动作语义交给悬停/按下反馈，行内不再画「＋」。
ADD_GLYPH_COLUMN = 16
ADD_GLYPH_GAP = 8
ADD_GLYPH_SIZE = 14
ADD_GLYPH_STROKE = 1.4
# 标题右侧的留白（没有说明列了，这段就是纯留白）；有状态点/箭头再让出一格。
ADD_TITLE_PAD = 10
ADD_STATE_DOT = 10
# 行尾那枚「›」：**有下一层的行才画**（技能、连接器）。它是"点开还有东西"的唯一
# 提示——2026-11-20 用户按参考稿定下的形态：父卡留在原地，子面板贴着它右侧展开。
ADD_CHEVRON_WIDTH = 12
ADD_CHEVRON_HEIGHT = 8
# 父卡与子卡之间（卡面到卡面）的缝：比行内缩大一档，两张卡才读成"两级"而不是
# 一张被切开的宽卡。摆放算法在 `desktop_glass._submenu_origin`。
ADD_SUBMENU_GAP = 8
# 分组线的上下留白：比行内距大一档，菜单才读成"几段"而不是"一串"。
ADD_RULE_MARGIN = 3
ADD_RULE_HEIGHT = 1 + 2 * ADD_RULE_MARGIN


class AddMenuRule(QWidget):
    """段与段之间的细分隔线：只画一条 hairline，不参与命中与焦点。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        set_ui_height(self, ADD_RULE_HEIGHT)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def paintEvent(self, event):
        from codepulse.desktop.theme.desktop_ui import draw_hairline
        with QPainter(self) as painter:
            draw_hairline(painter, 12, self.height() / 2, self.width() - 12,
                          color=theme.token("hairline"))


def add_glyph_path(name):
    """「添加」菜单的行内图案，统一在 16×16 设计盒里定义，绘制时按行高等比缩放。

    2026-11-20 对齐原型的线性小图标（lucide 风格：stroke 1.75 档、圆角端点，
    这里按 16 盒折算成 1.4）。只登记六个行名；画不出的返回 `None`，调用方
    跳过——行保持「只有加号」，不会画出一个空壳。
    """
    path = QPainterPath()
    if name == "file":
        # 文档：一张竖页 + 右上折角。旧版回形针三道折返线在 16px 下笔画粘连
        # （2026-11-20 用户截图"乱线团"），换成一笔轮廓 + 一笔折痕——页角折起
        # 是"文件"最直白的写法，四个切角靠 1.4 圆头笔自然收圆。
        path.moveTo(9.8, 1.8)           # 折角起点（顶边）
        path.lineTo(4.6, 1.8)           # 顶边
        path.lineTo(3.2, 3.2)           # 左上切角
        path.lineTo(3.2, 12.8)          # 左边
        path.lineTo(4.6, 14.2)          # 左下切角
        path.lineTo(11.4, 14.2)         # 底边
        path.lineTo(12.8, 12.8)         # 右下切角
        path.lineTo(12.8, 4.8)          # 右边上行到折角底
        path.lineTo(9.8, 1.8)           # 折角斜边，闭合
        path.moveTo(9.8, 1.8)           # 折痕
        path.lineTo(9.8, 4.8)
        path.lineTo(12.8, 4.8)
    elif name == "goal":
        # 靶心：外环 + 内环 + 实心圆点。
        path.addEllipse(QRectF(1.8, 1.8, 12.4, 12.4))
        path.addEllipse(QRectF(5.4, 5.4, 5.2, 5.2))
        path.addEllipse(QRectF(7.1, 7.1, 1.8, 1.8))
    elif name == "plan":
        # 清单：圆角卡片 + 三行渐短的字。
        path.addRoundedRect(QRectF(2.2, 1.8, 11.6, 12.4), 2.4, 2.4)
        path.moveTo(5.2, 5.6)
        path.lineTo(10.8, 5.6)
        path.moveTo(5.2, 8.4)
        path.lineTo(9.2, 8.4)
        path.moveTo(5.2, 11.2)
        path.lineTo(8.0, 11.2)
    elif name == "feedback":
        # 纸飞机：一条机翼折线 + 闭合的机身三角（lucide send）。
        path.moveTo(14.6, 1.4)
        path.lineTo(7.2, 8.8)
        path.moveTo(14.6, 1.4)
        path.lineTo(10.0, 14.6)
        path.lineTo(7.2, 8.8)
        path.lineTo(1.4, 6.0)
        path.closeSubpath()
    elif name == "skill":
        # 星芒：一大一小两枚四角星，凹边用三次贝塞尔收腰（lucide sparkle）。
        path.moveTo(6.5, 2.0)
        path.cubicTo(6.9, 4.6, 8.4, 6.1, 11.0, 6.5)
        path.cubicTo(8.4, 6.9, 6.9, 8.4, 6.5, 11.0)
        path.cubicTo(6.1, 8.4, 4.6, 6.9, 2.0, 6.5)
        path.cubicTo(4.6, 6.1, 6.1, 4.6, 6.5, 2.0)
        path.moveTo(11.5, 9.0)
        path.cubicTo(11.8, 10.7, 12.3, 11.2, 14.0, 11.5)
        path.cubicTo(12.3, 11.8, 11.8, 12.3, 11.5, 14.0)
        path.cubicTo(11.2, 12.3, 10.7, 11.8, 9.0, 11.5)
        path.cubicTo(10.7, 11.2, 11.2, 10.7, 11.5, 9.0)
    elif name == "connector":
        # 链环：左右两枚相扣的圆环。旧版 link-2（两枚 C 勾 + 横杠）在 16px 下
        # 笔画挤成一团读成字母（2026-11-20 用户截图"HD"）；圆环是链条最直白的
        # 写法，两枚交叠 1.6 单位，扣得住也分得开。
        path.addEllipse(QRectF(2.2, 4.7, 6.6, 6.6))    # 左环：中心 (5.5, 8) r3.3
        path.addEllipse(QRectF(7.2, 4.7, 6.6, 6.6))    # 右环：中心 (10.5, 8) r3.3
    else:
        return None
    return path


def _pointer_over(widget) -> bool:
    """指针此刻是否真落在 `widget` 上：按光标几何现算，不读 `underMouse()`。

    「添加」父卡与技能/连接器子卡是两张 Qt::Popup：子卡抓着指针的整段时间里，
    父卡的 enter/leave 事件流被冻结（`desktop_popup.settle_popup_trigger` 的
    文档把这条讲透了），`underMouse()` 就把上一次悬停永远记着——2026-11-21
    录屏里「技能 → 连接器」换卡后「技能」行的灰底不褪，就是它。绘制时直接量
    光标位置，每次重绘自愈；enter/leave 只当重绘触发器用（各行的
    `enterEvent` / `leaveEvent`）。
    """
    return widget.rect().contains(widget.mapFromGlobal(QCursor.pos()))


class GlassAddRow(QPushButton):
    """一行「图案 标题」，行尾可选一枚状态点或一枚箭头。

    背景、行内图案、标题与行尾标记全部自绘：QPushButton 的样式表画不了"标题
    随可用宽度省略"，也画不了行尾那枚状态点。`state="on"` 时行尾点一枚强调色
    圆点——计划模式这类"开着"的状态要回显在入口上，不能只留在工具条的徽标里。
    `submenu=True` 时行尾画「›」：这一行点开的是**下一层**（技能 / 连接器），
    父菜单留在原地，子面板贴着它的右侧展开（参考稿 2026-11-20）。

    2026-11-20 晚定稿：段首那枚蓝色「＋」整列撤掉（用户看视频后明确），图案
    （`add_glyph_path`）自己站到行首当标识。名字没登记的行不画图案，但列宽
    照旧留着——各行标题对齐，不会因为某行缺图案而左右跳。

    构造参数里的 `detail` 不再画在行里（用户 2026-11-16 砍掉了右侧的说明列），
    只作为 tooltip 与无障碍描述：悬停能读到"为什么这一行是灰的"、"连接器有几
    条"，屏幕上则保持一行一个动作。
    """

    def __init__(self, icon, title, english, detail, callback, parent, *,
                 enabled=True, state=None, submenu=False):
        super().__init__(parent)
        self.title, self.english, self.detail = title, english, detail
        self.icon = icon
        self.state = state
        self.submenu = bool(submenu)
        # 子面板正挂在这一行旁边：底色要一直亮着。鼠标此刻早已经在面板里，悬停
        # 态已经掉了——不亮的话用户看不出这张面板是从哪一行长出来的。
        self.open = False
        self._lit_drawn = False
        self.title_font = popup_font(13, 500)
        # `theme.refresh_popup_fonts` 按行内 font 的 pixelSize 重算字号；detail_font
        # 留着是给刷新路径与既有测试用的同一个量（说明文字本身不再绘制）。
        self.detail_font = popup_font(13)
        self.setFont(self.title_font)
        set_ui_height(self, ADD_ROW_HEIGHT)
        # 宽度只能由弹层决定：QPushButton 的 sizeHint 跟着文本走，一条长路径能把
        # 卡片撑得比窗口还宽，标题就再也不会被省略。
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setAccessibleName(title)
        self.setAccessibleDescription(detail)
        self.setToolTip(detail)
        self.setEnabled(bool(enabled))
        self.clicked.connect(lambda: parent.choose(callback, self))

    def should_highlight(self, keyboard: bool = False) -> bool:
        """当前这一行是否应点亮底色（真实悬停、对应子卡展开中、或键盘焦点）。"""
        return bool(
            self.isEnabled()
            and (_pointer_over(self) or self.open or (self.hasFocus() and keyboard))
        )

    def _sync_parent_hover(self) -> None:
        sync = getattr(self.parentWidget(), "sync_hover", None)
        if callable(sync):
            sync()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            parent = self.parentWidget()
            if parent is not None and getattr(parent, "keyboard_focus", False):
                parent.keyboard_focus = False
                self._sync_parent_hover()
        super().mousePressEvent(event)

    def enterEvent(self, event):
        # enter/leave 只当重绘触发器：底色画不画由 `_pointer_over` 现算，事件
        # 本身不记状态——子卡抓着指针时它们根本到不了父卡（见 `_pointer_over`）。
        self.update()
        self._sync_parent_hover()
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        if not getattr(self, "_lit_drawn", False) and self.rect().contains(event.position().toPoint()):
            self.update()
            self._sync_parent_hover()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self.update()
        self._sync_parent_hover()
        super().leaveEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            block = theme.inside_stroke_rect(painter, self.rect(), 2.0)
            keyboard = getattr(self.parentWidget(), "keyboard_focus", False)
            # 悬停底只认鼠标手势（悬停/子卡挂在本行）；焦点底只认键盘流程——
            # 弹层打开时首行本来就带焦点（showEvent 塞的），2026-11-20 视频里
            # "鼠标不在菜单上「文件」行却亮着"就是它，模板的打开态是全灰的。
            # 悬停走 `_pointer_over` 的几何现算：子卡抓着指针时本行的 leave 被
            # 冻结，`underMouse()` 会把旧悬停一直记着（2026-11-21 录屏）。
            lit = self.should_highlight(keyboard)
            self._lit_drawn = lit
            if lit:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover"))
                painter.drawRoundedRect(block, ADD_ROW_RADIUS, ADD_ROW_RADIUS)
            if self.hasFocus() and keyboard:
                # 只有键盘走过来才补一圈内描边：弹层打开时首个可执行行本来就带
                # 焦点，直接画环会让它看起来"已经被选中"，和参考稿的悬停态混淆。
                painter.setPen(QPen(theme.token_color("focus"), 1.0))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(block, ADD_ROW_RADIUS, ADD_ROW_RADIUS)
            enabled = self.isEnabled()
            # 行首图案列（2026-11-20 晚）：加号撤掉，图案自己站到 9 这一列。
            glyph_left = 9.0
            self._paint_glyph(painter, QRectF(glyph_left, 0,
                                              ui_px(ADD_GLYPH_COLUMN), self.height()))
            left = glyph_left + ui_px(ADD_GLYPH_COLUMN) + ui_px(ADD_GLYPH_GAP)
            # 右边距比说明列时期多留一格：标题现在是行里唯一的字，让它贴到内沿
            # 会读成"被裁断"。行尾要画东西时再让出相应的格。
            right = ADD_TITLE_PAD + (ADD_STATE_DOT if self.state else 0)
            if self.submenu:
                right += ADD_CHEVRON_WIDTH
            title_width = max(1.0, self.width() - left - right)
            painter.setFont(self.title_font)
            painter.setPen(theme.token_color("ink" if enabled else "faint"))
            typography.draw_text_centred(
                painter, QRectF(left, 0, title_width, self.height()),
                elide(self.title, self.title_font, title_width))
            if self.state:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("accent" if enabled else "faint"))
                painter.drawEllipse(QPointF(self.width() - ADD_TITLE_PAD - 3, self.height() / 2),
                                    2.6, 2.6)
            if self.submenu:
                self._paint_chevron(painter, enabled)

    def _paint_glyph(self, painter, rect):
        """行首图案（2026-11-20 对齐原型，模板 group-hover 的点亮效果）。

        与行尾「›」同一套笔：细描边、圆角端点。色阶跟着行的状态走——静止时
        muted（比标题低一档，原型里图标本来就比文字淡），鼠标悬停 / 子卡挂在
        本行 / 键盘焦点时提到 ink，禁用行降到 faint。16×16 设计盒按行高等比
        缩放，笔画粗细跟着缩，比例不散。
        """
        path = add_glyph_path(self.icon)
        if path is None:
            return
        size = ui_px(ADD_GLYPH_SIZE)
        scale = size / ADD_GLYPH_SIZE
        painter.save()
        painter.translate(rect.left() + (rect.width() - size) / 2,
                          rect.top() + (rect.height() - size) / 2)
        painter.scale(scale, scale)
        keyboard = getattr(self.parentWidget(), "keyboard_focus", False)
        lit = self.should_highlight(keyboard)
        pen = QPen(theme.token_color("ink" if lit else
                                     ("muted" if self.isEnabled() else "faint")),
                   ADD_GLYPH_STROKE)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)
        painter.restore()

    def _paint_chevron(self, painter, enabled):
        """行尾「›」：两笔折线，与卡片上其它描边同色阶（禁用时降到 faint）。"""
        tip_x = float(self.width() - ADD_TITLE_PAD)
        centre = self.height() / 2
        reach = ui_px(ADD_CHEVRON_HEIGHT) / 2
        depth = reach * 0.72
        pen = QPen(theme.token_color("ink" if enabled else "faint"), 1.5)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPolyline(QPolygonF([
            QPointF(tip_x - depth, centre - reach),
            QPointF(tip_x, centre),
            QPointF(tip_x - depth, centre + reach)]))

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space}:
            if self.isEnabled():
                self.click()
            event.accept()
            return
        parent = self.parentWidget()
        if parent is not None:
            if event.key() == Qt.Key.Key_Right and self.submenu:
                # 键盘用户的"展开"：和点这一行同一个入口。
                if self.isEnabled():
                    self.click()
                event.accept()
                return
            if event.key() == Qt.Key.Key_Left and self.submenu:
                closer = getattr(parent, "close_submenu", None)
                if callable(closer):
                    closer()
                event.accept()
                return
            parent.keyPressEvent(event)
            return
        super().keyPressEvent(event)


class GlassAddPopup(GlassPopup):
    """「添加」菜单：一行标题 + 若干行，`None` 表示一段之间的细分隔线。

    `actions` 每项三种写法：

    * 五元组 ``(icon, title, english, detail, callback)``——旧写法，保留；
    * 字典——需要禁用或状态回显时用：``icon`` / ``title`` / ``detail`` /
      ``callback`` / ``enabled`` / ``state``（``"on"`` 画行尾状态点）；
      ``submenu``（回调，收这一行做锚点）表示这一行点开的是下一层：行尾画
      「›」，本菜单不收起，由调用方在旁边挂子卡；
    * ``None``——分隔线。

    `width` 只是上限（调用方通常传输入卡宽度）；卡片实际宽度贴着最长的标题
    收（见 `_card_width`），夹在 `ADD_CARD_MIN_WIDTH` 与 `ADD_CARD_WIDTH` 之间：
    它是一张浮层，不是输入区的延伸。
    """

    corner_radius = 12

    # 卡面细亮边（模板 border-white/[0.09]）已提升为 WhitePopup 基类默认
    # （`desktop_popup.popup_card_border`），所有弹窗统一有一道轮廓线；
    # 这里不再覆写。

    # 类级默认值：`GlassSessionPopup` 继承本类但自己走 `GlassPopup.__init__`，
    # 这些字段在它身上不存在——收起时（hideEvent/closeEvent）读不到就会在
    # Qt 的事件回调里抛 AttributeError，表现为整进程 access violation。
    on_close = None
    on_submenu_close = None
    open_row = None
    _close_notified = False
    keyboard_focus = False

    @staticmethod
    def _card_width(actions, width=None):
        """按最长标题定宽：图标列 + 标题 + 右侧留白 + 两侧内沿，再夹到上下限。"""
        titles, has_state, has_submenu = [], False, False
        for entry in actions:
            if entry is None:
                continue
            if isinstance(entry, dict):
                titles.append(entry.get("title", ""))
                has_state = has_state or bool(entry.get("state"))
                has_submenu = has_submenu or bool(entry.get("submenu"))
            else:
                titles.append(entry[1])
        metrics = QFontMetricsF(popup_font(13, 500, scaled=False))
        widest = max((metrics.horizontalAdvance(title) for title in titles), default=0.0)
        card_needed = (2 * ADD_ROW_INSET + 9 + ADD_GLYPH_COLUMN + ADD_GLYPH_GAP
                       + widest + ADD_TITLE_PAD + (ADD_STATE_DOT if has_state else 0)
                       + (ADD_CHEVRON_WIDTH if has_submenu else 0))
        needed = 2 * POPUP_MARGIN + ui_px(math.ceil(card_needed))
        limit = ui_px(ADD_CARD_WIDTH) if width is None else min(ui_px(ADD_CARD_WIDTH), int(width))
        return int(max(min(limit, needed), min(ui_px(ADD_CARD_MIN_WIDTH), limit)))

    def __init__(self, owner, actions, width=None, heading="添加", *, on_close=None,
                 on_submenu_close=None):
        super().__init__(owner, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.on_close = on_close
        # 子面板是调用方弹出来的：Left / 「‹」要收起它，只有调用方知道怎么收。
        # 弹层自己不认识那张卡，只负责把键盘意图转出去。
        self.on_submenu_close = on_submenu_close
        self.open_row = None
        self._close_notified = False
        # 行内的焦点描边只在"用键盘走过来的"时候画，见 GlassAddRow.paintEvent。
        self.keyboard_focus = False
        self.setFixedWidth(self._card_width(actions, width))
        layout = QVBoxLayout(self)
        inset = POPUP_MARGIN + ADD_ROW_INSET
        layout.setContentsMargins(inset, POPUP_MARGIN + 4, inset, POPUP_MARGIN + 4)
        layout.setSpacing(1)
        heading_label = label(heading, "muted")
        heading_label.setContentsMargins(6, 0, 0, 0)
        theme.style_widget(heading_label, "color:@muted; font-size:11px; font-weight:500;")
        set_ui_height(heading_label, 18)
        layout.addWidget(heading_label)
        self.rows, self.rules = [], []
        for entry in actions:
            if entry is None:
                rule = AddMenuRule(self)
                layout.addWidget(rule)
                self.rules.append(rule)
                continue
            if isinstance(entry, dict):
                submenu = entry.get("submenu")
                row = GlassAddRow(entry.get("icon", ""), entry.get("title", ""), "",
                                  entry.get("detail", ""),
                                  submenu if submenu is not None
                                  else entry.get("callback", lambda: None),
                                  self, enabled=entry.get("enabled", True),
                                  state=entry.get("state"), submenu=submenu is not None)
            else:
                icon, title, english, detail, callback = entry
                row = GlassAddRow(icon, title, english, detail, callback, self)
            layout.addWidget(row)
            self.rows.append(row)
        items = 1 + len(self.rows) + len(self.rules)
        self.setFixedHeight(2 * (POPUP_MARGIN + 4) + ui_px(18)
                            + ui_px(ADD_ROW_HEIGHT) * len(self.rows)
                            + ui_px(ADD_RULE_HEIGHT) * len(self.rules)
                            + 1 * max(0, items - 1))

    def showEvent(self, event):
        super().showEvent(event)
        self.keyboard_focus = False
        enabled = self.enabled_rows()
        if enabled:
            enabled[0].setFocus(Qt.FocusReason.PopupFocusReason)

    def enabled_rows(self):
        return [row for row in self.rows if row.isEnabled()]

    def choose(self, callback, row=None):
        """点了一行。

        有价值的区别只有两条：**这一行后面还有一层吗**，以及**这层是不是已经
        开着**。有下一层且没开，就把菜单留在原地、把这一行点亮，让调用方在
        旁边挂上子面板；这层已经开着（open_row 就是这一行），再点一下是收起
        子卡（toggle，2026-11-20 用户明确：重复点同一行不是"重建"，是收起）；
        没有下一层，照旧收起后再执行。
        """
        if row is not None and row.submenu:
            self._open_submenu(row, callback)
            return
        self.close()
        callback()

    def _open_submenu(self, row, callback):
        if self.open_row is row:
            # 同一行再点 = 收起子卡，父菜单留在原地。收起走调用方的
            # `on_submenu_close`（`_close_add_panel`）：它只摘子卡、不牵连
            # 父菜单，正好是 toggle 要的语义；高亮在这里自己撤掉。
            self.clear_open_row()
            self.close_submenu()
            return
        self.open_row = row
        for other in self.rows:
            if other.open != (other is row):
                other.open = other is row
                other.update()
        self.sync_hover()
        callback(row)

    def sync_hover(self) -> None:
        """同步每行的悬停/展开高亮，清掉子卡 grab 期间漏掉 leave 的残留底色。"""
        keyboard = self.keyboard_focus
        for row in self.rows:
            check = getattr(row, "should_highlight", None)
            if not callable(check):
                continue
            if getattr(row, "_lit_drawn", False) != check(keyboard):
                row.update()

    def clear_open_row(self):
        """子面板收起了：撤掉那一行的高亮，下次打开菜单从干净状态开始。

        `open` 只有 `GlassAddRow` 才有——`GlassSessionPopup` 的行是 `MenuRow`，
        继承链上拿不到这个属性，读不到就当没亮过（在 closeEvent 里抛异常会变成
        整进程 access violation，见类头那条注释）。
        """
        self.open_row = None
        for row in self.rows:
            if getattr(row, "open", False):
                row.open = False
                row.update()
        self.sync_hover()

    def close_submenu(self):
        closer = self.on_submenu_close
        if callable(closer):
            closer()

    def notify_closed(self):
        """收起只通知一次：`close()` 与 Qt 自己收起弹层都可能走到这里。"""
        if self._close_notified:
            return
        self._close_notified = True
        self.clear_open_row()
        if self.on_close is not None:
            self.on_close()

    def closeEvent(self, event):
        self.notify_closed()
        super().closeEvent(event)

    def hideEvent(self, event):
        # Qt 收起 `Qt::Popup` 时只 hide、不发 closeEvent（见 WhitePopup 的说明），
        # 所以"菜单已关"这条状态得在 hide 里也记一次。
        self.notify_closed()
        super().hideEvent(event)

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key.Key_Escape:
            self.close()
            return
        rows = self.enabled_rows()
        if not rows:
            super().keyPressEvent(event)
            return
        if key in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End}:
            self.keyboard_focus = True
            current = next((i for i, row in enumerate(rows) if row.hasFocus()), -1)
            if key == Qt.Key.Key_Home:
                target = 0
            elif key == Qt.Key.Key_End:
                target = len(rows) - 1
            elif current < 0:
                target = 0 if key == Qt.Key.Key_Down else len(rows) - 1
            else:
                target = (current + (1 if key == Qt.Key.Key_Down else -1)) % len(rows)
            rows[target].setFocus()
            event.accept()
            return
        super().keyPressEvent(event)


# ── 技能面板 ────────────────────────────────────────────────────
#
# 形态照参考稿（WorkBuddy「技能」子面板，2026-11-20 用户逐项比对后定稿）：
# 卡里**没有标题行**，第一眼就是一块圆角搜索胶囊；列表每项是「圆形彩色徽标 +
# 名称 + 一行灰说明」，说明只占一行、放不下就省略（不换行）；底部两条管理
# 动作。卡面里没有任何分隔线——分组靠留白和色阶，线一多就退回表格。
#
# 与「添加」卡刻意不共用行高：那是动作菜单（34 行），这是浏览器。但参考稿
# （WorkBuddy 2026-11-20 第三次比对）里子卡的行距**和父卡菜单行一样紧**——两行
# 文字塞进一行菜单行的高度，卡宽约父卡的 1.6 倍，整卡只比父卡高一点。照这个比例
# 定数：行高压到 38，宽压到 305，两张卡才读成同一层（"太大了"两轮反馈的终值）。

SKILL_CARD_WIDTH = 264
SKILL_CARD_MIN_WIDTH = 228
# 列表区最高 252。它只是**设计上限**——真正能长多高由 `fit_to_height`
# 按屏幕剩余高度决定。
SKILL_LIST_MAX_HEIGHT = 252
SKILL_ROW_GAP = 1
# 两行式行：3 上留白 + 15 标题 + 1 缝 + 说明行 + 3 下留白。
SKILL_ROW_HEIGHT = 35
# 底部动作行（只有一行字 + 一枚线性图标），与「添加」卡行高同档。
SKILL_ACTION_HEIGHT = 28
SKILL_BADGE_SIZE = 16
SKILL_TITLE_HEIGHT = 15
# 行内左右留白、徽标到文字的间距。量宽与绘制共用这一套数（见 `_text_width`）。
# 行内只留 2：徽标左缘要与搜索框左缘对齐——参考稿那两条竖线是齐的，多缩一格
# 就能看出"列表比搜索框往里挪了一截"。
SKILL_ROW_PAD_X = 2
SKILL_BADGE_GAP = 7
# 列表与底部动作之间：**不画线**，用一段比行距更宽的留白分段（参考稿如此）。
SKILL_ACTION_GAP = 6

# 列表宽度不再给滚动条留位：纵向条在子卡里改成常隐（滚轮仍可滚），行块左右
# 才会对称——参考稿那两侧是等宽的。
SUB_SEARCH_HEIGHT = 28
SUB_SEARCH_RADIUS = 7
SUB_SEARCH_ICON = 12
SUB_SEARCH_ICON_INSET = 8

# 徽标配色：饱和实心圆 + 压在上面的字。只求"相邻两项颜色不同、能一眼分开"，
# 不做语义映射（技能类别本来也不稳定）。
_SKILL_BADGE_TOKENS = ("accent", "positive", "warning", "danger")


def _skill_badge_colors(name: str) -> tuple[QColor, QColor]:
    """返回 (字色, 圆底色)：彩底圆徽标，浅底自动换近黑的字。"""
    seed = sum(ord(char) for char in name) if name else 0
    token = _SKILL_BADGE_TOKENS[seed % len(_SKILL_BADGE_TOKENS)]
    fill = theme.token_color(token)
    ink = QColor("#ffffff") if fill.lightness() < 200 else QColor("#1a1a1c")
    return ink, fill


def _paint_row_glyph(painter, rect: QRectF, kind: str):
    """子卡里的线性图标：`import`（托盘+上箭头）与 `settings`（同心圆环）。

    参考稿这两枚是细笔画图标，不是文字符号——`+`/`◎` 这类字在 15 号下重心
    会偏，两行摆在一起看得出来。
    """
    color = theme.token_color("muted")
    painter.save()
    painter.setBrush(Qt.BrushStyle.NoBrush)
    pen = QPen(color, max(1.0, rect.width() / 13.0))
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    inner = rect.adjusted(rect.width() * 0.22, rect.width() * 0.22,
                          -rect.width() * 0.22, -rect.width() * 0.22)
    cx = inner.center().x()
    if kind == "import":
        # 向上箭头 + 托盘：箭头指向卡外（"从本地拿进来"），底下一横是托盘。
        top, bottom = inner.top(), inner.bottom()
        painter.drawLine(QPointF(cx, top), QPointF(cx, bottom - inner.height() * 0.22))
        painter.drawLine(QPointF(cx, top), QPointF(cx - inner.width() * 0.26, top + inner.height() * 0.26))
        painter.drawLine(QPointF(cx, top), QPointF(cx + inner.width() * 0.26, top + inner.height() * 0.26))
        painter.drawLine(QPointF(inner.left(), bottom), QPointF(inner.right(), bottom))
    elif kind == "add":
        # 细线加号：用于「添加连接器」等新建动作，与托盘图标统一笔画粗细。
        cy = inner.center().y()
        arm = min(inner.width(), inner.height()) * 0.38
        painter.drawLine(QPointF(cx - arm, cy), QPointF(cx + arm, cy))
        painter.drawLine(QPointF(cx, cy - arm), QPointF(cx, cy + arm))
    else:
        # 同心圆环（设置）：外环 + 中心实点。
        painter.drawEllipse(inner)
        painter.setBrush(color)
        painter.setPen(Qt.PenStyle.NoPen)
        dot = inner.width() * 0.26
        painter.drawEllipse(QRectF(cx - dot / 2, inner.center().y() - dot / 2, dot, dot))
    painter.restore()


class PanelSearch(QLineEdit):
    """子卡顶部的搜索框：圆角填充胶囊 + 左侧一枚放大镜。

    QSS 画不出"图标压在输入框里"（border/padding 撑不出图标定位），所以底色
    与圆角自己画、文字靠 `setTextMargins` 从图标后面起排。底色取
    `composer_hover`——它比卡面 `sheet` 亮一档；通用 `hover` 是"变暗"，压在
    卡面上等于没画。
    """

    def __init__(self, placeholder, parent=None):
        super().__init__(parent)
        self.setPlaceholderText(placeholder)
        self.setClearButtonEnabled(True)
        self.setFixedHeight(ui_px(SUB_SEARCH_HEIGHT))
        icon = ui_px(SUB_SEARCH_ICON)
        self.setTextMargins(ui_px(SUB_SEARCH_ICON_INSET) * 2 + icon, 0, ui_px(6), 0)
        theme.style_widget(
            self,
            "QLineEdit { background:transparent; border:none; color:@ink;"
            " font-size:13px; }")

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color("composer_hover"))
            radius = ui_px(SUB_SEARCH_RADIUS)
            painter.drawRoundedRect(QRectF(self.rect()), radius, radius)
            size = ui_px(SUB_SEARCH_ICON)
            x = ui_px(SUB_SEARCH_ICON_INSET)
            centre = QPointF(x + size * 0.42, self.height() / 2 - size * 0.06)
            ring = size * 0.36
            pen = QPen(theme.token_color("muted"), max(1.2, ui_px(1.5)))
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(centre, ring, ring)
            # 手柄：从环的右下缘 45° 探出。
            offset = ring * 0.72
            painter.drawLine(QPointF(centre.x() + offset, centre.y() + offset),
                             QPointF(centre.x() + offset + ring * 0.62,
                                     centre.y() + offset + ring * 0.62))
        super().paintEvent(event)


def _owner_panel(widget):
    parent = widget.parentWidget()
    while parent is not None and not hasattr(parent, "keyboard_focus"):
        parent = parent.parentWidget()
    return parent


class SkillRow(QPushButton):
    """技能行：圆形徽标 + 名称 + 一行说明（放不下就省略，不换行）。

    说明只占一行是刻意的：一列技能扫读时，用户靠"名字 + 前半句"就能定位，
    换行会让每行高度各不相同、列表看起来参差不齐（参考稿就是这么排的）。
    完整描述留在 tooltip / 无障碍描述里。

    `detail` 为空时退化成动作行（底部「从本地添加技能」「管理技能」），此时
    `glyph` 是矢量图标名（``import`` / ``settings``），占徽标位。
    """

    def __init__(self, title, detail, callback, parent, *, content_width=0,
                 glyph=None, active=False, on_pick=None):
        super().__init__(parent)
        self.title, self.detail, self.active, self.glyph = title, detail, active, glyph
        self.title_font = popup_font(13, 500)
        self.detail_font = popup_font(11)
        self.setFont(self.title_font)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setAccessibleName(title)
        self.setAccessibleDescription(detail)
        # 宽度由面板给：QPushButton 的 sizeHint 跟着文本走，一条长描述能把卡片
        # 撑得比屏幕还宽。
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._content_width = content_width
        self._sync_tooltip()
        self.setFixedHeight(self.preferred_height())
        # `on_pick` 是"就地翻转"的路子（技能行）：面板不收起，用户能连着挑
        # 好几个。不给就走 `choose`——动作行（添加/管理）点完就该关。
        if on_pick is None:
            self.clicked.connect(lambda: parent.choose(callback))
        else:
            self.clicked.connect(lambda: on_pick(self, callback))

    def _text_width(self):
        """说明/标题的可用宽度：量宽和绘制必须用同一个数。

        以前量高按 26 的内缩、绘制按 14，差出 12 px：卡在边界上的那句话会被量
        成两行、画成一行，行里留下一条看不见的空白。现在说明是单行省略，宽度
        仍然只在这里算一次，绘制与 elide 都取它——两处一分开，省略号就会提前
        或滞后。
        """
        width = self.width()
        if width <= 200:      # 构造期还没进布局，宽度是默认值
            width = self._content_width
        return max(60.0, width - (ui_px(SKILL_ROW_PAD_X) + ui_px(SKILL_BADGE_SIZE)
                                  + ui_px(SKILL_BADGE_GAP)) - ui_px(SKILL_ROW_PAD_X))

    def preferred_height(self):
        # 固定行高：说明单行省略以后，行高与文本长度无关——这也是列表整齐的
        # 前提（`_whole_rows_height` 按固定高度累加，不会出现半行）。
        return ui_px(SKILL_ACTION_HEIGHT if not self.detail else SKILL_ROW_HEIGHT)

    def _sync_tooltip(self):
        if not self.detail:
            self.setToolTip("")
            return
        reserve = ui_px(22) if self.active else 0
        available = max(1.0, self._text_width() - reserve)
        clipped = QFontMetricsF(self.detail_font).horizontalAdvance(self.detail) > available
        self.setToolTip(self.detail if clipped else "")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_tooltip()

    def enterEvent(self, event):
        # enter/leave 只当重绘触发器：底色画不画由 `_pointer_over` 现算。子卡
        # 抓着指针时父卡收不到这些事件，也不需要——重绘只发生在状态真变的
        # 时候，光标几何那时自愈。
        self.update()
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        if not getattr(self, "_lit_drawn", False) and self.rect().contains(event.position().toPoint()):
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            block = theme.inside_stroke_rect(painter, self.rect(), 2.0)
            if _pointer_over(self) or self.hasFocus():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover"))
                painter.drawRoundedRect(block, ADD_ROW_RADIUS, ADD_ROW_RADIUS)
            panel = _owner_panel(self)
            if self.hasFocus() and getattr(panel, "keyboard_focus", False):
                painter.setPen(QPen(theme.token_color("focus"), 1.0))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(block, ADD_ROW_RADIUS, ADD_ROW_RADIUS)
            badge = ui_px(SKILL_BADGE_SIZE)
            pad = ui_px(SKILL_ROW_PAD_X)
            # 有说明时徽标与**标题行**对齐（不是与整行居中）：下面那行说明是
            # 附属信息，徽标跟着它一起往下沉会让首行文字看起来"低了一截"。
            top = ui_px(4) if self.detail else 0
            title_h = ui_px(SKILL_TITLE_HEIGHT)
            badge_y = (top + (title_h - badge) / 2 if self.detail
                       else (self.height() - badge) / 2)
            if self.glyph:
                _paint_row_glyph(painter, QRectF(pad, badge_y, badge, badge), self.glyph)
            else:
                foreground, background = _skill_badge_colors(self.title)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(background)
                painter.drawEllipse(QRectF(pad, badge_y, badge, badge))
                painter.setFont(popup_font(11, 600))
                painter.setPen(foreground)
                initial = (self.title[:1] or "?").upper()
                typography.draw_text_centred(
                    painter, QRectF(pad, badge_y, badge, badge), initial,
                    Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
            left = pad + badge + ui_px(SKILL_BADGE_GAP)
            # 已激活的行尾有一枚勾，标题要让出那一格；说明行同理。
            reserve = ui_px(22) if self.active else 0
            text_width = max(1.0, self._text_width() - reserve)
            painter.setFont(self.title_font)
            painter.setPen(theme.token_color("ink"))
            if self.detail:
                typography.draw_text_centred(
                    painter, QRectF(left, top, text_width, title_h),
                    elide(self.title, self.title_font, text_width))
                painter.setFont(self.detail_font)
                painter.setPen(theme.token_color("muted"))
                detail_rect = QRectF(left, top + title_h + ui_px(1), text_width,
                                     self.height() - top - title_h - ui_px(3))
                typography.draw_text_centred(
                    painter, detail_rect,
                    elide(self.detail, self.detail_font, detail_rect.width()))
            else:
                typography.draw_text_centred(
                    painter, QRectF(left, 0, text_width, self.height()),
                    elide(self.title, self.title_font, text_width))
            if self.active:
                x = self.width() - ui_px(16)
                y = (top + title_h / 2 if self.detail else self.height() / 2)
                painter.setPen(QPen(theme.token_color("accent"), 1.5))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawLine(QPointF(x - 4, y), QPointF(x - 1, y + 3))
                painter.drawLine(QPointF(x - 1, y + 3), QPointF(x + 5, y - 4))

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space}:
            self.click()
            event.accept()
            return
        panel = _owner_panel(self)
        if panel is not None:
            panel.keyPressEvent(event)
            return
        super().keyPressEvent(event)


def _list_chrome_height(panel):
    """卡片里**除列表滚动区以外**的固定开销（外沿留白、标题、搜索框、分隔线、底部动作）。

    列表高度要按"屏幕能给多少"倒推，就得先知道这些拿走多少。全部子控件都被
    `setFixedHeight` 钉过，所以布局最小尺寸是一本准账。
    """
    return panel.layout().minimumSize().height() - panel.scroll.height()


def _whole_rows_height(heights, gap, cap):
    """在 `cap` 里能**整行**放下的高度：宁可少露一行，也不留半截行。

    以前直接 `min(cap, 总和)`，列表底边经常把一行切成两半——用户看到的是一句话
    被卡片边缘削掉（2026-11-20 截图）。这里按行累加，最后一行放不下就停在上一行。
    """
    total = 0
    for index, height in enumerate(heights):
        step = height if index == 0 else height + gap
        if index and total + step > cap:
            break
        total += step
    return total


class SkillPanel(GlassPopup):
    """技能面板：搜索 + 可滚动列表 + 底部管理动作。

    `skills` 每项：``name`` / ``detail`` / ``active`` / ``callback``。
    与「添加」卡共用同一条收起通知路径（`on_close` 只发一次）。

    它是「技能」这一行的**下一层**：由调用方摆在那一行右侧（参考稿 2026-11-20），
    所以自己的高度不能由内容想长多长就长多长——`fit_to_height` 按屏幕给的高度
    反推列表能放几行，卡片整体永不越出屏幕。
    """

    corner_radius = 12
    on_close = None
    on_resize = None
    _close_notified = False
    keyboard_focus = False

    def __init__(self, owner, skills, width=None, *, heading="技能",
                 install=None, manage=None, on_close=None, max_list_height=None,
                 on_resize=None):
        super().__init__(owner, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.on_close = on_close
        self.on_resize = on_resize
        self._close_notified = False
        self.keyboard_focus = False
        # 列表上限既受设计高度约束，也要给屏幕留位置。`_design_list_cap` 是设计
        # 上限（不随一次摆放而变），`_max_list_height` 是本次实际可用值。
        self._design_list_cap = min(ui_px(SKILL_LIST_MAX_HEIGHT),
                                    int(max_list_height) if max_list_height else 10**6)
        self._max_list_height = self._design_list_cap
        limit = ui_px(SKILL_CARD_WIDTH)
        requested = (limit if width is None
                     else max(ui_px(SKILL_CARD_MIN_WIDTH), min(int(width), limit)))
        self.setFixedWidth(requested)
        inset = POPUP_MARGIN + ADD_ROW_INSET
        # 纵向滚动条常隐（滚轮/键盘照样滚），行块才会左右对称。
        self._content_width = requested - 2 * inset
        layout = QVBoxLayout(self)
        layout.setContentsMargins(inset, POPUP_MARGIN + 6, inset, POPUP_MARGIN + 6)
        layout.setSpacing(ui_px(4))
        # 标题**不上屏**：参考稿的第一行就是搜索框。控件留着只是为了
        # `_sync_heading` 有个地方写「已激活 N」——它是无障碍与测试读的状态，
        # 屏幕上由行尾那枚勾回显。
        self.heading = label(heading, "muted")
        theme.style_widget(self.heading, "color:@muted; font-size:13px;")
        set_ui_height(self.heading, 20)
        self.heading.hide()
        layout.addWidget(self.heading)
        self._heading_base = heading

        self.search = PanelSearch("搜索技能", self)
        self.search.textChanged.connect(self.filter_rows)
        self.search.installEventFilter(self)
        layout.addWidget(self.search)

        self.scroll = QScrollArea(self)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.viewport().setAutoFillBackground(False)
        content = QWidget()
        content.setAutoFillBackground(False)
        rows_layout = QVBoxLayout(content)
        rows_layout.setContentsMargins(0, 0, 0, 0)
        rows_layout.setSpacing(ui_px(SKILL_ROW_GAP))
        self.rows = []
        for entry in skills:
            row = SkillRow(entry["name"], entry.get("detail", ""), entry["callback"], self,
                           content_width=self._content_width, active=entry.get("active", False),
                           on_pick=self._pick)
            self.rows.append(row)
            rows_layout.addWidget(row)
        rows_layout.addStretch(1)
        self.scroll.setWidget(content)
        layout.addWidget(self.scroll)

        self.actions = []
        if install is not None or manage is not None:
            # 分段用留白，不画线：卡里一有条线就退回"表格"，参考稿整张卡没有线。
            layout.addSpacing(ui_px(SKILL_ACTION_GAP))
            if install is not None:
                self.actions.append(self._action("从本地添加技能", "import", install))
            if manage is not None:
                self.actions.append(self._action("管理技能", "settings", manage))
            for row in self.actions:
                layout.addWidget(row)
        self._sync_heading()
        self._sync_list_height()

    def _action(self, title, glyph, callback):
        return SkillRow(title, "", callback, self, content_width=self._content_width, glyph=glyph)

    def filter_rows(self, text):
        needle = text.strip().casefold()
        for row in self.rows:
            # 名称与描述都参与匹配：只背得出"图像处理"这种描述词的用户，
            # 也应该能把 buddy-image-processing 筛出来。
            haystack = f"{row.title} {row.detail}".casefold()
            row.setVisible(not needle or needle in haystack)
        self._sync_list_height()

    def _sync_list_height(self):
        visible = [row for row in self.rows if not row.isHidden()]
        heights = [row.height() for row in visible]
        gap = round(ui_px(SKILL_ROW_GAP))
        natural = sum(heights) + gap * max(0, len(visible) - 1)
        floor = min(ui_px(SKILL_ROW_HEIGHT), natural) if visible else ui_px(28)
        cap = max(self._max_list_height, floor)
        if natural > cap:
            natural = max(_whole_rows_height(heights, gap, cap), floor)
        self.scroll.setFixedHeight(natural)
        self.layout().activate()
        # 卡片高度取**布局最小值**，不是 sizeHint：QScrollArea 的 sizeHint 与它被
        # 钉死的高度是两个数，按 sizeHint 定高会让卡片比内容矮一截，最后一行
        # （「管理技能」）被卡边裁掉——2026-11-20 用户截图。
        self.setFixedHeight(self.layout().minimumSize().height())
        self._notify_resized()

    def fit_to_height(self, budget):
        """把整张卡片的高压进 `budget`（屏幕可用高度）：列表自己滚，卡片不越界。"""
        cap = int(budget) - _list_chrome_height(self)
        self._max_list_height = max(ui_px(ADD_ROW_HEIGHT),
                                    min(self._design_list_cap, cap))
        self._sync_list_height()
        return self.height()

    def min_card_height(self):
        """再压也要放得下的部分：固定开销 + 两行列表（列表还能滚）。

        `fit_to_height` 只保证"放得进预算"——给 10 像素它也会老实压成一条。
        调用方拿这个当下界：行贴着屏幕底边时，宁可让卡片往上借一点空间，也不要
        压成只剩标题（两行是"还看得出这是个列表"的最小值）。
        """
        return (_list_chrome_height(self) + ui_px(SKILL_ROW_HEIGHT) * 2
                + ui_px(SKILL_ROW_GAP))

    def refresh_typography(self):
        """换字号档/主题后重算一次高度账。

        `WhitePopup.refresh_typography` 会把子控件钉回**建卡那一刻**记下的固定
        高度（`_popupTypographyHeight`）——列表的滚动区也在里面。不接这一棒，
        换一次主题，按屏幕预算收窄过的列表就弹回构造时的高度，卡片又长出屏幕。
        """
        changed = super().refresh_typography()
        # 构造期的 StyleChange 会挂一个延迟调用，那时滚动区可能还没建好。
        if changed and getattr(self, "scroll", None) is not None:
            self._sync_list_height()
        return changed

    def _notify_resized(self):
        notify = self.on_resize
        if notify is not None and self.isVisible():
            notify(self)

    def enabled_rows(self):
        return [row for row in [*self.rows, *self.actions]
                if not row.isHidden() and row.isEnabled()]

    def choose(self, callback):
        self.close()
        callback()

    def _pick(self, row, callback):
        """技能行：就地翻转，面板不收起。

        装技能很少只装一个——关掉面板再开一次是白白打断。勾选态本身就是
        回执，所以这里不再弹提示条：浮层上再叠一条反而挡住下一行。
        `callback` 返回真实状态（预算不够时激活会失败），面板以它为准。
        """
        wanted = not row.active
        typing = self.search.hasFocus()
        result = callback(wanted)
        row.active = wanted if result is None else bool(result)
        row._sync_tooltip()
        row.update()
        self._sync_heading()
        # 正在搜索框里筛技能的人，点一行只是想装它：焦点别被按钮抢走，
        # 不然接着敲的两个字就落进空气里了。键盘上下选行时搜索框本来没有
        # 焦点，这里自然也不会把焦点环从那一行挪开。
        if typing:
            self.search.setFocus(Qt.FocusReason.OtherFocusReason)

    def active_count(self):
        return sum(1 for row in self.rows if row.active)

    def _sync_heading(self):
        count = self.active_count()
        self.heading.setText(
            self._heading_base if not count else f"{self._heading_base} · 已激活 {count}")

    def notify_closed(self):
        if self._close_notified:
            return
        self._close_notified = True
        if self.on_close is not None:
            self.on_close()

    def closeEvent(self, event):
        self.notify_closed()
        super().closeEvent(event)

    def hideEvent(self, event):
        self.notify_closed()
        super().hideEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        self.keyboard_focus = False
        # 行高是按真实宽度量的；真实宽度要进了布局才拿得到，所以这里补一次
        # 复量，否则构造期按兜底宽度算出来的行高会多留或少留一两行。
        for row in self.rows:
            row.setFixedHeight(row.preferred_height())
        self._sync_list_height()
        self.search.setFocus(Qt.FocusReason.PopupFocusReason)

    def eventFilter(self, obj, event):
        if obj is self.search and event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if key in {Qt.Key.Key_Down, Qt.Key.Key_Up, Qt.Key.Key_Escape}:
                self.keyPressEvent(event)
                return True
            if key in {Qt.Key.Key_Return, Qt.Key.Key_Enter}:
                # 回车进搜索结果里的第一条：多条不猜用户想要哪条是空想——
                # 列表里永远有"最上面那条"，和鼠标点第一行是同一个结果。
                rows = [row for row in self.rows if not row.isHidden()]
                if rows:
                    rows[0].click()
                return True
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key.Key_Escape:
            self.close()
            return
        rows = self.enabled_rows()
        if not rows:
            super().keyPressEvent(event)
            return
        if key in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End}:
            self.keyboard_focus = True
            current = next((index for index, row in enumerate(rows) if row.hasFocus()), -1)
            if key == Qt.Key.Key_Home:
                target = 0
            elif key == Qt.Key.Key_End:
                target = len(rows) - 1
            elif current < 0:
                target = 0 if key == Qt.Key.Key_Down else len(rows) - 1
            else:
                target = (current + (1 if key == Qt.Key.Key_Down else -1)) % len(rows)
            rows[target].setFocus()
            if rows[target] in self.rows:
                self.scroll.ensureWidgetVisible(rows[target])
            event.accept()
            return
        super().keyPressEvent(event)


# ── 连接器面板 ──────────────────────────────────────────────────
#
# 参考稿（WorkBuddy，2026-11-17）与技能面板同一形态：顶部搜索框、一列
# 「徽标 + 名称 + 行尾动作」的条目、底部一个管理动作。差别在行尾那枚动作是
# **可以就地翻转的开关**（连接/断开），点行本身则进配置——所以行被切成两个
# 命中区，见 `ConnectorRow._switch_rect`。
#
# 行只有一行文字：外部服务的启动命令往往很长，塞进卡里只能截成
# 「npx -y @modelcontext…」，读不出是哪个服务。完整命令留在 tooltip 里。
CONNECTOR_CARD_WIDTH = 264
CONNECTOR_CARD_MIN_WIDTH = 228
# 设计上限，真正的高度由 `fit_to_height` 按屏幕剩余高度定（见 SKILL_LIST_MAX_HEIGHT）。
# 最多展示 5 行连接器（5 * 32 + 4 * 1 = 164），超出后在列表内滚动，避免连接器过多时弹窗拉得过长。
CONNECTOR_LIST_MAX_HEIGHT = 164
CONNECTOR_ROW_GAP = 1
CONNECTOR_ROW_HEIGHT = 32
CONNECTOR_BADGE_SIZE = 16
# 行尾开关：iOS 比例（宽 ≈ 1.7 × 高）的胶囊轨 + 白钮，尺寸固定——以前那枚
# 「已启用 / 启用」文字胶囊的宽度跟着字走，中英混排时行尾参差不齐。
CONNECTOR_SWITCH_WIDTH = 30
CONNECTOR_SWITCH_HEIGHT = 18
# 右缘内缩与左侧徽标对称（徽标也压在 8px 上）。
CONNECTOR_SWITCH_INSET = 8

# 状态的文字口径：只进 tooltip / 无障碍描述，屏幕上画的是开关本身。
_CONNECTOR_STATE_TEXT = {True: "已启用", False: "已停用"}


class ConnectorRow(QPushButton):
    """一个连接器：徽标 + 名称 + 行尾开关。

    两个命中区：点行尾的开关只做启用/停用（就地翻转，面板不关）；点行其它
    位置进配置窗。把两件事压在同一个 `clicked` 上会变成"点哪儿都在切状态"，
    想改地址的人会先把服务关掉。
    """

    def __init__(self, entry, parent, *, content_width=0, on_toggle=None, on_edit=None):
        super().__init__(parent)
        # 原始条目留着：开关回调要按来源决定写哪一层配置，面板不该替调用方猜。
        self.entry = entry
        self.name = entry["name"]
        self.detail = entry.get("detail", "")
        self.origin_label = entry.get("origin_label", "")
        self.status = entry.get("status", "")
        self.enabled = bool(entry.get("enabled", True))
        self.tone = entry.get("tone", "muted")
        self.title_font = popup_font(13, 500)
        self.setFont(self.title_font)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(self.name)
        self.setAccessibleDescription(self._accessible_text())
        self.setToolTip(self._tip_text())
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        set_ui_height(self, CONNECTOR_ROW_HEIGHT)
        self._content_width = content_width
        self._on_toggle = on_toggle
        self._on_edit = on_edit
        # 指针压在开关上时提亮轨道：这行有两个动作，得让人看出"这一小块"才是开关。
        self._hover_switch = False
        self.setMouseTracking(True)
        self.setFixedHeight(ui_px(CONNECTOR_ROW_HEIGHT))

    def _tip_text(self):
        if self.status:
            return self.status
        detail = self.detail.strip()
        if len(detail) > 48:
            return detail[:45].rstrip() + "..."
        return detail

    def _accessible_text(self):
        status = self.status or self.state_text()
        return " · ".join(part for part in (self.origin_label, self.detail, status) if part)

    def state_text(self):
        return _CONNECTOR_STATE_TEXT[self.enabled]

    def _switch_rect(self) -> QRectF:
        """行尾开关的矩形；绘制与命中用同一个函数，不会错位。"""
        width = ui_px(CONNECTOR_SWITCH_WIDTH)
        height = ui_px(CONNECTOR_SWITCH_HEIGHT)
        right = self.width() - ui_px(CONNECTOR_SWITCH_INSET)
        return QRectF(right - width, (self.height() - height) / 2, width, height)

    def _hover_area(self) -> QRectF:
        """悬停高亮的命中范围：比轨道四周各宽出几像素，贴边也不算走空。"""
        return self._switch_rect().adjusted(-4, -7, 4, 7)

    def enterEvent(self, event):
        # 行底与开关各自记悬停：enter/leave 只当重绘触发器，行底画不画由
        # `_pointer_over` 现算（子卡抓着指针时 underMouse() 是坏掉的，见它）。
        self.update()
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        hover = self._hover_area().contains(event.position())
        if hover != self._hover_switch:
            self._hover_switch = hover
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self.update()
        if self._hover_switch:
            self._hover_switch = False
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            inside_switch = self._switch_rect().contains(event.position())
            handler = self._on_toggle if inside_switch else self._on_edit
            if handler is not None:
                handler(self)
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            block = theme.inside_stroke_rect(painter, self.rect(), 2.0)
            if _pointer_over(self) or self.hasFocus():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover"))
                painter.drawRoundedRect(block, ADD_ROW_RADIUS, ADD_ROW_RADIUS)
            panel = _owner_panel(self)
            if self.hasFocus() and getattr(panel, "keyboard_focus", False):
                painter.setPen(QPen(theme.token_color("focus"), 1.0))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(block, ADD_ROW_RADIUS, ADD_ROW_RADIUS)

            badge = ui_px(CONNECTOR_BADGE_SIZE)
            badge_y = (self.height() - badge) / 2
            foreground, background = _skill_badge_colors(self.name)
            painter.setPen(Qt.PenStyle.NoPen)
            # 停用的条目把徽标压成灰底：列表里一眼分得开"在用"和"挂着"。
            painter.setBrush(background if self.enabled else theme.token_color("hover"))
            painter.drawEllipse(QRectF(ui_px(SKILL_ROW_PAD_X), badge_y, badge, badge))
            painter.setFont(popup_font(11, 600))
            painter.setPen(foreground if self.enabled else theme.token_color("faint"))
            typography.draw_text_centred(
                painter, QRectF(ui_px(SKILL_ROW_PAD_X), badge_y, badge, badge),
                (self.name[:1] or "?").upper(),
                Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)

            switch = self._switch_rect()
            left = ui_px(SKILL_ROW_PAD_X) + badge + ui_px(SKILL_BADGE_GAP)
            title_width = max(1.0, switch.left() - left - 10)
            painter.setFont(self.title_font)
            painter.setPen(theme.token_color("ink" if self.enabled else "muted"))
            typography.draw_text_centred(
                painter, QRectF(left, 0, title_width, self.height()),
                elide(self.name, self.title_font, title_width))

            # 开关：iOS 式绿轨白钮，关掉是中性灰轨白钮。几何与配色都在
            # theme.paint_switch 里，改尺寸/圆角/钮径只动那一处。
            theme.paint_switch(painter, switch, self.enabled, hover=self._hover_switch)

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter}:
            if self._on_edit is not None:
                self._on_edit(self)
            event.accept()
            return
        if event.key() == Qt.Key.Key_Space:
            if self._on_toggle is not None:
                self._on_toggle(self)
            event.accept()
            return
        panel = _owner_panel(self)
        if panel is not None:
            panel.keyPressEvent(event)
            return
        super().keyPressEvent(event)


class ConnectorPanel(GlassPopup):
    """连接器面板：搜索 + 可滚动列表 + 底部「添加连接器」。

    `entries` 每项：``name`` / ``detail``（启动命令或地址）/ ``status`` /
    ``enabled`` / ``on_toggle`` / ``on_edit``。开关与编辑都走调用方给的
    回调：面板只负责画和翻转，不碰配置——写盘失败时它拿不到原因，状态还
    会停在"已启用"上。调用方按返回值调 `set_enabled` 回填真实状态。
    """

    corner_radius = 12
    on_close = None
    on_resize = None
    _close_notified = False
    keyboard_focus = False

    def __init__(self, owner, entries, width=None, *, heading="连接器", add=None,
                 on_close=None, max_list_height=None, empty_hint="", on_resize=None):
        super().__init__(owner, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.on_close = on_close
        self.on_resize = on_resize
        self._close_notified = False
        self.keyboard_focus = False
        self._design_list_cap = min(ui_px(CONNECTOR_LIST_MAX_HEIGHT),
                                    int(max_list_height) if max_list_height else 10**6)
        self._max_list_height = self._design_list_cap
        limit = ui_px(CONNECTOR_CARD_WIDTH)
        requested = (limit if width is None
                     else max(ui_px(CONNECTOR_CARD_MIN_WIDTH), min(int(width), limit)))
        self.setFixedWidth(requested)
        inset = POPUP_MARGIN + ADD_ROW_INSET
        # 与技能卡同一套：纵向条常隐，行块左右对称，标题不上屏。
        self._content_width = requested - 2 * inset
        layout = QVBoxLayout(self)
        layout.setContentsMargins(inset, POPUP_MARGIN + 6, inset, POPUP_MARGIN + 6)
        layout.setSpacing(ui_px(4))

        self._heading_base = heading
        self.heading = label(heading, "muted")
        theme.style_widget(self.heading, "color:@muted; font-size:13px;")
        set_ui_height(self.heading, 20)
        self.heading.hide()
        layout.addWidget(self.heading)

        self.search = PanelSearch("搜索连接器", self)
        self.search.textChanged.connect(self.filter_rows)
        self.search.installEventFilter(self)
        layout.addWidget(self.search)

        self.scroll = QScrollArea(self)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.viewport().setAutoFillBackground(False)
        content = QWidget()
        content.setAutoFillBackground(False)
        rows_layout = QVBoxLayout(content)
        rows_layout.setContentsMargins(0, 0, 0, 0)
        rows_layout.setSpacing(ui_px(CONNECTOR_ROW_GAP))
        self.rows = []
        for entry in entries:
            row = ConnectorRow(entry, self, content_width=self._content_width,
                               on_toggle=entry.get("on_toggle"), on_edit=entry.get("on_edit"))
            self.rows.append(row)
            rows_layout.addWidget(row)
        rows_layout.addStretch(1)
        self.scroll.setWidget(content)
        layout.addWidget(self.scroll)

        self.actions = []
        if add is not None:
            if self.rows:
                layout.addSpacing(ui_px(SKILL_ACTION_GAP))
            self.actions.append(self._action("添加连接器", "add", add))
            for row in self.actions:
                layout.addWidget(row)
        self._sync_heading()
        self._sync_list_height()

    def _action(self, title, glyph, callback):
        return SkillRow(title, "", callback, self, content_width=self._content_width, glyph=glyph)

    def connector_rows(self):
        return [row for row in self.rows if isinstance(row, ConnectorRow)]

    def filter_rows(self, text):
        needle = text.strip().casefold()
        for row in self.connector_rows():
            haystack = f"{row.name} {row.detail} {row.origin_label} {row.status}".casefold()
            row.setVisible(not needle or needle in haystack)
        self._sync_list_height()

    def _sync_list_height(self):
        if not self.rows:
            self.scroll.setFixedHeight(0)
            self.scroll.setVisible(False)
        else:
            self.scroll.setVisible(True)
            visible = [row for row in self.rows if not row.isHidden()]
            heights = [row.height() for row in visible]
            gap = round(ui_px(CONNECTOR_ROW_GAP))
            natural = sum(heights) + gap * max(0, len(visible) - 1)
            floor = min(ui_px(ADD_ROW_HEIGHT), natural) if visible else ui_px(28)
            cap = max(self._max_list_height, floor)
            if natural > cap:
                # 整行窗口：连接器行是单行 38，切一半比技能行更明显。
                natural = max(_whole_rows_height(heights, gap, cap), floor)
            self.scroll.setFixedHeight(natural)
        self.layout().activate()
        # 与 SkillPanel 同一本账：卡片高度 = 布局最小值（见那处的说明）。
        self.setFixedHeight(self.layout().minimumSize().height())
        self._notify_resized()

    def fit_to_height(self, budget):
        """把整张卡片的高压进 `budget`：列表自己滚，卡片不越界。"""
        cap = int(budget) - _list_chrome_height(self)
        self._max_list_height = max(ui_px(ADD_ROW_HEIGHT),
                                    min(self._design_list_cap, cap))
        self._sync_list_height()
        return self.height()

    def min_card_height(self):
        """再压也要放得下的部分：固定开销 + 两行列表（理由见 SkillPanel 同名方法）。"""
        if not self.rows:
            return _list_chrome_height(self)
        return (_list_chrome_height(self) + ui_px(ADD_ROW_HEIGHT) * 2
                + ui_px(CONNECTOR_ROW_GAP))

    def refresh_typography(self):
        """换字号档/主题后重算一次高度账（理由见 SkillPanel 的同名方法）。"""
        changed = super().refresh_typography()
        # 构造期的 StyleChange 会挂一个延迟调用，那时滚动区可能还没建好。
        if changed and getattr(self, "scroll", None) is not None:
            self._sync_list_height()
        return changed

    def _notify_resized(self):
        notify = self.on_resize
        if notify is not None and self.isVisible():
            notify(self)

    def set_enabled(self, name, enabled, *, status=None):
        """按写盘结果回填开关：面板不自己假设写成功了。"""
        for row in self.connector_rows():
            if row.name != name:
                continue
            row.enabled = bool(enabled)
            if status is not None:
                row.status = status
            row.setToolTip(row._tip_text())
            row.setAccessibleDescription(row._accessible_text())
            row.update()
        self._sync_heading()

    def enabled_count(self):
        return sum(1 for row in self.connector_rows() if row.enabled)

    def _sync_heading(self):
        total = len(self.connector_rows())
        if not total:
            self.heading.setText(self._heading_base)
            return
        self.heading.setText(f"{self._heading_base} · {self.enabled_count()}/{total} 个已启用")

    def enabled_rows(self):
        return [row for row in [*self.rows, *self.actions]
                if not row.isHidden() and row.isEnabled()]

    def choose(self, callback):
        self.close()
        callback()

    def notify_closed(self):
        if self._close_notified:
            return
        self._close_notified = True
        if self.on_close is not None:
            self.on_close()

    def closeEvent(self, event):
        self.notify_closed()
        super().closeEvent(event)

    def hideEvent(self, event):
        self.notify_closed()
        super().hideEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        self.keyboard_focus = False
        self._sync_list_height()
        self.search.setFocus(Qt.FocusReason.PopupFocusReason)

    def eventFilter(self, obj, event):
        if obj is self.search and event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if key in {Qt.Key.Key_Down, Qt.Key.Key_Up, Qt.Key.Key_Escape}:
                self.keyPressEvent(event)
                return True
            if key in {Qt.Key.Key_Return, Qt.Key.Key_Enter}:
                # 回车进搜索结果里的第一条的**配置**（不是开关）：搜索的人是想
                # 找到某个服务再改它，回车直接把它停掉就太过了。
                rows = [row for row in self.connector_rows() if not row.isHidden()]
                if rows and rows[0]._on_edit is not None:
                    rows[0]._on_edit(rows[0])
                return True
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key.Key_Escape:
            self.close()
            return
        rows = self.enabled_rows()
        if not rows:
            super().keyPressEvent(event)
            return
        if key in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End}:
            self.keyboard_focus = True
            current = next((index for index, row in enumerate(rows) if row.hasFocus()), -1)
            if key == Qt.Key.Key_Home:
                target = 0
            elif key == Qt.Key.Key_End:
                target = len(rows) - 1
            elif current < 0:
                target = 0 if key == Qt.Key.Key_Down else len(rows) - 1
            else:
                target = (current + (1 if key == Qt.Key.Key_Down else -1)) % len(rows)
            rows[target].setFocus()
            if rows[target] in self.rows:
                self.scroll.ensureWidgetVisible(rows[target])
            event.accept()
            return
        super().keyPressEvent(event)


_SESSION_MENU_ICONS: dict[str, str] = {
    "pin": (
        '<path d="M12 17v5"/>'
        '<path d="M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4 1 1 0 0 1 1 1z"/>'
    ),
    "unpin": (
        '<path d="M12 17v5"/>'
        '<path d="M15 9.34V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H7.89"/>'
        '<path d="m2 2 20 20"/>'
        '<path d="M9 9v1.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16a1 1 0 0 0 1 1h11"/>'
    ),
    "rename": (
        '<path d="M21.174 6.812a1 1 0 0 0-3.986-3.987L3.842 16.174a2 2 0 0 0-.5.83l-1.321 4.352a.5.5 0 0 0 .623.622l4.353-1.32a2 2 0 0 0 .83-.497z"/>'
        '<path d="m15 5 4 4"/>'
    ),
    "export": (
        '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/>'
        '<polyline points="17 8 12 3 7 8"/>'
        '<line x1="12" y1="3" x2="12" y2="15"/>'
    ),
    "trash": (
        '<path d="M3 6h18"/>'
        '<path d="M19 6v14c0 1-1 2-2 2H7c-1 0-2-1-2-2V6"/>'
        '<path d="M8 6V4c0-1 1-2 2-2h4c1 0 2 1 2 2v2"/>'
        '<line x1="10" y1="11" x2="10" y2="17"/>'
        '<line x1="14" y1="11" x2="14" y2="17"/>'
    ),
    "folder": (
        '<path d="M3.25 7.5A2.25 2.25 0 0 1 5.5 5.25h3.35a1.8 1.8 0 0 1 1.44.72l.82 1.08'
        'h7.39a2.25 2.25 0 0 1 2.25 2.25V17.5a2.25 2.25 0 0 1-2.25 2.25h-13'
        'A2.25 2.25 0 0 1 3.25 17.5Z" fill="currentColor" fill-opacity=".08"/>'
        '<path d="M3.5 9.6h17"/>'
    ),
    "remove": (
        '<path d="M18 6 6 18"/>'
        '<path d="m6 6 12 12"/>'
    ),
}


class _SessionMenuRule(QWidget):
    """会话/文件菜单分组细线：绘制 1 物理像素分隔线，避免多段 spacer 拉开过大空隙。"""

    def __init__(self, parent=None, *, compact: bool = False):
        super().__init__(parent)
        self._compact = compact
        set_ui_height(self, 7 if compact else 11)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def paintEvent(self, event):
        from codepulse.desktop.theme.desktop_ui import draw_hairline

        inset = ui_px(6) if self._compact else ui_px(4)
        with QPainter(self) as painter:
            draw_hairline(
                painter,
                float(inset),
                self.height() / 2.0,
                max(float(inset + 1), float(self.width() - inset)),
                color=theme.token("divider"),
            )


class MenuRow(QPushButton):
    """事件驱动自绘菜单行：统一绘制悬停胶囊、主题感知矢量图标、居中文本与对勾。

    不依赖 QSS `:hover`：Windows 150% DPI 与 `Qt::Popup` 下 QSS `:hover` 易因
    Enter 丢失或分数像素边界错位而无响应；这里由显式 `_hovered` 与父弹层的
    `_sync_hover_at` 共同驱动重绘，并支持 `icon_name`（随主题与悬停变色）及
    外部传入的 `QIcon`。
    """

    def __init__(self, text="", parent=None, *, subtitle="", compact: bool = False,
                 icon_name: str = ""):
        self._title = str(text)
        self._subtitle = str(subtitle or "")
        self._compact = bool(compact)
        self._icon_name = str(icon_name or "")
        self._hovered = False
        super().__init__(self._title, parent)
        self.setProperty("keyboardFocus", False)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)

    def text(self):
        return self._title

    def setText(self, text):
        self._title = str(text)
        super().setText(self._title)
        self.update()

    def set_subtitle(self, subtitle):
        self._subtitle = str(subtitle or "")
        self.update()

    def set_icon_name(self, icon_name: str):
        self._icon_name = str(icon_name or "")
        self.update()

    def has_visual_icon(self) -> bool:
        return bool(self._icon_name and self._icon_name in _SESSION_MENU_ICONS) or not self.icon().isNull()

    def set_hovered(self, hovered: bool):
        want = bool(hovered) and self.isEnabled()
        if self._hovered != want:
            self._hovered = want
            self.update()

    def _notify_parent_hover(self, entering: bool):
        parent = self.parentWidget()
        if parent is None:
            return
        if entering:
            clear = getattr(parent, "_clear_keyboard_focus", None)
            if callable(clear):
                clear()
            setter = getattr(parent, "_set_hovered_row", None)
            if callable(setter):
                setter(self if self.isEnabled() else None)
                return
            self.set_hovered(True)
        else:
            setter = getattr(parent, "_on_row_left", None)
            if callable(setter):
                setter(self)
                return
            self.set_hovered(False)

    def enterEvent(self, event):
        self._notify_parent_hover(True)
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        if self.rect().contains(event.position().toPoint()):
            self._notify_parent_hover(True)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._notify_parent_hover(False)
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._hovered = False
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            self._notify_parent_hover(True)
        elif kind == QEvent.Type.HoverLeave:
            self._notify_parent_hover(False)
        elif kind == QEvent.Type.WindowDeactivate or (kind == QEvent.Type.EnabledChange and not self.isEnabled()):
            self.set_hovered(False)
        return super().event(event)

    def paintEvent(self, event):
        from codepulse.desktop.theme import svg_icon

        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            enabled = self.isEnabled()
            danger = bool(self.property("danger"))
            kb_focus = bool(self.property("keyboardFocus")) and self.hasFocus()
            active = enabled and (self._hovered or kb_focus or self.isDown())
            pressed = enabled and self.isDown()
            dark = theme.is_dark()

            pill = QRectF(0.0, 0.0, float(self.width()), float(self.height()))
            radius = float(ui_px(7 if self._compact else 8))
            if active:
                if danger:
                    fill = QColor(theme.token_color("danger_soft"))
                    if pressed:
                        fill.setAlpha(min(255, int(fill.alpha() * 1.35) + 12))
                    border = QColor(theme.token_color("danger_ink"))
                    border.setAlpha(42 if dark else 26)
                else:
                    if pressed:
                        fill = theme.token_color("selected")
                    else:
                        fill = theme.token_color("hover")
                    border = theme.token_color("border") if dark else QColor(0, 0, 0, 6)
                theme.paint_surface(painter, pill, radius, fill=fill, border=border)

            parent = self.parentWidget()
            has_icon_col = bool(
                parent is not None
                and getattr(parent, "_has_icon_column", None) is not None
                and parent._has_icon_column()
            )
            pad_x = float(ui_px(8 if self._compact else 11))
            icon_sz = ui_px(14 if self._compact else 16)
            icon_gap = float(ui_px(7 if self._compact else 9))

            if self.has_visual_icon():
                ix = round(pad_x)
                iy = round((self.height() - icon_sz) / 2.0)
                if self._icon_name and self._icon_name in _SESSION_MENU_ICONS:
                    if not enabled:
                        icon_color = theme.token("faint")
                    elif danger:
                        icon_color = theme.token("danger_ink")
                    elif active:
                        icon_color = theme.token("ink")
                    else:
                        icon_color = theme.token("muted")
                    pm = svg_icon.svg_pixmap(
                        _SESSION_MENU_ICONS[self._icon_name],
                        icon_color,
                        dpr=self.devicePixelRatioF(),
                        width=icon_sz,
                        height=icon_sz,
                    )
                    painter.drawPixmap(ix, iy, pm)
                else:
                    mode = QIcon.Mode.Normal if enabled else QIcon.Mode.Disabled
                    self.icon().paint(painter, QRect(ix, iy, icon_sz, icon_sz), Qt.AlignmentFlag.AlignCenter, mode)

            left = pad_x + (float(icon_sz) + icon_gap if has_icon_col else 0.0)
            right_pad = float(ui_px(22 if self._compact else 26)) if self.isCheckable() else float(ui_px(6 if self._compact else 11))
            width = max(1.0, float(self.width()) - left - right_pad)

            if not enabled:
                title_color = theme.token_color("faint")
            elif danger:
                title_color = theme.token_color("danger_ink")
            else:
                title_color = theme.token_color("ink")

            painter.setFont(self.font())
            painter.setPen(title_color)
            title_elided = QFontMetricsF(self.font()).elidedText(
                self._title, Qt.TextElideMode.ElideRight, width
            )
            if self._subtitle:
                sub_color = theme.token_color("muted" if enabled else "faint")
                typography.draw_text_centred(
                    painter,
                    QRectF(left, float(ui_px(4)), width, float(ui_px(19))),
                    title_elided,
                )
                sub_font = control_font(11)
                painter.setFont(sub_font)
                painter.setPen(sub_color)
                sub_elided = QFontMetricsF(sub_font).elidedText(
                    self._subtitle, Qt.TextElideMode.ElideRight, width
                )
                typography.draw_text_centred(
                    painter,
                    QRectF(left, float(ui_px(22)), width, float(ui_px(16))),
                    sub_elided,
                )
            else:
                typography.draw_text_centred(
                    painter,
                    QRectF(left, 0.0, width, float(self.height())),
                    title_elided,
                )

            if not self.isChecked():
                return
            pen = QPen(theme.token_color("ink" if active else "ink_soft"), 1.8 if self._compact else 1.7)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            right = self.width() - (ui_px(9) if self._compact else 13)
            middle = self.height() / 2.0
            path = QPainterPath()
            path.moveTo(right - 9.5, middle + .4)
            path.lineTo(right - 6.4, middle + 3.5)
            path.lineTo(right - 1.2, middle - 3.2)
            painter.drawPath(path)


class GlassSessionPopup(GlassAddPopup):
    # 灰底（行的悬停/焦点底色）要"比白卡小一圈"才好看：34 高 + 6px 内缩时灰块几乎
    # 糊满整张白卡，用户连提两次「灰底可以小点」。行高 28、四周留白 10px——灰块
    # 明显缩进白卡内沿，白边读起来像画框，文字上下仍各有 7px 余量不至于挤。
    # 紧凑模式（compact=True）则对齐「自定义显示项」卡片：12px 圆角、5/6px 边缘留白、
    # 26px 行高、6px 行圆角与 1px 行距。
    ROW_HEIGHT = 32
    COMPACT_ROW_HEIGHT = 25
    INSET = 8
    COMPACT_INSET = 4

    @staticmethod
    def _fit_width(actions, *, compact: bool) -> int:
        row_size = 13 if compact else 14
        row_metrics = QFontMetricsF(popup_font(row_size, 500, scaled=False))
        info_metrics = QFontMetricsF(popup_font(12 if compact else 13, 400, scaled=False))
        sub_metrics = QFontMetricsF(popup_font(11, 400, scaled=False))
        widest = 0.0
        has_icon = False
        has_check = False
        for entry in actions:
            if isinstance(entry, dict):
                title = str(entry.get('title', '') or '')
                if entry.get('info'):
                    widest = max(widest, info_metrics.horizontalAdvance(title))
                else:
                    row_w = row_metrics.horizontalAdvance(title)
                    sub = str(entry.get('subtitle', '') or '')
                    if sub:
                        row_w = max(row_w, sub_metrics.horizontalAdvance(sub))
                    widest = max(widest, row_w)
                    has_icon = has_icon or (entry.get('icon') is not None) or bool(entry.get('icon_name'))
                    has_check = has_check or (entry.get('checked') is not None)
            else:
                title, _ = entry
                if title is not None:
                    widest = max(widest, row_metrics.horizontalAdvance(str(title)))
        h_inset = GlassSessionPopup.COMPACT_INSET if compact else GlassSessionPopup.INSET
        row_pad = 8 if compact else 11
        icon_extra = (21 if compact else 25) if has_icon else 0
        check_extra = (22 if compact else 26) if has_check else 10
        needed = 2 * h_inset + 2 * row_pad + icon_extra + widest + check_extra
        floor, ceil_w = (116, 216) if compact else (176, 248)
        return int(max(floor, min(ceil_w, math.ceil(needed))))

    def __init__(self, owner, actions, width: int | None = 216, *, compact: bool = False):
        """`actions` 每项三种写法：

        * `(标题, 回调)`——最常用，`(None, None)` 是分隔线；
        * 字典——`title` + 可选 `callback` / `icon` / `icon_name` / `enabled` / `checked` / `info`，
          文件预览那种"带图标、有禁用项、有勾选态、还有一行只读信息"的菜单用；
        * 两种可以混着写。
        """
        GlassPopup.__init__(self, owner, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self._compact = compact
        self._hovered_row: MenuRow | None = None
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        if compact:
            self.corner_radius = 12
        if width is None:
            card_w = self._fit_width(actions, compact=compact)
            self.setFixedWidth(ui_px(card_w) + 2 * POPUP_MARGIN)
        else:
            self.setFixedWidth(ui_px(width))
        layout = QVBoxLayout(self)
        h_inset = POPUP_MARGIN + ui_px(self.COMPACT_INSET if compact else self.INSET)
        v_inset = POPUP_MARGIN + ui_px(self.COMPACT_INSET if compact else self.INSET)
        layout.setContentsMargins(h_inset, v_inset, h_inset, v_inset)
        layout.setSpacing(1 if compact else 2)
        self.rows = []
        for entry in actions:
            if isinstance(entry, dict):
                self._add_entry(layout, entry)
                continue
            title, callback = entry
            if title is None:
                self._add_rule(layout)
                continue
            self._add_row(layout, title, callback)
        self.adjustSize()

    def _has_icon_column(self) -> bool:
        return any(row.has_visual_icon() for row in self.rows)

    def _add_rule(self, layout):
        """分组细线：用单行自绘 1 物理像素 hairline，保持紧凑分组节奏。"""
        layout.addWidget(_SessionMenuRule(self, compact=self._compact))

    def _add_entry(self, layout, entry):
        if entry.get('info'):
            info = label(entry['title'], 'muted')
            if self._compact:
                set_ui_height(info, 20)
                info.setContentsMargins(ui_px(9), 0, ui_px(9), 0)
                info.setFont(control_font(12))
                theme.style_widget(info, "color:@muted; font-size:12px; font-weight:400;")
            else:
                set_ui_height(info, 24)
                info.setContentsMargins(12, 0, 12, 0)
                theme.style_widget(info, "color:@muted; font-size:13px;")
            layout.addWidget(info)
            return
        self._add_row(layout, entry['title'], entry.get('callback'), icon=entry.get('icon'),
                      icon_name=entry.get('icon_name', ''),
                      enabled=entry.get('enabled', True), checked=entry.get('checked'),
                      danger=entry.get('danger', False), subtitle=entry.get('subtitle', ''))

    def _add_row(self, layout, title, callback, icon=None, icon_name="", enabled=True, checked=None,
                 danger=False, subtitle=""):
        compact = getattr(self, "_compact", False) and not subtitle
        row = MenuRow(title, self, subtitle=subtitle, compact=compact, icon_name=icon_name)
        set_ui_height(row, (40 if getattr(self, "_compact", False) else 44) if subtitle else (self.COMPACT_ROW_HEIGHT if compact else self.ROW_HEIGHT))
        row.setFont(control_font(13 if compact else 14))
        row.setCursor(Qt.CursorShape.PointingHandCursor)
        # 自绘外观，但保留透明样式与字号声明以便 TypographyController 跟随缩放。
        font_px = 13 if compact else 14
        style = (
            f"QPushButton {{ background: transparent; border: none; padding: 0; font-size:{font_px}px; font-weight:500; }}\n"
        )
        if danger:
            row.setProperty("danger", True)
        theme.style_widget(row, style)
        if icon is not None:
            row.setIcon(icon)
            row.setIconSize(QSize(14, 14) if compact else QSize(16, 16))
        if checked is not None:
            row.setCheckable(True)
            row.setChecked(bool(checked))
        row.setEnabled(bool(enabled))
        if callback is not None:
            row.clicked.connect(lambda _checked=False, fn=callback: self.choose(fn))
        layout.addWidget(row)
        self.rows.append(row)
        return row

    def _row_at_local(self, pos: QPoint) -> MenuRow | None:
        """按局部坐标定位当前应点亮的可用菜单行，兼容 150% DPI 分数边界。"""
        for row in self.rows:
            if not row.isVisible() or not row.isEnabled():
                continue
            if row.geometry().contains(pos):
                return row
        # 150% PassThrough 下边缘 1px 可能因物理像素舍入落到父容器上：
        # 只要仍在行水平范围内且紧贴某可用行上下 1px，就归属到该行。
        for row in self.rows:
            if not row.isVisible() or not row.isEnabled():
                continue
            g = row.geometry()
            if g.left() <= pos.x() <= g.right() and (g.top() - 1) <= pos.y() <= (g.bottom() + 1):
                return row
        return None

    def _set_hovered_row(self, row: MenuRow | None) -> None:
        if row is not None and (not row.isVisible() or not row.isEnabled()):
            row = None
        if row is not None:
            self._clear_keyboard_focus()
        if self._hovered_row is not row:
            prev = self._hovered_row
            self._hovered_row = row
            if prev is not None:
                prev.set_hovered(False)
            if row is not None:
                row.set_hovered(True)
        want_cursor = Qt.CursorShape.PointingHandCursor if row is not None else Qt.CursorShape.ArrowCursor
        if self.cursor().shape() != want_cursor:
            self.setCursor(want_cursor)

    def _on_row_left(self, row: MenuRow) -> None:
        local = self.mapFromGlobal(QCursor.pos())
        if self.rect().contains(local):
            target = self._row_at_local(local)
            if target is not None:
                self._set_hovered_row(target)
                return
        if self._hovered_row is row:
            self._set_hovered_row(None)

    def _sync_hover_at(self, local_pos: QPoint) -> None:
        self._set_hovered_row(self._row_at_local(local_pos))

    def mouseMoveEvent(self, event):
        self._sync_hover_at(event.position().toPoint())
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            row = self._row_at_local(event.position().toPoint())
            if row is not None and row.isEnabled():
                row.click()
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event):
        self._set_hovered_row(None)
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._set_hovered_row(None)
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            self._sync_hover_at(event.position().toPoint())
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            self._set_hovered_row(None)
        return super().event(event)

    def _sync_keyboard_focus(self):
        active = bool(getattr(self, "keyboard_focus", False))
        for row in self.rows:
            want = active and row.hasFocus()
            if bool(row.property("keyboardFocus")) != want:
                row.setProperty("keyboardFocus", want)
                row.update()

    def _clear_keyboard_focus(self):
        if getattr(self, "keyboard_focus", False):
            self.keyboard_focus = False
            self._sync_keyboard_focus()

    def showEvent(self, event):
        self._set_hovered_row(None)
        super().showEvent(event)
        self._sync_keyboard_focus()

    def keyPressEvent(self, event):
        super().keyPressEvent(event)
        if getattr(self, "keyboard_focus", False):
            self._set_hovered_row(None)
        self._sync_keyboard_focus()

    def closeEvent(self, event):
        # 顶栏菜单的锚点状态记在窗口上（`_topbar_menu` 每次重新登记），收起时
        # 一并清掉——留着已销毁的包装对象会让锚点永远开不出菜单。
        parent = self.parentWidget()
        owner = parent.window() if parent is not None else None
        try:
            if owner is not None and getattr(owner, "_topbar_popup", None) is self:
                owner._topbar_popup = None
        except RuntimeError:      # 窗口已经销毁，没有残留可清
            pass
        super().closeEvent(event)


class GlassSelector(KeyboardFocusMixin, HoverSuppressionMixin, QPushButton):
    currentIndexChanged = Signal(int)

    def __init__(self, heading):
        super().__init__()
        self.heading = heading
        self.hover_tip = {
            "工具权限": "更改权限",
            "选择模型": "更改模型",
            "能力模式": "更改能力模式",
        }.get(heading, heading)
        self.items = []
        self._current = -1
        self._icon = ""
        self.compact = False
        self.popup = None
        self._chevron = ChevronAnimator(self)
        self._chevron.changed.connect(self.update)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(heading)
        # 气泡固定在胶囊**正上方**（用户给的参考图四）。不写这一句的话走默认规则
        # （下半部弹上方），结果是同一件事——但显式声明让"这个组件固定在哪儿"变成
        # 代码里读得出来的事实，而不是靠锚点位置倒推出来的巧合。
        self.setProperty(TIP_SIDE_PROPERTY, "above")
        self.clicked.connect(self.showPopup)
        # 「再点一次就收起」交给 PopupToggle：键盘/重放/直接投递三种路径行为一致。
        self.popup_toggle = PopupToggle.attach(
            self, lambda: popup_open(self.popup), self._dismiss_popup)
        self._sync_selector_height()

    def _dismiss_popup(self):
        if self.popup is not None:
            self.popup.close()

    def addItem(self, title, data=None, description="", icon="", short=""):
        """登记一个候选项。`short` 是折叠态胶囊上的短名，缺省与标题相同。"""
        self.items.append((title, data, description, icon, short or title))
        if self._current < 0:
            self.setCurrentIndex(0)

    def count(self):
        return len(self.items)

    def currentIndex(self):
        return self._current

    def currentData(self):
        return self.items[self._current][1] if self._current >= 0 else None

    def itemData(self, index):
        return self.items[index][1]

    def clear(self):
        """Drop every item so the selector can be refilled.

        Used when the workspace changes and the provider list is rebuilt.
        """
        if self.popup is not None:
            self.popup.close()
            self.popup = None
        self.items.clear()
        self._current = -1
        self._icon = ""
        self.setText("")
        self.setToolTip("")
        self.setAccessibleDescription("")
        self.updateGeometry()
        self.update()

    def setCurrentIndex(self, index):
        if not 0 <= index < len(self.items) or index == self._current:
            return
        self._current = index
        title, _data, description, icon, short = self.items[index]
        self._icon = icon
        self.setText(short)
        self._update_selection_tip()
        self.updateGeometry()
        self.update()
        self.currentIndexChanged.emit(index)

    def _sync_selector_height(self):
        """Keep fixed height aligned with the current compact/flat pill design height."""
        flat = bool(self.property("composerFlat") or getattr(self, "_composer_pill", False))
        design_height = FLAT_PILL_HEIGHT if flat else (32 if self.compact else 30)
        self.setProperty("_typographyControlHeight", design_height)
        self.setFixedHeight(typography.ui_px(design_height))

    def set_compact(self, compact):
        """Change presentation without changing selection or popup behavior."""
        compact = bool(compact)
        if compact == self.compact:
            return
        self.compact = compact
        self._sync_selector_height()
        self._update_selection_tip()
        self.updateGeometry()
        self.update()

    def _update_selection_tip(self):
        """悬停提示只说这个胶囊**干什么**，不把当前值拼进去。

        拼值的那版是「更改模型：DeepSeek-V4.1-Flash · Max」——图标态下锚点只有
        32px，气泡却有一整行那么长，被窗口左边缘一夹就横贯整张输入卡（用户截图
        反馈"悬浮窗口太长了"）。当前值仍在 `accessibleDescription` 里，读屏照拿。
        """
        self.setToolTip(self.hover_tip)
        self.setAccessibleDescription(self.text())

    def sizeHint(self):
        if self.compact:
            flat = bool(self.property("composerFlat") or getattr(self, "_composer_pill", False))
            return QSize(ui_px(32), ui_px(FLAT_PILL_HEIGHT if flat else 32))
        return self.expanded_size_hint()

    def expanded_size_hint(self):
        """Measure labels independently of the current responsive state."""
        if self.property("composerFlat"):
            # 宽度用实际绘制字体（12.5px）计算，并按与上下文胶囊相同的 8px 对称留白。
            font = ui_font(12.5, 500)
            text = math.ceil(QFontMetricsF(font).horizontalAdvance(self.text()))
            pad = ui_px(FLAT_SELECTOR_PAD)
            icon_sz = ui_px(FLAT_SELECTOR_ICON)
            icon = icon_sz + ui_px(FLAT_SELECTOR_ICON_GAP) if self._icon else 0
            if self.property("composerSuffix"):
                # 能力档位是模型名后的灰色后缀：不画箭头，左右留白对称。
                extra = pad * 2
                minimum = ui_px(52)
            elif self.property("hideArrow"):
                extra = pad * 2 + icon
                minimum = ui_px(78)
            else:
                extra = pad * 2 + icon + ui_px(FLAT_SELECTOR_ARROW)
                minimum = ui_px(78)
            return QSize(min(ui_px(300), max(minimum, text + extra)), ui_px(FLAT_PILL_HEIGHT))
        # 带图标时左侧要多留图标与间距；箭头那侧本来就含在余量里。
        label_font = ui_font(14, 500)
        text = math.ceil(QFontMetricsF(label_font).horizontalAdvance(self.text()))
        extra = ui_px(66 if self._icon else 44)
        return QSize(min(ui_px(300), max(ui_px(85), text + extra)), ui_px(30))

    @Property(float)
    def arrowAngle(self):
        return self._chevron.angle

    def _set_popup_open(self, is_open):
        self._chevron.set_open(is_open)

    def paintEvent(self, event):
        """Selectors share the editing surface semantic palette."""
        self._paint_selector(event)

    def _paint_selector(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            flat = bool(self.property("composerFlat"))
            suffix = bool(self.property("composerSuffix"))
            hover = self.hover_is_visible()
            active = hover or self.paints_keyboard_focus() or self.popup is not None
            if not flat:
                paint_lens(painter, self.rect(), 8, strength=1.08 if hover else .94,
                           hover=self.paints_keyboard_focus())
            elif active:
                # 与上下文用量胶囊、模型选择器共用同一款 28px 紧凑圆角胶囊悬停底色。
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("composer_hover", theme.token("hover")))
                area = theme.inside_stroke_rect(painter, self.rect(), 2.0)
                painter.drawRoundedRect(area, area.height() / 2.0, area.height() / 2.0)
            # 带图标的选择器（权限档位）只在「完全访问权限」档走强调色，与弹层规则一致；
            # 其余档位普通黑，避免用户误以为橙=选中态。
            # 计划模式禁用切换仅锁定操作，当前权限档位的强调色仍需保留。
            accent = self.currentData() == "bypassPermissions"
            hide_arrow = bool(self.property("hideArrow"))
            label_font = ui_font(12.5 if flat else 14, 500)
            painter.setFont(label_font)
            metrics = QFontMetricsF(label_font)
            if accent:
                ink = theme.color(theme.accent())
            elif suffix or self.property("mutedLabel"):
                ink = theme.token_color("ink_soft" if active else "muted")
            else:
                ink = theme.token_color("ink" if self.isEnabled() else "muted")
            painter.setPen(ink)

            icon_sz = ui_px(FLAT_SELECTOR_ICON)
            if self.compact:
                if self._icon:
                    painter.drawPixmap((self.width() - icon_sz) // 2,
                                       (self.height() - icon_sz) // 2,
                                       permission_icon(self._icon, ink.name(), icon_sz,
                                                       dpr=self.devicePixelRatioF()))
                return

            pad = ui_px(FLAT_SELECTOR_PAD)
            icon_space = icon_sz + ui_px(FLAT_SELECTOR_ICON_GAP) if self._icon else 0
            arrow_space = 0 if (suffix or hide_arrow) else ui_px(FLAT_SELECTOR_ARROW)
            if flat:
                # 先在可用的文字宽度里做省略，再把「图标 + 文字」这个整体
                # 放进胶囊中央。短标签（如「均匀」）不会再被挤到左边。
                available = self.width() - pad * 2 - icon_space - arrow_space
                text = elide(self.text(), label_font, available)
                shown = metrics.horizontalAdvance(text)
                if suffix:
                    if self._icon:
                        group = icon_space + shown
                        icon_left = max(pad, round((self.width() - group) / 2))
                        text_left = icon_left + icon_space
                    else:
                        icon_left = text_left = max(pad, round((self.width() - shown) / 2))
                    text_width = self.width() - text_left
                elif hide_arrow:
                    group = icon_space + shown
                    icon_left = max(pad, round((self.width() - group) / 2))
                    text_left = icon_left + icon_space
                    text_width = self.width() - text_left
                else:
                    icon_left = pad
                    text_left = icon_left + icon_space
                    text_width = self.width() - text_left - pad - arrow_space
            else:
                left = ui_px(4 if suffix else 6)
                icon_left = left
                if self._icon:
                    left += ui_px(22)
                trailing = ui_px(4 if suffix else 6 if hide_arrow else 22)
                text_left = left
                text_width = self.width() - left - trailing
                text = elide(self.text(), label_font, text_width)
            if self._icon:
                painter.drawPixmap(icon_left, (self.height() - icon_sz) // 2,
                                   permission_icon(self._icon,
                                                   theme.accent() if accent else theme.token("muted"),
                                                   icon_sz, dpr=self.devicePixelRatioF()))
            typography.draw_text_centred(painter, QRectF(text_left, 0, max(1, text_width), self.height()), text)
            if suffix or hide_arrow:
                return
            x = self.width() - pad - 4.5 * typography.ui_scale() if flat else self.width() - ui_px(13)
            y = self.height() / 2
            from codepulse.desktop.theme.desktop_ui import draw_chevron

            draw_chevron(painter, QPointF(x, y), size=2.8 if flat else 3.2,
                         color=theme.token_color("faint"), direction="down",
                         angle=self._chevron.angle)

    def _create_popup(self):
        return GlassChoicePopup(self)

    def showPopup(self):
        if not self.isEnabled() or not self.items:
            return
        if self.popup is not None:
            self.popup.close()
            return
        self.popup = self._create_popup()
        anchor = self.mapToGlobal(QPoint(0, 0))
        screen = self.screen()
        if screen is not None:
            available = screen.availableGeometry()
            x = anchor.x() if self.heading == "工具权限" else anchor.x()+self.width()-self.popup.width()
            x = max(available.left()+8, min(x, available.right()-self.popup.width()-8))
            y = anchor.y()-self.popup.height()-8
            if y < available.top()+8:
                y = anchor.y()+self.height()+8
            y = max(available.top()+8, min(y, available.bottom()-self.popup.height()-8))
        else:
            x = anchor.x() if self.heading == "工具权限" else anchor.x()+self.width()-self.popup.width()
            y = anchor.y()-self.popup.height()-8
        self.popup.move(x, y)
        self.popup.show()
        self._set_popup_open(True)

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Return, Qt.Key.Key_Enter}:
            self.showPopup()
        else:
            super().keyPressEvent(event)

    def event(self, event):
        handled = super().event(event)
        if event.type() == QEvent.Type.DynamicPropertyChange and bytes(event.propertyName()) == b"composerFlat":
            self._sync_selector_height()
            self.updateGeometry()
        return handled

    def changeEvent(self, event):
        if not self.isEnabled() and self.popup is not None:
            self.popup.close()
        super().changeEvent(event)


class EditNoticeBar(QFrame):
    """输入卡上方的独立「编辑消息」提示条：白底圆角条 + 提示文案 + 描边取消按钮。"""

    _FULL_TEXT = "正在编辑此条消息（发送后将从此处重新生成）"
    _SHORT_TEXT = "正在编辑此条消息"

    def __init__(self, *, on_cancel, parent=None):
        super().__init__(parent)
        self.setObjectName("editNotice")
        set_ui_height(self, 36)

        row = QHBoxLayout(self)
        row.setContentsMargins(ui_px(14), 0, ui_px(6), 0)
        row.setSpacing(ui_px(8))

        self.title_label = centered_label(self._FULL_TEXT, "editNoticeTitle")
        self.title_label.setMinimumWidth(0)
        self.title_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        row.addWidget(self.title_label, 1)

        self.cancel_button = LiquidButton("取消", self)
        self.cancel_button.setObjectName("cancelEdit")
        self.cancel_button.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_height(self.cancel_button, 24)
        self.cancel_button.setToolTip("取消编辑 · Esc")
        self.cancel_button.clicked.connect(on_cancel)
        row.addWidget(self.cancel_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self.sync_theme()

    def _sync_text(self):
        avail = self.title_label.width()
        if avail <= 0:
            self.title_label.setText(self._FULL_TEXT)
            return
        fm = QFontMetricsF(self.title_label.font())
        if fm.horizontalAdvance(self._FULL_TEXT) <= avail:
            self.title_label.setText(self._FULL_TEXT)
        elif fm.horizontalAdvance(self._SHORT_TEXT) <= avail:
            self.title_label.setText(self._SHORT_TEXT)
        else:
            self.title_label.setText(fm.elidedText(self._SHORT_TEXT, Qt.TextElideMode.ElideRight, max(24, avail)))

    def sync_theme(self):
        theme.style_widget(
            self.title_label,
            "QLabel#editNoticeTitle { color: @muted; font-size: 13px; font-weight: 400;"
            " border: none; background: transparent; }",
        )
        theme.style_widget(
            self.cancel_button,
            "QPushButton#cancelEdit { background: transparent; border: none;"
            " font-size: 12px; padding: 0 11px; }",
        )
        self._sync_text()
        self.cancel_button.update()
        self.update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_text()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if not theme.paint_animation_surface(self, painter, self.rect(), ui_px(12)):
                border = "border_strong" if theme.is_dark() else "border"
                theme.paint_surface(painter, self.rect(), ui_px(12), fill="sheet", border=border)

