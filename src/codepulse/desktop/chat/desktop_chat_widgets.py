"""对话区的富文本浏览器、操作按钮、图片缩略图与气泡卡片组件库。"""
from __future__ import annotations

from bisect import bisect_left
from datetime import datetime
import math
from pathlib import Path
import re
import time
import weakref

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QAbstractTextDocumentLayout,
    QColor,
    QCursor,
    QFont,
    QFontMetricsF,
    QImage,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
    QTextFormat,
    QTextLayout,
    QTextListFormat,
    QTextOption,
    QTransform,
)
from PySide6.QtWidgets import (
    QApplication,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextBrowser,
    QTextEdit,
    QWidget,
)
from shiboken6 import isValid

from codepulse.desktop.chat.desktop_chat_code import MAJOR_DIVIDER_PROP, PRIORITY_TIER_PROP, restore_prose_selection
from codepulse.desktop.chat.desktop_chat_navigator import _timestamp_moment
from codepulse.desktop.chat.desktop_stream_widgets import span_text
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_scrollbars import ContainWheelMixin
from codepulse.desktop.theme.svg_icon import render_svg, wrap_body
from codepulse.desktop.workspace.desktop_diff import DiffStatsLabel
from codepulse.desktop.workspace.desktop_tables import paint_tables, reflow_tables, table_clipboard
from codepulse.glass.editors import _SelectableEditor, show_text_context_popup

# 会真正改变**每条消息**长相的外观字段。其余字段（玻璃层不透明度、滚动条宽度）
# 只影响对话区这个容器，改动它们时不必遍历消息树逐条重排富文本。
MESSAGE_APPEARANCE_FIELDS = frozenset(
    {"theme", "wallpaper_effects_enabled", "chat_font_size", "chat_font_family", "stream_animation"}
)


def message_appearance_signature(preferences):
    """One comparison contract for eagerly and lazily refreshed message rows."""
    return (theme.current(), preferences.chat_font_size, preferences.chat_font_family,
            preferences.show_elapsed, getattr(preferences, 'stream_animation', True),
            theme.overlay_revision(), theme.animation_enabled())



def message_clock(created_at=None, heading=None, *, historical=False):
    """Keep original timestamps; missing history must not look newly sent.

    时间始终带日期（如 ``10月19日 11:05``），这样跨天阅读时不用回头找上下文。
    """
    if created_at is not None:
        moment = _timestamp_moment(created_at)
        if moment is None:
            return "--:--"
        return f"{moment.month}月{moment.day}日 {moment:%H:%M}"
    clock = re.search(r"\b(?:[01]\d|2[0-3]):[0-5]\d\b", heading or "")
    if clock:
        return clock.group()
    if historical:
        return "--:--"
    moment = datetime.now()
    return f"{moment.month}月{moment.day}日 {moment:%H:%M}"


def duration(seconds):
    return span_text(seconds)


def short_duration(seconds):
    """整轮耗时文案；口径与过程区里每段的小时数保持一致。"""
    return span_text(seconds)


# 少于这个行数的围栏块（比如 `javac xxx` 两行命令提示）不上框。


def open_workspace_link(widget, url):
    """Use the containing desktop's browser for web and local file links."""
    parent = widget
    while parent is not None:
        workspace = getattr(parent, 'file_workspace', None)
        if workspace is not None:
            workspace.open_url(url.toString() if isinstance(url, QUrl) else str(url))
            return
        parent = parent.parentWidget()
    target = url if isinstance(url, QUrl) else QUrl(str(url))
    if (target.scheme() or '').lower() not in {'http', 'https'}:
        return
    from PySide6.QtGui import QDesktopServices
    QDesktopServices.openUrl(target)


def _pill_fill_path(box: QRectF, radius: float, *, open_left: bool, open_right: bool) -> QPainterPath:
    """Build a rounded pill fill path with square corners on open wrap edges."""
    l, t, r_, b = box.left(), box.top(), box.right(), box.bottom()
    rad = max(0.0, min(radius, box.width() / 2.0, box.height() / 2.0))
    d = rad * 2.0
    path = QPainterPath()
    if not open_left and rad > 0:
        path.moveTo(l, t + rad)
        path.arcTo(l, t, d, d, 180.0, -90.0)
    else:
        path.moveTo(l, t)
    if not open_right and rad > 0:
        path.lineTo(r_ - rad, t)
        path.arcTo(r_ - d, t, d, d, 90.0, -90.0)
        path.lineTo(r_, b - rad)
        path.arcTo(r_ - d, b - d, d, d, 0.0, -90.0)
    else:
        path.lineTo(r_, t)
        path.lineTo(r_, b)
    if not open_left and rad > 0:
        path.lineTo(l + rad, b)
        path.arcTo(l, b - d, d, d, 270.0, -90.0)
    else:
        path.lineTo(l, b)
    path.closeSubpath()
    return path


def _pill_stroke_path(box: QRectF, radius: float, *, open_left: bool, open_right: bool) -> QPainterPath:
    """Build a continuous border path leaving line-wrap split edges unclosed."""
    l, t, r_, b = box.left(), box.top(), box.right(), box.bottom()
    rad = max(0.0, min(radius, box.width() / 2.0, box.height() / 2.0))
    d = rad * 2.0
    path = QPainterPath()
    if open_left and open_right:
        path.moveTo(l, t)
        path.lineTo(r_, t)
        path.moveTo(l, b)
        path.lineTo(r_, b)
    elif open_right:
        path.moveTo(r_, t)
        if rad > 0:
            path.lineTo(l + rad, t)
            path.arcTo(l, t, d, d, 90.0, 90.0)
            path.lineTo(l, b - rad)
            path.arcTo(l, b - d, d, d, 180.0, 90.0)
        else:
            path.lineTo(l, t)
            path.lineTo(l, b)
        path.lineTo(r_, b)
    else:
        path.moveTo(l, t)
        if rad > 0:
            path.lineTo(r_ - rad, t)
            path.arcTo(r_ - d, t, d, d, 90.0, -90.0)
            path.lineTo(r_, b - rad)
            path.arcTo(r_ - d, b - d, d, d, 0.0, -90.0)
        else:
            path.lineTo(r_, t)
            path.lineTo(r_, b)
        path.lineTo(l, b)
    return path


def _paint_inline_pill_slice(painter: QPainter, rect: QRectF, radius: float, *,
                             fill, border, open_left: bool = False,
                             open_right: bool = False) -> None:
    """Paint one inline code pill segment, keeping wrapped split edges open."""
    if not open_left and not open_right:
        theme.paint_surface(painter, rect, radius, fill=fill, border=border)
        return
    frame = QRectF(rect)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    if border is None:
        # Match paint_surface's inward pixel snapping so wrapped and unwrapped
        # slices share identical heights and preserve inter-line gaps.
        fill_box, _ = theme._snapped_surface_rect(painter, frame)
        # A line break has no closing border. Cover the last fractional
        # pixel at the cut while preserving the vertical inter-line gap.
        bounds = theme.inside_stroke_rect(painter, frame, 0.0)
        if open_left:
            fill_box.setLeft(bounds.left())
        if open_right:
            fill_box.setRight(bounds.right())
    else:
        fill_box = theme.inside_stroke_rect(painter, frame, 0.0)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(theme.paint_color(fill))
    painter.drawPath(_pill_fill_path(fill_box, radius, open_left=open_left, open_right=open_right))
    if border is not None:
        line_box = theme.inside_stroke_rect(painter, frame, 1.0)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(border if isinstance(border, QPen) else theme.outline_pen(theme.paint_color(border)))
        painter.drawPath(_pill_stroke_path(
            line_box, max(0.0, radius - 0.5), open_left=open_left, open_right=open_right
        ))
    painter.restore()


def _blit_device_pixmap(
    painter: QPainter,
    pixmap: QPixmap,
    phys_x0: int = 0,
    phys_y0: int = 0,
) -> None:
    """Blit a DPR-matched offscreen pixmap onto exact integer device pixels.

    On fractional DPRs (1.25x/1.5x/1.75x) with a non-integer device translation
    (e.g. an odd logical scroll offset at 150% DPI), Qt 6's QRasterPaintEngine
    switches rounding mid-pixmap in ``drawPixmap``, shifting one half by 1px and
    causing text lines to jump or slice when toggling between cached and layer
    painting. Toggling the pixmap's DPR metadata to 1.0 (zero-copy when unique)
    and drawing at a 1:1 integer device offset removes the midpoint seam.
    """
    ratio = pixmap.devicePixelRatioF() or 1.0
    dt = painter.deviceTransform()
    if (dt.isRotating() or dt.m11() <= 0.0 or dt.m22() <= 0.0
            or abs(dt.m11() - ratio) > 1e-4 or abs(dt.m22() - ratio) > 1e-4):
        painter.drawPixmap(QPointF(phys_x0 / ratio, phys_y0 / ratio), pixmap)
        return
    sx, sy = float(dt.m11()), float(dt.m22())
    base_x = math.floor(dt.dx() + 0.5)
    base_y = math.floor(dt.dy() + 0.5)
    if (ratio == float(int(ratio))
            and abs(dt.dx() - base_x) < 1e-6 and abs(dt.dy() - base_y) < 1e-6):
        painter.drawPixmap(QPointF(phys_x0 / ratio, phys_y0 / ratio), pixmap)
        return
    painter.save()
    try:
        painter.setTransform(
            QTransform.fromTranslate(
                (base_x + phys_x0 - dt.dx()) / sx,
                (base_y + phys_y0 - dt.dy()) / sy,
            ),
            True,
        )
        painter.scale(1.0 / sx, 1.0 / sy)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        pixmap.setDevicePixelRatio(1.0)
        try:
            painter.drawPixmap(0, 0, pixmap)
        finally:
            pixmap.setDevicePixelRatio(ratio)
    finally:
        painter.restore()


_CACHED_BROWSER_REFS: list[weakref.ref] = []
_MAX_CACHED_BROWSERS = 36
_LAST_SCROLL_BROWSER = None


class ChatTextBrowser(ContainWheelMixin, _SelectableEditor, QTextBrowser):
    """聊天正文编辑器；代码块的圆角卡片画在文字**下面**。"""

    resized = Signal()
    _code_cards = ()
    _inline_codes = ()
    _prefix_layer = None
    _prefix_revision = None
    # 悬停中的那条链接：(begin, finish, 字色, 字体)；None = 指针没压在链接上。
    # 下划线是画出来的，不进文档格式（见 `_paint_link_underline`）。
    _hover_link = None
    _hover_link_rects = ()
    _hover_link_revision = -1
    # 整段选中时补画列表项目符号要用的底色：Qt 在 marker 矩形里刷了选区底，
    # 补画前得先盖回去。助手正文压在画布上、用户正文压在气泡上，两处不同色，
    # 由 `ChatMessage` 按角色指定。
    marker_backdrop = "canvas"
    # 右键菜单开关：用户消息把它关掉（复制/编辑在页脚常驻），助手正文保留
    # 复制/全选/链接这些纯文本操作。
    suppress_context_menu = False
    # 嵌套在无自身滚动条的外层 QScrollArea（如 ChatTranscript）里时，左键拖选越过
    # 外层视口上下缘后按固定节拍滚动外层容器并延伸选区（像素/拍）。
    _DRAG_AUTOSCROLL_INTERVAL_MS = 16
    _DRAG_AUTOSCROLL_MIN_STEP = 3
    _DRAG_AUTOSCROLL_MAX_STEP = 48
    _DRAG_AUTOSCROLL_DISTANCE_SCALE = 0.25
    _DRAG_AUTOSCROLL_EDGE_CLEARANCE = 28

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Conversation output is read-only. Neither Qt's focus caret nor a
        # second, manually painted caret belongs in the streamed answer.
        self.setCursorWidth(0)
        # 这一下按下之后出来的选区是人有意拖/双击/三击/Shift扩选的吗（点链接默认不是）。
        self._selection_is_intentional = False
        self._shift_selecting = False
        self._shift_handled_anchor = False
        self._last_double_click_at = 0.0
        self._last_reflow_width = None
        self._owner_message_ref = None
        self._cards_sig_cache = None
        self._drag_anchor = None
        self._drag_initial_span = None
        self._drag_vp_point = None
        self._drag_area_ref = None
        self._drag_via_viewport = False
        self._applying_drag_scroll = False
        self._drag_timer_obj: QTimer | None = None
        self.anchorClicked.connect(lambda url: open_workspace_link(self, url))

    @property
    def _drag_timer(self) -> QTimer:
        timer = self._drag_timer_obj
        if timer is None:
            timer = QTimer(self)
            timer.setInterval(self._DRAG_AUTOSCROLL_INTERVAL_MS)
            timer.timeout.connect(self._on_drag_autoscroll_tick)
            self._drag_timer_obj = timer
        return timer

    def _drag_timer_active(self) -> bool:
        return bool(self._drag_timer_obj is not None and self._drag_timer_obj.isActive())

    def _drag_scroll_area(self):
        """Return the enclosing QScrollArea when this browser does not scroll itself."""
        own_bar = self.verticalScrollBar()
        if (self.verticalScrollBarPolicy() != Qt.ScrollBarPolicy.ScrollBarAlwaysOff
                and own_bar is not None
                and own_bar.maximum() > own_bar.minimum()):
            return None
        parent = self.parentWidget()
        while parent is not None:
            if isinstance(parent, QScrollArea):
                area_bar = parent.verticalScrollBar()
                if area_bar is not None and area_bar.maximum() > area_bar.minimum():
                    return parent
            parent = parent.parentWidget()
        return None

    def _active_drag_area(self):
        ref = self._drag_area_ref
        if ref is not None:
            area = ref()
            if area is not None and isValid(area) and area.isAncestorOf(self):
                bar = area.verticalScrollBar()
                if bar is not None and bar.maximum() > bar.minimum():
                    return area
        area = self._drag_scroll_area()
        self._drag_area_ref = weakref.ref(area) if area is not None else None
        return area

    @staticmethod
    def _set_area_drag_scrolling(area, active: bool) -> None:
        if area is not None and isValid(area) and hasattr(area, "_drag_scrolling"):
            area._drag_scrolling = bool(active)

    def _map_to_area_viewport(self, area: QScrollArea, local_point: QPoint) -> QPoint:
        area_vp = area.viewport()
        browser_vp = self.viewport()
        if area_vp.isAncestorOf(browser_vp):
            return browser_vp.mapTo(area_vp, local_point)
        return area_vp.mapFromGlobal(browser_vp.mapToGlobal(local_point))

    def _map_from_area_viewport(self, area: QScrollArea, vp_point: QPoint) -> QPoint:
        area_vp = area.viewport()
        browser_vp = self.viewport()
        if area_vp.isAncestorOf(browser_vp):
            return browser_vp.mapFrom(area_vp, vp_point)
        return browser_vp.mapFromGlobal(area_vp.mapToGlobal(vp_point))

    @staticmethod
    def _is_edge_message(messages, owner, *, first: bool) -> bool:
        seq = messages if first else reversed(messages)
        for msg in seq:
            if isValid(msg) and not msg.isHidden():
                return msg is owner
        return False

    def _drag_scroll_room(self, area: QScrollArea, *, above: bool) -> int:
        """How many pixels `area` may scroll to reveal more of this browser."""
        bar = area.verticalScrollBar()
        if bar is None:
            return 0
        vp_h = area.viewport().height()
        if vp_h <= 0:
            return 0
        clearance = min(self._DRAG_AUTOSCROLL_EDGE_CLEARANCE, max(0, vp_h // 6))
        messages = getattr(area, "messages", None)
        owner = self._owner_message() if messages else None
        if above:
            available = bar.value() - bar.minimum()
            if available <= 0:
                return 0
            if (owner is not None and owner._body is self
                    and self._is_edge_message(messages, owner, first=True)
                    and (owner.activity is None or owner.activity.isHidden())):
                return available
            top_in_vp = self._map_to_area_viewport(area, QPoint(0, 0)).y()
            return max(0, min(available, clearance - top_in_vp))
        available = bar.maximum() - bar.value()
        if available <= 0:
            return 0
        if (owner is not None and owner._body is self
                and self._is_edge_message(messages, owner, first=False)):
            has_lower_card = (
                (owner.artifacts is not None and not owner.artifacts.isHidden())
                or (owner.summary_card is not None and not owner.summary_card.isHidden())
                or (getattr(owner, "failure_card", None) is not None and not owner.failure_card.isHidden())
                or (owner.clarification_prompt is not None and not owner.clarification_prompt.isHidden())
            )
            if not has_lower_card:
                return available
        bottom_in_vp = self._map_to_area_viewport(area, QPoint(0, self.viewport().height())).y()
        return max(0, min(available, bottom_in_vp - (vp_h - clearance)))

    def _begin_drag_selection(self, *, is_span: bool) -> None:
        cursor = self.textCursor()
        self._drag_anchor = cursor.anchor()
        if is_span and cursor.hasSelection():
            self._drag_initial_span = (cursor.selectionStart(), cursor.selectionEnd())
        else:
            self._drag_initial_span = None

    def _set_drag_selection_to(self, target_pos: int) -> None:
        doc = self.document()
        max_pos = max(0, doc.characterCount() - 1)
        pos = max(0, min(int(target_pos), max_pos))
        span = self._drag_initial_span
        if span is not None:
            sel_start = max(0, min(span[0], max_pos))
            sel_end = max(0, min(span[1], max_pos))
            if pos >= sel_start:
                anchor, end = sel_start, max(pos, sel_end)
            else:
                anchor, end = sel_end, pos
        else:
            if self._drag_anchor is None:
                return
            anchor = max(0, min(self._drag_anchor, max_pos))
            end = pos
        cursor = self.textCursor()
        if cursor.anchor() == anchor and cursor.position() == end:
            return
        cursor.setPosition(anchor)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        self.setTextCursor(cursor)

    def _apply_drag_edge_selection(self, area: QScrollArea, vp_point: QPoint, *, above: bool) -> None:
        area_vp = area.viewport()
        browser_vp = self.viewport()
        if area_vp.height() <= 0 or browser_vp.width() <= 0 or browser_vp.height() <= 0:
            return
        bar = area.verticalScrollBar()
        if above:
            top_in_vp = self._map_to_area_viewport(area, QPoint(0, 0)).y()
            if top_in_vp >= 0 or (bar is not None and bar.value() <= bar.minimum() and top_in_vp >= -4):
                self._set_drag_selection_to(0)
                return
            edge_local = self._map_from_area_viewport(area, QPoint(vp_point.x(), 0))
        else:
            bottom_in_vp = self._map_to_area_viewport(area, QPoint(0, browser_vp.height())).y()
            if (bottom_in_vp <= area_vp.height()
                    or (bar is not None and bar.value() >= bar.maximum()
                        and bottom_in_vp <= area_vp.height() + 4)):
                self._set_drag_selection_to(max(0, self.document().characterCount() - 1))
                return
            edge_local = self._map_from_area_viewport(area, QPoint(vp_point.x(), area_vp.height() - 1))
        x = max(0, min(edge_local.x(), browser_vp.width() - 1))
        y = max(0, min(edge_local.y(), browser_vp.height() - 1))
        self._set_drag_selection_to(self.cursorForPosition(QPoint(x, y)).position())

    def _step_drag_autoscroll(self) -> bool:
        area = self._active_drag_area()
        vp_point = self._drag_vp_point
        if area is None or vp_point is None or self._drag_anchor is None:
            return False
        vp_h = area.viewport().height()
        if vp_h <= 0:
            return False
        above = vp_point.y() < 0
        below = vp_point.y() >= vp_h
        if not above and not below:
            return False
        distance = (-vp_point.y()) if above else (vp_point.y() - (vp_h - 1))
        step = max(
            self._DRAG_AUTOSCROLL_MIN_STEP,
            min(
                self._DRAG_AUTOSCROLL_MAX_STEP,
                round(self._DRAG_AUTOSCROLL_MIN_STEP + distance * self._DRAG_AUTOSCROLL_DISTANCE_SCALE),
            ),
        )
        room = self._drag_scroll_room(area, above=above)
        bar = area.verticalScrollBar()
        moved = False
        if bar is not None and room > 0:
            delta = min(step, room)
            value = bar.value()
            target = max(bar.minimum(), value - delta) if above else min(bar.maximum(), value + delta)
            if target != value:
                wheel = getattr(area, "_wheel_scroll", None)
                if wheel is not None and hasattr(wheel, "stop"):
                    wheel.stop()
                self._set_area_drag_scrolling(area, True)
                prev_scroll_up = getattr(area, "_user_scroll_up", False)
                if above:
                    if hasattr(area, "follow_bottom"):
                        area.follow_bottom = False
                    scroll_timer = getattr(area, "_scroll_timer", None)
                    if scroll_timer is not None:
                        scroll_timer.stop()
                    if hasattr(area, "_user_scroll_up"):
                        area._user_scroll_up = True
                self._applying_drag_scroll = True
                try:
                    bar.setValue(target)
                finally:
                    self._applying_drag_scroll = False
                    if above and hasattr(area, "_user_scroll_up"):
                        area._user_scroll_up = prev_scroll_up
                moved = bar.value() != value
        self._apply_drag_edge_selection(area, vp_point, above=above)
        return moved

    def _on_drag_autoscroll_tick(self) -> None:
        if not self.isVisible() or self._drag_anchor is None:
            self._end_drag_autoscroll()
            return
        if not self._step_drag_autoscroll():
            self._stop_drag_timer()

    def _stop_drag_timer(self) -> None:
        if self._drag_timer_active():
            assert self._drag_timer_obj is not None
            self._drag_timer_obj.stop()
        ref = self._drag_area_ref
        if ref is not None:
            self._set_area_drag_scrolling(ref(), False)

    def _end_drag_autoscroll(self) -> None:
        self._stop_drag_timer()
        self._drag_anchor = None
        self._drag_initial_span = None
        self._drag_vp_point = None
        self._drag_area_ref = None
        self._drag_via_viewport = False

    def viewportEvent(self, event):
        if event.type() == QEvent.Type.MouseMove:
            vp = self.viewport()
            mapped = vp.mapFromGlobal(event.globalPosition().toPoint())
            local = event.position().toPoint()
            self._drag_via_viewport = (
                abs(mapped.x() - local.x()) <= 1
                and abs(mapped.y() - local.y()) <= 1
            )
        return super().viewportEvent(event)

    def focusOutEvent(self, event):
        self._end_drag_autoscroll()
        super().focusOutEvent(event)

    def hideEvent(self, event):
        self._end_drag_autoscroll()
        super().hideEvent(event)

    def changeEvent(self, event):
        if event.type() == QEvent.Type.ParentChange:
            self._end_drag_autoscroll()
        super().changeEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._end_drag_autoscroll()
        if event.button() == Qt.MouseButton.LeftButton and self._shift_selecting:
            self._shift_selecting = False
            if self._shift_handled_anchor:
                self._shift_handled_anchor = False
                self._shift_drag_anchor = None
                event.accept()
                return
            QTextEdit.mouseReleaseEvent(self, event)
            return
        super().mouseReleaseEvent(event)
        # 点链接时 Qt 会把「当前锚点」整段选中，再给这一圈画点线框（给键盘链接
        # 导航用的焦点提示）。正文是只读流：那层选区本来就看不见，框却一直留在
        # 那里，看着像按钮按下去没弹起来。单击就把光标收到链接右侧；拖选、双击、
        # 三击与 Shift 扩选出来的选区是人要的，原样留着。
        if event.button() == Qt.MouseButton.LeftButton and not self._selection_is_intentional:
            self.drop_anchor_focus_ring()

    def loadResource(self, resource_type, url):
        """Never auto-fetch remote or UNC/SMB resources referenced inside Markdown."""
        return None

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._end_drag_autoscroll()
        # 每一轮按下的默认预期是"这一下只是点链接"，拖动/双击/三击/Shift扩选保留选区。
        interval = max(0.25, QApplication.doubleClickInterval() / 1000.0)
        is_triple_click = (
            event.button() == Qt.MouseButton.LeftButton
            and (time.monotonic() - self._last_double_click_at) <= interval
        )
        is_shift_extend = (
            event.button() == Qt.MouseButton.LeftButton
            and bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        )
        pressed_inside_existing_selection = False
        if (event.button() == Qt.MouseButton.LeftButton
                and not is_shift_extend and not is_triple_click):
            prev_cursor = self.textCursor()
            if prev_cursor.hasSelection():
                hit = self.cursorForPosition(event.position().toPoint()).position()
                if prev_cursor.selectionStart() <= hit <= prev_cursor.selectionEnd():
                    pressed_inside_existing_selection = True
        self._shift_selecting = is_shift_extend
        self._shift_handled_anchor = False
        self._shift_drag_anchor = None
        self._selection_is_intentional = is_triple_click or is_shift_extend
        if is_shift_extend:
            point = event.position().toPoint()
            if self.anchorAt(point):
                self._shift_handled_anchor = True
                self.setFocus(Qt.FocusReason.MouseFocusReason)
                cursor = self.textCursor()
                self._shift_drag_anchor = cursor.anchor()
                cursor.setPosition(
                    self.cursorForPosition(point).position(),
                    QTextCursor.MoveMode.KeepAnchor,
                )
                self.setTextCursor(cursor)
                self._begin_drag_selection(is_span=False)
                event.accept()
                return
            QTextEdit.mousePressEvent(self, event)
            self._begin_drag_selection(is_span=False)
            return
        super().mousePressEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            if pressed_inside_existing_selection and self.textCursor().hasSelection():
                return
            self._begin_drag_selection(is_span=is_triple_click)

    def mouseMoveEvent(self, event):
        via_viewport = self._drag_via_viewport
        self._drag_via_viewport = False
        if event.buttons() & Qt.MouseButton.LeftButton:
            if self._applying_drag_scroll or (self._drag_timer_active() and not via_viewport):
                event.accept()
                return
            self._selection_is_intentional = True
            if self._drag_anchor is not None:
                area = self._active_drag_area()
                if area is not None:
                    local_pt = event.position().toPoint()
                    vp_point = self._map_to_area_viewport(area, local_pt)
                    vp_h = area.viewport().height()
                    if vp_h > 0 and (vp_point.y() < 0 or vp_point.y() >= vp_h):
                        self._drag_vp_point = vp_point
                        self._set_hover_link(None)
                        if self._drag_timer_active():
                            self._apply_drag_edge_selection(area, vp_point, above=vp_point.y() < 0)
                        elif self._step_drag_autoscroll():
                            self._drag_timer.start()
                        event.accept()
                        return
                    self._stop_drag_timer()
            if getattr(self, "_shift_handled_anchor", False) and self._shift_drag_anchor is not None:
                cursor = self.textCursor()
                cursor.setPosition(self._shift_drag_anchor)
                cursor.setPosition(
                    self.cursorForPosition(event.position().toPoint()).position(),
                    QTextCursor.MoveMode.KeepAnchor,
                )
                self.setTextCursor(cursor)
                self._set_hover_link(None)
                event.accept()
                return
            super().mouseMoveEvent(event)
            self._set_hover_link(None)
            return
        if self._drag_timer_active():
            self._end_drag_autoscroll()
        super().mouseMoveEvent(event)
        self._sync_hover_link(event.position().toPoint())

    def leaveEvent(self, event):
        # 指针离开正文：那条线不能留在屏上。
        self._set_hover_link(None)
        super().leaveEvent(event)

    @staticmethod
    def _cursor_at(document, position):
        cursor = QTextCursor(document)
        cursor.setPosition(position)
        return cursor

    def _link_span_at(self, position):
        """`position` 所在那条链接的范围、字色与字体；不在链接里返回 None。

        一条链接会被强调、行内芯片切成好几段 fragment，但视觉上是一条，下划线
        要一口气画到底——这里把同一 href 且首尾相接的片段并回一整段。
        """
        block = self.document().findBlock(position)
        if not block.isValid():
            return None
        runs = []
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid() and fragment.length():
                start = fragment.position()
                stop = start + fragment.length()
                fmt = fragment.charFormat()
                if not fmt.isAnchor():
                    runs.append(None)
                elif (runs and runs[-1] is not None and runs[-1][1] == start
                        and runs[-1][2].anchorHref() == fmt.anchorHref()):
                    runs[-1] = (runs[-1][0], stop, runs[-1][2])
                else:
                    runs.append((start, stop, fmt))
            iterator += 1
        for run in runs:
            if run is not None and run[0] <= position < run[1]:
                color = run[2].foreground().color()
                return (run[0], run[1], color, run[2].font())
        return None

    def _link_line_rects(self, span):
        """链接逐行的 (左, 右, 基线 y)，都是视口坐标。

        横坐标走 `QTextLine.cursorToX`：它按"行内位置"算，折行处不会像光标矩形
        那样把边界解释到下一行去。竖坐标从同一行内某个**严格落在行中**的字位取
        光标矩形——折行边界上的字位会被 Qt 判给上一行。
        """
        begin, finish = span[0], span[1]
        document = self.document()
        rects = []
        block = document.findBlock(begin)
        while block.isValid() and block.position() < finish:
            text_layout = block.layout()
            base = block.position()
            for index in range(text_layout.lineCount()):
                line = text_layout.lineAt(index)
                first = max(begin - base, line.textStart())
                last = min(finish - base, line.textStart() + line.textLength())
                if last <= first:
                    continue
                inside = line.textStart() + min(1, max(0, line.textLength() - 1))
                anchor = self.cursorRect(self._cursor_at(document, base + inside))
                origin = line.cursorToX(inside)[0]
                left = anchor.x() + line.cursorToX(first)[0] - origin
                right = anchor.x() + line.cursorToX(last)[0] - origin
                if last > first:
                    tail_cursor = self._cursor_at(document, base + last)
                    tail_fmt = tail_cursor.charFormat()
                    if (tail_fmt.fontLetterSpacingType() == QFont.SpacingType.AbsoluteSpacing
                            and tail_fmt.fontLetterSpacing() > 0):
                        right -= tail_fmt.fontLetterSpacing()
                if right <= left:
                    continue
                rects.append((left, right, anchor.y() + line.ascent()))
            block = block.next()
        return rects

    def _hover_link_area(self):
        """那条线可能覆盖的区域，用来只重画这一小条。"""
        area = QRect()
        for left, right, baseline in self._hover_link_rects:
            band = QRectF(left - 1, baseline - 2, right - left + 2, 14).toAlignedRect()
            area = band if area.isNull() else area.united(band)
        return area

    def _set_hover_link(self, span):
        if self._hover_link is not None and span is not None:
            if self._hover_link[:2] == span[:2]:
                return
        elif self._hover_link is None and span is None:
            return
        dirty = self._hover_link_area()
        self._hover_link = span
        self._hover_link_rects = self._link_line_rects(span) if span else ()
        self._hover_link_revision = self.document().revision()
        dirty = dirty.united(self._hover_link_area())
        if not dirty.isNull():
            self.viewport().update(dirty)

    def _sync_hover_link(self, point):
        span = None
        if self.anchorAt(point):
            position = self.cursorForPosition(point).position()
            span = self._link_span_at(position)
            if span is None and position > 0:
                # 指针压在最末一个字的右半边时，光标落在链接**之后**那一格。
                span = self._link_span_at(position - 1)
        self._set_hover_link(span)

    def sync_hover_from_cursor(self):
        """Re-sync hovered link underline and cursor when parent transcript scrolls."""
        if self._hover_link is None:
            return
        vp = self.viewport()
        local = vp.mapFromGlobal(QCursor.pos())
        if vp.rect().contains(local):
            self._sync_hover_link(local)
            if self._hover_link is None:
                vp.setCursor(Qt.CursorShape.IBeamCursor)
        else:
            self._set_hover_link(None)
            vp.setCursor(Qt.CursorShape.IBeamCursor)

    def _paint_link_underline(self, *, painter=None):
        """指针底下那条链接的一道线：常显的下划线会被满屏路径连成横线。"""
        if self._hover_link is None:
            return
        revision = self.document().revision()
        wrap_sig = (self.document().textWidth(), self.font().key())
        if (revision != self._hover_link_revision
                or getattr(self, "_hover_link_wrap_sig", None) != wrap_sig):
            # 流式追加、改字号、改折行宽度、重排都会让字符位置与行几何一起失效：
            # 按旧起点重新认一次这段文字还是不是链接，再重算几何。
            span = self._link_span_at(self._hover_link[0])
            self._hover_link = span
            self._hover_link_rects = self._link_line_rects(span) if span else ()
            self._hover_link_revision = revision
            self._hover_link_wrap_sig = wrap_sig
        if not self._hover_link_rects:
            return
        metrics = QFontMetricsF(self._hover_link[3])
        ratio = self.viewport().devicePixelRatioF() or 1.0
        link_color = self._hover_link[2]
        cursor = self.textCursor()
        if cursor.hasSelection() and cursor.selectionStart() < self._hover_link[1] and cursor.selectionEnd() > self._hover_link[0]:
            link_color = theme.token_color('text_selection_ink')
        pen = QPen(link_color)
        pen.setCosmetic(True)
        pen.setWidthF(max(1.0, metrics.lineWidth()))
        pen.setCapStyle(Qt.PenCapStyle.FlatCap)
        owns_painter = painter is None
        if owns_painter:
            painter = QPainter(self.viewport())
        else:
            painter.save()
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            painter.setPen(pen)
            offset = metrics.underlinePos()
            for left, right, baseline in self._hover_link_rects:
                # 落在整设备像素的中间才是一条实线，否则抗锯齿会糊成两行浅灰。
                y = (round((baseline + offset) * ratio) + 0.5) / ratio
                painter.drawLine(QPointF(left, y), QPointF(right, y))
        finally:
            if owns_painter:
                painter.end()
            else:
                painter.restore()

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._end_drag_autoscroll()
            self._selection_is_intentional = True
            self._last_double_click_at = time.monotonic()
        super().mouseDoubleClickEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            self._begin_drag_selection(is_span=True)

    def anchor_stop(self, position):
        """`position` 落在某个锚点里时返回它右侧边界，否则 None。"""
        span = self._link_span_at(position)
        return span[1] if span is not None else None

    def drop_anchor_focus_ring(self):
        """把落在链接上的光标（和那层看不见的选中）收掉，焦点框就不会画出来。"""
        cursor = self.textCursor()
        position = cursor.selectionEnd() if cursor.hasSelection() else cursor.position()
        # 两个锚点紧挨着时右侧边界仍算在下一个锚点里，继续往右挪。
        for _ in range(4):
            stop = self.anchor_stop(position)
            if stop is None:
                break
            position = stop
        if position == cursor.position() and not cursor.hasSelection():
            return
        cursor.setPosition(position)
        self.setTextCursor(cursor)
        # 那一圈是随"当前锚点"画的：光标挪走之后要主动重画，否则旧像素还留在屏上。
        self.viewport().update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        width = (
            self.lineWrapColumnOrWidth()
            if (self.lineWrapMode() == QTextBrowser.LineWrapMode.FixedPixelWidth
                and self.lineWrapColumnOrWidth() > 0)
            else self.viewport().width()
        )
        if width != self._last_reflow_width:
            self._last_reflow_width = width
            reflow_tables(self.document(), width, self.font())
        if self._hover_link is not None:
            self._hover_link_rects = self._link_line_rects(self._hover_link)
            self._hover_link_revision = self.document().revision()
            self._hover_link_wrap_sig = (self.document().textWidth(), self.font().key())
        self.resized.emit()

    def scrollContentsBy(self, dx, dy):
        super().scrollContentsBy(dx, dy)
        # 隐藏横向滚动条时若 Qt 因舍入溢出在点击瞬间微滚数像素，整块重绘避免视口位块撕裂。
        if dx and self.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff:
            self.viewport().update()
        # 行几何是视口坐标，且滚动后指针底下可能已经换了别的链接或离开链接。
        if self.viewport().underMouse():
            self._sync_hover_link(self.viewport().mapFromGlobal(QCursor.pos()))
        if self._hover_link is not None:
            self._hover_link_rects = self._link_line_rects(self._hover_link)
            self._hover_link_revision = self.document().revision()
            self._hover_link_wrap_sig = (self.document().textWidth(), self.font().key())

    def createMimeDataFromSelection(self):
        mime = super().createMimeDataFromSelection()
        cursor = self.textCursor()
        start, end = cursor.selectionStart(), cursor.selectionEnd()
        previous = self.document().findBlock(start)
        following = previous.next()
        # Selecting a list row from its left margin can include the preceding
        # paragraph terminator, although that terminator has no selected ink.
        # Drop only this boundary, never strip user whitespace or code lines.
        if (start < end and following.isValid()
                and following.textList() is not None
                and start == following.position() - 1 and end > following.position()):
            cursor.setPosition(end)
            cursor.setPosition(following.position(), QTextCursor.MoveMode.KeepAnchor)
        first = self.document().findBlock(cursor.selectionStart())
        if cursor.hasSelection() and first.textList() is not None:
            if (mime.text().startswith('\n')
                    and not cursor.selectedText().startswith(('\n', '\u2029'))):
                # Qt's fragment export can itself prepend an empty paragraph
                # to a list item, even when the cursor starts at its first glyph.
                rich = QTextDocument()
                target = QTextCursor(rich)
                target.insertFragment(cursor.selection())
                if not rich.firstBlock().text() and rich.firstBlock().next().textList() is not None:
                    target.setPosition(0)
                    target.deleteChar()
                # Export the normalized document, not selectedText(): the
                # latter exposes internal frame markers inside table selections.
                mime.setText(rich.toPlainText())
                mime.setHtml(rich.toHtml())
        if cursor.hasSelection():
            restore_prose_selection(cursor, mime)
        return mime

    def _owner_message(self):
        ref = getattr(self, "_owner_message_ref", None)
        if ref is not None:
            owner = ref()
            if owner is not None and isValid(owner):
                return owner
            self._owner_message_ref = None
        owner = self.parentWidget()
        from codepulse.desktop.chat.desktop_chat import ChatMessage
        while owner is not None and not isinstance(owner, ChatMessage):
            owner = owner.parentWidget()
        if owner is not None:
            self._owner_message_ref = weakref.ref(owner)
        return owner

    def _can_use_paint_cache(self, doc) -> bool:
        if getattr(self, "_disable_paint_cache", False):
            return False
        if self.textCursor().hasSelection() or self.extraSelections():
            return False
        if self.verticalScrollBar().maximum() > 0 or self.horizontalScrollBar().maximum() > 0:
            return False
        if doc.isEmpty():
            return False
        vp = self.viewport()
        w, h = vp.width(), vp.height()
        if w <= 0 or h <= 0 or w > 1600 or h > 4800 or (w * h) > 2_400_000:
            return False
        owner = self._owner_message()
        if owner is not None and getattr(owner, "_generating", False):
            return False
        return True

    def _paint_layers_onto(
        self,
        painter: QPainter,
        rect: QRect,
        *,
        draw_document: bool = False,
        clip_rect: QRectF | None = None,
        include_selections: bool = False,
        transparent_layer: bool = True,
    ) -> None:
        doc = self.document()
        table_cache = getattr(doc, '_codepulse_table_paint_geometry', None)
        may_have_tables = (table_cache is None or table_cache.frames is None
                           or bool(table_cache.frames))
        if may_have_tables or self._code_cards or self._inline_codes:
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if may_have_tables:
                paint_tables(self, painter, rect)
            if self._inline_codes:
                self._paint_inline_code_pills(painter, rect)
            if self._code_cards:
                clip = clip_rect if clip_rect is not None else QRectF(rect)
                first = bisect_left(self._code_cards, clip.top(), key=lambda r: r.bottom())
                fill = theme.token_color("code_bg")
                for index in range(first, len(self._code_cards)):
                    card_rect = self._code_cards[index]
                    if card_rect.top() > clip.bottom():
                        break
                    if card_rect.intersects(clip):
                        theme.paint_surface(painter, card_rect, 8, fill=fill, border="code_border")
            painter.restore()
        if draw_document:
            doc_clip = clip_rect if clip_rect is not None else QRectF(rect)
            offset_x = self.horizontalScrollBar().value()
            offset_y = self.verticalScrollBar().value()
            ctx = QAbstractTextDocumentLayout.PaintContext()
            ctx.palette = self.palette()
            ctx.clip = doc_clip.translated(offset_x, offset_y) if (offset_x or offset_y) else doc_clip
            if include_selections:
                selections = []
                for extra in self.extraSelections():
                    sel = QAbstractTextDocumentLayout.Selection()
                    sel.cursor = extra.cursor
                    sel.format = extra.format
                    selections.append(sel)
                cursor = self.textCursor()
                if cursor.hasSelection():
                    sel = QAbstractTextDocumentLayout.Selection()
                    sel.cursor = cursor
                    sel_fmt = QTextCharFormat()
                    sel_fmt.setBackground(ctx.palette.brush(QPalette.ColorRole.Highlight))
                    sel_fmt.setForeground(ctx.palette.brush(QPalette.ColorRole.HighlightedText))
                    sel.format = sel_fmt
                    selections.append(sel)
                if selections:
                    ctx.selections = selections
            painter.save()
            painter.setClipRect(doc_clip)
            if offset_x or offset_y:
                painter.translate(-offset_x, -offset_y)
            doc.documentLayout().draw(painter, ctx)
            painter.restore()
            if include_selections:
                # 列表项被选中时 Qt 连项目符号一起刷成选区底 + 白点，这里在同一透明层补回原样，
                # 保持与未选中缓存层完全一致的灰度抗锯齿与零像素位置偏差。
                self._paint_selected_list_markers(
                    rect,
                    painter=painter,
                    transparent_layer=transparent_layer,
                )
            self._paint_crisp_circle_markers(
                rect,
                painter=painter,
                include_selections=include_selections,
                transparent_layer=transparent_layer,
            )
            self._paint_block_accents(rect, painter=painter)

    def _paint_cache_key(self, doc, w: int, h: int, ratio: float) -> tuple:
        table_cache = getattr(doc, '_codepulse_table_paint_geometry', None)
        table_sig = (
            (len(table_cache.frames), id(table_cache))
            if table_cache is not None and table_cache.frames is not None
            else 0
        )
        font = self.font()
        font_sig = (font.family(), font.pixelSize(), font.pointSizeF(), font.weight())
        cards = self._code_cards
        inlines = self._inline_codes
        cards_cache = getattr(self, "_cards_sig_cache", None)
        if cards_cache is not None and cards_cache[0] is cards and cards_cache[1] is inlines:
            cards_sig, inlines_sig = cards_cache[2], cards_cache[3]
        else:
            cards_sig = tuple(
                (round(r.x(), 2), round(r.y(), 2), round(r.width(), 2), round(r.height(), 2))
                for r in cards
            ) if cards else ()
            inlines_sig = tuple(inlines) if inlines else ()
            self._cards_sig_cache = (cards, inlines, cards_sig, inlines_sig)
        return (
            w, h, ratio, doc.revision(), doc.textWidth(),
            self.lineWrapMode().value, self.lineWrapColumnOrWidth(),
            theme.current(), theme.overlay_revision(), font_sig,
            self.palette().color(self.palette().ColorRole.Text).rgba(),
            cards_sig,
            inlines_sig,
            table_sig,
        )

    def _cached_browser_pixmap(self, ratio: float | None = None) -> QPixmap | None:
        doc = self.document()
        if not self._can_use_paint_cache(doc):
            if getattr(self, "_disable_paint_cache", False) or doc.isEmpty():
                self._paint_cache = None
            return None
        vp = self.viewport()
        w, h = vp.width(), vp.height()
        ratio = ratio or vp.devicePixelRatioF() or 1.0
        key = self._paint_cache_key(doc, w, h, ratio)
        cached = getattr(self, "_paint_cache", None)
        if cached is not None and cached[0] == key:
            return cached[1]
        # 分栏拖动时宽度每帧都变。命中仍可复用（如短气泡），否则走
        # paintEvent 的局部绘制，避免为长回复反复生成整篇离屏位图。
        if getattr(doc, '_codepulse_live_resize', False):
            return None
        target_w = max(1, math.ceil(w * ratio))
        target_h = max(1, math.ceil(h * ratio))
        image = QPixmap(target_w, target_h)
        image.setDevicePixelRatio(ratio)
        image.fill(Qt.GlobalColor.transparent)
        full_rect = QRect(0, 0, w, h)
        with QPainter(image) as painter:
            self._paint_layers_onto(painter, full_rect, draw_document=True)
        # paint_tables 会在首绘时惰性挂上 _codepulse_table_paint_geometry，
        # 按绘制完成后的签名入缓存可避免第二帧再次无效重绘。
        self._paint_cache = (self._paint_cache_key(doc, w, h, ratio), image)
        if not getattr(self, "_in_paint_cache_lru", False):
            self._in_paint_cache_lru = True
            _CACHED_BROWSER_REFS.append(weakref.ref(self))
            if len(_CACHED_BROWSER_REFS) > _MAX_CACHED_BROWSERS:
                live = []
                for ref in _CACHED_BROWSER_REFS:
                    obj = ref()
                    if obj is None or not isValid(obj):
                        continue
                    if getattr(obj, "_paint_cache", None) is None:
                        obj._in_paint_cache_lru = False
                    else:
                        live.append(ref)
                while len(live) > _MAX_CACHED_BROWSERS:
                    oldest = live.pop(0)()
                    if oldest is not None and isValid(oldest):
                        oldest._paint_cache = None
                        oldest._in_paint_cache_lru = False
                _CACHED_BROWSER_REFS[:] = live
        return image

    def paintEvent(self, event):
        vp = self.viewport()
        dirty = event.rect().intersected(vp.rect())
        if dirty.isEmpty():
            return
        with QPainter(vp) as painter:
            # 重定向绘制时，目标缩放可能与视口不同。整页缓存与选区局部层
            # 必须按同一目标像素网格栅格化，否则奇数滚动偏移会让正文跳动。
            transform = painter.deviceTransform()
            ratio = vp.devicePixelRatioF() or 1.0
            if not transform.isRotating() and transform.m11() == transform.m22() > 0:
                ratio = transform.m11()
            painter.setClipRegion(event.region())
            cached = self._cached_browser_pixmap(ratio)
            if cached is None:
                self._paint_partial_layer(painter, dirty, ratio)
            else:
                _blit_device_pixmap(painter, cached)
                if self._hover_link is not None:
                    self._paint_link_underline(painter=painter)

    def _stable_region(self, dirty, ratio):
        """Reuse the previous viewport above a live tail or in a long, finished message."""
        if (dirty.width() != self.viewport().width() or dirty.height() < 96
                or dirty.width() * dirty.height() * ratio ** 2 > 3_000_000
                or self._hover_link is not None or self.textCursor().hasSelection()
                or self.extraSelections() or self.verticalScrollBar().value()
                or self.horizontalScrollBar().value() or getattr(self, '_disable_paint_cache', False)):
            return None
        owner = self._owner_message()
        if owner is None or owner._body is not self:
            return None
        doc = self.document()
        if getattr(doc, '_codepulse_live_resize', False):
            return None
        if owner._generating:
            stream = owner._markdown_stream
            if not stream or not stream.tail_position:
                return None
            tail = doc.findBlock(stream.tail_position)
            if not tail.isValid():
                return None
            boundary = stream.tail_position
            end = doc.documentLayout().blockBoundingRect(tail).top() - 4
        else:
            boundary = None
            end = self.viewport().height()
            if end <= dirty.height():
                return None
        if end <= dirty.top():
            return None
        key = (doc, boundary, ratio, dirty.width(), doc.textWidth(),
               self.font().key(), self.palette().cacheKey(), theme.current(), theme.overlay_revision(),
               self._code_cards, self._inline_codes)
        return key, math.floor(end * ratio)

    def _paint_partial_layer(self, vp_painter: QPainter, dirty: QRect, ratio: float) -> None:
        # 无论是否选中都统一先画到按设备像素对齐的透明离屏 QPixmap 再合成到视口：
        # 避免 Windows DirectWrite 在不透明视口上切换 ClearType RGB 亚像素渲染，
        # 让未选中行在产生/撤销选区时零字形抖动、零彩边变化。
        phys_x0 = math.floor(dirty.left() * ratio)
        phys_y0 = math.floor(dirty.top() * ratio)
        phys_x1 = math.ceil((dirty.right() + 1) * ratio)
        phys_y1 = math.ceil((dirty.bottom() + 1) * ratio)
        layer = QPixmap(max(1, phys_x1 - phys_x0), max(1, phys_y1 - phys_y0))
        layer.fill(Qt.GlobalColor.transparent)
        prefix = self._stable_region(dirty, ratio)
        previous, self._prefix_layer = self._prefix_layer, None
        revision = self.document().revision()
        strips = [(phys_y0, phys_y1)]
        if (prefix and previous and self._prefix_revision == revision and previous[0] == prefix[0]):
            _, old_y, old_end, old = previous
            top = max(phys_y0, old_y)
            bottom = min(phys_y1, old_end, prefix[1])
            if top < bottom:
                # Copy in integer device coordinates, including on odd logical
                # scroll offsets at fractional DPR. Never resample text.
                with QPainter(layer) as painter:
                    painter.setClipRect(QRect(0, top - phys_y0, layer.width(), bottom - top))
                    painter.drawPixmap(0, old_y - phys_y0, old)
                strips = [(phys_y0, top), (bottom, phys_y1)]
        layer.setDevicePixelRatio(ratio)
        origin = QPointF(phys_x0 / ratio, phys_y0 / ratio)
        with QPainter(layer) as painter:
            painter.translate(-origin)
            for start, stop in strips:
                if start >= stop:
                    continue
                clip_rect = QRectF(origin.x(), start / ratio, layer.width() / ratio, (stop - start) / ratio)
                painter.save()
                painter.setClipRect(clip_rect)
                self._paint_layers_onto(painter, clip_rect.toAlignedRect(), draw_document=True,
                                        clip_rect=clip_rect, include_selections=True)
                painter.restore()
            # 下划线画在文字之上、只在指针压着的那条链接下面。
            self._paint_link_underline(painter=painter)
        _blit_device_pixmap(vp_painter, layer, phys_x0, phys_y0)
        if prefix:
            # Keep at most one extra viewport in memory across the transcript.
            global _LAST_SCROLL_BROWSER
            last = _LAST_SCROLL_BROWSER() if _LAST_SCROLL_BROWSER else None
            if last is not self:
                if last is not None and isValid(last):
                    last._prefix_layer = None
                _LAST_SCROLL_BROWSER = weakref.ref(self)
            layer.setDevicePixelRatio(1.0)
            self._prefix_layer = (prefix[0], phys_y0, min(phys_y1, prefix[1]), layer)
            self._prefix_revision = revision

    def _first_block_near(self, clip_top: float, doc_layout, offset_y: int):
        """从裁切带上沿定位起始块，并在表格或带底边距的块之前多回退一步。"""
        block = self.cursorForPosition(QPoint(0, max(0, int(clip_top)))).block()
        while block.isValid():
            prev = block.previous()
            if not prev.isValid():
                break
            in_table = (
                QTextCursor(block).currentTable() is not None
                or QTextCursor(prev).currentTable() is not None
            )
            if in_table:
                block = prev
                continue
            prev_bounds = doc_layout.blockBoundingRect(prev).translated(0, -offset_y)
            prev_bottom = prev_bounds.bottom() + prev.blockFormat().bottomMargin() + 4.0
            if prev_bottom >= clip_top:
                block = prev
                continue
            break
        return block

    def _erase_marker_backdrop(
        self,
        painter: QPainter,
        rect: QRectF,
        backdrop: QColor,
        *,
        transparent_layer: bool = False,
        table_fill: QColor | None = None,
    ) -> None:
        """擦除列表符号处的选区蓝底；在透明离屏层上直接清透（表格单元格内则填回表格底色）。"""
        if transparent_layer:
            if table_fill is not None:
                painter.fillRect(rect, table_fill)
                return
            painter.save()
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
            painter.fillRect(rect, Qt.GlobalColor.transparent)
            painter.restore()
            return
        if self.marker_backdrop == "canvas":
            transcript = self.parentWidget()
            while transcript is not None and not hasattr(transcript, "_local_backdrop"):
                transcript = transcript.parentWidget()
            if transcript is not None and getattr(transcript, "_local_backdrop", False):
                host = transcript.window()
                from codepulse.desktop.theme import desktop_backdrop
                if (host is not None
                        and not desktop_backdrop.is_solid_backdrop(host)
                        and not desktop_backdrop.is_lightweight_mode(host)):
                    vp = transcript.viewport()
                    ground = vp.ground()
                    ratio = ground.devicePixelRatioF() or 1.0
                    offset = self.viewport().mapTo(vp, QPoint(0, 0))
                    src = QRectF(
                        (rect.left() + offset.x()) * ratio,
                        (rect.top() + offset.y()) * ratio,
                        rect.width() * ratio,
                        rect.height() * ratio,
                    )
                    painter.drawPixmap(rect, ground, src)
                    return
        painter.fillRect(rect, backdrop)

    def _paint_selected_list_markers(
        self,
        dirty_rect,
        *,
        painter: QPainter | None = None,
        transparent_layer: bool = False,
    ):
        """选中的列表项：把项目符号补回墨色，盖掉 Qt 刷的那枚蓝底白点。

        `QTextDocumentLayoutPrivate::drawListItem` 仅在选区跨过块首边界
        （`sel_start < block.position() <= sel_end`）时用选区前景/底画 marker
        （`setPen(selectionFormat->foreground())` + `fillRect(r, selectionFormat->background())`），
        所以跨段拖选后黑点/序号会变成"蓝底白点/白字"；仅在单行中间拖选时 Qt 不会
        改色，无需重绘。
        """
        selection = self.textCursor()
        if not selection.hasSelection():
            return
        sel_start, sel_end = selection.selectionStart(), selection.selectionEnd()
        document = self.document()
        doc_layout = document.documentLayout()
        offset_x = self.horizontalScrollBar().value()
        offset_y = self.verticalScrollBar().value()
        clip = QRectF(dirty_rect)
        default_ink = QColor(theme.color(typography.INK))
        backdrop = QColor(theme.token_color(self.marker_backdrop))
        owns_painter = painter is None
        active_painter = painter
        block = self._first_block_near(clip.top(), doc_layout, offset_y)
        try:
            while block.isValid():
                bounds = doc_layout.blockBoundingRect(block).translated(-offset_x, -offset_y)
                in_table = QTextCursor(block).currentTable() is not None
                if bounds.top() > clip.bottom() and not in_table:
                    break
                listing = block.textList()
                # Qt 仅在选区跨过该块起始位置（即包含前一个段落分隔符）时重染 marker。
                selected = listing is not None and sel_start < block.position() <= sel_end
                if selected and bounds.intersects(clip):
                    if active_painter is None:
                        active_painter = QPainter(self.viewport())
                    block_fmt = block.charFormat()
                    ink = (
                        QColor(block_fmt.foreground().color())
                        if block_fmt.hasProperty(QTextFormat.Property.ForegroundBrush)
                        else default_ink
                    )
                    self._paint_list_marker(
                        active_painter,
                        block,
                        listing,
                        ink,
                        backdrop,
                        QPointF(-offset_x, -offset_y),
                        transparent_layer=transparent_layer,
                    )
                block = block.next()
        finally:
            if owns_painter and active_painter is not None:
                active_painter.end()

    def _list_marker_body_font(self, block) -> QFont:
        """Return the prose font driving bullet size and midline (skipping leading inline code)."""
        default = self.document().defaultFont()
        if block.blockFormat().headingLevel():
            if not block.begin().atEnd():
                return block.begin().fragment().charFormat().font().resolve(default)
            return default
        it = block.begin()
        while not it.atEnd():
            frag = it.fragment()
            if frag.isValid() and frag.text().strip() and not frag.charFormat().fontFixedPitch():
                return frag.charFormat().font().resolve(default)
            it += 1
        return default

    def _paint_list_marker(
        self,
        painter,
        block,
        listing,
        ink,
        backdrop,
        offset,
        *,
        transparent_layer: bool = False,
    ):
        """按 Qt 的基线与几何落点重画一枚项目符号（实心/空心圆点统一抗锯齿居中）。"""
        layout = block.layout()
        if layout is None or layout.lineCount() == 0:
            return
        line = layout.lineAt(0)
        font = QFont(block.charFormat().font()).resolve(self.document().defaultFont())
        metrics = QFontMetricsF(font)
        style = listing.format().style()
        if block.blockFormat().hasProperty(QTextFormat.Property.ListStyle):
            style = QTextListFormat.Style(
                block.blockFormat().intProperty(QTextFormat.Property.ListStyle))
        position = layout.position() + line.naturalTextRect().topLeft() + offset
        space_w = metrics.horizontalAdvance(' ')
        text = ''
        qt_size = metrics.lineSpacing() / 3.0
        body_font = self._list_marker_body_font(block)
        if style in (QTextListFormat.Style.ListDisc, QTextListFormat.Style.ListCircle,
                     QTextListFormat.Style.ListSquare):
            body_px = body_font.pixelSize() if body_font.pixelSize() > 0 else max(12.0, metrics.height() * 0.72)
            # 实心一级圆点取精致的 ~5.0px（14px 字号，150% 屏约 7.5px），空心二级圆点略小一圈形成层级。
            if style == QTextListFormat.Style.ListDisc:
                size = max(4.6, min(6.2, body_px * 0.34))
            elif style == QTextListFormat.Style.ListCircle:
                size = max(4.4, min(5.8, body_px * 0.32))
            else:
                size = qt_size
            width = height = size
        elif style == QTextListFormat.Style.ListStyleUndefined:
            return
        else:
            text = listing.itemText(block)
            width = metrics.horizontalAdvance(text)
            height = metrics.height()
        table_fill = None
        current_table = QTextCursor(block).currentTable()
        if current_table is not None:
            table_fill = QColor(theme.token_color('table_bg' if theme.animation_enabled() else 'canvas'))
        left = position.x() - space_w - qt_size if not text else position.x() - space_w - width
        if not text:
            # 保持圆点几何中心与 Qt 原位置对齐，避免增大/微调直径后左右偏心。
            center_x = left + qt_size / 2.0
            left = center_x - width / 2.0
        if text:
            marker = QTextLayout(text, font)
            option = QTextOption(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignAbsolute)
            option.setTextDirection(block.textDirection())
            marker.setTextOption(option)
            marker.beginLayout()
            marker_line = marker.createLine()
            if marker_line.isValid():
                marker_line.setLeadingIncluded(True)
            marker.endLayout()
            # Qt 原生 drawListItem 以 QFontMetricsF(font).ascent() 为偏移落笔；
            # QTextLayout 因混排/回退字族自带更大 ascent，直接用 marker_line.ascent()
            # 会抵消成 0 并导致选中后上跳 2~4px。
            marker_height = marker_line.height() if marker_line.isValid() else height
            marker_top = position.y() + line.ascent() - metrics.ascent()
            erase_left = max(0.0, left - 2.0)
            erase_right = max(erase_left, min(position.x() - 0.5, left + width + space_w))
            erase_top = min(position.y(), marker_top) - 1.5
            erase_bottom = max(position.y() + line.height(), marker_top + marker_height) + 1.5
            self._erase_marker_backdrop(
                painter,
                QRectF(erase_left, erase_top, erase_right - erase_left, erase_bottom - erase_top),
                backdrop,
                transparent_layer=transparent_layer,
                table_fill=table_fill,
            )
            if transparent_layer:
                # 直接在同一透明离屏层按精确亚像素坐标绘制，与未选中缓存层
                # 的 QTextDocumentLayout::drawListItem 保持 0px 横纵偏差。
                painter.save()
                painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
                painter.setPen(QPen(ink, 0))
                marker.draw(painter, QPointF(left, marker_top))
                painter.restore()
                return
            # 若外部未经过离屏透明层直接绘到不透明表面，落回独立透明小图以保持灰度 AA。
            dpr = painter.device().devicePixelRatioF() or 1.0
            pad_x = 2.0
            img_w = max(2, math.ceil((width + pad_x * 2) * dpr))
            img_h = max(2, math.ceil((marker_height + 2.0) * dpr))
            layer = QImage(img_w, img_h, QImage.Format.Format_ARGB32_Premultiplied)
            layer.setDevicePixelRatio(dpr)
            layer.fill(Qt.GlobalColor.transparent)
            with QPainter(layer) as text_painter:
                text_painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
                text_painter.setPen(QPen(ink, 0))
                marker.draw(text_painter, QPointF(pad_x, 1.0))
            painter.drawImage(QPointF(left - pad_x, marker_top - 1.0), layer)
            return
        # 垂直锚定到首行正文大写字母/汉字墨迹中线，使圆点与同行文字及行内代码胶囊严格中心对齐。
        body_metrics = QFontMetricsF(body_font)
        cap = body_metrics.capHeight() or body_metrics.ascent() * 0.72
        baseline = position.y() + line.ascent()
        optical_mid = baseline - cap * 0.50
        qt_top = position.y() + line.ascent() - metrics.ascent() + metrics.height() / 2.0 - qt_size / 2.0
        top = optical_mid - height / 2.0
        rect = QRectF(left, top, width, height)
        erase_left = max(0.0, min(rect.left(), position.x() - space_w - qt_size) - 3.0)
        erase_right = max(erase_left, min(position.x() - 0.5, max(rect.right(), position.x() - space_w) + 3.0))
        erase_top = min(rect.top(), qt_top) - 3.0
        erase_bottom = max(rect.bottom(), qt_top + qt_size) + 3.0
        self._erase_marker_backdrop(
            painter,
            QRectF(erase_left, erase_top, erase_right - erase_left, erase_bottom - erase_top),
            backdrop,
            transparent_layer=transparent_layer,
            table_fill=table_fill,
        )
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if style == QTextListFormat.Style.ListSquare:
            painter.fillRect(rect, ink)
        elif style == QTextListFormat.Style.ListCircle:
            stroke = max(1.15, min(1.5, body_metrics.height() * 0.068))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(ink, stroke))
            inset = stroke * 0.25
            painter.drawEllipse(rect.adjusted(inset, inset, -inset, -inset))
        else:  # ListDisc
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(ink)
            painter.drawEllipse(rect)
        painter.restore()

    def _paint_crisp_circle_markers(
        self,
        dirty_rect,
        *,
        painter: QPainter,
        include_selections: bool = False,
        transparent_layer: bool = True,
    ):
        """重绘无序列表的实心/空心圆点，确保 HiDPI 下绝对圆润居中且无锯齿。"""
        doc = self.document()
        rev = doc.revision()
        bullet_styles = (QTextListFormat.Style.ListDisc, QTextListFormat.Style.ListCircle)
        if getattr(self, '_circle_marker_rev', None) != rev:
            has_circles = False
            probe = doc.begin()
            while probe.isValid():
                listing = probe.textList()
                if listing is not None:
                    style = listing.format().style()
                    if probe.blockFormat().hasProperty(QTextFormat.Property.ListStyle):
                        style = QTextListFormat.Style(
                            probe.blockFormat().intProperty(QTextFormat.Property.ListStyle)
                        )
                    if style in bullet_styles:
                        has_circles = True
                        break
                probe = probe.next()
            self._circle_marker_rev = rev
            self._has_circle_markers = has_circles
        if not self._has_circle_markers:
            return
        selection = self.textCursor() if include_selections else None
        has_sel = selection is not None and selection.hasSelection()
        sel_start = selection.selectionStart() if has_sel else -1
        sel_end = selection.selectionEnd() if has_sel else -1
        doc_layout = doc.documentLayout()
        offset_x = self.horizontalScrollBar().value()
        offset_y = self.verticalScrollBar().value()
        clip = QRectF(dirty_rect)
        default_ink = QColor(theme.color(typography.INK))
        backdrop = QColor(theme.token_color(self.marker_backdrop))
        block = self._first_block_near(clip.top(), doc_layout, offset_y)
        while block.isValid():
            bounds = doc_layout.blockBoundingRect(block).translated(-offset_x, -offset_y)
            in_table = QTextCursor(block).currentTable() is not None
            if bounds.top() > clip.bottom() and not in_table:
                break
            listing = block.textList()
            if listing is not None and bounds.intersects(clip):
                style = listing.format().style()
                if block.blockFormat().hasProperty(QTextFormat.Property.ListStyle):
                    style = QTextListFormat.Style(
                        block.blockFormat().intProperty(QTextFormat.Property.ListStyle)
                    )
                already_selected = has_sel and sel_start < block.position() <= sel_end
                if style in bullet_styles and not already_selected:
                    block_fmt = block.charFormat()
                    ink = (
                        QColor(block_fmt.foreground().color())
                        if block_fmt.hasProperty(QTextFormat.Property.ForegroundBrush)
                        else default_ink
                    )
                    self._paint_list_marker(
                        painter,
                        block,
                        listing,
                        ink,
                        backdrop,
                        QPointF(-offset_x, -offset_y),
                        transparent_layer=transparent_layer,
                    )
            block = block.next()

    def _paint_block_accents(self, dirty_rect, *, painter=None):
        """Draw restrained vertical tier bars, quote rules and chapter hairlines."""
        doc = self.document()
        rev = doc.revision()
        tier_tokens = {'high': 'danger', 'medium': 'warning', 'low': 'faint'}
        if getattr(self, '_block_accents_rev', None) != rev:
            has_accents = False
            probe = doc.begin()
            while probe.isValid():
                fmt = probe.blockFormat()
                if (fmt.property(PRIORITY_TIER_PROP) in tier_tokens
                        or fmt.boolProperty(MAJOR_DIVIDER_PROP)
                        or fmt.intProperty(QTextFormat.Property.BlockQuoteLevel)):
                    has_accents = True
                    break
                probe = probe.next()
            self._block_accents_rev = rev
            self._has_block_accents = has_accents
        if not self._has_block_accents:
            return
        doc_layout = doc.documentLayout()
        offset_x = self.horizontalScrollBar().value()
        offset_y = self.verticalScrollBar().value()
        viewport_w = self.viewport().width()
        clip_top = dirty_rect.top()
        clip_bottom = dirty_rect.bottom()
        block = self._first_block_near(clip_top, doc_layout, offset_y)
        owns_painter = painter is None
        painted_quote_until = -1
        quote_color = None
        try:
            while block.isValid():
                bounds = doc_layout.blockBoundingRect(block).translated(-offset_x, -offset_y)
                fmt = block.blockFormat()
                top_edge = bounds.top() - fmt.topMargin()
                in_table = QTextCursor(block).currentTable() is not None
                if top_edge > clip_bottom and not in_table:
                    break
                quote = fmt.intProperty(QTextFormat.Property.BlockQuoteLevel)
                extend_bottom = bounds.bottom() + (fmt.bottomMargin() + 2.0 if quote else 0.0)
                if extend_bottom >= clip_top:
                    tier = fmt.property(PRIORITY_TIER_PROP)
                    divider = fmt.boolProperty(MAJOR_DIVIDER_PROP)
                    if tier in tier_tokens or divider or quote:
                        if painter is None:
                            painter = QPainter(self.viewport())
                            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                        elif owns_painter:
                            pass
                        else:
                            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                        if divider:
                            rule_y = round(bounds.top())
                            painter.fillRect(QRectF(bounds.left(), rule_y, max(0.0, viewport_w - bounds.left()), 1.0),
                                             theme.token_color('divider'))
                        if (tier in tier_tokens or quote) and block.layout().lineCount() > 0:
                            text_layout = block.layout()
                            first_line = text_layout.lineAt(0)
                            char_font = (block.begin().fragment().charFormat().font().resolve(doc.defaultFont())
                                         if not block.begin().atEnd() else self.font())
                            metrics = QFontMetricsF(char_font)
                            cap = metrics.capHeight() or metrics.ascent() * .72
                            painter.setPen(Qt.PenStyle.NoPen)
                            if tier in tier_tokens:
                                bar_h = max(12.0, round(cap + 2))
                                center_y = bounds.top() + first_line.y() + first_line.ascent() - cap / 2 + 1.0
                                painter.setBrush(theme.token_color(tier_tokens[tier]))
                                painter.drawRoundedRect(
                                    QRectF(bounds.left(), center_y - bar_h / 2, 3.0, bar_h), 1.5, 1.5)
                            if quote and block.position() > painted_quote_until:
                                first_q = block
                                while first_q.previous().isValid():
                                    prev_b = first_q.previous()
                                    if (QTextCursor(prev_b).currentTable() is not None
                                            or not prev_b.blockFormat().intProperty(QTextFormat.Property.BlockQuoteLevel)
                                            or prev_b.layout().lineCount() == 0):
                                        break
                                    first_q = prev_b
                                last_q = block
                                while last_q.next().isValid():
                                    next_b = last_q.next()
                                    if (QTextCursor(next_b).currentTable() is not None
                                            or not next_b.blockFormat().intProperty(QTextFormat.Property.BlockQuoteLevel)
                                            or next_b.layout().lineCount() == 0):
                                        break
                                    last_q = next_b
                                first_bounds = doc_layout.blockBoundingRect(first_q).translated(-offset_x, -offset_y)
                                first_q_line = first_q.layout().lineAt(0)
                                first_q_font = (first_q.begin().fragment().charFormat().font().resolve(doc.defaultFont())
                                                if not first_q.begin().atEnd() else self.font())
                                first_q_metrics = QFontMetricsF(first_q_font)
                                first_q_cap = first_q_metrics.capHeight() or first_q_metrics.ascent() * .72
                                last_bounds = doc_layout.blockBoundingRect(last_q).translated(-offset_x, -offset_y)
                                last_q_layout = last_q.layout()
                                last_q_line = last_q_layout.lineAt(last_q_layout.lineCount() - 1)
                                last_q_font = (last_q.begin().fragment().charFormat().font().resolve(doc.defaultFont())
                                               if not last_q.begin().atEnd() else self.font())
                                last_q_metrics = QFontMetricsF(last_q_font)
                                bar_top = first_bounds.top() + first_q_line.y() + first_q_line.ascent() - first_q_cap - 1.0
                                bar_bottom = (last_bounds.top() + last_q_line.y() + last_q_line.ascent()
                                              + max(2.0, last_q_metrics.descent() * .5))
                                if quote_color is None:
                                    canvas_c = QColor(theme.token_color('canvas'))
                                    faint_c = QColor(theme.token_color('faint'))
                                    blend = 0.48 if theme.is_dark() else 0.42
                                    quote_color = QColor(
                                        round(canvas_c.red() + (faint_c.red() - canvas_c.red()) * blend),
                                        round(canvas_c.green() + (faint_c.green() - canvas_c.green()) * blend),
                                        round(canvas_c.blue() + (faint_c.blue() - canvas_c.blue()) * blend),
                                    )
                                painter.setBrush(quote_color)
                                painter.drawRoundedRect(
                                    QRectF(first_bounds.left() + 2, bar_top, 3.0, max(10.0, bar_bottom - bar_top)),
                                    1.5, 1.5)
                                painted_quote_until = last_q.position()
                block = block.next()
        finally:
            if owns_painter and painter is not None:
                painter.end()

    INLINE_PILL_TABLE_PAD = (6.8, 2.6)
    INLINE_PILL_PROSE_PAD = (5.6, 2.3)
    INLINE_PILL_TABLE_RADIUS = 6.0
    INLINE_PILL_PROSE_RADIUS = 5.5
    _INLINE_PILL_V_BOUNDS: dict[tuple[str, str, float, float], tuple[float, float]] = {}

    @classmethod
    def _inline_pill_vertical_bounds(
        cls,
        code_font: QFont,
        code_metrics: QFontMetricsF,
        body_font: QFont,
        pad_y: float,
        baseline_offset_pct: float = 0.0,
    ) -> tuple[float, float]:
        """Compute font-uniform pill bounds strictly centered on the prose optical midline."""
        key = (code_font.key(), body_font.key(), round(float(pad_y), 3), round(float(baseline_offset_pct), 2))
        cached = cls._INLINE_PILL_V_BOUNDS.get(key)
        if cached is not None:
            return cached
        code_px = code_font.pixelSize()
        body_px = body_font.pixelSize()
        if body_px > 0 and code_px > 0 and code_px < body_px:
            body_metrics = QFontMetricsF(body_font)
            center_above = (body_metrics.capHeight() or body_metrics.ascent() * 0.72) * 0.50
        else:
            center_above = (code_metrics.capHeight() or code_metrics.ascent() * 0.72) * 0.50
        lift_dp = float(round(baseline_offset_pct * max(1.0, code_metrics.height()) / 100.0)) if baseline_offset_pct else 0.0
        asc_ink = -code_metrics.tightBoundingRect("Adh").top()
        desc_ink = code_metrics.tightBoundingRect("gpy_").bottom()
        glyph_top = asc_ink + lift_dp
        glyph_bot = desc_ink - lift_dp
        half_h = max(glyph_top - center_above + pad_y, center_above + glyph_bot + 1.0)
        uniform_above = center_above + half_h
        uniform_below = half_h - center_above
        bounds = (uniform_above, uniform_below)
        if len(cls._INLINE_PILL_V_BOUNDS) > 128:
            cls._INLINE_PILL_V_BOUNDS.clear()
        cls._INLINE_PILL_V_BOUNDS[key] = bounds
        return bounds

    def _inline_code_span_rects(self, begin, end, pad_x=4., pad_y=2., *, uniform_height=False, clamp_tight=False):
        document = self.document()
        cursor = QTextCursor(document)
        cursor.setPosition(begin)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        fmt = cursor.charFormat()
        default_font = document.defaultFont()
        resolved_font = fmt.font().resolve(default_font)
        measure_font = QFont(resolved_font)
        measure_font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 100.0)
        metrics = QFontMetricsF(measure_font)
        baseline_offset_pct = float(fmt.baselineOffset()) if fmt.hasProperty(QTextFormat.Property.TextBaselineOffset) else 0.0
        block = document.findBlock(begin)
        block_text = block.text()
        layout = block.layout()
        origin = document.documentLayout().blockBoundingRect(block).topLeft()
        # Use pure font-level metrics centered on the body optical midline so every
        # inline code pill shares identical height and aligns center-to-center with CJK prose.
        uniform_above, uniform_below = self._inline_pill_vertical_bounds(
            measure_font, metrics, default_font, pad_y, baseline_offset_pct,
        )
        body_measure_font = QFont(default_font)
        body_measure_font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 100.0)
        body_metrics = QFontMetricsF(body_measure_font)
        rects = []
        for index in range(layout.lineCount()):
            line = layout.lineAt(index)
            line_start = line.textStart()
            line_end = line_start + line.textLength()
            first = max(begin-block.position(), line_start)
            last = min(end-block.position(), line_end)
            if last <= first:
                continue
            # cursorToX 返回的是"笔位"：末位已含字体右侧边距（以及边界让位），
            # 取整段墨迹的真实左右沿再对称加 pad_x，确保左右留白一致。
            x0 = line.cursorToX(first)[0]
            x1 = line.cursorToX(last)[0]
            cursor.setPosition(block.position()+first)
            cursor.setPosition(block.position()+last, QTextCursor.MoveMode.KeepAnchor)
            ink = metrics.tightBoundingRect(cursor.selectedText())
            anchor_x = origin.x()+min(x0, x1)
            left = anchor_x+ink.left()-pad_x
            width = max(1., ink.width()+pad_x*2)
            if clamp_tight:
                # Guard against overlapping adjacent glyphs using their actual laid-out ink edges.
                right = left + width
                if first > line_start and first - 1 < len(block_text):
                    prev_ch = block_text[first - 1]
                    if not prev_ch.isspace():
                        prev_x = origin.x() + line.cursorToX(first - 1)[0]
                        prev_ink_right = prev_x + body_metrics.tightBoundingRect(prev_ch).right()
                        left = max(left, prev_ink_right + 0.5)
                if last < line_end and last < len(block_text):
                    next_ch = block_text[last]
                    if not next_ch.isspace():
                        next_x = origin.x() + max(x0, x1)
                        next_ink_left = next_x + body_metrics.tightBoundingRect(next_ch).left()
                        right = min(right, next_ink_left - 0.5)
                width = max(1., right - left)
            # Keep pill borders inside the paintable viewport so a span starting
            # at column 0 or ending at the right wrap edge never loses its rounded cap.
            right = left + width
            left = max(0.0, left)
            viewport_w = float(self.viewport().width())
            if viewport_w > 0 and self.horizontalScrollBar().maximum() == 0:
                right = min(viewport_w, max(left + 1.0, right))
            width = max(1.0, right - left)
            # 垂直：以墨迹自己的中线为锚，芯片上下各留 pad_y。
            # 不能用行盒居中——行盒比拉丁字形高出一大截，会把芯片顶到
            # 中文字缝里去。所以先算墨迹在文档坐标里的上下沿，再对称外扩。
            baseline = origin.y()+line.y()+line.ascent()
            if uniform_height:
                top = baseline-uniform_above
                height = max(1., uniform_above+uniform_below)
            else:
                ink_top = baseline+ink.top()
                top = ink_top-pad_y
                height = max(1., ink.height()+pad_y*2)
            rects.append(QRectF(left, top, width, height))
        return rects

    def _paint_inline_code_pills(self, painter, dirty_rect):
        """Draw subtle pill chips behind inline code spans."""
        document = self.document()
        offset = QPointF(-self.horizontalScrollBar().value(), -self.verticalScrollBar().value())
        clip = QRectF(dirty_rect)
        clip_top = clip.top() - 8.0
        clip_bottom = clip.bottom() + 8.0
        accent_color = theme.token_color('inline_code_accent')
        link_color = theme.token_color('link')
        dark = theme.is_dark()
        animated = theme.animation_enabled()
        if dark:
            accent_fill = QColor(30, 44, 74, 145)
            neutral_fill = QColor(34, 38, 48, 170)
        else:
            accent_fill = QColor(227, 236, 253, 105)
            neutral_fill = QColor(232, 234, 234, 145)
        accent_stroke = None
        if animated:
            neutral_fill = QColor(theme.token_color('table_header'))
            neutral_stroke = QColor(theme.token_color('border'))
            neutral_stroke.setAlpha(120)
        else:
            neutral_stroke = None
        cache_key = (
            document.revision(),
            document.textWidth(),
            self.lineWrapMode().value,
            self.lineWrapColumnOrWidth(),
            self.viewport().width(),
            self.horizontalScrollBar().maximum() == 0,
            document.defaultFont().key(),
            accent_color.rgba(),
            link_color.rgba(),
            tuple(self._inline_codes),
        )
        cached = getattr(self, '_inline_pill_geom_cache', None)
        if cached is not None and cached[0] == cache_key:
            span_cache = cached[1]
        else:
            span_cache = {}
            self._inline_pill_geom_cache = (cache_key, span_cache)
        off_y = offset.y()
        doc_layout = document.documentLayout()
        cursor = None
        band_top = clip_top - off_y - 32.0
        band_bottom = clip_bottom - off_y + 32.0
        for key in self._inline_codes:
            entry = span_cache.get(key)
            if entry is None:
                begin, end = key
                block = document.findBlock(begin)
                if not block.isValid():
                    span_cache[key] = ()
                    continue
                block_rect = doc_layout.blockBoundingRect(block)
                # 仅计算与当前绘制裁切带相交的段落，流式长文不再每帧全量排版所有药丸。
                if block_rect.bottom() < band_top or block_rect.top() > band_bottom:
                    continue
                if cursor is None:
                    cursor = QTextCursor(document)
                cursor.setPosition(begin)
                in_table = cursor.currentTable() is not None
                cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
                char_fmt = cursor.charFormat()
                fg_color = char_fmt.foreground().color()
                # Dense paragraphs are readable with monospace and link ink
                # alone. The ranges are sorted by document position.
                first = bisect_left(self._inline_codes, (block.position(),))
                threshold = first + typography.INLINE_CODE_DENSE_COUNT - 1
                if (not in_table and threshold < len(self._inline_codes)
                        and self._inline_codes[threshold][0] < block.position() + block.length()):
                    span_cache[key] = ()
                    continue
                is_accent = (fg_color == accent_color) or char_fmt.isAnchor() or (fg_color == link_color)
                pad_x, pad_y = self.INLINE_PILL_TABLE_PAD if in_table else self.INLINE_PILL_PROSE_PAD
                rects = self._inline_code_span_rects(
                    begin, end, pad_x=pad_x, pad_y=pad_y, uniform_height=True, clamp_tight=not in_table
                )
                if not rects:
                    span_cache[key] = ()
                    continue
                min_y = min(r.top() for r in rects)
                max_y = max(r.bottom() for r in rects)
                entry = (min_y, max_y, is_accent, in_table, tuple(rects))
                span_cache[key] = entry
            if not entry:
                continue
            min_y, max_y, is_accent, in_table, rects = entry
            if max_y + off_y < clip_top:
                continue
            if min_y + off_y > clip_bottom:
                if not in_table:
                    break
                continue
            fill, stroke = ((accent_fill, accent_stroke) if is_accent
                            else (neutral_fill, neutral_stroke))
            radius = self.INLINE_PILL_TABLE_RADIUS if in_table else self.INLINE_PILL_PROSE_RADIUS
            last_idx = len(rects) - 1
            for idx, rect in enumerate(rects):
                pill = rect.translated(offset)
                if not pill.intersects(clip):
                    continue
                _paint_inline_pill_slice(
                    painter, pill, radius, fill=fill, border=stroke,
                    open_left=idx > 0, open_right=idx < last_idx,
                )

    def inline_code_rects(self):
        """Glyph-anchored bounds for wrapped inline code spans."""
        result = []
        for begin, end in self._inline_codes:
            result.extend(self._inline_code_span_rects(begin, end))
        return result

    def contextMenuEvent(self, event):
        if self.suppress_context_menu:
            # 用户消息的复制/编辑都已经在页脚常驻，右键再弹一层只是重复，
            # 还会盖住正文。这里直接吞掉，不弹任何菜单。
            event.accept()
            return
        show_text_context_popup(self, event, link=self.anchorAt(event.pos()))

    def _has_selection(self):
        return self.textCursor().hasSelection()

    def context_actions(self, event):
        table = self.cursorForPosition(event.pos()).currentTable()
        if table is None:
            return []
        # Capture data now: a streaming tail may be replaced while the
        # context menu is open, invalidating its original QTextTable.
        data = table_clipboard(table)
        from codepulse.glass.editors import set_clipboard_mime
        return [("复制表格", "", lambda data=data: set_clipboard_mime(data), True)]

    def clear_selection(self):
        cursor = self.textCursor()
        if cursor.hasSelection():
            cursor.clearSelection()
            self.setTextCursor(cursor)



_COPY_SVG = (
    '<rect x="9.0" y="3.5" width="10.5" height="13.0" rx="1.6"/>'
    '<path d="M5.0 7.5v11.5a1.5 1.5 0 0 0 1.5 1.5h8.0"/>'
)
_RECALL_SVG = (
    '<path d="M8.5 6.0 4.5 10.0 8.5 14.0"/>'
    '<path d="M4.8 10.0h10.7a4.0 4.0 0 1 1 0 8.0H7.5"/>'
)
_EDIT_PENCIL_SVG = (
    '<path d="M19.5 6.8a1.75 1.75 0 0 0-2.5-2.5L5.2 16.1a1.5 1.5 0 0 0-.4.65'
    'l-.7 3.05a.45.45 0 0 0 .55.55l3.05-.7a1.5 1.5 0 0 0 .65-.4Z"/>'
    '<path d="M14.7 6.6 17.0 4.3a1.75 1.75 0 0 1 2.5 2.5L17.2 9.1Z"'
    ' fill="currentColor" stroke="none"/>'
)
_ACTION_SVGS = {
    "copy": _COPY_SVG,
    "recall": _RECALL_SVG,
    "edit": _EDIT_PENCIL_SVG,
}


_ACTION_ICON_CACHE: dict[tuple, QPixmap] = {}


def _render_action_icon_pixmap(action: str, ink: str, copied: bool, checked: bool,
                               enabled: bool, ratio: float, width: int, height: int) -> QPixmap:
    ink_hex = theme.token(ink if enabled else "faint")
    key = (action, ink_hex, copied, checked, enabled, ratio, width, height)
    cached = _ACTION_ICON_CACHE.get(key)
    if cached is not None:
        return cached
    target_w = max(1, math.ceil(width * ratio))
    target_h = max(1, math.ceil(height * ratio))
    pixmap = QPixmap(target_w, target_h)
    pixmap.setDevicePixelRatio(ratio)
    pixmap.fill(Qt.GlobalColor.transparent)
    with QPainter(pixmap) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        svg_body = None if copied else _ACTION_SVGS.get(action)
        if svg_body is not None:
            svg_pix = render_svg(
                wrap_body(svg_body, ink_hex, stroke=1.45),
                dpr=ratio, width=16, height=16,
            )
            sw, sh = svg_pix.width() / ratio, svg_pix.height() / ratio
            origin = QPointF(
                round(((width - sw) / 2.0) * ratio) / ratio,
                round(((height - sh) / 2.0) * ratio) / ratio,
            )
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
            painter.drawPixmap(origin, svg_pix)
        else:
            painter.translate(width / 2.0, height / 2.0)
            scale = .6 if action == "pin" else .65
            painter.scale(scale, scale)
            painter.translate(-14, -14)
            pen = QPen(QColor(ink_hex), 1.65)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            if copied:
                painter.drawLine(QPointF(7, 14), QPointF(12, 19))
                painter.drawLine(QPointF(12, 19), QPointF(22, 9))
            elif action == "pin":
                if checked:
                    painter.setBrush(theme.color(typography.INK))
                path = QPainterPath()
                path.moveTo(10, 5); path.lineTo(19, 5); path.lineTo(17, 8)
                path.lineTo(17, 13); path.lineTo(20, 16); path.lineTo(9, 16)
                path.lineTo(12, 13); path.lineTo(12, 8); path.closeSubpath()
                painter.drawPath(path)
                painter.drawLine(QPointF(14, 16), QPointF(14, 23))
    if len(_ACTION_ICON_CACHE) >= 128:
        _ACTION_ICON_CACHE.clear()
    _ACTION_ICON_CACHE[key] = pixmap
    return pixmap


class MessageAction(QPushButton):
    """Quiet vector actions, with clipboard confirmation while hovered."""
    def __init__(self, action, parent=None, *, ink="muted"):
        super().__init__(parent)
        self.action = action
        self.ink = ink
        self.copied = False
        self.revealed = True
        self.setFixedSize(26, 26)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        title = {"recall": "撤回消息", "edit": "编辑消息", "pin": "标记消息"}.get(action, "复制消息")
        self.title = title
        self.setToolTip(title)
        self.setAccessibleName(title)
        self._confirmation_timer: QTimer | None = None

    @property
    def _confirmation(self) -> QTimer:
        timer = self._confirmation_timer
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self._reset)
            self._confirmation_timer = timer
        return timer

    def _reset(self):
        self.copied = False
        self.setToolTip(self.title)
        self.update()

    def confirm_copy(self):
        self.copied = True
        self.setToolTip("已复制")
        self._confirmation.start(1600)
        self.update()

    def set_revealed(self, revealed):
        # Keep the hit area and tab order stable; entering the message or
        # focusing this action reveals it before it can be activated.
        if self.revealed != revealed:
            self.revealed = revealed
            self.update()

    def paintEvent(self, event):
        if not self.revealed:
            return
        with QPainter(self) as painter:
            hovered = self.underMouse() and self.isEnabled()
            if hovered:
                theme.paint_surface(
                    painter,
                    self.rect(),
                    min(self.width(), self.height()) / 2.0,
                    fill="hover",
                    border=None,
                )
            ratio = painter.device().devicePixelRatioF() or 1.0
            effective_ink = "ink" if (hovered or self.copied) else self.ink
            pixmap = _render_action_icon_pixmap(
                self.action, effective_ink, self.copied,
                self.isChecked() if self.action == "pin" else False,
                self.isEnabled(), ratio, self.width(), self.height(),
            )
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
            painter.drawPixmap(0, 0, pixmap)


class ImageThumbnail(QPushButton):
    """Square, center-cropped image card with rounded corners and a hairline border."""

    SIZE = 72
    RADIUS = 12

    def __init__(self, pixmap):
        super().__init__()
        self._pixmap = pixmap
        self._hovered = False
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)

    def paintEvent(self, event):
        if self._pixmap.isNull():
            return
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            # 发丝边先铺在底下、图再裁进边内一格。描边环和图片裁切各有一条抗锯齿
            # 边，压在同一条半径上时两条半透明的边会叠在一起透出页面底色——
            # 150%/200% 下四角就是一圈灰白毛边（直边却是干净的一格）。
            theme.paint_outline(painter, self.rect(), self.RADIUS, "border")
            # width=2 表示「描边内侧那条线」：比 1 物理像素再往里收一格。
            target = theme.inside_stroke_rect(painter, self.rect(), 2.0)
            inset = (self.width() - target.width()) / 2.0
            radius = max(0.0, self.RADIUS - inset)
            # 居中裁切：短边铺满方块，长边两侧裁掉，不留空白。
            src = QRectF(self._pixmap.rect())
            side_ratio = target.width() / max(1.0, target.height())
            if src.width() / max(1.0, src.height()) > side_ratio:
                w = src.height() * side_ratio
                src = QRectF(src.x() + (src.width() - w) / 2, src.y(), w, src.height())
            else:
                h = src.width() / side_ratio
                src = QRectF(src.x(), src.y() + (src.height() - h) / 2, src.width(), h)
            path = QPainterPath()
            path.addRoundedRect(target, radius, radius)
            painter.save()
            painter.setClipPath(path)
            painter.drawPixmap(target, self._pixmap, src)
            if self._hovered or self.underMouse():
                painter.fillRect(target, QColor(255, 255, 255, 18) if theme.is_dark() else QColor(0, 0, 0, 14))
            painter.restore()

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        if not self._hovered and self.rect().contains(event.position().toPoint()):
            self._hovered = True
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._hovered = False
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            if not self._hovered:
                self._hovered = True
                self.update()
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            if self._hovered:
                self._hovered = False
                self.update()
        return super().event(event)


# 平衡 14px/16px 字号下的气泡总高与上下墨迹留白（14px 35px / 11-11；16px 38px / 11-12）。
USER_BUBBLE_MARGINS = (16, 4, 16, 4)


class UserBubble(QWidget):
    """Content-sized bubble using the active base or animation theme."""

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color('user_bg'))
            max_radius = 16 if self.property('hasFileStrip') else 22
            radius = min(max_radius, self.height() / 2)
            if theme.animation_enabled():
                theme.paint_animation_surface(self, painter, self.rect(), radius)
            else:
                painter.drawRoundedRect(QRectF(self.rect()), radius, radius)


class MessageSurface(QWidget):
    """Readable message card that still lets the chosen backdrop show around it."""

    # 固定浅色面：置 True 后无论深浅色档都按浅色卡绘制（变更卡专用）。
    stays_light = False

    def __init__(self, role):
        super().__init__()
        self.role = role

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self.stays_light:
                fill, border = QColor("#ffffff"), QColor("#dfdfdf")
            else:
                if theme.paint_animation_surface(self, painter, self.rect(), 10):
                    return
                fill, border = theme.token_color("sheet"), theme.token_color("border")
            theme.paint_surface(painter, self.rect(), 10, fill=fill, border=border)


class TurnSummaryCard(MessageSurface):
    """Post-turn change summary: 已编辑 N 个文件 +A -D, with 撤销 / 查看变更."""

    changed = Signal()
    undoRequested = Signal()
    diffRequested = Signal(object)
    stays_light = False

    def __init__(self, files, parent=None):
        super().__init__("assistant")
        self.files = list(files)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._compact_rows = False
        self.checkpoint_index: int | None = None
        self.turn_backups: dict[str, str | None] | None = None
        self.turn_after: dict[str, str | None] | None = None
        added = sum(item[1] for item in self.files)
        removed = sum(item[2] for item in self.files)
        layout = QGridLayout(self)
        layout.setContentsMargins(14, 7, 12, 7)
        layout.setHorizontalSpacing(10)
        layout.setVerticalSpacing(0)
        layout.setColumnStretch(3, 1)
        self.heading = QLabel(f"已编辑 {len(self.files)} 个文件")
        self.heading.setTextFormat(Qt.TextFormat.PlainText)
        theme.style_widget(self.heading, "background:transparent; border:none; color:@ink; font-size:14px;")
        layout.addWidget(self.heading, 0, 0)
        self.stats = DiffStatsLabel()
        self.stats.setTextFormat(Qt.TextFormat.PlainText)
        parts = []
        if added:
            parts.append(f"+{added}")
        if removed:
            parts.append(f"−{removed}")
        self.stats.setText(" ".join(parts))
        theme.style_widget(self.stats, "background:transparent; border:none; color:@muted; font-size:14px;")
        self.stats.setToolTip(self._tooltip())
        layout.addWidget(self.stats, 0, 1)
        self.chevron = QLabel("›")
        self.chevron.setTextFormat(Qt.TextFormat.PlainText)
        theme.style_widget(self.chevron, "background:transparent; border:none; color:@faint; font-size:15px;")
        layout.addWidget(self.chevron, 0, 2)
        self._actions_bar = QWidget(self)
        theme.style_widget(self._actions_bar, "background:transparent; border:none;")
        actions = QHBoxLayout(self._actions_bar)
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(10)
        self.undo_button = summary_button("撤销", self.undoRequested.emit)
        self.diff_button = summary_button("查看变更", lambda: self.diffRequested.emit(self.files))
        actions.addWidget(self.undo_button)
        actions.addWidget(self.diff_button)
        layout.addWidget(self._actions_bar, 0, 4, Qt.AlignmentFlag.AlignRight)

    def _single_row_width(self) -> int:
        layout = self.layout()
        margins = layout.contentsMargins()
        spacing = max(0, layout.horizontalSpacing())
        items = [self.heading, self.stats, self.chevron, self._actions_bar]
        return (
            margins.left() + margins.right()
            + sum(item.sizeHint().width() for item in items)
            + len(items) * spacing
        )

    def _target_height(self, compact: bool | None = None) -> int:
        layout = self.layout()
        margins = layout.contentsMargins()
        info_h = max(self.heading.sizeHint().height(), self.stats.sizeHint().height(), self.chevron.sizeHint().height())
        if self._compact_rows if compact is None else compact:
            return margins.top() + margins.bottom() + info_h + 6 + self._actions_bar.sizeHint().height()
        row0_h = max(info_h, self._actions_bar.sizeHint().height())
        return margins.top() + margins.bottom() + row0_h

    def minimumSizeHint(self) -> QSize:
        layout = self.layout()
        margins = layout.contentsMargins()
        row0_min = max(self.heading.minimumSizeHint().width() + 40, self._actions_bar.minimumSizeHint().width())
        min_w = min(self._single_row_width(), margins.left() + margins.right() + row0_min)
        return QSize(max(120, min_w), self._target_height())

    def sizeHint(self) -> QSize:
        return QSize(self._single_row_width(), self._target_height())

    def _sync_responsive_layout(self, width: int) -> None:
        compact = bool(width > 0 and width < self._single_row_width())
        if compact == self._compact_rows:
            return
        self._compact_rows = compact
        layout = self.layout()
        layout.removeWidget(self._actions_bar)
        if compact:
            layout.setVerticalSpacing(6)
            layout.addWidget(self._actions_bar, 1, 0, 1, 5, Qt.AlignmentFlag.AlignRight)
        else:
            layout.setVerticalSpacing(0)
            layout.addWidget(self._actions_bar, 0, 4, 1, 1, Qt.AlignmentFlag.AlignRight)
        layout.activate()
        self.updateGeometry()
        self.changed.emit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_responsive_layout(event.size().width())

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.diffRequested.emit(self.files)

    def paintEvent(self, event):
        hovered = self.underMouse()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if not theme.paint_animation_surface(self, painter, self.rect(), 12, hover=hovered):
                fill_token = "artifact_hover" if hovered else "artifact_bg"
                border_token = "artifact_border_hover" if hovered else "artifact_border"
                theme.paint_surface(painter, self.rect(), 12, fill=fill_token, border=border_token)

    def _tooltip(self):
        lines = [f"{Path(item[0]).name}  +{item[1]} -{item[2]}" for item in self.files]
        return "\n".join(lines)

    def totals(self):
        return (sum(item[1] for item in self.files), sum(item[2] for item in self.files))


def summary_button(text, callback):
    button = QPushButton(text)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setFixedHeight(28)
    theme.style_widget(
        button,
        "QPushButton { border: 1px solid @artifact_border; border-radius: 8px; padding: 0 12px 2px 12px;"
        " font-size:13px; color: @ink; background: @artifact_pill_bg; }"
        "QPushButton:hover { background: @artifact_pill_hover; border-color: @artifact_border_hover; }"
    )
    button.clicked.connect(callback)
    return button

