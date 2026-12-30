"""Per-project activity and model table rows."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QSizePolicy, QToolTip, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import set_ui_height, ui_px
from codepulse.usage_stats import (
    format_cost_usd, format_tokens_compact, format_tokens_exact, HEATMAP_DAYS, ProjectUsageRow,
)

from codepulse.desktop.shell.usage_surface import _paint_card_row_hover
from codepulse.desktop.shell.usage_metrics import _ColorDot, _ElidedLabel, _ExternalLinkIconButton
from codepulse.desktop.shell.usage_charts import BlueUsageHeatmap


class _ProjectActivityStrip(QWidget):
    """29-day mini blue activity bar strip inside each project sub-card."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._dates: tuple[str, ...] = ()
        self._values: tuple[float, ...] = ()
        self._metric: str = "tokens"
        self._cells: list[tuple[QRectF, int]] = []
        self._hover_idx = -1
        self.setFixedHeight(ui_px(13))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(True)

    def set_values(self, dates: tuple[str, ...], values: tuple[float, ...], metric: str) -> None:
        self._dates = dates
        self._values = values
        self._metric = metric
        self._cells = []
        self._hover_idx = -1
        self.update()

    def leaveEvent(self, event) -> None:
        if self._hover_idx != -1:
            self._hover_idx = -1
            self.update()
        QToolTip.hideText()
        super().leaveEvent(event)

    def mouseMoveEvent(self, event) -> None:
        pos = event.position()
        hit = -1
        for rect, idx in self._cells:
            if rect.contains(pos):
                hit = idx
                break
        if hit != self._hover_idx:
            self._hover_idx = hit
            self.update()
        if 0 <= hit < len(self._values):
            d_str = self._dates[hit] if hit < len(self._dates) else ""
            val = self._values[hit]
            if self._metric == "requests":
                v_txt = f"{int(val)} 次请求"
            elif self._metric == "cost":
                v_txt = format_cost_usd(val if val > 0 else None)
            else:
                v_txt = f"{format_tokens_exact(int(val))} tokens"
            QToolTip.showText(event.globalPosition().toPoint(), f"{d_str}\n{v_txt}", self)
        else:
            QToolTip.hideText()
        super().mouseMoveEvent(event)

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            cols = len(self._values) or HEATMAP_DAYS
            avail_w = max(40.0, float(self.width()) - 2.0)
            cell_h = max(6.0, float(self.height()) - 2.0)
            gap = max(2.5, min(4.2, avail_w * 0.007))
            cell_w = max(3.0, (avail_w - gap * (cols - 1)) / cols)
            origin_x = 1.0
            peak = max(self._values, default=0.0)
            dark = theme.is_dark()
            if dark:
                active_ramp = BlueUsageHeatmap._ramp_colors()[1:]
                idle_col = QColor("#272a35")
            else:
                active_ramp = (
                    QColor("#a3c2ed"),
                    QColor("#7ba6e6"),
                    QColor("#568bdb"),
                    QColor("#3a72cf"),
                    QColor("#255ec2"),
                )
                idle_col = QColor("#ededf0")

            self._cells = []
            for i in range(cols):
                val = self._values[i] if i < len(self._values) else 0.0
                x = origin_x + i * (cell_w + gap)
                rect = QRectF(x, 1.0, cell_w, cell_h)
                self._cells.append((rect, i))
                if val <= 0 or peak <= 0:
                    fill = idle_col
                else:
                    r = (val / peak) ** 0.65
                    if r < 0.16:
                        fill = active_ramp[0]
                    elif r < 0.36:
                        fill = active_ramp[1]
                    elif r < 0.58:
                        fill = active_ramp[2]
                    elif r < 0.82:
                        fill = active_ramp[3]
                    else:
                        fill = active_ramp[4]
                painter.setPen(QPen(theme.token_color("ink"), 1.1) if i == self._hover_idx else Qt.PenStyle.NoPen)
                painter.setBrush(fill)
                painter.drawRoundedRect(rect, 2.5, 2.5)


class _ProjectRowCard(QFrame):
    """Rounded sub-card displaying one project's share, counts & 29-day activity strip."""

    def __init__(
        self,
        row: ProjectUsageRow,
        color: QColor,
        dates: tuple[str, ...],
        metric: str,
        share: float,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        set_ui_height(self, 60)
        col = QVBoxLayout(self)
        col.setContentsMargins(ui_px(14), ui_px(9), ui_px(14), ui_px(9))
        col.setSpacing(ui_px(7))
        self._col = col

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(ui_px(6))
        self._top = top

        name_lbl = _ElidedLabel(row.project_name, objectName="usageProjectName", parent=self, compact=True)
        dot = _ColorDot(color, name_lbl, width=10, parent=self)
        top.addWidget(dot)
        top.addWidget(name_lbl)

        pct_lbl = QLabel(f"{share * 100:.1f}%", objectName="usageMuted")
        top.addWidget(pct_lbl)
        top.addStretch(1)

        if metric == "requests":
            main_txt = f"{format_tokens_compact(row.requests)} 次"
            sub_txt = format_tokens_compact(row.total_tokens)
            vals = tuple(float(v) for v in row.daily_requests)
        elif metric == "cost":
            main_txt = format_cost_usd(row.cost_usd if row.cost_usd > 0 else None)
            sub_txt = f"{format_tokens_compact(row.requests)} 次"
            vals = row.daily_cost
        else:
            main_txt = format_tokens_compact(row.total_tokens)
            sub_txt = f"{format_tokens_compact(row.requests)} 次"
            vals = tuple(float(v) for v in row.daily_tokens)

        val_lbl = QLabel(main_txt, objectName="usageProjectValue")
        top.addWidget(val_lbl)
        sub_lbl = QLabel(sub_txt, objectName="usageMuted")
        top.addWidget(sub_lbl)
        self.open_btn = _ExternalLinkIconButton(self)
        self.open_btn.setToolTip(f"打开 {row.project_name}")
        top.addWidget(self.open_btn)
        col.addLayout(top)

        strip = _ProjectActivityStrip(self)
        strip.set_values(dates, vals, metric)
        col.addWidget(strip)

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            radius = float(ui_px(10))
            if theme.is_dark():
                fill = QColor("#181a21")
                border = QColor("#232632")
                rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
                painter.setBrush(fill)
                painter.setPen(QPen(border, 1.0))
                painter.drawRoundedRect(rect, radius, radius)
            else:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor("#fafafa"))
                painter.drawRoundedRect(QRectF(self.rect()), radius, radius)


class _TableRowWidget(QWidget):
    """Interactive table row with subtle full-width hover fill."""

    def __init__(self, parent: QWidget | None = None, *, header: bool = False) -> None:
        super().__init__(parent)
        self._header = header
        self._hovered = False
        self._round_bottom = False
        set_ui_height(self, 34 if header else 44)
        if not header:
            self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def set_round_bottom(self, enabled: bool) -> None:
        flag = bool(enabled)
        if flag != self._round_bottom:
            self._round_bottom = flag
            if self._hovered:
                self.update()

    def event(self, event) -> bool:
        if not self._header:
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

    def paintEvent(self, event) -> None:
        if not self._hovered or self._header:
            return
        with QPainter(self) as painter:
            _paint_card_row_hover(
                painter,
                QRectF(self.rect()),
                card_radius=12,
                round_bottom=self._round_bottom,
            )
