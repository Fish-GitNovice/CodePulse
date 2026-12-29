"""Shared fading scrollbars for the conversation and native workspace views."""
import math

from PySide6.QtCore import Qt, QEvent, QObject, QPointF, QRect, QRectF, QTimer, QVariantAnimation
from PySide6.QtGui import QColor, QCursor, QPainter, QPainterPath
from PySide6.QtWidgets import QAbstractItemView, QListWidget, QPlainTextEdit, QScrollArea, QScrollBar, QStyle, QStyleOptionSlider

from codepulse.desktop.theme import desktop_theme as theme


def _rounded_triangle_path(points: list[QPointF], radius: float) -> QPainterPath:
    """Build a crisp closed triangle path with subtle rounded vertex fillets."""
    path = QPainterPath()
    count = len(points)
    for idx in range(count):
        prev_pt = points[(idx - 1) % count]
        curr_pt = points[idx]
        next_pt = points[(idx + 1) % count]
        v1 = QPointF(prev_pt.x() - curr_pt.x(), prev_pt.y() - curr_pt.y())
        v2 = QPointF(next_pt.x() - curr_pt.x(), next_pt.y() - curr_pt.y())
        len1 = math.hypot(v1.x(), v1.y())
        len2 = math.hypot(v2.x(), v2.y())
        fillet = min(radius, len1 * 0.35, len2 * 0.35)
        start = QPointF(curr_pt.x() + v1.x() / len1 * fillet, curr_pt.y() + v1.y() / len1 * fillet)
        end = QPointF(curr_pt.x() + v2.x() / len2 * fillet, curr_pt.y() + v2.y() / len2 * fillet)
        if idx == 0:
            path.moveTo(start)
        else:
            path.lineTo(start)
        path.quadTo(curr_pt, end)
    path.closeSubpath()
    return path


def _paint_scroll_arrow(
    painter,
    center: QPointF,
    orientation,
    direction: int,
    color: QColor,
    *,
    width: float = 6.8,
    height: float = 4.8,
    radius: float = 0.9,
) -> None:
    """Draw a refined, DPI-aligned rounded triangle arrow centered at `center`."""
    device = painter.device()
    dpr = max(1.0, float(device.devicePixelRatio())) if device is not None else 1.0
    half_w = width / 2.0
    if orientation == Qt.Orientation.Vertical:
        cx = round(center.x() * dpr * 2.0) / (dpr * 2.0)
        base_y = round((center.y() - direction * height / 2.0) * dpr) / dpr
        tip_y = base_y + direction * height
        points = [
            QPointF(cx - half_w, base_y),
            QPointF(cx + half_w, base_y),
            QPointF(cx, tip_y),
        ]
    else:
        cy = round(center.y() * dpr * 2.0) / (dpr * 2.0)
        base_x = round((center.x() - direction * height / 2.0) * dpr) / dpr
        tip_x = base_x + direction * height
        points = [
            QPointF(base_x, cy - half_w),
            QPointF(base_x, cy + half_w),
            QPointF(tip_x, cy),
        ]
    painter.save()
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(color)
    painter.drawPath(_rounded_triangle_path(points, radius))
    painter.restore()


class ReasoningScrollBar(QScrollBar):
    """Quiet, always visible reasoning controls with native scrolling behavior."""

    TRACK_WIDTH = 18
    HANDLE_WIDTH = 8
    ARROW_EXTENT = 16

    def __init__(self, parent=None):
        super().__init__(Qt.Orientation.Vertical, parent)
        # Consume context-menu requests here; do not open Qt's menu or forward to the view.
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)
        self._hover_control = QStyle.SubControl.SC_None
        self.setMouseTracking(True)
        # QSS owns the native hit regions; painting below is independent of the
        # platform's arrow glyphs. Keep the full slot available for dragging.
        self.setStyleSheet(
            f'QScrollBar:vertical {{ background:transparent; width:{self.TRACK_WIDTH}px;'
            f' margin:{self.ARROW_EXTENT}px 0; padding:0; border:0; }}'
            'QScrollBar::handle:vertical { background:transparent; min-height:20px; border:0; }'
            f'QScrollBar::sub-line:vertical {{ background:transparent; height:{self.ARROW_EXTENT}px;'
            ' subcontrol-origin:margin; subcontrol-position:top; border:0; }'
            f'QScrollBar::add-line:vertical {{ background:transparent; height:{self.ARROW_EXTENT}px;'
            ' subcontrol-origin:margin; subcontrol-position:bottom; border:0; }'
            'QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background:transparent; }'
            'QScrollBar::up-arrow:vertical, QScrollBar::down-arrow:vertical { image:none; }')
        self.valueChanged.connect(self._sync_hover)
        self.rangeChanged.connect(self._sync_hover)
        self.sliderPressed.connect(self.update)
        self.sliderReleased.connect(self.update)

    def control_rect(self, control):
        option = QStyleOptionSlider()
        self.initStyleOption(option)
        return self.style().subControlRect(QStyle.ComplexControl.CC_ScrollBar, option, control, self)

    def handle_rect(self):
        rect = self.control_rect(QStyle.SubControl.SC_ScrollBarSlider)
        w = self.HANDLE_WIDTH
        return QRectF((self.width() - w) / 2, rect.y(), w, rect.height())

    def _set_hover(self, pos):
        option = QStyleOptionSlider()
        self.initStyleOption(option)
        control = self.style().hitTestComplexControl(QStyle.ComplexControl.CC_ScrollBar, option, pos, self)
        if control != self._hover_control:
            self._hover_control = control
            self.update()

    def _sync_hover(self, *_):
        if self.underMouse():
            self._set_hover(self.mapFromGlobal(QCursor.pos()))

    def enterEvent(self, event):
        self._set_hover(event.position().toPoint())
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        super().mouseMoveEvent(event)
        self._set_hover(event.position().toPoint())

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        self._set_hover(event.position().toPoint())
        self.update()

    def leaveEvent(self, event):
        self._hover_control = QStyle.SubControl.SC_None
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event):
        if self.maximum() <= self.minimum():
            return
        rest = QColor('#858b95' if theme.is_dark() else '#cccccc')
        hover = QColor('#626975' if theme.is_dark() else '#999999')
        slider = QStyle.SubControl.SC_ScrollBarSlider
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(hover if self._hover_control == slider or self.isSliderDown() else rest)
            painter.drawRoundedRect(self.handle_rect(), self.HANDLE_WIDTH / 2.0, self.HANDLE_WIDTH / 2.0)
            handle_x = self.handle_rect().center().x()
            for control, direction in ((QStyle.SubControl.SC_ScrollBarSubLine, -1),
                                       (QStyle.SubControl.SC_ScrollBarAddLine, 1)):
                slot = QRectF(self.control_rect(control))
                color = hover if self._hover_control == control else rest
                _paint_scroll_arrow(
                    painter, QPointF(handle_x, slot.center().y()),
                    Qt.Orientation.Vertical, direction, color,
                    width=7.0, height=5.0, radius=0.95)


class PillScrollBar(QScrollBar):
    """Always-visible, antialiased rounded pill scrollbar for compact popup lists."""

    TRACK_WIDTH = 10
    HANDLE_WIDTH = 6
    RIGHT_GAP = 1
    MIN_HANDLE_LENGTH = 24

    def __init__(self, parent=None):
        super().__init__(Qt.Orientation.Vertical, parent)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)
        self._hover_control = QStyle.SubControl.SC_None
        self.setMouseTracking(True)
        # Explicitly reset margin/padding/border so ancestor QSS cannot squeeze the thumb.
        self.setStyleSheet(
            f'QScrollBar:vertical {{ background:transparent; width:{self.TRACK_WIDTH}px;'
            ' margin:2px 0; padding:0; border:0; }'
            f'QScrollBar::handle:vertical {{ background:transparent;'
            f' min-height:{self.MIN_HANDLE_LENGTH}px; margin:0; padding:0; border:0; }}'
            'QScrollBar::sub-line:vertical, QScrollBar::add-line:vertical {'
            ' background:transparent; height:0; margin:0; border:0; }'
            'QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background:transparent; }'
        )
        self.valueChanged.connect(self._sync_hover)
        self.rangeChanged.connect(self._sync_hover)
        self.sliderPressed.connect(self.update)
        self.sliderReleased.connect(self.update)

    def handle_rect(self) -> QRectF:
        """Return the pill handle geometry with full semicircular end caps."""
        option = QStyleOptionSlider()
        self.initStyleOption(option)
        slider = self.style().subControlRect(
            QStyle.ComplexControl.CC_ScrollBar, option,
            QStyle.SubControl.SC_ScrollBarSlider, self,
        )
        if slider.isEmpty():
            return QRectF()
        width = float(min(self.HANDLE_WIDTH, max(2, self.width() - self.RIGHT_GAP)))
        x = max(0.0, self.width() - width - self.RIGHT_GAP)
        height = max(width, float(slider.height()) - 1.0)
        return QRectF(x, slider.y() + 0.5, width, height)

    def _set_hover(self, pos) -> None:
        option = QStyleOptionSlider()
        self.initStyleOption(option)
        control = self.style().hitTestComplexControl(
            QStyle.ComplexControl.CC_ScrollBar, option, pos, self,
        )
        if control != self._hover_control:
            self._hover_control = control
            self.update()

    def _sync_hover(self, *_) -> None:
        if self.underMouse():
            self._set_hover(self.mapFromGlobal(QCursor.pos()))

    def enterEvent(self, event):
        self._set_hover(event.position().toPoint())
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        super().mouseMoveEvent(event)
        self._set_hover(event.position().toPoint())

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        self._set_hover(event.position().toPoint())
        self.update()

    def leaveEvent(self, event):
        self._hover_control = QStyle.SubControl.SC_None
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event):
        if self.maximum() <= self.minimum():
            return
        rect = self.handle_rect()
        if rect.isEmpty():
            return
        slider = QStyle.SubControl.SC_ScrollBarSlider
        active = self._hover_control == slider or self.isSliderDown()
        color = theme.token_color('scrollbar_hover' if active else 'scrollbar')
        radius = rect.width() / 2.0
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawRoundedRect(rect, radius, radius)


class RevealScrollBar(QScrollBar):
    """悬停才显形的细把手：鼠标落进滚动槽淡入，移开淡出（2026-10-20 用户定稿）。

    几何（槽宽、把手左右边距、圆角）由 `reveal_scrollbar_style` 的 QSS
    决定——把手的 QSS 底色恒为透明，这里只在 `subControlRect` 给出的把手矩形上
    按 `_reveal` 不透明度补画一层主题色，淡入淡出由 QVariantAnimation 驱动。
    拖动中（`isSliderDown`）即使光标滑出槽也保持显形，松手后再淡出。

    色档与左侧栏滚动条同口径（显形用 `scrollbar`，压到把手上再深一档 `scrollbar_hover`；
    2026-11-21 浅色档由泛蓝 #9ca3af 调整为中性浅灰 #cccccc）。
    """

    FADE_MS = 140

    # 与 `reveal_scrollbar_style` 同口径：QSS 的 subControlRect 只给
    # 把手的纵向位置/长度，横向几何（贴右缘那条缝）必须自己按同样的常量算。
    HANDLE_WIDTH = 7
    HANDLE_RIGHT_GAP = 2
    HORIZONTAL_HEIGHT = 12
    MIN_HANDLE_LENGTH = 28
    ARROW_EXTENT = 16

    REST_INK = "scrollbar"
    HOVER_INK = "scrollbar_hover"

    def __init__(self, parent=None, *, orientation=Qt.Orientation.Vertical, thumb_length_scale=1., always_visible=False):
        super().__init__(orientation, parent)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)
        self._always_visible = bool(always_visible)
        self._thumb_length_scale = thumb_length_scale
        self._thumb_base_style = ''
        self._syncing_thumb = False
        self._applied_thumb_length = None
        self._thumb_pending = False
        self._thumb_sync_timer = QTimer(self)
        self._thumb_sync_timer.setSingleShot(True)
        self._thumb_sync_timer.setInterval(120)
        self._thumb_sync_timer.timeout.connect(lambda: self._sync_thumb_length(_force=True))
        self._overlay = False
        self._hovered = False
        self._handle_hovered = False
        self._hover_control = QStyle.SubControl.SC_None
        self._reveal_alpha = 1.0 if self._always_visible else 0.0
        # 没有按键时也要收到 mouseMoveEvent，才能判断光标有没有压在把手上。
        self.setMouseTracking(True)
        self._fade = QVariantAnimation(self)
        self._fade.setDuration(self.FADE_MS)
        self._fade.valueChanged.connect(self._on_fade)
        self._fade.finished.connect(self._schedule_suspend_updates)
        # 滚轮 / 拖动会让把手自己挪走，光标不动也得重算命中，否则色档停在旧位置。
        self.valueChanged.connect(self._sync_handle_hover_from_cursor)
        # 隐身期停掉重绘请求，防止 QAbstractSlider::setValue 在每次滚轮步进时
        # 连带把外层透明祖先整链标脏。
        self.setUpdatesEnabled(self._always_visible)

    @property
    def _reveal(self) -> float:
        return self._reveal_alpha

    @_reveal.setter
    def _reveal(self, value: float) -> None:
        self._reveal_alpha = float(value)
        if self._reveal_alpha > 0.01 and not self.updatesEnabled():
            self.setUpdatesEnabled(True)

    def _schedule_suspend_updates(self) -> None:
        QTimer.singleShot(0, self, self._sync_updates_enabled)

    def _sync_updates_enabled(self) -> None:
        hidden = (self._reveal_alpha <= 0.01
                  and self._fade.state() != QVariantAnimation.State.Running
                  and self.reveal_target() == 0.0)
        if hidden:
            if self.updatesEnabled():
                self.setUpdatesEnabled(False)
        elif not self.updatesEnabled():
            self.setUpdatesEnabled(True)

    def setStyleSheet(self, style):
        self._thumb_base_style = style
        self._applied_thumb_length = None
        self._thumb_pending = False
        self._syncing_thumb = True
        try:
            super().setStyleSheet(style)
        finally:
            self._syncing_thumb = False
        self._sync_thumb_length(_force=True)

    def _sync_thumb_length(self, *, _force: bool = False):
        if (getattr(self, '_syncing_thumb', False)
                or getattr(self, '_thumb_length_scale', 1.) == 1.
                or self.orientation() != Qt.Orientation.Vertical
                or not getattr(self, '_thumb_base_style', '')):
            return
        if not _force and (
            getattr(self, '_reveal_alpha', 0.0) <= 0.01
            and not getattr(self, '_hovered', False)
            and not self.isSliderDown()
        ):
            self._thumb_pending = True
            return
        option = QStyleOptionSlider()
        self.initStyleOption(option)
        groove = self.style().subControlRect(
            QStyle.ComplexControl.CC_ScrollBar, option,
            QStyle.SubControl.SC_ScrollBarGroove, self)
        available = max(0, groove.height())
        total = self.maximum() - self.minimum() + self.pageStep()
        natural = available * self.pageStep() // total if total else available
        natural = min(available, max(self.MIN_HANDLE_LENGTH, natural))
        # A scrollable document still needs travel when it almost fits.
        maximum = max(0, available - (self.maximum() > self.minimum()))
        length = min(maximum, round(natural * self._thumb_length_scale))
        applied = getattr(self, '_applied_thumb_length', None)
        if applied == length:
            self._thumb_pending = False
            return
        if not _force and applied is not None and abs(length - applied) < 4:
            self._thumb_pending = True
            if not self._thumb_sync_timer.isActive():
                self._thumb_sync_timer.start()
            return
        self._thumb_pending = False
        if self._thumb_sync_timer.isActive():
            self._thumb_sync_timer.stop()
        # Let Qt own the enlarged slider's painting, hit regions and value
        # mapping. pageStep/range remain the actual viewport/document sizes.
        style = (self._thumb_base_style
                 + f'QScrollBar::handle:vertical {{ min-height:{length}px; }}')
        self._applied_thumb_length = length
        if self.styleSheet() == style:
            return
        self._syncing_thumb = True
        try:
            super().setStyleSheet(style)
        finally:
            self._syncing_thumb = False

    def _flush_pending_thumb_length(self):
        if getattr(self, '_thumb_pending', False):
            self._sync_thumb_length(_force=True)

    def sliderChange(self, change):
        super().sliderChange(change)
        if change != QScrollBar.SliderChange.SliderValueChange:
            self._sync_thumb_length()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_thumb_length()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.StyleChange:
            self._sync_thumb_length()

    def sizeHint(self):
        hint = super().sizeHint()
        if self._overlay:
            # The original scrollbar still owns its range, page step and input
            # handling, but its native container must reserve no viewport space.
            if self.orientation() == Qt.Orientation.Vertical:
                hint.setWidth(0)
            else:
                hint.setHeight(0)
        return hint

    def overlay_extent(self):
        hint = super().sizeHint()
        return hint.width() if self.orientation() == Qt.Orientation.Vertical else hint.height()

    def handle_rect(self, *, flush=True) -> QRect:
        """把手在滚动条坐标系里的矩形（横向自算，纵向取样式给出的滑块几何）。"""
        if flush:
            self._flush_pending_thumb_length()
        option = QStyleOptionSlider()
        self.initStyleOption(option)
        slider = self.style().subControlRect(
            QStyle.ComplexControl.CC_ScrollBar, option,
            QStyle.SubControl.SC_ScrollBarSlider, self)
        vertical = self.orientation() == Qt.Orientation.Vertical
        width = self.width() if vertical else self.height()
        gap = self.HANDLE_RIGHT_GAP
        handle = self.HANDLE_WIDTH
        left = max(0, width - handle - gap)
        if left == 0:
            handle = max(2, width - gap)
        thickness = max(1, min(handle, width - gap))
        return (QRect(left, slider.y(), thickness, slider.height()) if vertical else
                QRect(slider.x(), left, slider.width(), thickness))

    def set_always_visible(self, always_visible: bool) -> None:
        """Toggle persistent visibility for this scrollbar without changing its hover ink."""
        always_visible = bool(always_visible)
        if always_visible == self._always_visible:
            return
        self._always_visible = always_visible
        if always_visible:
            self._fade.stop()
            self._flush_pending_thumb_length()
            self._reveal = 1.0
            if not self.updatesEnabled():
                self.setUpdatesEnabled(True)
            self.update()
        else:
            self.sync_reveal()

    def reveal_target(self) -> float:
        """当前应有的显形度：常显、悬停或拖动中为 1，否则 0。"""
        return 1.0 if (self._always_visible or self._hovered or self.isSliderDown()) else 0.0

    def handle_hit_rect(self) -> QRect:
        """把手的命中区：细把手左右各放宽 1px，宽把手保持自身边界。"""
        rect = self.handle_rect(flush=False)
        if rect.isEmpty():
            return rect
        vertical = self.orientation() == Qt.Orientation.Vertical
        thickness = rect.width() if vertical else rect.height()
        if thickness > 6:
            return rect
        return rect.adjusted(-1, 0, 1, 0) if vertical else rect.adjusted(0, -1, 0, 1)

    def ink_token(self) -> str:
        """当前该用的色档：压住把手用深一档，其余用常规档。"""
        return self.HOVER_INK if self._handle_hovered else self.REST_INK

    def control_rect(self, control) -> QRect:
        option = QStyleOptionSlider()
        self.initStyleOption(option)
        return self.style().subControlRect(QStyle.ComplexControl.CC_ScrollBar, option, control, self)

    def sync_handle_hover(self, pos) -> None:
        """按光标位置刷新「是否压在把手或箭头上」，只在状态翻转时重绘。"""
        hovered = self.maximum() > 0 and self.handle_hit_rect().contains(pos)
        control = QStyle.SubControl.SC_None
        if self.maximum() > 0:
            option = QStyleOptionSlider()
            self.initStyleOption(option)
            control = self.style().hitTestComplexControl(
                QStyle.ComplexControl.CC_ScrollBar, option, pos, self)
        if hovered == self._handle_hovered and control == self._hover_control:
            return
        self._handle_hovered = hovered
        self._hover_control = control
        self.update()

    def _sync_handle_hover_from_cursor(self, *_):
        """把手位置变了（滚轮、拖拽、内容增高）时按当前光标重算一次。"""
        if not self.underMouse():
            return
        self.sync_handle_hover(self.mapFromGlobal(QCursor.pos()))

    def sync_reveal(self) -> None:
        """朝 `reveal_target()` 动画；已经到位且没有动画在跑时不空转。"""
        target = self.reveal_target()
        if target > 0.01 and not self.updatesEnabled():
            self.setUpdatesEnabled(True)
        running = self._fade.state() == QVariantAnimation.State.Running
        if not running and abs(target - self._reveal) <= 1e-3:
            if target == 0.0:
                self._sync_updates_enabled()
            return
        self._fade.stop()
        self._fade.setStartValue(self._reveal)
        self._fade.setEndValue(target)
        self._fade.start()

    def _on_fade(self, value):
        previous = self._reveal_alpha
        self._reveal = float(value)
        if self._reveal_alpha > 0.01:
            self._flush_pending_thumb_length()
        if self._reveal_alpha > 0.01 or previous > 0.01:
            if not self.updatesEnabled():
                self.setUpdatesEnabled(True)
            self.update()
        if (self._reveal_alpha <= 0.01
                and self._fade.state() != QVariantAnimation.State.Running
                and self.reveal_target() == 0.0):
            self._schedule_suspend_updates()

    def enterEvent(self, event):
        self._hovered = True
        self._flush_pending_thumb_length()
        if not self.updatesEnabled():
            self.setUpdatesEnabled(True)
        self.sync_handle_hover(event.position().toPoint())
        self.sync_reveal()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self._handle_hovered = False
        self._hover_control = QStyle.SubControl.SC_None
        self.sync_reveal()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if not self.updatesEnabled():
            self.setUpdatesEnabled(True)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        self.sync_handle_hover(event.position().toPoint())
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        # 在槽外松手不会再来 leaveEvent，松手这一刻补一次收敛。
        self.sync_reveal()
        self.sync_handle_hover(event.position().toPoint())

    def showEvent(self, event):
        super().showEvent(event)
        if self.reveal_target() > 0.01:
            if self._always_visible and self._reveal_alpha < 0.99:
                self._reveal = 1.0
            self._flush_pending_thumb_length()
            if not self.updatesEnabled():
                self.setUpdatesEnabled(True)

    def hideEvent(self, event):
        self._fade.stop()
        self._hovered = False
        self._handle_hovered = False
        self._hover_control = QStyle.SubControl.SC_None
        self._reveal_alpha = 1.0 if self._always_visible else 0.0
        self.setUpdatesEnabled(self._always_visible)
        super().hideEvent(event)

    def paintEvent(self, event):
        # QSS 画透明轨道；把手与两端箭头由这里按显形度补画。
        super().paintEvent(event)
        if self._reveal <= 0.01 or self.maximum() <= 0 or self.width() <= 0:
            return
        rect = self.handle_rect(flush=False)
        if rect.isEmpty():
            return
        ink = QColor(theme.token_color(self.ink_token()))
        ink.setAlpha(round(ink.alpha() * self._reveal))
        vertical = self.orientation() == Qt.Orientation.Vertical
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(ink)
            radius = max(2, self.HANDLE_WIDTH // 2)
            painter.drawRoundedRect(QRectF(rect), radius, radius)
            handle_center = QRectF(rect).center()
            for control, direction in ((QStyle.SubControl.SC_ScrollBarSubLine, -1),
                                       (QStyle.SubControl.SC_ScrollBarAddLine, 1)):
                slot = QRectF(self.control_rect(control))
                if slot.isEmpty():
                    continue
                center = (QPointF(handle_center.x(), slot.center().y()) if vertical
                          else QPointF(slot.center().x(), handle_center.y()))
                arrow_ink = QColor(theme.token_color(
                    self.HOVER_INK if self._hover_control == control else self.REST_INK))
                arrow_ink.setAlpha(round(arrow_ink.alpha() * self._reveal))
                _paint_scroll_arrow(painter, center, self.orientation(), direction, arrow_ink)


def reveal_scrollbar_style(width: int, orientation=Qt.Orientation.Vertical, *, handle_width=None) -> str:
    """Keep the thumb near the edge, inside a wider transparent grab area."""
    vertical = orientation == Qt.Orientation.Vertical
    # A wide vertical grab area must not become a blank row below the document.
    if not vertical:
        width = RevealScrollBar.HORIZONTAL_HEIGHT
    handle = RevealScrollBar.HANDLE_WIDTH if handle_width is None else handle_width
    right = RevealScrollBar.HANDLE_RIGHT_GAP
    left = max(0, width - handle - right)
    if left == 0:
        handle = max(2, width - right)
    radius = max(2, handle // 2)
    direction = 'vertical' if vertical else 'horizontal'
    arrow = RevealScrollBar.ARROW_EXTENT
    size = f'width:{width}px; margin:{arrow}px 0;' if vertical else f'height:{width}px; margin:0 {arrow}px;'
    minimum = RevealScrollBar.MIN_HANDLE_LENGTH
    thumb = (f'min-height:{minimum}px; min-width:0; margin:0 {right}px 0 {left}px;' if vertical else
             f'min-width:{minimum}px; min-height:0; margin:{left}px 0 {right}px 0;')
    sub_pos = 'top' if vertical else 'left'
    add_pos = 'bottom' if vertical else 'right'
    arrow_extent = f'height:{arrow}px;' if vertical else f'width:{arrow}px;'
    return (
        f'QScrollBar:{direction} {{ background:transparent; {size} padding:0; border:0; }}'
        f'QScrollBar::handle:{direction} {{ background:transparent; border-radius:{radius}px; {thumb} border:0; }}'
        f'QScrollBar::sub-line:{direction} {{ background:transparent; {arrow_extent}'
        f' subcontrol-origin:margin; subcontrol-position:{sub_pos}; border:0; }}'
        f'QScrollBar::add-line:{direction} {{ background:transparent; {arrow_extent}'
        f' subcontrol-origin:margin; subcontrol-position:{add_pos}; border:0; }}'
        'QScrollBar::add-page, QScrollBar::sub-page { background:transparent; }'
        'QScrollBar::up-arrow, QScrollBar::down-arrow, QScrollBar::left-arrow, QScrollBar::right-arrow'
        ' { width:0; height:0; image:none; }'
    )


class ScrollBarOverlay(QObject):
    """Float the area's own scrollbars over its full-size viewport.

    Keep native policies, range calculations, wheel events and slider dragging.
    Only the presentation changes: zero-size native slots and transparent sibling
    bars above the viewport. Siblings also stay put when a text viewport scrolls
    its child widgets. Geometry is refreshed on layout/range changes, never polled.
    """

    def __init__(self, area, *, bottom_inset: int = 0):
        super().__init__(area)
        self.area = area
        self._bottom_inset = max(0, int(bottom_inset))
        self._syncing = False
        self._geometry_key = None
        self._layout = QTimer(self)
        self._layout.setSingleShot(True)
        self._layout.timeout.connect(self.sync)
        area.installEventFilter(self)
        area.viewport().installEventFilter(self)
        for bar in (area.verticalScrollBar(), area.horizontalScrollBar()):
            container = bar.parentWidget()
            container.installEventFilter(self)
            bar._overlay = True
            bar.setParent(area)
            bar.installEventFilter(self)
            bar.updateGeometry()
            bar.rangeChanged.connect(self.schedule)
        self.schedule()

    def set_bottom_inset(self, bottom_inset: int) -> None:
        inset = max(0, int(bottom_inset))
        if inset != self._bottom_inset:
            self._bottom_inset = inset
            self.schedule()

    def schedule(self, *_):
        if not self._layout.isActive():
            self._layout.start(0)

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.Resize, QEvent.Type.Show, QEvent.Type.Hide,
                            QEvent.Type.LayoutRequest, QEvent.Type.StyleChange,
                            QEvent.Type.ChildAdded):
            self.schedule()
        return False

    def sync(self):
        self._layout.stop()
        if self._syncing:
            return
        self._syncing = True
        try:
            area = self.area
            vertical, horizontal = area.verticalScrollBar(), area.horizontalScrollBar()
            show_vertical = (area.verticalScrollBarPolicy() != Qt.ScrollBarPolicy.ScrollBarAlwaysOff
                             and vertical.maximum() > vertical.minimum())
            show_horizontal = (area.horizontalScrollBarPolicy() != Qt.ScrollBarPolicy.ScrollBarAlwaysOff
                               and horizontal.maximum() > horizontal.minimum())
            bounds = area.rect()
            viewport = area.viewport().geometry()
            width = max(0, min(bounds.width(), vertical.overlay_extent()))
            height = max(0, min(bounds.height(), horizontal.overlay_extent()))
            h_left = max(bounds.left(), viewport.left())
            v_bottom = max(height if show_horizontal else 0, self._bottom_inset)
            h_right = max(width if show_vertical else 0, self._bottom_inset)
            h_width = max(0, bounds.right() - h_left + 1 - h_right)
            key = (bounds.x(), bounds.y(), bounds.width(), bounds.height(),
                   h_left, width, height, show_vertical, show_horizontal, self._bottom_inset)
            if key == self._geometry_key:
                return
            self._geometry_key = key
            vertical.setGeometry(bounds.right() - width + 1, bounds.top(), width,
                                 max(0, bounds.height() - v_bottom))
            horizontal.setGeometry(h_left, bounds.bottom() - height + 1, h_width, height)
            vertical.setVisible(show_vertical)
            horizontal.setVisible(show_horizontal)
            vertical.raise_()
            horizontal.raise_()
        finally:
            self._syncing = False


def install_reveal_scrollbars(area, width=10, *, handle_width=None, always_visible_vertical=False, bottom_inset=0):
    """Install before connecting application signals to an area's scrollbars."""
    for orientation, getter, setter in (
            (Qt.Orientation.Vertical, area.verticalScrollBar, area.setVerticalScrollBar),
            (Qt.Orientation.Horizontal, area.horizontalScrollBar, area.setHorizontalScrollBar)):
        always_visible = always_visible_vertical and orientation == Qt.Orientation.Vertical
        bar = getter()
        if not isinstance(bar, RevealScrollBar):
            bar = RevealScrollBar(area, orientation=orientation, always_visible=always_visible)
            setter(bar)
        else:
            bar.set_always_visible(always_visible)
        bar.HANDLE_WIDTH = RevealScrollBar.HANDLE_WIDTH if handle_width is None else handle_width
        style = reveal_scrollbar_style(width, orientation, handle_width=handle_width)
        if bar.styleSheet() != style:
            theme.style_widget(bar, style)
    if not hasattr(area, '_scrollbar_overlay'):
        area._scrollbar_overlay = ScrollBarOverlay(area, bottom_inset=bottom_inset)
    else:
        if bottom_inset:
            area._scrollbar_overlay.set_bottom_inset(bottom_inset)
        area._scrollbar_overlay.schedule()


def _axis_scrollable(area, orientation: Qt.Orientation) -> bool:
    """Return True when ``area`` has an active scrollbar along ``orientation``."""
    if orientation == Qt.Orientation.Vertical:
        policy = area.verticalScrollBarPolicy()
        bar = area.verticalScrollBar()
    else:
        policy = area.horizontalScrollBarPolicy()
        bar = area.horizontalScrollBar()
    return (
        policy != Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        and bar is not None
        and bar.maximum() > bar.minimum()
    )


def contain_boundary_wheel(area, event) -> bool:
    """Accept an unaccepted wheel event when ``area`` owns scrolling on that axis.

    Nested scrollable previews sit inside :class:`ChatTranscript`. Once an inner
    scrollbar reaches its top or bottom, Qt ignores the wheel event so it bubbles
    up and scrolls the outer conversation. Accepting boundary wheel events keeps
    scrolling contained inside the hovered scrollable box while still letting
    non-scrollable boxes pass wheel events to the transcript.
    """
    if event.isAccepted() or (event.modifiers() & Qt.KeyboardModifier.ControlModifier):
        return False
    angle = event.angleDelta()
    pixel = event.pixelDelta()
    dx = pixel.x() if pixel.x() else angle.x()
    dy = pixel.y() if pixel.y() else angle.y()
    if not dx and not dy:
        return False
    if event.modifiers() & Qt.KeyboardModifier.AltModifier:
        dx, dy = dy, dx
    contain = (
        (bool(dy) and _axis_scrollable(area, Qt.Orientation.Vertical))
        or (bool(dx) and abs(dx) > abs(dy) and _axis_scrollable(area, Qt.Orientation.Horizontal))
    )
    if contain:
        event.accept()
        return True
    return False


class ContainWheelMixin:
    """Contain boundary wheel events within a scrollable child widget.

    Routes wheel events from non-viewport regions (gutters, overlay scrollbars)
    through ``wheelEvent`` and accepts boundary wheel events when this widget
    owns scrolling along that axis, preventing scroll chaining into outer views.
    """

    def event(self, event):
        if event.type() == QEvent.Type.Wheel:
            point = event.position().toPoint()
            if self.rect().contains(point):
                on_bar = any(
                    bar is not None and bar.isVisible() and bar.geometry().contains(point)
                    for bar in (self.verticalScrollBar(), self.horizontalScrollBar())
                )
                if on_bar or not self.viewport().geometry().contains(point):
                    self.wheelEvent(event)
                    return event.isAccepted()
        return super().event(event)

    def wheelEvent(self, event):
        super().wheelEvent(event)
        contain_boundary_wheel(self, event)


class RevealScrollAreaMixin:
    def __init__(self, *args, bottom_inset: int = 0, **kwargs):
        super().__init__(*args, **kwargs)
        install_reveal_scrollbars(self, bottom_inset=bottom_inset)
        if isinstance(self, QAbstractItemView):
            self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        if not isinstance(self, QPlainTextEdit):
            from codepulse.desktop.theme.desktop_smooth_scroll import SmoothWheelScroll
            self._wheel_scroll = SmoothWheelScroll(self, immediate_first_step=True)

    def wheelEvent(self, event):
        wheel = getattr(self, '_wheel_scroll', None)
        if wheel is not None and wheel.wheel(event):
            return
        super().wheelEvent(event)

    def setHorizontalScrollBarPolicy(self, policy):
        super().setHorizontalScrollBarPolicy(policy)
        overlay = getattr(self, '_scrollbar_overlay', None)
        if overlay is not None:
            overlay.schedule()

    def setVerticalScrollBarPolicy(self, policy):
        super().setVerticalScrollBarPolicy(policy)
        overlay = getattr(self, '_scrollbar_overlay', None)
        if overlay is not None:
            overlay.schedule()


class RevealScrollArea(RevealScrollAreaMixin, QScrollArea):
    pass


class RevealPlainTextEdit(RevealScrollAreaMixin, QPlainTextEdit):
    pass


class RevealListWidget(RevealScrollAreaMixin, QListWidget):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from codepulse.desktop.theme.desktop_ui import enable_item_view_hover

        enable_item_view_hover(self)


