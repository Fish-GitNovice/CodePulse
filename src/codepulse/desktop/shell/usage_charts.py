"""Usage heatmap, provider health and distribution charts."""
from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFontMetricsF, QPainter, QPen
from PySide6.QtWidgets import QSizePolicy, QToolTip, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import set_ui_height, ui_px
from codepulse.desktop.theme.desktop_ui import ui_font
from codepulse.usage_stats import (
    format_cost_usd, format_tokens_exact, HEATMAP_DAYS, HEATMAP_SLOTS, ModelHealthRow,
)


class BlueUsageHeatmap(QWidget):
    """PowerTools-style 29-day x 7-row square blue intensity heatmap."""

    _SLOT_LABELS = (
        "00:00-03:25",
        "03:25-06:50",
        "06:50-10:15",
        "10:15-13:40",
        "13:40-17:05",
        "17:05-20:30",
        "20:30-24:00",
    )

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._dates: tuple[str, ...] = ()
        self._grid: tuple[tuple[tuple[int, int, float], ...], ...] = ()
        self._metric: str = "tokens"
        self._cells: list[tuple[QRectF, int, int]] = []
        self._hover_cell: tuple[int, int] | None = None
        set_ui_height(self, 146)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def refresh_typography(self) -> None:
        set_ui_height(self, 146)
        self.update()

    def set_data(
        self,
        dates: tuple[str, ...],
        grid: tuple[tuple[tuple[int, int, float], ...], ...],
        *,
        metric: str = "tokens",
    ) -> None:
        self._dates = dates
        self._grid = grid
        self._metric = metric
        self._cells = []
        self._hover_cell = None
        self.update()

    def set_metric(self, metric: str) -> None:
        self._metric = metric
        self.update()

    def leaveEvent(self, event) -> None:
        if self._hover_cell is not None:
            self._hover_cell = None
            self.update()
        QToolTip.hideText()
        super().leaveEvent(event)

    def _cell_value(self, slot_i: int, day_i: int) -> float:
        if slot_i >= len(self._grid) or day_i >= len(self._grid[slot_i]):
            return 0.0
        tok, req, cost = self._grid[slot_i][day_i]
        if self._metric == "requests":
            return float(req)
        if self._metric == "cost":
            return float(cost)
        return float(tok)

    def mouseMoveEvent(self, event) -> None:
        pos = event.position()
        hit: tuple[int, int] | None = None
        for rect, slot_i, day_i in self._cells:
            if rect.contains(pos):
                hit = (slot_i, day_i)
                break
        if hit != self._hover_cell:
            self._hover_cell = hit
            self.update()
        if hit is not None:
            s_i, d_i = hit
            if 0 <= s_i < len(self._grid) and 0 <= d_i < len(self._grid[s_i]):
                d_str = self._dates[d_i] if d_i < len(self._dates) else ""
                slot_lbl = self._SLOT_LABELS[s_i] if s_i < len(self._SLOT_LABELS) else ""
                tok, req, cost = self._grid[s_i][d_i]
                tip = (
                    f"{d_str}  {slot_lbl}\n"
                    f"Token：{format_tokens_exact(tok)}\n"
                    f"请求：{req} 次 · 费用：{format_cost_usd(cost if cost > 0 else None)}"
                )
                QToolTip.showText(event.globalPosition().toPoint(), tip, self)
            else:
                QToolTip.hideText()
        else:
            QToolTip.hideText()
        super().mouseMoveEvent(event)

    @staticmethod
    def _ramp_colors() -> tuple[QColor, ...]:
        if theme.is_dark():
            return (
                QColor("#252833"),
                QColor("#1a3260"),
                QColor("#1e4794"),
                QColor("#2563eb"),
                QColor("#3b82f6"),
                QColor("#60a5fa"),
            )
        return (
            QColor("#eceef2"),
            QColor("#c7dbf7"),
            QColor("#93b9ef"),
            QColor("#5e91e3"),
            QColor("#376fd6"),
            QColor("#2459bf"),
        )

    def _level_color(self, value: float, peak: float) -> QColor:
        ramp = self._ramp_colors()
        if value <= 0 or peak <= 0:
            return ramp[0]
        ratio = value / peak
        if ratio < 0.12:
            return ramp[1]
        if ratio < 0.30:
            return ramp[2]
        if ratio < 0.55:
            return ramp[3]
        if ratio < 0.80:
            return ramp[4]
        return ramp[5]

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            cols = len(self._dates) or HEATMAP_DAYS
            rows = len(self._grid) or HEATMAP_SLOTS
            axis_h = 20.0
            avail_w = max(80.0, float(self.width()) - 2.0)
            avail_h = max(56.0, float(self.height()) - axis_h - 4.0)

            # True rounded squares matching PowerTools' iconic heatmap grid
            gap_y = 3.0
            cell_w_max = (avail_w - 3.0 * (cols - 1)) / cols
            cell_h_max = (avail_h - gap_y * (rows - 1)) / rows
            cell = max(5.0, min(14.5, cell_w_max, cell_h_max))
            gap_x = min(4.5, max(2.5, (avail_w - cols * cell) / max(1, cols - 1)))
            grid_w = cols * cell + (cols - 1) * gap_x
            grid_h = rows * cell + (rows - 1) * gap_y
            origin_x = 1.0 + max(0.0, (avail_w - grid_w) / 2.0)
            top_y = max(2.0, (avail_h - grid_h) / 2.0)

            peak = 0.0
            for s_i in range(rows):
                for d_i in range(cols):
                    v = self._cell_value(s_i, d_i)
                    if v > peak:
                        peak = v

            self._cells = []
            for s_i in range(rows):
                y = top_y + s_i * (cell + gap_y)
                for d_i in range(cols):
                    x = origin_x + d_i * (cell + gap_x)
                    rect = QRectF(x, y, cell, cell)
                    self._cells.append((rect, s_i, d_i))
                    val = self._cell_value(s_i, d_i)
                    is_hov = self._hover_cell == (s_i, d_i)
                    painter.setPen(QPen(theme.token_color("ink"), 1.2) if is_hov else Qt.PenStyle.NoPen)
                    painter.setBrush(self._level_color(val, peak))
                    painter.drawRoundedRect(rect, 2.5, 2.5)

            # Bottom X-axis date ticks aligned to grid columns (11/20  11/27  12/04  12/11  12/18)
            if self._dates:
                painter.setFont(ui_font(10.5, 400))
                painter.setPen(theme.token_color("faint"))
                tick_y = top_y + grid_h + 4.0
                tick_indices = list(range(0, cols, 7))
                if (cols - 1) not in tick_indices:
                    tick_indices.append(cols - 1)
                for i, d_i in enumerate(tick_indices):
                    d_str = self._dates[d_i]
                    lbl = f"{d_str[5:7]}/{d_str[8:10]}" if len(d_str) >= 10 else d_str
                    x = origin_x + d_i * (cell + gap_x)
                    if i == 0:
                        painter.drawText(QRectF(origin_x, tick_y, 50.0, 16.0), Qt.AlignmentFlag.AlignLeft, lbl)
                    elif i == len(tick_indices) - 1:
                        painter.drawText(QRectF(origin_x + grid_w - 50.0, tick_y, 50.0, 16.0), Qt.AlignmentFlag.AlignRight, lbl)
                    else:
                        painter.drawText(QRectF(x + cell / 2.0 - 25.0, tick_y, 50.0, 16.0), Qt.AlignmentFlag.AlignCenter, lbl)


class ModelHealthTimeline(QWidget):
    """PowerTools-style per-model 29-day green/red/gray health status bar grid."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._rows: tuple[ModelHealthRow, ...] = ()
        self._cells: list[tuple[QRectF, int, int]] = []
        self._hover_cell: tuple[int, int] | None = None
        self._loading: bool = False
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        set_ui_height(self, 146)

    def refresh_typography(self) -> None:
        set_ui_height(self, 146)
        self.update()

    def set_loading(self, loading: bool) -> None:
        flag = bool(loading)
        if flag != self._loading:
            self._loading = flag
            self.update()

    def set_rows(self, rows: tuple[ModelHealthRow, ...]) -> None:
        self._rows = rows[:6]
        self._cells = []
        self._hover_cell = None
        self._loading = False
        self.update()

    def leaveEvent(self, event) -> None:
        if self._hover_cell is not None:
            self._hover_cell = None
            self.update()
        QToolTip.hideText()
        super().leaveEvent(event)

    def mouseMoveEvent(self, event) -> None:
        pos = event.position()
        hit: tuple[int, int] | None = None
        for rect, r_i, d_i in self._cells:
            if rect.contains(pos):
                hit = (r_i, d_i)
                break
        if hit != self._hover_cell:
            self._hover_cell = hit
            self.update()
        if hit is not None:
            r_i, d_i = hit
            if 0 <= r_i < len(self._rows) and 0 <= d_i < len(self._rows[r_i].days):
                row = self._rows[r_i]
                day_str, ok_cnt, err_cnt = row.days[d_i]
                tot = ok_cnt + err_cnt
                if tot == 0:
                    tip = f"{row.display_name} · {day_str}\n当日无请求"
                else:
                    tip = f"{row.display_name} · {day_str}\n成功 {ok_cnt} 次 · 错误 {err_cnt} 次（{ok_cnt / tot * 100:.1f}%）"
                QToolTip.showText(event.globalPosition().toPoint(), tip, self)
            else:
                QToolTip.hideText()
        else:
            QToolTip.hideText()
        super().mouseMoveEvent(event)

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            w = float(self.width())
            if not self._rows:
                painter.setFont(ui_font(12, 400))
                painter.setPen(theme.token_color("faint"))
                msg = "正在加载模型健康记录…" if self._loading else "所选时间范围内暂无模型请求记录"
                painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, msg)
                return

            name_font = ui_font(12, 400)
            name_fm = QFontMetricsF(name_font)
            rate_font = ui_font(11.5, 500)
            longest_name = max((name_fm.horizontalAdvance(r.display_name) for r in self._rows), default=120.0)
            rate_w = float(ui_px(38))
            min_grid_w = max(float(ui_px(150)), w * 0.34)
            max_name_w = max(float(ui_px(140)), min(float(ui_px(340)), w - min_grid_w - rate_w - float(ui_px(18))))
            name_w = min(max(float(ui_px(110)), longest_name + 6.0), max_name_w)
            grid_x = name_w + float(ui_px(10))
            grid_w = max(80.0, w - grid_x - rate_w - float(ui_px(8)))
            count = len(self._rows)
            row_h = min(float(ui_px(25)), max(float(ui_px(20)), (float(self.height()) - 4.0) / max(1, count)))
            gap = 2.8
            # Auto-pick recent N days (up to 29) that keep every health block a crisp true square!
            min_sq = 8.5
            max_fit = max(8, min(HEATMAP_DAYS, int((grid_w + gap) // (min_sq + gap))))
            cols = max_fit
            cell = min(float(ui_px(13.5)), row_h - 8.0, (grid_w - gap * (cols - 1)) / cols)
            used_grid_w = cols * cell + (cols - 1) * gap
            start_x = grid_x + max(0.0, (grid_w - used_grid_w) / 2.0)
            total_h = count * row_h
            start_y = max(2.0, (float(self.height()) - total_h) / 2.0)

            col_idle = QColor("#272a35") if theme.is_dark() else QColor("#eceef2")
            col_ok = QColor("#5d9968") if theme.is_dark() else QColor("#22c55e")
            col_err = QColor("#de5c63") if theme.is_dark() else QColor("#ef4444")
            ink_soft = theme.token_color("ink_soft")
            muted = theme.token_color("muted")

            self._cells = []
            offset_day = HEATMAP_DAYS - cols
            for r_i, row in enumerate(self._rows):
                ry = start_y + r_i * row_h
                painter.setFont(name_font)
                painter.setPen(ink_soft)
                shown = name_fm.elidedText(row.display_name, Qt.TextElideMode.ElideRight, name_w)
                painter.drawText(
                    QRectF(0.0, ry, name_w, row_h),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    shown,
                )

                cy = ry + (row_h - cell) / 2.0
                for col_i in range(cols):
                    d_i = offset_day + col_i
                    if d_i >= len(row.days):
                        continue
                    _day_str, ok_cnt, err_cnt = row.days[d_i]
                    cx = start_x + col_i * (cell + gap)
                    rect = QRectF(cx, cy, cell, cell)
                    self._cells.append((rect, r_i, d_i))
                    if err_cnt > 0:
                        fill = col_err
                    elif ok_cnt > 0:
                        fill = col_ok
                    else:
                        fill = col_idle
                    is_hov = self._hover_cell == (r_i, d_i)
                    painter.setPen(QPen(theme.token_color("ink"), 1.2) if is_hov else Qt.PenStyle.NoPen)
                    painter.setBrush(fill)
                    painter.drawRoundedRect(rect, 2.5, 2.5)

                painter.setFont(rate_font)
                painter.setPen(muted)
                painter.drawText(
                    QRectF(w - rate_w, ry, rate_w, row_h),
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    f"{int(round(row.success_rate * 100))}%",
                )


class _DonutChartWidget(QWidget):
    """Crisp anti-aliased PowerTools donut ring with centered primary value & sub-label."""

    def __init__(self, diameter: int = 126, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._design_diameter = diameter
        self._segments: list[tuple[float, QColor, str]] = []
        self._center_value = "0"
        self._center_label = ""
        self.setFixedSize(ui_px(diameter), ui_px(diameter))

    def refresh_typography(self) -> None:
        self.setFixedSize(ui_px(self._design_diameter), ui_px(self._design_diameter))
        self.update()

    def set_data(self, segments: list[tuple[float, QColor, str]], center_value: str, center_label: str) -> None:
        self._segments = [(s, c, lbl) for s, c, lbl in segments if s > 0]
        self._center_value = center_value
        self._center_label = center_label
        self.update()

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            w, h = float(self.width()), float(self.height())
            thickness = max(9.0, min(13.5, w * 0.092))
            pad = thickness / 2.0 + 3.0
            rect = QRectF(pad, pad, w - pad * 2.0, h - pad * 2.0)

            track = theme.token_color("border") if theme.is_dark() else QColor("#eef0f4")
            pen_track = QPen(track, thickness)
            pen_track.setCapStyle(Qt.PenCapStyle.FlatCap)
            painter.setPen(pen_track)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(rect)

            total = sum(s for s, _, _ in self._segments)
            drawn: list[tuple[float, float]] = []
            if total > 0:
                start_deg = 90.0  # 12 o'clock, sweeping clockwise (negative span in Qt)
                for share, col, _lbl in self._segments:
                    frac = share / total
                    span_deg = -360.0 * frac
                    if abs(span_deg) < 0.8:
                        continue
                    pen = QPen(col, thickness)
                    pen.setCapStyle(Qt.PenCapStyle.FlatCap)
                    painter.setPen(pen)
                    painter.drawArc(rect, int(round(start_deg * 16)), int(round(span_deg * 16)))
                    drawn.append((start_deg, span_deg))
                    start_deg += span_deg

                # Crisp radial gap at 12 o'clock / between substantial segments (never obscuring <4° slivers)
                if drawn:
                    sep_col = QColor("#131418") if theme.is_dark() else QColor("#ffffff")
                    sep_pen = QPen(sep_col, 1.8)
                    sep_pen.setCapStyle(Qt.PenCapStyle.FlatCap)
                    painter.setPen(sep_pen)
                    cx, cy = w / 2.0, h / 2.0
                    r_in = rect.width() / 2.0 - thickness / 2.0 - 0.8
                    r_out = rect.width() / 2.0 + thickness / 2.0 + 0.8
                    for idx, (seg_start, seg_span) in enumerate(drawn):
                        prev_span = drawn[idx - 1][1]
                        if len(drawn) == 1 or (abs(seg_span) >= 4.0 and abs(prev_span) >= 4.0):
                            rad = math.radians(seg_start)
                            painter.drawLine(
                                QPointF(cx + r_in * math.cos(rad), cy - r_in * math.sin(rad)),
                                QPointF(cx + r_out * math.cos(rad), cy - r_out * math.sin(rad)),
                            )

            # Centered value + unit label
            inner_w = max(40.0, w - thickness * 2.0 - 10.0)
            n_chars = len(self._center_value)
            val_size = 18.5 if n_chars <= 6 else (15.5 if n_chars <= 8 else 13.5)
            painter.setFont(ui_font(val_size, 700))
            painter.setPen(theme.token_color("ink") if theme.is_dark() else QColor("#18181b"))
            painter.drawText(
                QRectF((w - inner_w) / 2.0, h / 2.0 - 20.0, inner_w, 24.0),
                Qt.AlignmentFlag.AlignCenter,
                self._center_value,
            )
            painter.setFont(ui_font(11.0, 400))
            painter.setPen(theme.token_color("faint") if theme.is_dark() else QColor("#71717a"))
            painter.drawText(
                QRectF((w - inner_w) / 2.0, h / 2.0 + 6.0, inner_w, 16.0),
                Qt.AlignmentFlag.AlignCenter,
                self._center_label,
            )
