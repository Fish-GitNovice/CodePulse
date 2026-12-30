"""Overview Panel host containers, topbar/capsule chrome, and layout controller."""
from __future__ import annotations

import math
import time
from typing import Any

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QApplication, QHBoxLayout, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from codepulse.desktop.shell.desktop_overview_panel import (
    CARD_RADIUS,
    DOCK_FRAME_MARGINS,
    DOCK_SCROLL_RESERVE,
    PANEL_WIDTH,
    STAGE_MIN_WIDTH,
    OverviewPanelContent,
)
from codepulse.desktop.shell.desktop_overview_rows import (
    _OVERVIEW_FONT_CSS,
    _ArtifactItemRow,
    _OverviewBgTaskRow,
    _PlanStepRow,
    _QuickActionRow,
    _SectionHeader,
    _SubagentRow,
    _ToolCallRow,
    _ov_font,
    _pill_ink_metrics,
    _svg_icon,
)
from codepulse.desktop.shell.desktop_overview_state import OverviewSnapshot, OverviewStore
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, paint_popup_shadow
from codepulse.desktop.theme.desktop_scaling import (
    hold_typography,
    mark_deferred_typography,
    sync_deferred_typography_on_show,
)
from codepulse.desktop.theme.desktop_scrollbars import RevealScrollArea
from codepulse.desktop.theme.desktop_spinner import PERIOD as SPINNER_PERIOD
from codepulse.desktop.theme.desktop_typography import (
    draw_text_centred,
    load_bundled_fonts,
    remember_font,
    set_ui_height,
    text_brush,
    ui_px,
)
from codepulse.font_catalog import CODE_FONT_FAMILY, UI_FONT_STACK

CAPSULE_DONE_LINGER_MS = 8000


def _paint_crisp_card(widget: QWidget, painter: QPainter, surface: QRectF, radius: float) -> None:
    """绘制纯净圆角卡面 + 严格 1 物理像素同心矢量圆角外框（全缩放档位四角顺滑无毛边）。"""
    if theme.paint_animation_surface(widget, painter, surface, radius, backdrop=True):
        return
    border_col = theme.token_color("border_strong") if theme.is_dark() else QColor(0, 0, 0, 28)
    theme.paint_surface(painter, surface, radius, fill=theme.token_color("sheet"), border=border_col)


class OverviewFloatingCard(QWidget):
    """未钉住时的窗内浮层卡片（轻柔环境投影 + 1 物理像素锐利圆角卡面）。"""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("overviewFloatingCard")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(POPUP_MARGIN, POPUP_MARGIN, POPUP_MARGIN, POPUP_MARGIN)
        self._layout.setSpacing(0)
        self.hide()

    def set_content(self, content: QWidget) -> None:
        if self._layout.indexOf(content) == -1:
            with hold_typography():
                self._layout.addWidget(content)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            surface = QRectF(self.rect()).adjusted(
                POPUP_MARGIN, POPUP_MARGIN, -POPUP_MARGIN, -POPUP_MARGIN
            )
            paint_popup_shadow(painter, surface, CARD_RADIUS, ring=POPUP_MARGIN, peak=34.0 if theme.is_dark() else 18.0)
            _paint_crisp_card(self, painter, surface, CARD_RADIUS)


_DOCK_SHADOW_PAD = 8


class _DockCardHost(QWidget):
    """右侧停靠槽内的圆角卡面（带极轻柔光晕与 1 物理像素锐利外框），高度随可见内容条数动态伸缩。"""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("overviewDockCard")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(_DOCK_SHADOW_PAD, _DOCK_SHADOW_PAD, _DOCK_SHADOW_PAD, _DOCK_SHADOW_PAD)
        self._layout.setSpacing(0)

    def set_content(self, content: QWidget) -> None:
        if self._layout.indexOf(content) == -1:
            with hold_typography():
                self._layout.addWidget(content)

    def paintEvent(self, event):
        surface = QRectF(self.rect()).adjusted(
            _DOCK_SHADOW_PAD, _DOCK_SHADOW_PAD, -_DOCK_SHADOW_PAD, -_DOCK_SHADOW_PAD
        )
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            paint_popup_shadow(painter, surface, CARD_RADIUS, ring=_DOCK_SHADOW_PAD, peak=28.0 if theme.is_dark() else 14.0)
            _paint_crisp_card(self, painter, surface, CARD_RADIUS)


class OverviewDockFrame(QWidget):
    """右侧停靠容器：占据独立右列让聊天与输入卡向左让位，内部圆角卡面贴顶按项数自适应高度。"""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("overviewDockFrame")
        self.setProperty("_codepulseDeferredTheme", True)
        self._rendered_theme_key = (theme.is_dark(), theme.overlay_revision())
        self._refreshing_theme = False
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._right_reserve = ui_px(DOCK_FRAME_MARGINS[2])
        self._layout = QVBoxLayout(self)
        self._sync_margins()
        self._layout.setSpacing(0)
        self.card = _DockCardHost(self)
        self._layout.addWidget(self.card, 0)
        self._layout.addStretch(1)
        mark_deferred_typography(self)
        self.hide()

    def _sync_margins(self) -> None:
        left, top, _right, bottom = DOCK_FRAME_MARGINS
        # 扣除内部投影环留白，保证卡面外缘落位与原边距完全一致且投影/描边零裁切
        self._margins = (
            max(0, ui_px(left) - _DOCK_SHADOW_PAD),
            max(0, ui_px(top) - _DOCK_SHADOW_PAD),
            max(0, self._right_reserve - _DOCK_SHADOW_PAD),
            max(0, ui_px(bottom) - _DOCK_SHADOW_PAD),
        )
        self._layout.setContentsMargins(*self._margins)
        self.setFixedWidth(self.dock_total_width())

    def set_right_reserve(self, right_px: int) -> bool:
        """为停靠槽右侧的窗口边缘滚动条与消息纲要条留出安全间距。"""
        target = max(ui_px(DOCK_FRAME_MARGINS[2]), int(right_px))
        if target == self._right_reserve:
            return False
        self._right_reserve = target
        self._sync_margins()
        return True

    def dock_total_width(self) -> int:
        return ui_px(PANEL_WIDTH) + _DOCK_SHADOW_PAD * 2 + self._margins[0] + self._margins[2]

    def max_card_height(self) -> int:
        avail = self.height() or (self.parentWidget().height() if self.parentWidget() is not None else 600)
        return max(ui_px(120), avail - self._margins[1] - self._margins[3] - _DOCK_SHADOW_PAD * 2)

    def set_card_height(self, height: int) -> None:
        h = max(ui_px(76), min(int(height), self.max_card_height())) + _DOCK_SHADOW_PAD * 2
        if self.card.height() != h or self.card.minimumHeight() != h or self.card.maximumHeight() != h:
            old_rect = self.card.geometry()
            self.card.setFixedHeight(h)
            if self._layout is not None:
                self._layout.activate()
            if self.card.layout() is not None:
                self.card.layout().activate()
            new_rect = self.card.geometry()
            self.card.update()
            if old_rect.isValid() and new_rect.height() < old_rect.height():
                self.update(old_rect.united(new_rect))

    def set_content(self, content: QWidget) -> None:
        self.card.set_content(content)

    def refresh_surface(self) -> None:
        self.card.update()
        self.update()

    def _refresh_theme_palette(self) -> None:
        if getattr(self, "_refreshing_theme", False):
            return
        self._refreshing_theme = True
        try:
            theme.refresh_widgets(self)
            self._rendered_theme_key = (theme.is_dark(), theme.overlay_revision())
            self.refresh_surface()
        finally:
            self._refreshing_theme = False

    def showEvent(self, event) -> None:
        super().showEvent(event)
        sync_deferred_typography_on_show(self)
        if getattr(self, "_rendered_theme_key", None) != (theme.is_dark(), theme.overlay_revision()):
            self._refresh_theme_palette()


class _OverviewPill(QPushButton):
    """抗锯齿渐变发丝描边 + 内高光微胶囊按钮，保持精细窄小轮廓。"""

    def __init__(self, parent: QWidget | None = None):
        super().__init__("", parent)
        self.setObjectName("overviewPill")
        self._hovered = False
        self._pressed = False
        self._compact = False
        self._state = "idle"  # "running" | "waiting" | "failed" | "plan" | "done" | "idle"
        self._plan_done = 0
        self._plan_total = 0
        self._spin_started = time.monotonic()
        self._spin_phase = 0.0
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(33)
        self._anim_timer.timeout.connect(self._tick_spin)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        # 显式锁定微胶囊自身字号与字重，与概览行「审查 / 文件 / 终端」保持一致（13px / weight 400），
        # 并防止主窗口/舞台样式表在 Polish 时将其字体覆写为 15px。
        theme.style_widget(
            self,
            f"QPushButton#overviewPill {{ background:transparent; border:none; padding:0;"
            f" font-family:{_OVERVIEW_FONT_CSS}; font-size:13px; font-weight:400; }}",
        )

    def set_compact(self, compact: bool) -> None:
        if self._compact != compact:
            self._compact = compact
            self.setProperty("compact", compact)
            self._sync_anim_timer()
            self.update()

    def set_state(self, state: str) -> None:
        if self._state != state:
            self._state = state
            if state == "running":
                self._spin_started = time.monotonic()
            self._sync_anim_timer()
            self.update()

    def set_plan_progress(self, done: int, total: int) -> None:
        done_i = max(0, int(done))
        total_i = max(0, int(total))
        if self._plan_done != done_i or self._plan_total != total_i:
            self._plan_done = done_i
            self._plan_total = total_i
            self._sync_anim_timer()
            self.update()

    def setText(self, text: str) -> None:
        super().setText(text)
        self._sync_anim_timer()

    def _sync_anim_timer(self) -> None:
        if self._should_animate():
            if not self._anim_timer.isActive():
                self._spin_started = time.monotonic()
                self._anim_timer.start()
        elif self._anim_timer.isActive():
            self._anim_timer.stop()

    def _tick_spin(self) -> None:
        if not self._should_animate():
            self._anim_timer.stop()
            return
        self._spin_phase = ((time.monotonic() - self._spin_started) / SPINNER_PERIOD) % 1.0
        self.update()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync_anim_timer()

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if not self._hovered and self.rect().contains(event.position().toPoint()):
            self._hovered = True
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self._pressed = False
        self.update()
        super().leaveEvent(event)

    def hideEvent(self, event) -> None:
        self._hovered = False
        self._pressed = False
        self._anim_timer.stop()
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            if not self._hovered:
                self._hovered = True
                self.update()
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            if self._hovered or self._pressed:
                self._hovered = False
                self._pressed = False
                self.update()
        return super().event(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = True
            self.update()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._pressed = False
        self.update()
        super().mouseReleaseEvent(event)

    def _paint_status_dot(self, p: QPainter, cx: float, cy: float, dot_r: float, dot_col: QColor) -> None:
        p.save()
        p.setPen(Qt.PenStyle.NoPen)
        col = QColor(dot_col)
        if not self._hovered and self._state not in {"running", "waiting", "failed", "plan"}:
            col.setAlpha(175)
        p.setBrush(col)
        p.drawEllipse(QPointF(cx, cy), dot_r, dot_r)
        p.restore()

    @staticmethod
    def _metric_font() -> QFont:
        """等宽数字计时字体（Google Sans Code），保证每秒跳动不左右抖动。"""
        load_bundled_fonts()
        f = QFont(CODE_FONT_FAMILY)
        f.setFamilies([CODE_FONT_FAMILY, *UI_FONT_STACK])
        f.setPixelSize(max(10, ui_px(12)))
        f.setWeight(QFont.Weight.Normal)
        f.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        return remember_font(f, 12)

    @classmethod
    def measure_pill_width(cls, text: str, *, compact: bool) -> int:
        f_num = cls._metric_font()
        tw = QFontMetricsF(f_num).horizontalAdvance(text)
        if compact:
            return math.ceil(ui_px(8) + ui_px(5) + ui_px(5) + tw + ui_px(8))
        return math.ceil(ui_px(7) + ui_px(5) + ui_px(6) + tw + ui_px(7))

    def _paint_compact_glyph(self, p: QPainter, w: float, h: float, dot_col: QColor, ink: QColor) -> None:
        """无计数紧凑态：极简任务概览横线 + 角落语义状态点，完全不使用旋转圆圈。"""
        cx, cy = w * 0.5, h * 0.5
        line_w = min(w, h) * 0.42
        x0 = cx - line_w * 0.5
        gap_y = max(3.2, min(w, h) * 0.145)
        stroke_w = max(1.35, float(ui_px(1.4)))

        bar_fg = QColor(ink)
        if not self._hovered:
            bar_fg.setAlpha(225 if theme.is_dark() else 210)
        bar_mid = QColor(bar_fg)
        bar_mid.setAlpha(int(bar_fg.alpha() * 0.68))
        bar_dim = QColor(bar_fg)
        bar_dim.setAlpha(int(bar_fg.alpha() * 0.36))

        p.save()
        if self._plan_total > 0:
            # 有结构化步骤时，三条横线按完成比例逐条点亮，不再画圆环
            frac = max(0.0, min(1.0, self._plan_done / float(self._plan_total)))
            lit = 3 if frac >= 1.0 else (2 if frac >= 0.5 else (1 if frac > 0.0 else 0))
            widths = (line_w, line_w * 0.80, line_w * 0.60)
            for idx, bw in enumerate(widths):
                ly = cy + (idx - 1) * gap_y
                col = bar_fg if idx < lit else bar_dim
                p.setPen(QPen(col, stroke_w, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawLine(QPointF(x0, ly), QPointF(x0 + bw, ly))
        elif self._state == "failed":
            r = min(w, h) * 0.165
            p.setPen(QPen(dot_col, stroke_w, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(QPointF(cx - r, cy - r), QPointF(cx + r, cy + r))
            p.drawLine(QPointF(cx + r, cy - r), QPointF(cx - r, cy + r))
        elif self._state == "done":
            r = min(w, h) * 0.19
            check = QPainterPath()
            check.moveTo(cx - r * 0.95, cy + r * 0.06)
            check.lineTo(cx - r * 0.18, cy + r * 0.78)
            check.lineTo(cx + r * 1.0, cy - r * 0.62)
            p.setPen(
                QPen(
                    bar_fg,
                    stroke_w,
                    Qt.PenStyle.SolidLine,
                    Qt.PenCapStyle.RoundCap,
                    Qt.PenJoinStyle.RoundJoin,
                )
            )
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPath(check)
        else:
            # running / waiting / idle：三条层次分明的极简任务线
            specs = (
                (line_w, bar_fg),
                (line_w * 0.72, bar_mid),
                (line_w * 0.50, bar_dim),
            )
            for idx, (bw, col) in enumerate(specs):
                ly = cy + (idx - 1) * gap_y
                p.setPen(QPen(col, stroke_w, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawLine(QPointF(x0, ly), QPointF(x0 + bw, ly))
        p.restore()

    def _should_animate(self) -> bool:
        # 按钮保持静止克制，不使用旋转圆圈动画
        return False

    def paintEvent(self, event) -> None:
        w = float(self.width())
        h = float(self.height())
        if w <= 2.0 or h <= 2.0:
            return
        dark = theme.is_dark()
        p = QPainter(self)
        if not p.isActive():
            return
        try:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

            text = self.text()
            is_square_compact = self._compact and not text
            has_inner_dot = is_square_compact and self._state in {"running", "waiting", "plan"}
            rect = theme.inside_stroke_rect(p, self.rect(), 1.0 if self._compact else 0.0)

            # 1) 紧凑态保留方圆微标/计数胶囊 1px 描边；展开态为无框极简（静息去框去底，悬停浮现柔和灰底）
            if self._compact:
                radius = float(ui_px(7)) if is_square_compact else rect.height() * 0.5
                if dark:
                    if self._pressed:
                        fill_col = QColor("#252935")
                        rim_col = QColor("#3a3f4f")
                    elif self._hovered:
                        fill_col = QColor("#1e212a")
                        rim_col = QColor("#363b4a")
                    else:
                        fill_col = QColor("#16181f")
                        rim_col = QColor("#2a2e39")
                else:
                    if self._pressed:
                        fill_col = QColor("#e4e7ec")
                        rim_col = QColor("#cbd1da")
                    elif self._hovered:
                        fill_col = QColor("#eceef2")
                        rim_col = QColor("#d0d5dd")
                    else:
                        fill_col = QColor("#f4f5f7")
                        rim_col = QColor("#e1e4e8")
                pen = QPen(rim_col, 1.0)
                pen.setCosmetic(True)
                p.setPen(pen)
                p.setBrush(fill_col)
                p.drawRoundedRect(rect, radius, radius)
            elif self._hovered or self._pressed:
                hover_rect = theme.inside_stroke_rect(p, self.rect(), 0.0)
                if dark:
                    fill_col = QColor(255, 255, 255, 26 if self._pressed else 16)
                else:
                    fill_col = QColor(0, 0, 0, 20 if self._pressed else 12)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(fill_col)
                p.drawRoundedRect(hover_rect, float(ui_px(8)), float(ui_px(8)))

            # 2) 语义状态圆点 + 等宽计时/数字（展开态静息去中文去箭头，悬停提亮并浮现轻柔灰底）
            if dark:
                num_ink = QColor("#e5e7eb" if self._hovered else "#8e9299")
                running_col = QColor(theme.token_color("live"))
            else:
                num_ink = QColor("#1f2329" if self._hovered else "#6e7278")
                running_col = QColor("#18a061")

            dot_col = {
                "running": running_col,
                "waiting": QColor(theme.token_color("warning")),
                "failed": QColor(theme.token_color("danger_ink")),
                "done": QColor(theme.token_color("muted")),
                "plan": QColor(theme.token_color("accent_strong" if dark else "accent")),
                "idle": QColor(theme.token_color("muted")),
            }.get(self._state, QColor(theme.token_color("muted")))

            if is_square_compact:
                p.save()
                if has_inner_dot:
                    # 微向左下移让位框内右上角状态点，保持视觉重心均衡且不碰边
                    p.translate(-1.0, 1.1)
                self._paint_compact_glyph(p, w, h, dot_col, QColor(theme.token_color("ink" if self._hovered else "muted")))
                p.restore()
                if has_inner_dot:
                    dot_r = 2.0
                    dp = QPointF(rect.right() - 5.2, rect.top() + 5.2)
                    p.setPen(Qt.PenStyle.NoPen)
                    p.setBrush(dot_col)
                    p.drawEllipse(dp, dot_r, dot_r)
                return

            f_num = self._metric_font()
            cy = rect.center().y()
            if self._compact:
                pad_l = float(ui_px(8))
                dot_d = float(ui_px(5))
                gap = float(ui_px(5))
                pad_r = float(ui_px(8))
                dot_r = 2.4
                text_ink = theme.token_color("ink")
            else:
                pad_l = float(ui_px(7))
                dot_d = float(ui_px(5))
                gap = float(ui_px(6))
                pad_r = float(ui_px(7))
                dot_r = 2.4
                text_ink = num_ink

            self._paint_status_dot(p, rect.left() + pad_l + dot_d * 0.5, cy, dot_r, dot_col)
            text_x = rect.left() + pad_l + dot_d + gap
            p.setFont(f_num)
            p.setPen(QPen(text_brush(QColor(text_ink)), 0))
            draw_text_centred(
                p,
                QRectF(text_x, rect.top(), max(1.0, rect.right() - text_x - pad_r), rect.height()),
                text,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextSingleLine,
            )
        finally:
            p.end()


class OverviewCapsule(QWidget):
    """聊天区右上角的动态运行态胶囊，替代原先单一后台任务胶囊。"""

    def __init__(self, store: OverviewStore, controller: "OverviewController", parent: QWidget):
        super().__init__(parent)
        self.store = store
        self.controller = controller
        self.compact = False
        self._full_text = ""
        self._last_session_id = ""
        self._had_active_work = False
        self._dismissed_sig = None
        self._linger_sig = None
        self._linger_timer = QTimer(self)
        self._linger_timer.setSingleShot(True)
        self._linger_timer.setInterval(CAPSULE_DONE_LINGER_MS)
        self._linger_timer.timeout.connect(self._on_linger_timeout)
        self.setObjectName("overviewCapsule")

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.pill = _OverviewPill(self)
        self.pill.setObjectName("overviewPill")
        self.pill.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pill.setAccessibleName("任务概览")
        set_ui_height(self.pill, 24)
        self.pill.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.pill.setFont(self._pill_font())
        self.pill.clicked.connect(self._on_pill_clicked)
        outer.addWidget(self.pill)
        self.hide()
        self.sync_theme()

    @staticmethod
    def _pill_font() -> QFont:
        return _OverviewPill._metric_font()

    @staticmethod
    def _resolve_state(snap: OverviewSnapshot) -> str:
        if snap.status_kind == "waiting":
            return "waiting"
        if snap.has_active_work:
            return "running"
        if snap.status_kind == "failed":
            return "failed"
        live_bgs = snap.live_background_tasks
        if live_bgs:
            statuses = {str(getattr(t, "status", "")) for t in live_bgs}
            if "failed" in statuses:
                return "failed"
            if "completed" in statuses:
                return "done"
            return "idle"
        if snap.plan.has_steps:
            return "done" if snap.plan.done_count >= snap.plan.total_count else "plan"
        live_subs = snap.live_subagents
        if live_subs:
            statuses = {str(getattr(s, "status", "")) for s in live_subs}
            if "failed" in statuses:
                return "failed"
            if "completed" in statuses:
                return "done"
            return "idle"
        return "done" if snap.status_kind == "done" else "idle"

    def sync_theme(self) -> None:
        snap = self.store.snapshot
        state = self._resolve_state(snap)
        self.pill.set_state(state)
        self.pill.set_plan_progress(
            snap.plan.done_count if snap.plan.has_steps else 0,
            snap.plan.total_count if snap.plan.has_steps else 0,
        )
        self.pill.set_compact(self.compact)
        self.pill.update()

    def _on_pill_clicked(self) -> None:
        if self._linger_sig is not None:
            self._dismissed_sig = self._linger_sig
            self._linger_timer.stop()
        self.controller.toggle_floating()

    def _on_linger_timeout(self) -> None:
        if self._linger_sig is not None:
            self._dismissed_sig = self._linger_sig
        self.sync()

    @staticmethod
    def _settled_signature(snap: OverviewSnapshot, *, include_completed_plan: bool) -> tuple | None:
        live_bgs = snap.live_background_tasks
        live_subs = snap.live_subagents
        incomplete_plan = snap.plan.has_steps and snap.plan.done_count < snap.plan.total_count
        completed_plan = include_completed_plan and snap.plan.has_steps and not incomplete_plan
        if not (live_bgs or live_subs or completed_plan):
            return None
        return (
            snap.session_id,
            tuple((str(getattr(t, "terminal_id", "")), str(getattr(t, "status", ""))) for t in live_bgs),
            tuple((s.id, s.status) for s in live_subs),
            snap.plan.done_count,
            snap.plan.total_count,
        )

    def _compose_text(self, snap: OverviewSnapshot) -> tuple[str, str]:
        """返回 (完整悬停提示文案, 界面极简等宽数字/计时文案)。"""
        if snap.running_subagents > 0 and snap.running_background > 0:
            full = f"{snap.running_subagents} 子智能体 · {snap.running_background} 后台"
            short = f"{snap.running_subagents + snap.running_background}"
            return full, short
        if snap.running_subagents > 0:
            return f"{snap.running_subagents} 个子智能体运行中", f"{snap.running_subagents}"
        if snap.running_background > 0:
            return f"{snap.running_background} 个后台任务运行中", f"{snap.running_background}"
        if snap.is_busy:
            return f"运行中 {snap.turn_elapsed_text}", snap.turn_elapsed_text
        if snap.plan.has_steps and (snap.plan.done_count < snap.plan.total_count or self._had_active_work):
            return f"进度 {snap.plan.done_count}/{snap.plan.total_count}", f"{snap.plan.done_count}/{snap.plan.total_count}"
        live_bgs = snap.live_background_tasks
        if live_bgs:
            return f"{len(live_bgs)} 个后台任务已完成", f"{len(live_bgs)}"
        live_subs = snap.live_subagents
        if live_subs:
            return f"{len(live_subs)} 个子智能体已完成", f"{len(live_subs)}"
        return "", ""

    def sync(self) -> None:
        snap = self.store.snapshot
        if snap.session_id != self._last_session_id:
            self._last_session_id = snap.session_id
            self._had_active_work = False
            self._dismissed_sig = None
            self._linger_sig = None
            self._linger_timer.stop()

        showing_chat = bool(getattr(self.store.window, "showing_chat", False))
        incomplete_plan = bool(showing_chat and snap.plan.has_steps and snap.plan.done_count < snap.plan.total_count)
        if snap.has_active_work or incomplete_plan:
            self._had_active_work = True
            self._dismissed_sig = None
            self._linger_sig = None
            self._linger_timer.stop()
            settled_sig = None
            has_work = True
        else:
            live_bgs = snap.live_background_tasks
            live_subs = snap.live_subagents if showing_chat else ()
            completed_plan = bool(showing_chat and snap.plan.has_steps and self._had_active_work)
            settled_sig = self._settled_signature(snap, include_completed_plan=completed_plan)
            if not (live_bgs or live_subs or completed_plan):
                self._linger_sig = None
                self._linger_timer.stop()
                has_work = False
            elif settled_sig is not None and settled_sig == self._dismissed_sig:
                self._linger_timer.stop()
                has_work = False
            else:
                state = self._resolve_state(snap)
                if state != "failed":
                    if settled_sig != self._linger_sig:
                        self._linger_sig = settled_sig
                        self._linger_timer.start()
                else:
                    self._linger_sig = settled_sig
                    self._linger_timer.stop()
                has_work = True

        # 概览面板已展开（无论是浮层还是停靠）时自动隐藏胶囊，彻底避免“双窗叠盖露边”
        should_show = has_work and not self.controller.is_open()
        if not should_show:
            if self.isVisible():
                self.hide()
            return
        full_text, short_text = self._compose_text(snap)
        if not full_text:
            self.hide()
            return
        self._full_text = full_text
        self._short_text = short_text
        self.sync_theme()
        if not self.isVisible():
            self.place(force=True)
            self.show()
        else:
            self.place()

    def place(self, *, force: bool = False) -> None:
        parent = self.parentWidget()
        if parent is None or (not force and not self.isVisible()):
            return
        window = self.store.window
        transcript = getattr(window, "transcript", None)
        viewport = transcript.viewport() if transcript is not None else None
        viewport_right = viewport.mapTo(parent, QPoint(viewport.width(), 0)).x() if viewport is not None else 0
        gutter = max(0, parent.width() - viewport_right)
        fw = getattr(window, "file_workspace", None)

        short_text = getattr(self, "_short_text", "") or self._full_text
        short_w = _OverviewPill.measure_pill_width(short_text, compact=False)
        right_panel_open = bool(fw is not None and fw.isVisible())
        if right_panel_open:
            available = max(0, gutter - ui_px(12))
        else:
            available = max(0, parent.width() - ui_px(20))
        compact = short_w > available

        if compact != self.compact:
            self.compact = compact
            self.pill.set_compact(compact)
            set_ui_height(self.pill, 24)
            self.pill.setFont(self._pill_font())
            self.sync_theme()

        if self.compact:
            snap = self.store.snapshot
            badge_n = snap.running_subagents + snap.running_background or len(snap.live_subagents) + len(snap.live_background_tasks)
            if badge_n > 0:
                text = str(badge_n)
                width = max(self.pill.height(), _OverviewPill.measure_pill_width(text, compact=True))
            else:
                text = ""
                width = self.pill.height()
        else:
            text = short_text
            width = short_w

        width = min(width, max(self.pill.height(), parent.width() - ui_px(20)))
        self.pill.setText(text)
        self.pill.setToolTip(self._full_text)
        self.pill.setFixedWidth(width)
        self.setFixedSize(width, self.pill.height())

        right_edge = parent.width() - ui_px(8)
        if transcript is not None and transcript.isVisible():
            bar = transcript.verticalScrollBar() if hasattr(transcript, "verticalScrollBar") else None
            if bar is not None and bar.isVisible():
                right_edge = min(right_edge, bar.mapTo(parent, QPoint(0, 0)).x() - ui_px(8))
        self.move(max(0, right_edge - width), ui_px(8))
        self.raise_()


class OverviewTopbarButton(QPushButton):
    """顶栏常驻「概览」按钮，空闲态亦可一键打开；存在未展开产物时右上角叠印轻量计数角标。"""

    def __init__(self, store: OverviewStore, controller: "OverviewController", parent=None):
        super().__init__("", parent)
        self.store = store
        self.controller = controller
        self._artifact_badge_count = 0
        self.setObjectName("overviewTopbarButton")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("任务概览")
        self.setAccessibleName("打开任务概览")
        self.setFixedSize(28, 28)
        theme.style_widget(
            self,
            "QPushButton#overviewTopbarButton { background:transparent; border:0; border-radius:14px; padding:0; }"
            "QPushButton#overviewTopbarButton:hover { background:@hover; }"
            "QPushButton#overviewTopbarButton:pressed, QPushButton#overviewTopbarButton[open=\"true\"] { background:@selected; }",
        )
        self.clicked.connect(self.controller.toggle)
        self.sync_theme()

    @property
    def artifact_badge_count(self) -> int:
        return self._artifact_badge_count

    def _visible_artifact_count(self) -> int:
        content = getattr(self.controller, "content", None)
        if content is not None and not content.is_section_enabled("artifacts"):
            return 0
        return len(getattr(self.store.snapshot, "artifacts", ()) or ())

    def sync_theme(self) -> None:
        dpr = round(float(self.devicePixelRatioF() or 1.0), 3)
        opened = self.controller.is_open()
        art_count = self._visible_artifact_count()
        badge_count = art_count if (art_count > 0 and not opened) else 0
        self._artifact_badge_count = badge_count

        tip = f"任务概览 · {art_count} 个产物" if art_count > 0 else "任务概览"
        acc = f"打开任务概览，{art_count} 个产物" if art_count > 0 else "打开任务概览"
        if self.toolTip() != tip:
            self.setToolTip(tip)
        if self.accessibleName() != acc:
            self.setAccessibleName(acc)

        color = theme.token("ink")
        key = (color, dpr, opened, badge_count, theme.is_dark(), theme.overlay_revision())
        if getattr(self, "_last_theme_key", None) != key:
            self._last_theme_key = key
            self.setIcon(_svg_icon("overview", color, dpr, 18, stroke=1.6))
            self.setIconSize(QSize(18, 18))
            self.setProperty("open", opened)
            self.style().unpolish(self)
            self.style().polish(self)
            self.update()

    def paintEvent(self, event):
        super().paintEvent(event)
        count = self._artifact_badge_count
        if count <= 0:
            return
        label = "9+" if count > 9 else str(count)
        dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
        dpr_key = round(dpr, 3)
        badge_h = 13.0
        badge_w = 13.0 if len(label) == 1 else 17.0
        bx = max(1.0, float(self.width()) - badge_w - 1.5)
        by = 1.5
        rect = QRectF(bx, by, badge_w, badge_h)
        radius = badge_h / 2.0

        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            if not theme.animation_enabled():
                halo_token = "selected" if self.isDown() else ("hover" if self.underMouse() else "topbar")
                halo_rect = rect.adjusted(-1.0, -1.0, 1.0, 1.0)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(theme.token_color(halo_token))
                p.drawRoundedRect(halo_rect, radius + 1.0, radius + 1.0)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(theme.token_color("accent"))
            p.drawRoundedRect(rect, radius, radius)

            px_size = 9 if len(label) == 1 else 8
            font = _ov_font(px_size, weight=700)
            font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
            ink_cx, ink_cy, _ink_w = _pill_ink_metrics(px_size, 700, label, dpr_key)
            tx = rect.center().x() - ink_cx
            ty = rect.center().y() - ink_cy
            p.setFont(font)
            p.setPen(theme.token_color("accent_ink"))
            p.drawText(QPointF(tx, ty), label)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.DevicePixelRatioChange, QEvent.Type.ParentChange):
            self.sync_theme()


class OverviewController(QObject):
    """协调浮层卡片、右侧停靠槽、动态胶囊与顶栏按钮的唯一控制器。"""

    def __init__(self, window: Any, store: OverviewStore, chat_panel: QWidget, stage: QWidget):
        super().__init__(window)
        self.window = window
        self.store = store
        self.chat_panel = chat_panel
        self.stage = stage
        # 默认采用右侧圆角分栏布局：点击顶栏概览打开时自动将对话与输入框向左居中让位，不遮挡消息；
        # 点击图钉按钮可随时切换为紧凑浮层卡片。
        self._prefer_pinned = True
        self._docked_active = False
        self._dock_suspended = False
        self._floating_open = False
        self._in_dock_sync = False
        self._last_float_geo: tuple[int, int, int, int] | None = None
        self._filter_installed = False
        self._content_dirty = True
        self._content_theme_key = (theme.is_dark(), theme.overlay_revision())

        self.content = OverviewPanelContent(store, self, chat_panel)
        mark_deferred_typography(self.content)
        self.dock_frame = OverviewDockFrame(chat_panel)
        self.floating_card = OverviewFloatingCard(chat_panel)
        # 默认偏好钉住停靠时直接挂在 dock_frame 下，避免首次点击概览按钮时再跨容器重挂引发 QSS 全树重抛光。
        if self._prefer_pinned:
            self.dock_frame.set_content(self.content)
        else:
            self.floating_card.set_content(self.content)

        self.capsule = OverviewCapsule(store, self, stage)
        self.topbar_button = OverviewTopbarButton(store, self)
        self.topbar_button.hide()

        self.store._is_panel_open = self.is_open
        self.store.add_listener(self._on_store_changed)
        self._on_store_changed()

    def sync_chat_mode(self, active: bool) -> None:
        """进入会话才展示顶栏概览入口；回到欢迎页时隐藏入口并收起面板。"""
        if not active:
            self._dock_suspended = False
            self.hide_floating()
            self._deactivate_dock()
        self.topbar_button.setVisible(bool(active))
        self._sync_chrome()

    # ── 状态查询 ──────────────────────────────────────────────────

    def is_docked_visible(self) -> bool:
        return self._docked_active and self.dock_frame.isVisible()

    def is_floating_visible(self) -> bool:
        return self._floating_open and self.floating_card.isVisible()

    def is_open(self) -> bool:
        return self.is_docked_visible() or self.is_floating_visible()

    def is_pinned(self) -> bool:
        return self._prefer_pinned

    # ── 开关与双形态切换 ──────────────────────────────────────────

    def toggle(self) -> None:
        if self.is_open():
            self.close_panel()
        elif self._prefer_pinned:
            if self._can_dock():
                self._activate_dock()
            else:
                self._dock_suspended = True
                self._show_floating_card(pinned_visual=True)
        else:
            self.show_floating()

    def toggle_floating(self) -> None:
        if self.is_floating_visible():
            self.hide_floating()
        elif self.is_docked_visible():
            self.close_panel()
        else:
            self.show_floating()

    def toggle_pinned(self) -> None:
        if self._prefer_pinned:
            self._prefer_pinned = False
            self._dock_suspended = False
            self._deactivate_dock()
            self.show_floating()
        else:
            self._prefer_pinned = True
            self._dock_suspended = False
            if self._can_dock():
                self.hide_floating()
                self._activate_dock()
            else:
                # 空间暂不足时保留偏好：先以「已钉住暂挂」浮层保留显示，加宽后自动停靠
                self._dock_suspended = True
                self._show_floating_card(pinned_visual=True)
                setter = getattr(self.window, "_set_status", None)
                if callable(setter):
                    setter("当前窗口较窄，概览暂以浮层展示，加宽后将自动停靠", timeout_ms=2600)
        self._sync_chrome()

    def _show_floating_card(self, *, pinned_visual: bool, refresh_data: bool = True) -> None:
        if self._docked_active or self.dock_frame.isVisible():
            self._deactivate_dock(reflow=False)
        self.floating_card.set_content(self.content)
        self._ensure_content_theme()
        self.content.set_pinned_visual(pinned_visual)
        self._floating_open = True
        if refresh_data:
            self.store.refresh()
            self.store.request_diff_refresh()
            self.content.render(self.store.snapshot)
            self._content_dirty = False
        elif self._content_dirty:
            self.content.render(self.store.snapshot)
            self._content_dirty = False
        self.place_floating(force=True)
        self.floating_card.show()
        self.floating_card.raise_()
        self._install_dismiss_filter()
        self._sync_chrome()

    def show_floating(self) -> None:
        self._prefer_pinned = False
        self._dock_suspended = False
        self._deactivate_dock()
        self._show_floating_card(pinned_visual=False)

    def _close_floating_widget(self) -> bool:
        self.content._close_more_menu()
        if not self._floating_open and not self.floating_card.isVisible():
            return False
        self._floating_open = False
        self.floating_card.hide()
        self._remove_dismiss_filter()
        return True

    def hide_floating(self) -> None:
        self._dock_suspended = False
        if self._close_floating_widget():
            self._sync_chrome()

    def close_panel(self) -> None:
        self._dock_suspended = False
        self._deactivate_dock()
        self.hide_floating()
        self._sync_chrome()

    def _can_dock(self) -> bool:
        avail = self.chat_panel.width()
        return avail >= self.dock_frame.dock_total_width() + ui_px(STAGE_MIN_WIDTH)

    def _activate_chat_layout(self) -> None:
        lay = self.chat_panel.layout()
        if lay is not None:
            lay.activate()

    def _reflow_stage_now(self) -> None:
        if self._in_dock_sync:
            return
        self._in_dock_sync = True
        try:
            self._activate_chat_layout()
            layout_stage = getattr(self.window, "_layout_stage", None)
            if callable(layout_stage):
                layout_stage()
        finally:
            self._in_dock_sync = False

    def _desired_right_reserve(self) -> int:
        return DOCK_SCROLL_RESERVE

    def sync_right_reserve(self) -> bool:
        changed = self.dock_frame.set_right_reserve(self._desired_right_reserve())
        if changed and self._docked_active and self.dock_frame.isVisible():
            self._reflow_stage_now()
        return changed

    def _activate_dock(self, *, reflow: bool = True) -> None:
        self.dock_frame.set_right_reserve(self._desired_right_reserve())
        self.dock_frame.setFixedWidth(self.dock_frame.dock_total_width())
        self.dock_frame.set_content(self.content)
        self._ensure_content_theme()
        self.content.set_pinned_visual(True)
        self._docked_active = True
        self._dock_suspended = False
        self.dock_frame.show()
        self.store.refresh()
        self.store.request_diff_refresh()
        self.content.render(self.store.snapshot)
        self._content_dirty = False
        if reflow:
            self._reflow_stage_now()
        else:
            self._activate_chat_layout()
        self.place_docked()
        self._sync_chrome()

    def _deactivate_dock(self, *, reflow: bool = True) -> None:
        was_visible = self._docked_active or self.dock_frame.isVisible()
        self._docked_active = False
        if self.dock_frame.isVisible():
            self.content._close_more_menu()
            self.dock_frame.hide()
        if was_visible:
            if reflow:
                self._reflow_stage_now()
            else:
                self._activate_chat_layout()

    # ── 布局、窄屏让位与主题同步 ──────────────────────────────────

    def sync_dock_visibility(self, *, reflow_stage: bool = False) -> bool:
        """根据当前 chat_panel 宽度决定停靠栏是否让位或恢复；返回是否发生切换。"""
        if self._in_dock_sync or not self._prefer_pinned:
            return False
        can_dock = self._can_dock()
        if can_dock and self._dock_suspended and not self._docked_active:
            # 只有未打开其他浮层、或当前正处于因窄屏暂挂的浮层时才恢复停靠
            if not self._floating_open or self._prefer_pinned:
                self._close_floating_widget()
                self._activate_dock(reflow=reflow_stage)
                return True
        if not can_dock and self._docked_active:
            self._dock_suspended = True
            self._deactivate_dock(reflow=reflow_stage)
            # 停靠让位时保持悬浮展示，避免一拖窄右侧栏就整块消失
            self._show_floating_card(pinned_visual=True, refresh_data=False)
            return True
        return False

    def relayout(self) -> None:
        # 1. 处理停靠态窄屏自动让位 / 宽屏自动恢复（若已在 _layout_stage 顶部同步过则此处无动作）
        self.sync_dock_visibility(reflow_stage=True)
        # 2. 更新胶囊、停靠卡高度与浮层几何
        self.capsule.place()
        if self._docked_active and self.dock_frame.isVisible():
            self.place_docked()
        if self._floating_open and self.floating_card.isVisible():
            self.place_floating()

    @staticmethod
    def _leaf_height(w: QWidget) -> int:
        msh = w.minimumSizeHint().height() if w.sizePolicy().verticalPolicy() != QSizePolicy.Policy.Ignored else 0
        h = max(0, w.sizeHint().height(), msh, w.minimumHeight())
        if w.maximumHeight() < 16777215:
            h = min(h, w.maximumHeight())
        return h

    @staticmethod
    def _measure_layout_height(layout) -> int:
        """递归精确累加当前真正可见子项的自然高度，跳过隐藏子项及其冗余间距。"""
        if layout is None:
            return 0
        is_horiz = isinstance(layout, QHBoxLayout)
        total = 0
        visible_n = 0
        for i in range(layout.count()):
            item = layout.itemAt(i)
            if item is None or item.spacerItem() is not None:
                continue
            w = item.widget()
            child_h = 0
            if w is not None:
                if w.isHidden():
                    continue
                if isinstance(w, RevealScrollArea):
                    child_h = OverviewController._leaf_height(w)
                elif w.layout() is not None and not isinstance(
                    w,
                    (
                        _QuickActionRow,
                        _SectionHeader,
                        _SubagentRow,
                        _OverviewBgTaskRow,
                        _ArtifactItemRow,
                        _PlanStepRow,
                        _ToolCallRow,
                    ),
                ):
                    child_h = OverviewController._measure_layout_height(w.layout())
                else:
                    child_h = OverviewController._leaf_height(w)
                visible_n += 1
            elif item.layout() is not None:
                child_h = OverviewController._measure_layout_height(item.layout())
                if child_h > 0:
                    visible_n += 1
            if child_h > 0:
                total = max(total, child_h) if is_horiz else (total + child_h)
        if visible_n == 0:
            return 0
        m = layout.contentsMargins()
        sp = 0 if is_horiz else max(0, layout.spacing())
        return total + m.top() + m.bottom() + max(0, visible_n - 1) * sp

    def _compute_card_height(self, max_h: int) -> int:
        root = self.content.layout()
        rm = root.contentsMargins()
        hm = self.content._header_layout.contentsMargins()
        header_h = max(
            ui_px(26),
            self.content.title_label.sizeHint().height(),
            self.content.pin_button.height(),
            self.content.more_button.height(),
        ) + hm.top() + hm.bottom()
        body_lay = self.content.body.layout()
        visible_body_h = self._measure_layout_height(body_lay)
        if body_lay is not None:
            visible_body_h = max(visible_body_h, body_lay.minimumSize().height())
        return min(
            max_h,
            max(ui_px(76), rm.top() + header_h + max(0, root.spacing()) + visible_body_h + rm.bottom()),
        )

    def place_docked(self) -> None:
        if not self._docked_active or not self.dock_frame.isVisible():
            return
        self.content.sync_inner_layouts()
        self.dock_frame.set_card_height(self._compute_card_height(self.dock_frame.max_card_height()))
        self.content.sync_layout_now()

    def place_floating(self, *, force: bool = False) -> None:
        parent = self.chat_panel
        if parent is None:
            return
        self.content.sync_inner_layouts()
        card_w = min(ui_px(PANEL_WIDTH), max(ui_px(252), parent.width() - ui_px(24)))
        max_h = max(ui_px(220), parent.height() - ui_px(18))

        # 精确求和当前真正可见内容高度（标题行 + 可见分区 + 精确边距），底部严丝合缝贴齐最后一行
        card_h = self._compute_card_height(max_h)

        total_w = card_w + POPUP_MARGIN * 2
        total_h = card_h + POPUP_MARGIN * 2

        card_top = ui_px(8)
        right_edge = parent.width() - ui_px(10)
        transcript = getattr(self.window, "transcript", None)
        if transcript is not None and transcript.isVisible():
            bar = transcript.verticalScrollBar() if hasattr(transcript, "verticalScrollBar") else None
            if bar is not None and bar.isVisible():
                bar_right = bar.mapTo(parent, QPoint(bar.width(), 0)).x()
                handle_w = getattr(bar, "HANDLE_WIDTH", 5) + getattr(bar, "HANDLE_RIGHT_GAP", 2)
                bar_visual_left = bar_right - handle_w
                if bar_visual_left > card_w:
                    right_edge = min(right_edge, bar_visual_left - ui_px(6))

        # 窄栏/右侧工作区展开时，消息与气泡右缘贴近边沟，浮层卡片直接对齐对话阅读列最右侧边缘，
        # 避免正文从卡片右侧探出；宽窗下仍保留右上角贴边落位。
        compose = getattr(self.window, "compose_group", None)
        if (
            compose is not None
            and compose.isVisible()
            and compose.width() > 0
            and getattr(self.window, "showing_chat", False)
        ):
            compose_right = compose.mapTo(parent, QPoint(compose.width(), 0)).x()
            if card_w < compose_right and 0 < (parent.width() - compose_right) <= ui_px(56):
                right_edge = min(right_edge, compose_right)

        x = max(-POPUP_MARGIN + ui_px(6), right_edge - card_w - POPUP_MARGIN)
        y = max(-POPUP_MARGIN + ui_px(6), card_top - POPUP_MARGIN)
        geo = (int(x), int(y), int(total_w), int(total_h))
        if not force and geo == self._last_float_geo:
            self.content.sync_layout_now()
            return
        self._last_float_geo = geo
        old_rect = self.floating_card.geometry()
        new_rect = QRect(*geo)
        self.floating_card.setGeometry(new_rect)
        if self.floating_card.layout() is not None:
            self.floating_card.layout().activate()
        self.content.sync_layout_now()
        self.floating_card.raise_()
        self.floating_card.update()
        if old_rect.isValid() and (new_rect.height() < old_rect.height() or new_rect.width() < old_rect.width()):
            parent.update(old_rect.united(new_rect))

    def _ensure_content_theme(self) -> None:
        sync_deferred_typography_on_show(self.content)
        key = (theme.is_dark(), theme.overlay_revision())
        if getattr(self, "_content_theme_key", None) != key:
            theme.refresh_widgets(self.content)
            self.content.sync_theme()
            self._content_theme_key = key

    def refresh_theme(self) -> None:
        if self.dock_frame.isVisible() or self.floating_card.isVisible():
            self.content.sync_theme()
            self._content_theme_key = (theme.is_dark(), theme.overlay_revision())
        else:
            self._content_theme_key = None
        self.capsule.sync_theme()
        self.topbar_button.sync_theme()
        if self.floating_card.isVisible():
            self.floating_card.update()
        if self.dock_frame.isVisible():
            self.dock_frame.refresh_surface()

    def _on_store_changed(self) -> None:
        snap = self.store.snapshot
        docked = self._docked_active and self.dock_frame.isVisible()
        floating = self._floating_open and self.floating_card.isVisible()
        tick_only = bool(getattr(self.store, "_last_change_tick_only", False))
        session_switch = bool(getattr(self.store, "_last_change_session_switch", False))
        turn_started = bool(getattr(self.store, "_last_change_turn_started", False))
        if docked or floating or (not tick_only and not session_switch and not turn_started):
            self.content.render(snap)
            self._content_dirty = False
        else:
            self._content_dirty = True
        self.capsule.sync()
        self.topbar_button.sync_theme()
        if docked:
            self.place_docked()
        if floating:
            self.place_floating()

    def _sync_chrome(self) -> None:
        self.capsule.sync()
        self.topbar_button.sync_theme()

    # ── 点击外部 / Esc 收起浮层 ───────────────────────────────────

    def _install_dismiss_filter(self) -> None:
        if self._filter_installed:
            return
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
            self._filter_installed = True

    def _remove_dismiss_filter(self) -> None:
        if not self._filter_installed:
            return
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        self._filter_installed = False

    def eventFilter(self, obj, event):
        if not self._floating_open or not self.floating_card.isVisible():
            return False
        etype = event.type()
        if etype == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            self.hide_floating()
            return True
        if etype == QEvent.Type.MouseButtonPress:
            # 钉住态只是因空间不足临时悬浮时，点击聊天区/工作台或拖动分隔条不应把概览收掉
            if self._prefer_pinned and self._dock_suspended:
                return False
            # 点击卡片内、触发按钮、弹出菜单/对话框或任何面板拖拽分隔条时绝不收起
            if QApplication.activePopupWidget() is not None or QApplication.activeModalWidget() is not None:
                return False
            fw = getattr(self.window, "file_workspace", None)
            guards = (
                self.floating_card,
                self.capsule,
                self.topbar_button,
                getattr(fw, "divider", None),
                getattr(self.window, "navigation_resize", None),
                getattr(self.window, "window_resize", None),
            )
            gpos = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else event.globalPos()
            for guard in guards:
                if guard is not None and guard.isVisible():
                    local = guard.mapFromGlobal(gpos)
                    if guard.rect().contains(local):
                        return False
            self.hide_floating()
        return False

    def shutdown(self) -> None:
        self.content._close_more_menu()
        self._remove_dismiss_filter()
        self.store.remove_listener(self._on_store_changed)
        self.content._anim_timer.stop()
        self.capsule.pill._anim_timer.stop()
