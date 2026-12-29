"""Live model throughput badge and compact '会话统计' popover card."""
from __future__ import annotations

import math
import sys

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QImage, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_typography import ui_px
from codepulse.font_catalog import UI_FONT_STACK_CSS
from codepulse.session_telemetry import (
    SessionTelemetry,
    TelemetrySummary,
    format_duration_cn,
    format_speed_recent,
    format_speed_tps,
    format_ttft_cn,
)
from codepulse.usage_stats import format_cost_usd, format_tokens_compact


def _speed_green() -> QColor:
    return QColor("#5cb874") if theme.is_dark() else QColor("#3f8f29")


def _tabular_font(font: QFont) -> QFont:
    """Enable OpenType tabular numerals ('tnum') so changing digits never wobble horizontally."""
    f = QFont(font)
    try:
        f.setFeature(QFont.Tag.fromString("tnum"), 1)
    except Exception:
        pass
    return f


def _draw_speedometer(painter: QPainter, rect: QRectF, color: QColor, *, tps: float = 0.0) -> None:
    """Draw a crisp circular speedometer gauge icon matching the 12px ContextRing scale."""
    cx, cy = rect.center().x(), rect.center().y()
    r = min(rect.width(), rect.height()) / 2.0 - 0.6
    if r <= 1.0:
        return

    outer_pen = QPen(color, 1.45)
    outer_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(outer_pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawEllipse(QPointF(cx, cy), r, r)

    arc_col = QColor(color)
    arc_col.setAlpha(115)
    arc_pen = QPen(arc_col, 1.15)
    arc_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(arc_pen)
    ir = r * 0.62
    painter.drawArc(QRectF(cx - ir, cy - ir, ir * 2.0, ir * 2.0), 215 * 16, -250 * 16)

    if tps > 0.0:
        frac = min(1.0, max(0.08, tps / 350.0))
        deg = 215.0 - frac * 245.0
    else:
        deg = -18.0
    rad = math.radians(deg)
    needle_len = r * 0.56
    nx = cx + needle_len * math.cos(rad)
    ny = cy - needle_len * math.sin(rad)

    needle_pen = QPen(color, 1.3)
    needle_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(needle_pen)
    painter.drawLine(QPointF(cx, cy), QPointF(nx, ny))

    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(color)
    painter.drawEllipse(QPointF(cx, cy), 1.35, 1.35)


class SessionStatsPopup(QWidget):
    """Compact '会话统计' floating card anchored above SpeedMeter."""

    RADIUS = 14
    CARD_WIDTH = 264

    def __init__(self, app_window, parent=None) -> None:
        super().__init__(parent if parent is not None else app_window)
        self.app_window = app_window
        self.setProperty("_codepulseDeferredTheme", True)
        self.setProperty("_codepulseStandaloneStyle", True)
        self.setVisible(False)
        self.setFixedWidth(self.CARD_WIDTH)

        root = QVBoxLayout(self)
        root.setContentsMargins(13, 10, 13, 10)
        root.setSpacing(5)

        self._title = QLabel("会话统计", self)
        self._title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        root.addWidget(self._title)

        self._rows: list[tuple[QLabel, QLabel]] = []

        def _add_kv_row(label_text: str) -> QLabel:
            row = QWidget(self)
            hl = QHBoxLayout(row)
            hl.setContentsMargins(0, 0, 0, 0)
            hl.setSpacing(8)
            k_lbl = QLabel(label_text, row)
            k_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            v_lbl = QLabel("-", row)
            v_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            v_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            hl.addWidget(k_lbl, 0)
            hl.addWidget(v_lbl, 1)
            root.addWidget(row)
            self._rows.append((k_lbl, v_lbl))
            return v_lbl

        self._turns_val = _add_kv_row("轮次 / 步数")
        self._model_val = _add_kv_row("实际模型")
        self._tokens_val = _add_kv_row("累计 Token")
        self._cost_val = _add_kv_row("API 参考费用")
        self._avg_speed_val = _add_kv_row("平均速度")
        self._peak_speed_val = _add_kv_row("峰值速度")
        self._recent_speed_val = _add_kv_row("最近速度")
        self._cache_hit_val = _add_kv_row("缓存命中")

        self._divider = QFrame(self)
        self._divider.setFixedHeight(1)
        root.addSpacing(2)
        root.addWidget(self._divider)
        root.addSpacing(2)

        self._model_time_val = _add_kv_row("模型用时")
        self._tool_time_val = _add_kv_row("工具用时")
        self._ttft_val = _add_kv_row("首 Token 延迟")

        self._last_anchor: QPoint | None = None
        self._style_key: tuple | None = None
        self._sync_ink()
        from codepulse.desktop.theme.desktop_scaling import mark_deferred_typography
        mark_deferred_typography(self)

    def set_summary(self, summary: TelemetrySummary) -> None:
        self._sync_ink()
        self._turns_val.setText(f"{summary.turns} / {summary.steps}")

        model_txt = summary.actual_model or "-"
        fm = QFontMetricsF(self._model_val.font())
        elided_model = fm.elidedText(model_txt, Qt.TextElideMode.ElideRight, 172.0)
        self._model_val.setText(elided_model)
        self._model_val.setToolTip(model_txt if elided_model != model_txt else "")

        self._tokens_val.setText(
            format_tokens_compact(summary.total_tokens) if summary.total_tokens > 0 else "0"
        )
        self._tokens_val.setToolTip(
            f"含 {summary.undated_tokens:,} 个缺少明细的历史 Token，未计入速度和费用估算。"
            if summary.undated_tokens else ""
        )
        self._cost_val.setText(format_cost_usd(summary.cost_usd))
        self._avg_speed_val.setText(format_speed_tps(summary.avg_tps) if summary.avg_tps > 0 else "-")
        self._peak_speed_val.setText(format_speed_tps(summary.peak_tps) if summary.peak_tps > 0 else "-")
        self._recent_speed_val.setText(format_speed_recent(summary.latest_tps))
        self._cache_hit_val.setText(
            f"{summary.cache_hit_rate * 100:.1f}%" if summary.cache_hit_rate is not None else "-"
        )
        self._model_time_val.setText(format_duration_cn(summary.model_ms))
        self._tool_time_val.setText(format_duration_cn(summary.tool_ms))
        self._ttft_val.setText(format_ttft_cn(summary.avg_ttft_ms))

        hint_h = self.sizeHint().height()
        if not self.isVisible() or self.height() != hint_h:
            layout = self.layout()
            if layout is not None:
                layout.activate()
            self.adjustSize()

    def show_at(self, anchor: QPoint) -> None:
        self._last_anchor = QPoint(anchor)
        self._sync_ink()
        hint_h = self.sizeHint().height()
        if not self.isVisible() or self.height() != hint_h:
            self.adjustSize()
        window = self.parentWidget()
        x = anchor.x() - self.width() // 2
        y = anchor.y() - self.height() - 10
        if window is not None:
            x = max(8, min(x, window.width() - self.width() - 8))
            y = max(8, min(y, window.height() - self.height() - 8))
        moved = self.x() != x or self.y() != y
        if moved:
            self.move(x, y)
        if not self.isVisible():
            self.update()
            self.raise_()
            self.show()
        elif moved:
            self.update()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        from codepulse.desktop.theme.desktop_scaling import sync_deferred_typography_on_show
        sync_deferred_typography_on_show(self)
        self._sync_ink()

    def _sync_ink(self) -> None:
        ink = theme.token("ink")
        muted = theme.token("muted")
        border = theme.token("border")
        font_css = UI_FONT_STACK_CSS
        scale_key = round(float(typography.ui_scale()), 3)
        key = (ink, muted, border, font_css, scale_key)
        if self._style_key == key:
            return
        self._style_key = key
        val_font = _tabular_font(typography.control_font(11.0))
        val_font.setWeight(QFont.Weight.Medium)
        theme.apply_stylesheet(
            self._title,
            f"background:transparent; border:none; color:{muted}; font-size:10px; font-weight:500; font-family:{font_css};",
        )
        for k_lbl, v_lbl in self._rows:
            theme.apply_stylesheet(
                k_lbl,
                f"background:transparent; border:none; color:{muted}; font-size:11px; font-weight:400; font-family:{font_css};",
            )
            v_lbl.setFont(val_font)
            theme.apply_stylesheet(
                v_lbl,
                f"background:transparent; border:none; color:{ink}; font-size:11px; font-weight:500; font-family:{font_css};",
            )
        self._divider.setStyleSheet(f"background:{border}; border:none;")

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect())
            if theme.animation_enabled():
                path = QPainterPath()
                path.addRoundedRect(rect, self.RADIUS, self.RADIUS)
                theme.paint_animation_backdrop(self, painter, rect, self.RADIUS, path=path)
                theme.paint_surface(
                    painter, rect, self.RADIUS,
                    fill=theme.animation_surface_color(), border="border_strong",
                )
                return
            theme.paint_surface(painter, rect, self.RADIUS, fill=theme.token_color("sheet"), border="border")


class SpeedMeter(QWidget):
    """Composer toolbar speed pill displaying live/latest tok/s and '会话统计' popup."""

    ICON_SIZE = 12.0

    def __init__(self, window, parent=None) -> None:
        super().__init__(parent)
        self.app_window = window
        self._compact = False
        self._speed_tps: float = 0.0
        self._streaming: bool = False
        self._stalled: bool = False
        self._pinned = False
        self._click_away = False
        self._text: str = "-- tok/s"
        self.setProperty("composerCompact", True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName("模型速度")
        self.popup = SessionStatsPopup(self.app_window)

        self._live_timer = QTimer(self)
        self._live_timer.setInterval(200)
        self._live_timer.timeout.connect(self._on_live_tick)

        self._sync_size()

    def _meter_font(self):
        font = _tabular_font(typography.control_font(11.5))
        font.setWeight(font.Weight.Medium)
        return font

    def _nominal_half_width(self) -> int:
        font = self._meter_font()
        fm = QFontMetricsF(font, self)
        w = int(round(8.0 + self.ICON_SIZE + 5.0 + fm.horizontalAdvance("00.0 tok/s") + 8.0))
        return w // 2

    def _popup_anchor(self) -> QPoint:
        """Anchor relative to SpeedMeter's stable right edge so digit-count changes never shift the popup."""
        right_pt = self.mapTo(self.app_window, QPoint(self.width(), 0))
        if self._compact:
            return QPoint(right_pt.x() - self.width() // 2, right_pt.y())
        return QPoint(right_pt.x() - self._nominal_half_width(), right_pt.y())

    def _width_sample_text(self, text: str) -> str:
        """Use a fixed-digit template per magnitude so digits never cause pill wobble or dead gap."""
        if not text or text.startswith("--"):
            return "-- tok/s"
        num_part = text.split(" ", 1)[0]
        if "." in num_part:
            whole, frac = num_part.split(".", 1)
            return f"{'0' * len(whole)}.{'0' * len(frac)} tok/s"
        return text

    def expanded_size_hint(self) -> QSize:
        font = self._meter_font()
        fm = QFontMetricsF(font, self)
        sample = self._width_sample_text(self._text)
        text_w = max(fm.horizontalAdvance(self._text), fm.horizontalAdvance(sample))
        w = int(round(8.0 + self.ICON_SIZE + 5.0 + text_w + 8.0))
        h = ui_px(28)
        return QSize(w, h)

    def sizeHint(self) -> QSize:
        if self._compact:
            s = ui_px(28)
            return QSize(s, s)
        return self.expanded_size_hint()

    def refresh_typography(self) -> None:
        self._align_cache = {}
        self._sync_size()
        self.popup._sync_ink()
        if self.popup.isVisible():
            self.popup.show_at(self._popup_anchor())
        self.update()

    def set_compact(self, compact: bool) -> None:
        flag = bool(compact)
        if flag != self._compact:
            self._compact = flag
            self.setToolTip(f"模型速度：{self._text}" if flag else "")
            self._sync_size()
            self.update()

    def _sync_size(self) -> None:
        sz = self.sizeHint()
        if self.width() != sz.width() or self.height() != sz.height():
            self.setFixedSize(sz)

    def _device_y_phase(self, device_dy: float | None = None) -> float:
        if device_dy is None:
            win = self.window()
            if win is not None and win is not self:
                dpr = float(self.devicePixelRatioF() or 1.0)
                device_dy = float(self.mapTo(win, QPoint(0, 0)).y()) * dpr
            else:
                device_dy = 0.0
        phase = round((float(device_dy) % 1.0) * 16.0) / 16.0
        return 0.0 if phase >= 1.0 or phase < 0.0 else phase

    def _text_alignment(self, text: str, dpr: float, dy_phase: float) -> tuple[float, float]:
        """Match ContextRing._percent_alignment so icon and text share the exact optical center."""
        height = float(self.height())
        font = self._meter_font()
        cache = getattr(self, "_align_cache", None)
        if cache is None:
            cache = {}
            self._align_cache = cache
        key = (font.key(), round(dpr, 3), round(dy_phase, 4), text, round(height, 2))
        cached = cache.get(key)
        if cached is not None:
            return cached

        path = QPainterPath()
        path.addText(0.0, 0.0, font, text)
        pb = path.boundingRect()
        line_centre = height / 2.0
        if pb.isEmpty():
            result = (line_centre, line_centre)
            cache[key] = result
            return result

        raw_baseline = line_centre - (pb.top() + pb.bottom()) / 2.0
        baseline_y = round(raw_baseline * dpr) / dpr if dpr > 0 else raw_baseline
        icon_center_y = line_centre

        w_px = max(16, int(math.ceil(pb.width() * dpr)) + 12)
        h_px = max(16, int(math.ceil((height + 2.0) * dpr)))
        probe = QImage(w_px, h_px, QImage.Format.Format_ARGB32_Premultiplied)
        probe.setDevicePixelRatio(dpr)
        probe.fill(0)
        with QPainter(probe) as p:
            p.translate(0.0, dy_phase / dpr)
            p.setFont(font)
            p.setPen(QColor(255, 255, 255))
            p.drawText(QPointF(2.0, baseline_y), text)
        raw = bytes(probe.constBits())
        stride = probe.bytesPerLine()
        span = probe.width() * 4
        alpha_offset = 3 if sys.byteorder == "little" else 0
        row_alphas = [
            max(raw[y * stride + alpha_offset : y * stride + span : 4], default=0)
            for y in range(probe.height())
        ]
        peak = max(row_alphas) if row_alphas else 0
        if peak > 0:
            threshold = peak * 0.4
            active = [y for y, alpha in enumerate(row_alphas) if alpha >= threshold]
            if active:
                text_mid_px = (active[0] + active[-1]) / 2.0 - dy_phase
                icon_center_y = (text_mid_px + 0.5) / dpr

        if len(cache) >= 64:
            cache.clear()
        result = (baseline_y, icon_center_y)
        cache[key] = result
        return result

    def _current_telemetry(self) -> SessionTelemetry:
        telemetry = getattr(self.app_window, "_session_telemetry", None)
        if isinstance(telemetry, SessionTelemetry):
            return telemetry
        telemetry = SessionTelemetry()
        self.app_window._session_telemetry = telemetry
        return telemetry

    def _current_summary(self) -> TelemetrySummary:
        from codepulse.desktop.chat.desktop_conversations import count_user_turns

        telemetry = self._current_telemetry()
        conv = getattr(self.app_window, "conversation", None)
        history = getattr(conv, "history", ()) or ()
        turns = count_user_turns(history, len(history)) if history else 0
        providers = getattr(self.app_window, "providers", None) or ()
        p_idx = int(getattr(self.app_window, "provider_index", 0) or 0)
        cfg = providers[p_idx] if 0 <= p_idx < len(providers) else None
        fallback_model = str(getattr(cfg, "model", "") or "")
        return telemetry.snapshot(turns=turns, fallback_model=fallback_model)

    def _on_live_tick(self) -> None:
        telemetry = self._current_telemetry()
        if not telemetry.in_flight and not self.popup.isVisible():
            self._live_timer.stop()
            return
        self.refresh()

    def refresh(self) -> None:
        telemetry = self._current_telemetry()
        tps = telemetry.current_speed_tps()
        streaming = telemetry.is_streaming_live()
        stalled = telemetry.is_streaming_stalled()
        new_text = format_speed_tps(tps)
        changed = (
            abs(tps - self._speed_tps) >= 0.05
            or streaming != self._streaming
            or stalled != self._stalled
            or new_text != self._text
        )
        self._speed_tps = tps
        self._streaming = streaming
        self._stalled = stalled
        self._text = new_text
        self._sync_size()
        if stalled:
            self.setAccessibleDescription(f"等待模型新输出，最近速度 {new_text}")
            self.setToolTip(f"等待模型新输出 · 最近 {new_text}")
        else:
            self.setAccessibleDescription(f"当前模型速度 {new_text}")
            self.setToolTip(f"模型速度：{new_text}" if self._compact else "")
        if changed:
            self.update()
        if telemetry.in_flight or self.popup.isVisible():
            if not self._live_timer.isActive() and self.isVisible():
                self._live_timer.start()
        elif self._live_timer.isActive():
            self._live_timer.stop()
        if self.popup.isVisible():
            # Only refresh values here; avoid re-anchoring between setFixedSize() and
            # the parent layout pass (moveEvent re-anchors once geometry has settled).
            self.popup.set_summary(self._current_summary())

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            hovered = self.underMouse()
            if hovered:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("composer_hover"))
                area = theme.inside_stroke_rect(painter, self.rect(), 2.0)
                painter.drawRoundedRect(area, area.height() / 2.0, area.height() / 2.0)

            active_col = (
                _speed_green()
                if (self._speed_tps > 0.0 and not self._stalled)
                else theme.token_color("ink" if hovered else "muted")
            )
            icon_sz = float(self.ICON_SIZE)
            if self._compact:
                ix = (self.width() - icon_sz) / 2.0
                iy = (self.height() - icon_sz) / 2.0
                _draw_speedometer(painter, QRectF(ix, iy, icon_sz, icon_sz), active_col, tps=self._speed_tps)
                return

            dpr = float(self.devicePixelRatioF() or 1.0)
            dy_phase = self._device_y_phase(painter.deviceTransform().dy())
            baseline_y, icon_center_y = self._text_alignment(self._text, dpr, dy_phase)
            ix = 8.0
            iy = icon_center_y - icon_sz / 2.0
            _draw_speedometer(painter, QRectF(ix, iy, icon_sz, icon_sz), active_col, tps=self._speed_tps)

            font = self._meter_font()
            painter.setFont(font)
            painter.setPen(active_col)
            painter.drawText(QPointF(ix + icon_sz + 5.0, baseline_y), self._text)

    def show_popup(self) -> None:
        from codepulse.desktop.theme.desktop_tooltip import hide_active_tooltip

        hide_active_tooltip()
        ring = getattr(self.app_window, "context_ring", None)
        if getattr(ring, "popup", None) is not None and ring.popup.isVisible():
            ring.hide_popup()
        self.popup.set_summary(self._current_summary())
        self.popup.show_at(self._popup_anchor())
        if self._pinned:
            self._arm_click_away()
        if not self._live_timer.isActive() and self._current_telemetry().in_flight:
            self._live_timer.start()

    def hide_popup(self) -> None:
        self._pinned = False
        self._disarm_click_away()
        rect = self.popup.geometry()
        self.popup.hide()
        parent = self.popup.parentWidget()
        if parent is not None:
            parent.update(rect)

    def pin_popup(self) -> None:
        if self._pinned:
            self.hide_popup()
            return
        self._pinned = True
        self.show_popup()

    def is_pinned(self) -> bool:
        return self._pinned

    def _arm_click_away(self) -> None:
        if self._click_away:
            return
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
            self._click_away = True

    def _disarm_click_away(self) -> None:
        if not self._click_away:
            return
        self._click_away = False
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)

    def _owns_press(self, watched, event) -> bool:
        widget = watched if isinstance(watched, QWidget) else None
        while widget is not None:
            if widget is self or widget is self.popup:
                return True
            widget = widget.parentWidget()
        position = getattr(event, "globalPosition", None)
        if not callable(position):
            return False
        point = position().toPoint()
        if self.rect().contains(self.mapFromGlobal(point)):
            return True
        popup = self.popup
        return popup.isVisible() and popup.rect().contains(popup.mapFromGlobal(point))

    def eventFilter(self, watched, event):
        etype = event.type()
        if etype in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick):
            if not self._owns_press(watched, event):
                self.hide_popup()
        elif etype == QEvent.Type.Wheel:
            if not self._owns_press(watched, event):
                self.hide_popup()
        elif etype == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            self.hide_popup()
        return super().eventFilter(watched, event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if (event.button() == Qt.MouseButton.LeftButton
                and self.rect().contains(event.position().toPoint())):
            self.pin_popup()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def enterEvent(self, event) -> None:
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self.update()
        super().leaveEvent(event)

    def hideEvent(self, event) -> None:
        self._live_timer.stop()
        self.hide_popup()
        super().hideEvent(event)

    def moveEvent(self, event) -> None:
        if self.popup.isVisible():
            self.popup.show_at(self._popup_anchor())
        super().moveEvent(event)

    def event(self, event):
        if event.type() == QEvent.Type.ToolTip and not self._compact:
            from codepulse.desktop.theme.desktop_tooltip import hide_active_tooltip
            hide_active_tooltip()
            return True
        return super().event(event)
