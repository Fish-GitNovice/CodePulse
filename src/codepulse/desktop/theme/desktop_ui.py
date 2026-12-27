"""Shared presentation primitives for the monochrome workbench.

CJK UI text uses the installed sans-serif stack; technical content uses a
monospaced stack. Semantic colors and keyboard focus are shared across pages.
"""
from __future__ import annotations

from contextlib import contextmanager
from math import ceil, floor

from PySide6.QtCore import (
    QEasingCurve, QEvent, QObject, QPoint, QPointF, Property, QPropertyAnimation, QRectF, QSize, Qt, QTimer,
    Signal,
)
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QImage, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QApplication, QComboBox, QPushButton, QScrollArea, QStyle, QStyleOptionButton, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import draw_text_centred, visual_centre_shift  # noqa: F401  (re-export)
from codepulse.font_catalog import CODE_FONT_FAMILY, UI_FONT_STACK, NAVIGATION_FONT_STACK

UI_STACK = UI_FONT_STACK
DISPLAY_STACK = UI_STACK
# 技术信息：时间、计数、快捷键、分类编号、设置页 eyebrow。
MONO_STACK = (
    CODE_FONT_FAMILY,
    "Cascadia Mono",
    "Consolas",
    "SF Mono",
    "Menlo",
    "Noto Sans Mono",
    "Courier New",
)

DISPLAY_TRACKING = 0.0
UI_TRACKING = 0.1
MONO_TRACKING = 0.5

_OVERLAY_CACHE: dict = {}


def cached_overlay_pixmap(key, logical_size, dpr, paint_layers) -> QImage:
    """Render rarely-changing multi-layer artwork once, then blit it forever.

    多层同心圆角矩形（弹层投影、输入框辉光、Toast 影子）的内容只跟尺寸和
    主题有关，却在动态壁纸模式下每秒被重绘几十次。键值命中就直接返回上次
    渲好的 ARGB 图；缓存有上限，几何变化后旧条目随之淘汰。
    """
    scaled = QSize(max(1, round(logical_size.width() * dpr)),
                   max(1, round(logical_size.height() * dpr)))
    full_key = (*key, scaled.width(), scaled.height())
    hit = _OVERLAY_CACHE.get(full_key)
    if hit is not None:
        return hit
    image = QImage(scaled, QImage.Format.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(dpr)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    paint_layers(painter)
    painter.end()
    if len(_OVERLAY_CACHE) > 48:
        _OVERLAY_CACHE.clear()
    _OVERLAY_CACHE[full_key] = image
    return image


def paint_device_ratio(painter) -> float:
    try:
        device = painter.device()
    except RuntimeError:
        return 1.0
    ratio = device.devicePixelRatioF() if device is not None else 1.0
    return ratio or 1.0


_FONT_CACHE: dict = {}


def _font(stack, size, weight, *, tracking=0.0, italic=False) -> QFont:
    from codepulse.desktop.theme.desktop_typography import load_bundled_fonts, ui_scale
    load_bundled_fonts()
    # 按样式缓存构造结果：视频壁纸模式下每秒几十次重绘 × 每块面板 2-3 次
    # 字体构造全是重复劳动。必须返回副本——shiboken 缓存命中给出的是同一个
    # C++ 对象，调用方就地改动（setPixelSize/setWeight…）会污染缓存条目；
    # QFont 拷贝只是浅引用计数，比重新解析字体栈便宜得多。缩放档位进 key，
    # 改字号后自然重建。
    key = (tuple(stack), size, weight, tracking, italic, round(ui_scale(), 3))
    hit = _FONT_CACHE.get(key)
    if hit is not None:
        return QFont(hit)
    font = QFont(stack[0])
    font.setFamilies(list(stack))
    from codepulse.desktop.theme.desktop_typography import ui_px, remember_font
    font.setPixelSize(ui_px(size))
    font.setKerning(True)
    font.setItalic(italic)
    font.setHintingPreference(QFont.HintingPreference.PreferFullHinting)
    from codepulse.desktop.theme.desktop_typography import TEXT_STRATEGY, apply_font_weight

    apply_font_weight(font, weight)
    font.setStyleStrategy(TEXT_STRATEGY)
    if tracking:
        font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, float(tracking))
    remember_font(font, size)
    _FONT_CACHE[key] = font
    return QFont(font)


class KeyboardFocusMixin:
    """Keep the focus shade for keyboard users only.

    Qt reports ``PopupFocusReason`` when a closing menu hands focus back to its
    trigger. Painting on every ``hasFocus()`` therefore leaves the trigger
    shaded after the popup is gone. Tab/Backtab focus stays visible; a mouse
    click clears the shade; the remaining reasons (popup return, window
    activation) keep whatever the last explicit input established.
    """

    _keyboard_focus = False

    def focusInEvent(self, event):
        reason = event.reason()
        if reason in (Qt.FocusReason.TabFocusReason,
                      Qt.FocusReason.BacktabFocusReason,
                      Qt.FocusReason.ShortcutFocusReason):
            self._keyboard_focus = True
        elif reason == Qt.FocusReason.MouseFocusReason:
            self._keyboard_focus = False
        super().focusInEvent(event)
        self.update()

    def paints_keyboard_focus(self) -> bool:
        return bool(self.hasFocus() and self._keyboard_focus)


class HoverSuppressionMixin:
    """Let a popup trigger fall back to rest as soon as its popup closes.

    Clicking the trigger a second time leaves the pointer on the control, so
    Qt still reports ``underMouse()``; painting the hover pill from that alone
    keeps the menu's "open" look after it is gone. Suppress hover until the
    pointer actually leaves and enters again.
    """

    _hover_suppressed = False
    # 显式的悬停态。`underMouse()` 只能回答"此刻指针在不在上面"，它变化本身
    # **不会**让 Qt 重绘——自绘控件没人 update，底圈就不会出现。以前只有
    # leaveEvent 里 update，于是「鼠标放上去有没有底圈」取决于那一瞬间是否
    # 恰好还有别的重绘在跑（光标闪烁、chevron 动画、父容器刷新）：有时有，
    # 有时没有。状态必须由事件驱动写下来，绘制只读它。
    _hovered = False

    def suppress_hover_until_leave(self):
        self._hover_suppressed = True
        self.update()

    def enterEvent(self, event):
        self._hovered = True
        super().enterEvent(event)
        self.update()

    def mouseMoveEvent(self, event):
        # Enter 会丢：拖动中移入、控件刚被 reparent、弹层收起时的合成事件都可能
        # 不经过 enterEvent。指针已在控件内再移动时补一次（Qt 会合并 update）。
        if not self._hovered:
            self._hovered = True
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        # Enter is not the reset point: closing the popup can make Qt deliver a
        # synthetic Enter while the pointer never actually left the trigger.
        # Likewise, settle_popup_trigger sends a synthetic Leave that must not
        # reset a suppression already armed by PopupToggle.
        if not getattr(self, "_settling_hover_leave", False):
            self._hover_suppressed = False
        super().leaveEvent(event)
        self.update()

    def hideEvent(self, event):
        if self._hovered or self._hover_suppressed:
            self._hovered = False
            self._hover_suppressed = False
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            if not self._hovered and self.isEnabled():
                self._hovered = True
                self.update()
        elif kind == QEvent.Type.WindowDeactivate:
            if self._hovered or self._hover_suppressed:
                self._hovered = False
                self._hover_suppressed = False
                self.update()
        elif kind == QEvent.Type.EnabledChange and not self.isEnabled():
            if self._hovered or self._hover_suppressed:
                self._hovered = False
                self._hover_suppressed = False
                self.update()
        return super().event(event)

    def hover_is_visible(self) -> bool:
        # 标记是主判据；`underMouse()` 兜住"控件出现在指针下方"时 Qt 没派
        # Enter 的窗口（如从折叠状态展开、被布局挪到指针底下）。
        return not self._hover_suppressed and (self._hovered or self.underMouse())


def enable_item_view_hover(view) -> None:
    """开启列表/树视图的鼠标悬停追踪，保证 ::item:hover 与 State_MouseOver 及时刷新。"""
    view.setMouseTracking(True)
    viewport = view.viewport() if hasattr(view, "viewport") else None
    if viewport is not None:
        viewport.setMouseTracking(True)
        viewport.setAttribute(Qt.WidgetAttribute.WA_Hover, True)


def mark_hover_passthrough(*widgets) -> None:
    """把只负责展示的标签/图标设为鼠标穿透，防止移到文字上时父卡片误收 Leave。"""
    for widget in widgets:
        if widget is not None:
            widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)


class HoverTrackMixin:
    """事件驱动的轻量悬停混入：同时兜底 Enter 丢失与离场/失活清理。"""

    _hovered = False

    def _on_hover_changed(self, hovered: bool) -> None:
        self.update()

    def _set_hover_state(self, hovered: bool) -> None:
        hovered = bool(hovered) and self.isEnabled()
        if self._hovered != hovered:
            self._hovered = hovered
            self._on_hover_changed(hovered)

    def enterEvent(self, event):
        self._set_hover_state(True)
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        if not self._hovered and self.rect().contains(event.position().toPoint()):
            self._set_hover_state(True)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._set_hover_state(False)
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._set_hover_state(False)
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            if not self._hovered:
                self._set_hover_state(True)
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            self._set_hover_state(False)
        elif kind == QEvent.Type.EnabledChange and not self.isEnabled():
            self._set_hover_state(False)
        return super().event(event)


def display_font(size: float = 34, weight: int = 600, *, tracking: float = DISPLAY_TRACKING) -> QFont:
    """Welcome and settings headings in the same clear sans family."""
    return _font(DISPLAY_STACK, size, weight, tracking=tracking)


def ui_font(size: float = 15, weight: int = 500, *, tracking: float = UI_TRACKING) -> QFont:
    """界面主体字体（默认 Medium：正文/控件文字比常规重一档，可读性更好）。"""
    return _font(UI_STACK, size, weight, tracking=tracking)


def navigation_font(size: float = 13, weight: int = 500) -> QFont:
    """Compact sidebar type, independent of the conversation's body family."""
    from codepulse.desktop.theme.desktop_typography import load_bundled_fonts
    load_bundled_fonts()
    return _font(NAVIGATION_FONT_STACK, size, weight, tracking=0)


def mono_font(size: float = 12, weight: int = 500, *, tracking: float = MONO_TRACKING) -> QFont:
    """时间、计数、快捷键等技术信息。"""
    return _font(MONO_STACK, size, weight, tracking=tracking)


def font_css(stack=UI_STACK) -> str:
    return ", ".join(f"'{name}'" for name in stack)


def text_width(text: str, font: QFont) -> int:
    return round(QFontMetricsF(font).horizontalAdvance(text))


def elide(text: str, font: QFont, width: float) -> str:
    return QFontMetricsF(font).elidedText(text, Qt.TextElideMode.ElideRight, max(1, round(width)))


def paper_path(rect: QRectF, radius: float) -> QPainterPath:
    path = QPainterPath()
    path.addRoundedRect(rect, radius, radius)
    return path


def draw_paper(
    painter: QPainter,
    rect: QRectF,
    *,
    radius: float = 12,
    fill: str | QColor | None = None,
    border: str | QColor | None = None,
    border_width: float = 1.0,
) -> QPainterPath:
    """一块纸面：实色填充 + 1 物理像素的发丝边，不叠渐变、不叠高光。

    边缘走 `theme.paint_surface` 的规范（线整格压在形状内侧），这里不再自己
    算内缩——以前那版把面和线画在同一条内缩路径上，线有一半压在形状外面。
    """
    theme.paint_surface(painter, rect, radius, fill=fill, border=border, width=border_width)
    return paper_path(theme.inside_stroke_rect(painter, rect, border_width), radius)


def draw_hairline(painter: QPainter, x1: float, y: float, x2: float, *, color: str | None = None) -> None:
    # Match the sidebar: a solid, aligned physical pixel at every display scale.
    ratio = painter.device().devicePixelRatioF()
    edge = round(y * ratio) / ratio
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
    painter.fillRect(QRectF(x1, edge, x2 - x1, 1 / ratio),
                     QColor(color or theme.token("sidebar_border")))
    painter.restore()


PULSE_BARS = (
    (0.0, 0.42, 2.7),
    (0.22, 0.78, 2.7),
    (0.44, 1.0, 2.7),
    (0.66, 0.58, 2.7),
    (0.88, 0.30, 2.7),
)


def draw_pulse_mark(
    painter: QPainter,
    rect: QRectF,
    *,
    color: str | QColor | None = None,
    alpha: int = 255,
) -> None:
    """CodePulse 的脉冲记号：五根不等高的竖线，像一小段心电图。

    不用现成图片：它在标题、空态与加载态里都会出现，矢量绘制能跟着 DPR
    和强调色走，也不会在缩放时发糊。
    """
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    tone = QColor(color or theme.token("accent"))
    tone.setAlpha(alpha)
    pen = QPen(tone, max(1.4, rect.width() * 0.105))
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(pen)
    for u, height, _weight in PULSE_BARS:
        x = rect.left() + 2 + u * (rect.width() - 4)
        half = rect.height() * height / 2
        painter.drawLine(QPointF(x, rect.center().y() - half), QPointF(x, rect.center().y() + half))
    painter.restore()


def draw_chevron(
    painter: QPainter,
    center: QPointF,
    *,
    size: float = 4.5,
    color: str | QColor | None = None,
    direction: str = "down",
    angle: float = 0.0,
) -> None:
    """Draw a chevron; `angle` rotates it around `center` (degrees, clockwise).

    Every dropdown in the app animates this angle instead of swapping glyphs,
    so the motion reads the same from the workspace pill down to settings
    combo boxes.
    """
    pen = QPen(QColor(color or theme.token("muted")), 1.15)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.save()
    painter.setPen(pen)
    painter.translate(center)
    if angle:
        painter.rotate(angle)
    if direction == "up":
        painter.rotate(180.0)
    elif direction == "right":
        painter.rotate(-90.0)
    s = size
    painter.drawLine(QPointF(-s, -s / 2), QPointF(0, s / 2))
    painter.drawLine(QPointF(0, s / 2), QPointF(s, -s / 2))
    painter.restore()


DISCLOSURE_DURATION = 200
DISCLOSURE_EASING = QEasingCurve.Type.OutCubic


def snap_frame(bounds, ratio: float = 1.0) -> QRectF:
    """Snap window bounds outward to device pixel boundaries."""
    ratio = ratio or 1.0
    left = floor(bounds.left() * ratio) / ratio
    top = floor(bounds.top() * ratio) / ratio
    right = ceil(bounds.right() * ratio) / ratio
    bottom = ceil(bounds.bottom() * ratio) / ratio
    return QRectF(left, top, max(0.0, right - left), max(0.0, bottom - top))


class SectionHeading(QPushButton):
    """侧栏/工作台分区标题（最近/空间/产物）：可点按折叠，文字右侧一枚细箭头。

    箭头由 paintEvent 现画（与全局下拉同款 chevron），不拼进文本字符；
    展开朝下、收起朝右，位置始终紧跟标题文字。
    """

    def __init__(self):
        super().__init__()
        self.setCheckable(True)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.chevron = ChevronAnimator(self, duration=DISCLOSURE_DURATION,
                                       easing=DISCLOSURE_EASING)
        self.chevron.changed.connect(self.update)
        self.toggled.connect(lambda checked: self.chevron.set_open(checked, animate=self.isVisible()))

    def sizeHint(self):
        return super().sizeHint() + self._arrow_space()

    def _arrow_space(self):
        from PySide6.QtCore import QSize
        from codepulse.desktop.theme.desktop_typography import ui_px
        return QSize(ui_px(22), 0)

    def _heading_geometry(self):
        option = QStyleOptionButton()
        self.initStyleOption(option)
        content = self.style().subElementRect(QStyle.SubElement.SE_PushButtonContents, option, self)
        room = self._arrow_space().width()
        text_rect = QRectF(content).adjusted(0, 0, -room, 0)
        text = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, max(0, round(text_rect.width())))
        x = text_rect.left() + self.fontMetrics().horizontalAdvance(text) + room / 2
        dpr = self.devicePixelRatioF()
        center = QPointF(round(x * dpr) / dpr, round(text_rect.center().y() * dpr) / dpr)
        return option, text_rect, text, center

    def paintEvent(self, event):
        option, text_rect, text, center = self._heading_geometry()
        with QPainter(self) as painter:
            # Use one content rectangle for label, count and arrow. Native text
            # painting includes QSS padding; the old arrow calculation did not.
            option.text = ''
            self.style().drawControl(QStyle.ControlElement.CE_PushButton, option, painter, self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setFont(self.font())
            painter.setPen(option.palette.buttonText().color())
            draw_text_centred(painter, text_rect, text)
            draw_chevron(painter, center,
                         size=3.2, direction="down", color=option.palette.buttonText().color(),
                         angle=self.chevron.angle / 2 - 90.0)


class ChevronAnimator(QObject):
    """A 0↔180° chevron rotation shared by pickers and combo boxes.

    It owns the animation so a widget only has to call :meth:`set_open` and
    paint with :attr:`angle`; the easing/duration stay identical everywhere.
    """

    changed = Signal()

    def __init__(self, parent=None, *, duration: int = 180,
                 easing=QEasingCurve.Type.InOutCubic):
        super().__init__(parent)
        self._angle = 0.0
        self._animation = QPropertyAnimation(self, b"angle", self)
        self._animation.setDuration(duration)
        self._animation.setEasingCurve(easing)

    @Property(float)
    def angle(self):
        return self._angle

    @angle.setter
    def angle(self, value):
        self._angle = float(value)
        self.changed.emit()

    def set_open(self, is_open: bool, *, animate: bool = True) -> None:
        target = 180.0 if is_open else 0.0
        if not animate:
            self._animation.stop()
            self.angle = target
            return
        if abs(self._angle - target) < 0.01:
            self._animation.stop()
            self.angle = target
            return
        if self._animation.state() == QPropertyAnimation.State.Running:
            if target == self._animation.startValue():
                self._animation.setDirection(QPropertyAnimation.Direction.Backward)
                return
            if target == self._animation.endValue():
                self._animation.setDirection(QPropertyAnimation.Direction.Forward)
                return
        self._animation.stop()
        self._animation.setDirection(QPropertyAnimation.Direction.Forward)
        self._animation.setStartValue(self._angle)
        self._animation.setEndValue(target)
        self._animation.start()

    def reset(self) -> None:
        self._animation.stop()
        self.angle = 0.0


class AnimatedComboBox(QComboBox):
    """QComboBox whose dropdown chevron rotates while the list is open.

    The stylesheet's static arrow image is neutralised for this subclass and
    the chevron is painted in ``paintEvent`` so the rotation can be animated.
    """

    _ARROW_OFF = (
        'QComboBox[animatedChevron="true"]::drop-down'
        " { subcontrol-origin: padding; subcontrol-position: center right;"
        " border: none; background: transparent; width: 24px; }\n"
        'QComboBox[animatedChevron="true"]::down-arrow'
        " { image: none; width: 0px; height: 0px; }"
    )

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setProperty("animatedChevron", True)
        self.chevron = ChevronAnimator(self)
        self._choice_popup = None
        self.chevron.changed.connect(self.update)
        # Install the arrow-hiding rule even when this combo is styled only by
        # an ancestor sheet (the settings page does exactly that).
        self.setStyleSheet("")
        # 再点一次下拉就收起。`showPopup` 的"已有弹层就 return"守卫只挡重复打开，
        # 自己不会收起——第二下点上去原本毫无反应（用户实测报的就是这个）。
        from codepulse.desktop.theme.desktop_popup import PopupToggle, popup_open
        self.popup_toggle = PopupToggle.attach(
            self, lambda: popup_open(self._choice_popup), self.hidePopup)

    def setStyleSheet(self, sheet: str) -> None:  # noqa: N802 (Qt API)
        sheet = sheet or ""
        if self._ARROW_OFF not in sheet:
            sheet = f"{sheet}\n{self._ARROW_OFF}".strip()
        super().setStyleSheet(sheet)

    def showPopup(self) -> None:  # noqa: N802 (Qt API)
        if not self.count() or not self.isEnabled() or self._choice_popup is not None:
            return
        from codepulse.desktop.theme.desktop_combo_popup import ComboPopup
        popup = self._choice_popup = ComboPopup(self)
        popup.closed.connect(self._choice_closed)
        popup.open_at_combo()
        self.chevron.set_open(True)

    def hidePopup(self) -> None:  # noqa: N802 (Qt API)
        if getattr(self, '_choice_popup', None) is not None:
            self._choice_popup.close()
        super().hidePopup()
        if hasattr(self, 'chevron'):
            # 收起不跟着做 180° 回转：弹层本身没有退场动画，而动画驱动的第一帧
            # 在 Windows 上常要等 30–50ms 才来。这段时间里列表已经消失、箭头却
            # 还停在朝上，看起来就是"收起时卡一下"。收起直接归位，让这一下干净。
            self.chevron.set_open(False, animate=False)

    def _choice_closed(self):
        self._choice_popup = None
        self.chevron.set_open(False, animate=False)

    def paintEvent(self, event):
        super().paintEvent(event)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            center = QPointF(self.width() - 13, self.height() / 2)
            draw_chevron(
                painter,
                center,
                size=3.2,
                color=theme.token_color("muted" if self.isEnabled() else "faint"),
                direction="down",
                angle=self.chevron.angle,
            )


class StartAction(QPushButton):
    """A task starting point, presented as a quiet two-column command row."""

    def __init__(self, title, detail, parent=None):
        super().__init__(parent)
        self.title, self.detail = title, detail
        self.setMinimumHeight(52)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(f"{title}：{detail}")

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            area = theme.inside_stroke_rect(p, self.rect(), 0.0)
            p.fillRect(area, theme.token_color("hover" if self.underMouse() or self.hasFocus() else "canvas"))
            draw_hairline(p, 0, area.bottom(), area.right())
            p.setFont(ui_font(15, 500))
            p.setPen(theme.token_color("ink"))
            draw_text_centred(p, QRectF(12, 0, 105, self.height()), self.title)
            p.setFont(ui_font(13))
            p.setPen(theme.token_color("muted"))
            detail = elide(self.detail, p.font(), self.width() - 155)
            draw_text_centred(p, QRectF(118, 0, max(1, self.width() - 155), self.height()), detail)
            draw_chevron(p, QPointF(self.width() - 15, self.height() / 2), direction="right", size=3.5)


def _toast_shadow_layers(painter, card, radius, color):
    """Toast 投影与 `desktop_popup.paint_popup_shadow` 共用同一高斯衰减。"""
    theme.paint_gaussian_shadow_layers(
        painter, card, float(radius), 16.0,
        42.0 if theme.is_dark() else 26.0, color=color,
    )


class StatusToast(QWidget):
    """A quiet, non-blocking status card at the top of the work area.

    The legacy status label lives in the layout and is intentionally hidden
    (tests pin that contract). This widget is the visible feedback channel:
    it floats, never changes geometry, and disappears on its own. It only
    appears for real notices — not for the ambient usage text.

    The card is white with a tone-colored icon and a soft shadow, anchored to
    the top edge of the chat pane. It deliberately stays away from the
    composer: a notice should be visible without covering the next action.
    """

    CARD_HEIGHT = 38
    SHADOW_PAD = 22
    ICON_DIAMETER = 18.0

    def __init__(self, parent=None):
        self._watched_targets = ()
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setVisible(False)
        self._text = ""
        self._tone = "accent"
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)

    def _set_position_filters(self, active: bool):
        parent = self.parentWidget()
        targets = (parent, getattr(parent, "main_panel", None)) if parent is not None else ()
        if active:
            if not self._watched_targets:
                installed = []
                for target in targets:
                    if target is not None:
                        target.installEventFilter(self)
                        installed.append(target)
                self._watched_targets = tuple(installed)
        elif self._watched_targets:
            for target in self._watched_targets:
                try:
                    target.removeEventFilter(self)
                except RuntimeError:
                    pass
            self._watched_targets = ()

    def hideEvent(self, event):
        self._set_position_filters(False)
        super().hideEvent(event)

    def eventFilter(self, watched, event):
        if self.isVisible() and event.type() in (QEvent.Type.Move, QEvent.Type.Resize):
            self._reposition()
        return super().eventFilter(watched, event)

    @staticmethod
    def tone_for(text: str) -> str:
        if any(word in text for word in ("失败", "未能", "无法", "错误", "不存在", "不可用", "只读", "拒绝")):
            return "danger"
        if any(word in text for word in ("已保存", "已完成", "已复制", "已删除", "移除", "已恢复",
                                          "已撤回", "已回滚", "已导出", "已重命名", "已置顶", "成功")):
            return "positive"
        return "accent"

    def show_message(self, text: str, *, tone: str | None = None, timeout: int = 3000) -> None:
        text = " ".join((text or "").split())
        if not text:
            return
        self._text = text
        self._tone = tone or self.tone_for(text)
        font = ui_font(13, 500, tracking=.1)
        metrics = QFontMetricsF(font)
        parent = self.parentWidget()
        max_card_width = 720
        if parent is not None and parent.width() > 200:
            max_card_width = min(max_card_width, parent.width() - 32)
        card_width = min(max_card_width, max(150, round(metrics.horizontalAdvance(text)) + 58))
        self.resize(card_width + self.SHADOW_PAD * 2, self.CARD_HEIGHT + self.SHADOW_PAD * 2)
        self._reposition()
        self._timer.stop()
        self._set_position_filters(True)
        self.show()
        self.raise_()
        self._timer.start(max(900, int(timeout)))

    def _reposition(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        # 水平居中锚在整个窗口（对齐 WorkBuddy 的观感）：锚在会话栏上会
        # 被左侧栏挤得整体偏右，看起来"不在中间"。垂直仍贴会话栏顶。
        panel = getattr(parent, "main_panel", None)
        if panel is not None and panel.width() > 0:
            try:
                origin = panel.mapTo(parent, QPointF(0, 0))
            except RuntimeError:
                origin = QPointF(0, 0)
            area = QRectF(origin.x(), origin.y(), panel.width(), panel.height())
        else:
            area = QRectF(0, 0, parent.width(), parent.height())
        x = round(parent.width() / 2 - self.width() / 2)
        min_x = 8 - self.SHADOW_PAD
        max_x = max(min_x, parent.width() - self.width() - 8 + self.SHADOW_PAD)
        x = max(min_x, min(x, max_x))
        y = max(8 - self.SHADOW_PAD, round(area.top() + 12 - self.SHADOW_PAD))
        self.move(x, y)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            pad = float(self.SHADOW_PAD)
            card = QRectF(self.rect()).adjusted(pad, pad, -pad, -pad)
            radius = 14.0
            shadow = QColor(theme.token_color("shadow"))
            image = cached_overlay_pixmap(
                ('toastShadow', shadow.rgba(), theme.is_dark(), round(paint_device_ratio(painter), 3)),
                self.rect().size(), paint_device_ratio(painter),
                lambda p: _toast_shadow_layers(p, card, radius, shadow))
            painter.drawImage(QPointF(0, 0), image)
            toast_border = theme.token("border") if theme.is_dark() else QColor(0, 0, 0, 22)
            draw_paper(painter, card, radius=radius, fill=theme.token("sheet"),
                       border=toast_border)

            center = QPointF(card.left() + 17, card.center().y())
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color(self._tone))
            painter.drawEllipse(center, self.ICON_DIAMETER / 2, self.ICON_DIAMETER / 2)
            pen = QPen(theme.token_color("white"), 2.0,
                       Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            if self._tone == "danger":
                painter.drawLine(QPointF(center.x(), center.y() - 4),
                                 QPointF(center.x(), center.y() + 1))
                painter.setBrush(theme.token_color("white"))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawEllipse(QPointF(center.x(), center.y() + 4), 1.1, 1.1)
            else:
                path = QPainterPath(QPointF(center.x() - 4, center.y()))
                path.lineTo(center.x() - 1, center.y() + 3)
                path.lineTo(center.x() + 4.5, center.y() - 3.5)
                painter.drawPath(path)

            font = ui_font(13, 500, tracking=.1)
            painter.setFont(font)
            painter.setPen(theme.token_color("ink"))
            text_left = card.left() + 34
            text_width = max(1, round(card.right() - 14 - text_left))
            text = QFontMetricsF(font).elidedText(self._text, Qt.TextElideMode.ElideRight, text_width)
            draw_text_centred(painter, QRectF(text_left, card.top(), text_width, card.height()), text)


class PulseMark(QWidget):
    """A small native pulse glyph used in the welcome header and brand rows."""

    def __init__(self, parent=None, *, size=(26, 14), tone=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFixedSize(*size)
        self._tone = tone

    def paintEvent(self, event):
        with QPainter(self) as painter:
            draw_pulse_mark(painter, QRectF(self.rect()), color=self._tone or theme.token("accent"))


def settle_disclosure_layout(widget: QWidget | None, *, stop_at: QWidget | None = None, max_passes: int = 8) -> None:
    """Synchronously converge nested layouts after a disclosure toggles visibility.

    Hiding a collapsible child posts ``LayoutRequest`` bottom-up, one event-loop
    turn per ancestor layer. Without converging those passes before painting,
    the inner ``QVBoxLayout`` lays out inside the parent's stale (expanded)
    height for 1-3 frames, causing headers/siblings to drop and then snap back.
    """
    if widget is None:
        return
    chain: list[QWidget] = []
    window = QWidget.window(widget) if isinstance(widget, QWidget) else None
    node: QWidget | None = widget
    while node is not None:
        chain.append(node)
        if node is stop_at or node is window:
            break
        node = node.parentWidget()
    for node in chain:
        layout = node.layout()
        if layout is not None and layout.isEnabled():
            layout.invalidate()
            layout.activate()
        node.updateGeometry()
    top_visible = window is not None and window.isVisible()
    if not top_visible:
        return
    for _ in range(max(1, int(max_passes))):
        QApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest)
    for node in chain:
        layout = node.layout()
        if layout is not None and layout.isEnabled():
            layout.activate()


@contextmanager
def disclosure_batch(
    widget: QWidget | None,
    *,
    anchor: QWidget | None = None,
    expanding: bool | None = None,
    changed_rows=None,
    max_passes: int = 8,
):
    """Run a collapse/expand visibility toggle in one atomic painted frame.

    Inside ``ChatTranscript`` this delegates to ``transcript.relayout_batch`` so
    row geometry, content height, and scroll anchor commit together while
    painting is paused. Elsewhere (settings, automation, workspace, popups) it
    pauses repaints on the nearest enclosing ``QScrollArea`` (or window), runs
    the toggle, settles ancestor layouts and posted ``LayoutRequest`` events,
    and resumes painting on the final settled geometry.
    """
    if widget is None:
        yield
        return

    transcript = None
    message = None
    activity_finished = False
    scroll_area = None
    node: QWidget | None = widget
    while node is not None:
        if message is None and hasattr(node, "column_layout") and hasattr(node, "row_layout"):
            message = node
        if hasattr(node, "_finished") and hasattr(node, "process_content") and getattr(node, "_finished", False):
            activity_finished = True
        if hasattr(node, "relayout_batch") and hasattr(node, "_commit_row_geometry") and hasattr(node, "content"):
            transcript = node
            break
        if scroll_area is None and isinstance(node, QScrollArea):
            scroll_area = node
        node = node.parentWidget()

    if transcript is not None:
        if getattr(transcript, "_restore_depth", 0) > 0:
            yield
            return
        anchor_control = anchor if (anchor is not None and anchor.isVisible()) else (
            widget if widget.isVisible() else None
        )
        expanding_while_following = (
            expanding is True
            and bool(getattr(transcript, "follow_bottom", False))
            and not activity_finished
        )
        if expanding_while_following or anchor_control is None:
            anchor_spec = None
        else:
            anchor_spec = (anchor_control, None, anchor_control.mapTo(transcript.viewport(), QPoint()).y())
        rows = changed_rows if changed_rows is not None else ((message,) if message is not None else None)
        with transcript.relayout_batch(anchor=anchor_spec, changed=rows):
            yield
            cur: QWidget | None = widget
            while cur is not None and cur is not transcript.content:
                layout = cur.layout()
                if layout is not None and layout.isEnabled():
                    layout.invalidate()
                    layout.activate()
                cur.updateGeometry()
                cur = cur.parentWidget()
        return

    window = QWidget.window(widget) if isinstance(widget, QWidget) else None
    host = scroll_area if scroll_area is not None else (window if window is not None else widget.parentWidget() or widget)
    freeze = host is not None and host.isVisible() and host.updatesEnabled()
    if freeze:
        host.setUpdatesEnabled(False)
    try:
        yield
    finally:
        try:
            settle_disclosure_layout(
                widget,
                stop_at=scroll_area if scroll_area is not None else window,
                max_passes=max_passes,
            )
        finally:
            if freeze:
                host.setUpdatesEnabled(True)
                host.update()


def paint_sheet_background(widget, painter: QPainter, *, radius: float | None = None) -> None:
    """一块跟随主题的纸面，供自绘控件复用。"""
    rect = QRectF(widget.rect())
    draw_paper(
        painter,
        rect,
        radius=widget.property("sheetRadius") or radius or 12,
        fill=theme.token("sheet"),
        border=theme.token("border"),
    )


__all__ = [
    "AnimatedComboBox", "ChevronAnimator", "DISPLAY_STACK", "MONO_STACK", "UI_STACK",
    "disclosure_batch", "display_font", "draw_chevron",
    "draw_hairline", "draw_paper", "draw_pulse_mark", "elide",
    "PulseMark", "StartAction", "StatusToast", "font_css", "mono_font",
    "paint_sheet_background", "paper_path", "settle_disclosure_layout", "text_width", "ui_font",
]
