"""PowerTools-inspired Token Usage, Health, Cost & Speed analytics dashboard."""
from __future__ import annotations

from datetime import date, datetime, timedelta
import math
import os
from pathlib import Path
import time

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, QSize, QThreadPool, QTimer, Qt, Signal, Slot
from PySide6.QtGui import QColor, QFontMetricsF, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolTip,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import (
    POPUP_MARGIN,
    arm_trigger_replay_guard,
    clamp_popup_to_screen,
    paint_popup_shadow,
    popup_card_border,
    register_hover_popup,
    settle_popup_trigger,
    unregister_hover_popup,
)
from codepulse.desktop.theme.desktop_scaling import (
    hold_typography,
    mark_deferred_typography,
    sync_deferred_typography_on_show,
)
from codepulse.desktop.theme.desktop_scrollbars import RevealScrollBar, install_reveal_scrollbars
from codepulse.desktop.theme.desktop_typography import (
    control_font,
    draw_text_centred,
    set_ui_height,
    set_ui_size,
    ui_px,
    ui_scale,
)
from codepulse.desktop.theme.desktop_ui import HoverTrackMixin, ui_font
from codepulse.desktop.theme.svg_icon import REFRESH_ICON_SVG, render_svg, wrap_body
from codepulse.desktop.workspace.desktop_workspace_data import WorkspaceJob
from codepulse.glass.surface import window_corner_radius, window_surface_path
from codepulse import userdirs
from codepulse.usage_stats import (
    HEATMAP_DAYS,
    HEATMAP_SLOTS,
    ModelHealthRow,
    ProjectUsageRow,
    RANGE_CHOICES,
    UsageDataset,
    UsageEvent,
    UsageScanResult,
    UsageSummary,
    format_cost_usd,
    format_tokens_compact,
    format_tokens_exact,
    load_usage_snapshot,
    save_usage_snapshot,
    scan_usage_dataset,
    summarize_usage,
)

_USAGE_SNAPSHOT_NAME = "usage_snapshot.json"


def collect_usage_projects(window) -> list[tuple[Path, str]]:
    registry = getattr(window, "project_registry", None)
    projects: list[tuple[Path, str]] = []
    if registry is not None:
        general = getattr(registry, "general_project", None)
        if general is not None:
            projects.append((Path(general), "默认工作区"))
        for path in registry.ordered_projects():
            if general is not None and Path(path) == Path(general):
                continue
            projects.append((Path(path), registry.display_name(path)))
    current = getattr(window, "project", None)
    if current is not None:
        name = (
            "默认工作区"
            if registry is not None and Path(current) == Path(getattr(registry, "general_project", ""))
            else (registry.display_name(current) if registry is not None else Path(current).name)
        )
        projects.append((Path(current), name))
    return projects


def _snapshot_path() -> Path | None:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    return userdirs.path(_USAGE_SNAPSHOT_NAME)

# PowerTools series palette: cobalt blue first, then amber, emerald, violet, rose, slate
_SERIES_COLORS_DARK = (
    "#5b8def",  # cobalt blue
    "#e5a93c",  # warm amber
    "#3cc680",  # emerald
    "#9d76f3",  # violet
    "#e05d7c",  # rose
    "#6b7280",  # slate
)
_SERIES_COLORS_LIGHT = (
    "#406ee0",  # cobalt royal blue
    "#c7753d",  # warm amber
    "#10b981",  # emerald
    "#7c3aed",  # violet
    "#e11d48",  # rose
    "#64748b",  # slate
)


def _series_color(index: int) -> QColor:
    palette = _SERIES_COLORS_DARK if theme.is_dark() else _SERIES_COLORS_LIGHT
    return QColor(palette[index % len(palette)])


def _blue_accent() -> QColor:
    return QColor("#5b8def") if theme.is_dark() else QColor("#3b69da")


def _green_accent() -> QColor:
    return QColor("#4ade80") if theme.is_dark() else QColor("#16a34a")


def _red_accent() -> QColor:
    return QColor("#f87171") if theme.is_dark() else QColor("#dc2626")


def _card_row_path(
    rect: QRectF,
    *,
    card_radius: int = 12,
    inset: float = 1.0,
    round_top: bool = False,
    round_bottom: bool = False,
) -> QPainterPath:
    """Build a flush row path inside a rounded card's border (flat edges against dividers)."""
    half_h = rect.height() / (2.0 if (round_top and round_bottom) else 1.0)
    r = max(0.0, min(float(ui_px(card_radius)) - 0.5 * inset, rect.width() / 2.0, half_h))
    rt = r if round_top else 0.0
    rb = r if round_bottom else 0.0
    left, top, right, bottom = rect.left(), rect.top(), rect.right(), rect.bottom()
    path = QPainterPath()
    if rt > 0:
        path.moveTo(left + rt, top)
        path.lineTo(right - rt, top)
        path.arcTo(QRectF(right - 2 * rt, top, 2 * rt, 2 * rt), 90.0, -90.0)
    else:
        path.moveTo(left, top)
        path.lineTo(right, top)
    if rb > 0:
        path.lineTo(right, bottom - rb)
        path.arcTo(QRectF(right - 2 * rb, bottom - 2 * rb, 2 * rb, 2 * rb), 0.0, -90.0)
        path.lineTo(left + rb, bottom)
        path.arcTo(QRectF(left, bottom - 2 * rb, 2 * rb, 2 * rb), -90.0, -90.0)
    else:
        path.lineTo(right, bottom)
        path.lineTo(left, bottom)
    if rt > 0:
        path.lineTo(left, top + rt)
        path.arcTo(QRectF(left, top, 2 * rt, 2 * rt), 180.0, -90.0)
    path.closeSubpath()
    return path


def _paint_card_row_hover(
    painter: QPainter,
    rect: QRectF,
    *,
    card_radius: int = 12,
    inset: float = 1.0,
    round_top: bool = False,
    round_bottom: bool = False,
    color: QColor | None = None,
) -> None:
    """Paint flush hover fill inside a rounded card (arc center matches _paint_card's 0.5px stroke)."""
    if rect.width() <= 0 or rect.height() <= 0:
        return
    painter.save()
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(theme.token_color("hover") if color is None else color)
    if round_top or round_bottom:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.drawPath(
            _card_row_path(
                rect,
                card_radius=card_radius,
                inset=inset,
                round_top=round_top,
                round_bottom=round_bottom,
            )
        )
    else:
        painter.drawRect(rect)
    painter.restore()


def _paint_card(widget: QFrame, painter: QPainter, *, radius: int = 12) -> None:
    r = float(ui_px(radius))
    if theme.paint_animation_surface(widget, painter, widget.rect(), int(r), hover=False):
        return
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    fill = QColor("#131418") if theme.is_dark() else QColor("#ffffff")
    border = QColor("#23252d") if theme.is_dark() else QColor("#e6e6e6")
    rect = QRectF(widget.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
    painter.setBrush(fill)
    painter.setPen(QPen(border, 1.0))
    painter.drawRoundedRect(rect, r, r)


class _SurfaceCard(QFrame):
    """Consistent monochrome rounded card matching CodePulse workbench surfaces."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("usageCard")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            _paint_card(self, painter)


# ── PowerTools Range Dropdown & Single-Month Date Range Calendar ─────────────

_CN_MONTHS: tuple[str, ...] = (
    "一月", "二月", "三月", "四月", "五月", "六月",
    "七月", "八月", "九月", "十月", "十一月", "十二月",
)


def _add_months(year: int, month: int, delta: int) -> tuple[int, int]:
    total = year * 12 + (month - 1) + delta
    return total // 12, total % 12 + 1


def _date_minutes_to_ts(d: date, minutes: int) -> float:
    base = datetime(d.year, d.month, d.day, 0, 0, 0)
    return (base + timedelta(minutes=max(0, min(1440, int(minutes))))).timestamp()


class _CustomDatePillButton(HoverTrackMixin, QPushButton):
    """PowerTools-style clock + date-range pill ('🕒 2026/12/17 - 2026/12/18')."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._open = False
        self.setObjectName("usageCustomDatePill")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setFont(ui_font(12.5, 500))
        self.setFixedHeight(ui_px(34))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet("QPushButton { background:transparent; border:none; padding:0; }")
        self._sync_width()

    def refresh_typography(self) -> None:
        self.setFont(ui_font(12.5, 500))
        self.setFixedHeight(ui_px(34))
        self._sync_width()
        self.update()

    def set_open(self, is_open: bool) -> None:
        flag = bool(is_open)
        if flag != self._open:
            self._open = flag
            self.update()

    def setText(self, text: str) -> None:  # noqa: N802
        super().setText(text)
        self._sync_width()
        self.update()

    def _sync_width(self) -> None:
        fm = QFontMetricsF(ui_font(12.5, 500))
        text_w = fm.horizontalAdvance(self.text())
        self.setFixedWidth(max(ui_px(160), int(round(text_w)) + ui_px(48)))

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            r = rect.height() / 2.0
            hovered = self._hovered or self._open
            if theme.is_dark():
                fill = QColor("#1a1c24") if hovered else QColor("#131418")
                border = QColor("#52586b") if self._open else (QColor("#383d4b") if hovered else QColor("#282b36"))
            else:
                fill = QColor("#f3f3f3") if hovered else QColor("#ffffff")
                border = QColor("#a8a8a8") if self._open else (QColor("#cccccc") if hovered else QColor("#e2e2e2"))
            painter.setBrush(fill)
            painter.setPen(QPen(border, 1.0))
            painter.drawRoundedRect(rect, r, r)

            # Thin vector clock icon on the left
            cx = float(ui_px(18))
            cy = self.height() / 2.0
            cr = float(ui_px(6))
            pen = QPen(theme.token_color("ink" if hovered else "ink_soft"), 1.35)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(QPointF(cx, cy), cr, cr)
            painter.drawLine(QPointF(cx, cy - cr * 0.55), QPointF(cx, cy))
            painter.drawLine(QPointF(cx, cy), QPointF(cx + cr * 0.42, cy + cr * 0.25))

            painter.setFont(ui_font(12.5, 500))
            painter.setPen(theme.token_color("ink"))
            left_x = float(ui_px(32))
            draw_text_centred(
                painter,
                QRectF(left_x, rect.y(), rect.width() - left_x - ui_px(14), rect.height()),
                self.text(),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            )


class _SingleMonthCalendar(QWidget):
    """PowerTools-style single-month calendar with inline Year/Month pills & blue rounded-square selection."""

    rangeChanged = Signal(object, object)
    _WEEKDAYS = ("一", "二", "三", "四", "五", "六", "日")

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        today = date.today()
        self._year = today.year
        self._month = today.month
        self._start_date: date = today - timedelta(days=1)
        self._end_date: date = today
        self._awaiting_end = False
        self._picker_mode: str = ""  # "" | "year" | "month"
        self._year_page_start: int = today.year - 5
        self._hover_part: str = ""  # "" | "prev" | "next" | "year" | "month"
        self._hover_date: date | None = None
        self._hover_pick_idx: int = -1
        self._prev_rect = QRectF()
        self._next_rect = QRectF()
        self._year_rect = QRectF()
        self._month_rect = QRectF()
        self._day_rects: list[tuple[QRectF, date]] = []
        self._pick_rects: list[tuple[QRectF, int]] = []
        self.setMouseTracking(True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setFixedSize(ui_px(292), ui_px(268))

    def refresh_typography(self) -> None:
        self.setFixedSize(ui_px(292), ui_px(268))
        self.update()

    def set_range(self, start_d: date, end_d: date) -> None:
        lo, hi = (start_d, end_d) if start_d <= end_d else (end_d, start_d)
        self._start_date = lo
        self._end_date = hi
        self._year = hi.year
        self._month = hi.month
        self._year_page_start = hi.year - 5
        self._awaiting_end = False
        self._picker_mode = ""
        self._hover_date = None
        self._hover_part = ""
        self._hover_pick_idx = -1
        self.update()

    def selected_dates(self) -> tuple[date, date]:
        return self._start_date, self._end_date

    def close_inline_picker(self) -> bool:
        if self._picker_mode:
            self._picker_mode = ""
            self._hover_pick_idx = -1
            self.update()
            return True
        return False

    def shift_month(self, delta: int) -> None:
        if self._picker_mode == "year":
            self._year_page_start += delta * 12
        else:
            self._year, self._month = _add_months(self._year, self._month, delta)
        self.update()

    def leaveEvent(self, event) -> None:
        if self._hover_part or self._hover_date is not None or self._hover_pick_idx != -1:
            self._hover_part = ""
            self._hover_date = None
            self._hover_pick_idx = -1
            self.update()
        super().leaveEvent(event)

    def mouseMoveEvent(self, event) -> None:
        pos = event.position()
        part = ""
        if self._prev_rect.contains(pos):
            part = "prev"
        elif self._next_rect.contains(pos):
            part = "next"
        elif self._year_rect.contains(pos):
            part = "year"
        elif self._month_rect.contains(pos):
            part = "month"

        hit_d: date | None = None
        hit_p = -1
        if not part:
            if self._picker_mode:
                for idx, (r, _val) in enumerate(self._pick_rects):
                    if r.contains(pos):
                        hit_p = idx
                        break
            else:
                for r, d in self._day_rects:
                    if r.contains(pos):
                        hit_d = d
                        break

        if part or hit_d is not None or hit_p >= 0:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        else:
            self.unsetCursor()

        if part != self._hover_part or hit_d != self._hover_date or hit_p != self._hover_pick_idx:
            self._hover_part = part
            self._hover_date = hit_d
            self._hover_pick_idx = hit_p
            self.update()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position()
            if self._prev_rect.contains(pos):
                self.shift_month(-1)
                return
            if self._next_rect.contains(pos):
                self.shift_month(1)
                return
            if self._year_rect.contains(pos):
                if self._picker_mode == "year":
                    self._picker_mode = ""
                else:
                    self._year_page_start = self._year - 5
                    self._picker_mode = "year"
                self._hover_pick_idx = -1
                self.update()
                return
            if self._month_rect.contains(pos):
                self._picker_mode = "" if self._picker_mode == "month" else "month"
                self._hover_pick_idx = -1
                self.update()
                return

            if self._picker_mode:
                for r, val in self._pick_rects:
                    if r.contains(pos):
                        if self._picker_mode == "year":
                            self._year = val
                        else:
                            self._month = val
                        self._picker_mode = ""
                        self._hover_pick_idx = -1
                        self.update()
                        return
                return

            for r, d in self._day_rects:
                if r.contains(pos):
                    if not self._awaiting_end:
                        self._start_date = d
                        self._end_date = d
                        self._awaiting_end = True
                    else:
                        if d < self._start_date:
                            self._start_date, self._end_date = d, self._start_date
                        else:
                            self._end_date = d
                        self._awaiting_end = False
                    if d.year != self._year or d.month != self._month:
                        self._year, self._month = d.year, d.month
                    self.update()
                    self.rangeChanged.emit(self._start_date, self._end_date)
                    return
        super().mouseReleaseEvent(event)

    def _effective_range(self) -> tuple[date, date]:
        if self._awaiting_end and self._hover_date is not None:
            if self._hover_date < self._start_date:
                return self._hover_date, self._start_date
            return self._start_date, self._hover_date
        return self._start_date, self._end_date

    def _draw_header_pill(self, painter: QPainter, rect: QRectF, text: str, *, active: bool, hovered: bool) -> None:
        r = rect.height() / 2.0
        dark = theme.is_dark()
        if dark:
            fill = QColor("#1f222c") if (hovered or active) else QColor("#15171e")
            border = _blue_accent() if active else (QColor("#3d4252") if hovered else QColor("#2a2d38"))
        else:
            fill = QColor("#efefef") if (hovered or active) else QColor("#ffffff")
            border = _blue_accent() if active else (QColor("#c4c4c4") if hovered else QColor("#e2e2e2"))
        painter.setBrush(fill)
        painter.setPen(QPen(border, 1.1 if active else 1.0))
        painter.drawRoundedRect(rect, r, r)

        painter.setFont(ui_font(12.5, 500))
        painter.setPen(theme.token_color("ink"))
        draw_text_centred(
            painter,
            QRectF(rect.x() + ui_px(11), rect.y(), rect.width() - ui_px(26), rect.height()),
            text,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
        )
        cx = rect.right() - ui_px(12)
        cy = rect.center().y()
        pen = QPen(theme.token_color("ink" if active else "muted"), 1.35)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        if active:
            painter.drawLine(QPointF(cx - 3.0, cy + 1.3), QPointF(cx, cy - 1.7))
            painter.drawLine(QPointF(cx, cy - 1.7), QPointF(cx + 3.0, cy + 1.3))
        else:
            painter.drawLine(QPointF(cx - 3.0, cy - 1.3), QPointF(cx, cy + 1.7))
            painter.drawLine(QPointF(cx, cy + 1.7), QPointF(cx + 3.0, cy - 1.3))

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            w = float(self.width())
            h = float(self.height())
            dark = theme.is_dark()
            head_h = float(ui_px(38))

            # Navigation arrows (<  >)
            nav_sz = float(ui_px(28))
            nav_y = (head_h - nav_sz) / 2.0
            self._prev_rect = QRectF(0.0, nav_y, nav_sz, nav_sz)
            self._next_rect = QRectF(w - nav_sz, nav_y, nav_sz, nav_sz)

            for nav_key, rect, direction in (("prev", self._prev_rect, -1), ("next", self._next_rect, 1)):
                if self._hover_part == nav_key:
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(theme.token_color("hover"))
                    painter.drawRoundedRect(rect, 8.0, 8.0)
                pen = QPen(theme.token_color("ink" if self._hover_part == nav_key else "muted"), 1.5)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                painter.setPen(pen)
                cx, cy = rect.center().x(), rect.center().y()
                painter.drawLine(QPointF(cx - direction * 2.2, cy - 4.0), QPointF(cx + direction * 2.2, cy))
                painter.drawLine(QPointF(cx + direction * 2.2, cy), QPointF(cx - direction * 2.2, cy + 4.0))

            # Center Year & Month selector pills ('2026 v'  '十二月 v')
            pill_h = float(ui_px(30))
            pill_y = (head_h - pill_h) / 2.0
            yr_w = float(ui_px(72))
            mo_w = float(ui_px(82))
            gap_pills = float(ui_px(8))
            start_pills_x = (w - (yr_w + gap_pills + mo_w)) / 2.0
            self._year_rect = QRectF(start_pills_x, pill_y, yr_w, pill_h)
            self._month_rect = QRectF(start_pills_x + yr_w + gap_pills, pill_y, mo_w, pill_h)

            self._draw_header_pill(
                painter, self._year_rect, str(self._year),
                active=(self._picker_mode == "year"),
                hovered=(self._hover_part == "year"),
            )
            self._draw_header_pill(
                painter, self._month_rect, _CN_MONTHS[self._month - 1],
                active=(self._picker_mode == "month"),
                hovered=(self._hover_part == "month"),
            )

            blue_fill = QColor("#3b82f6") if dark else QColor("#2563eb")
            ink = theme.token_color("ink")
            ink_soft = theme.token_color("ink_soft")
            faint = theme.token_color("faint")
            hover_bg = QColor("#232632") if dark else QColor("#efefef")

            # Inline Year or Month 3x4 grid
            if self._picker_mode:
                self._day_rects = []
                self._pick_rects = []
                items = (
                    [(self._year_page_start + i, str(self._year_page_start + i)) for i in range(12)]
                    if self._picker_mode == "year"
                    else [(i + 1, _CN_MONTHS[i]) for i in range(12)]
                )
                active_val = self._year if self._picker_mode == "year" else self._month
                grid_top = head_h + float(ui_px(14))
                grid_h = h - grid_top - float(ui_px(4))
                cols, rows = 3, 4
                gap_g = float(ui_px(8))
                cw = (w - gap_g * (cols - 1)) / cols
                ch = (grid_h - gap_g * (rows - 1)) / rows
                for idx, (val, label) in enumerate(items):
                    r_i, c_i = divmod(idx, cols)
                    rect = QRectF(c_i * (cw + gap_g), grid_top + r_i * (ch + gap_g), cw, ch)
                    self._pick_rects.append((rect, val))
                    is_sel = val == active_val
                    is_hov = idx == self._hover_pick_idx
                    if is_sel:
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(blue_fill)
                        painter.drawRoundedRect(rect, 8.0, 8.0)
                        painter.setFont(ui_font(12.5, 700))
                        painter.setPen(QColor("#ffffff"))
                    elif is_hov:
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(hover_bg)
                        painter.drawRoundedRect(rect, 8.0, 8.0)
                        painter.setFont(ui_font(12.5, 500))
                        painter.setPen(ink)
                    else:
                        painter.setFont(ui_font(12.5, 400))
                        painter.setPen(ink_soft)
                    if label.endswith("月"):
                        fm = QFontMetricsF(painter.font())
                        dx = fm.horizontalAdvance(label) / 2.0 - fm.tightBoundingRect(label).center().x()
                        draw_text_centred(painter, rect.translated(dx, 0.0), label, Qt.AlignmentFlag.AlignCenter)
                    else:
                        draw_text_centred(painter, rect, label, Qt.AlignmentFlag.AlignCenter)
                return

            # Normal 6x7 Calendar Grid (with leading/trailing adjacent-month days)
            self._pick_rects = []
            self._day_rects = []
            wk_y = head_h + float(ui_px(6))
            wk_h = float(ui_px(24))
            cell_w = w / 7.0

            painter.setFont(ui_font(11.5, 400))
            painter.setPen(faint)
            for col_i, wk_name in enumerate(self._WEEKDAYS):
                painter.drawText(QRectF(col_i * cell_w, wk_y, cell_w, wk_h), Qt.AlignmentFlag.AlignCenter, wk_name)

            grid_y = wk_y + wk_h + float(ui_px(2))
            first_of_month = date(self._year, self._month, 1)
            next_y, next_m = _add_months(self._year, self._month, 1)
            days_in_month = (date(next_y, next_m, 1) - first_of_month).days
            total_slots = first_of_month.weekday() + days_in_month
            num_rows = 5 if total_slots <= 35 else 6
            row_h = (h - grid_y) / float(num_rows)
            grid_start = first_of_month - timedelta(days=first_of_month.weekday())
            lo, hi = self._effective_range()
            other_col = QColor("#565b6c") if dark else QColor("#b3bac7")
            mid_fill = QColor(59, 130, 246, 56) if dark else QColor(37, 99, 235, 36)

            for slot in range(num_rows * 7):
                row_i, col_i = divmod(slot, 7)
                cur_d = grid_start + timedelta(days=slot)
                cell = QRectF(col_i * cell_w, grid_y + row_i * row_h, cell_w, row_h)
                self._day_rects.append((cell, cur_d))

                is_cur_month = (cur_d.year == self._year and cur_d.month == self._month)
                is_edge = cur_d == lo or cur_d == hi
                in_mid = lo < cur_d < hi

                sq_sz = min(cell.width() - 4.0, cell.height() - 4.0)
                sq = QRectF(
                    cell.center().x() - sq_sz / 2.0,
                    cell.center().y() - sq_sz / 2.0,
                    sq_sz,
                    sq_sz,
                )

                if is_edge:
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(blue_fill)
                    painter.drawRoundedRect(sq, 8.0, 8.0)
                    painter.setFont(ui_font(12.5, 700))
                    painter.setPen(QColor("#ffffff"))
                elif in_mid:
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(mid_fill)
                    painter.drawRoundedRect(sq, 8.0, 8.0)
                    painter.setFont(ui_font(12.5, 500))
                    painter.setPen(ink if dark else blue_fill)
                else:
                    if cur_d == self._hover_date:
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(hover_bg)
                        painter.drawRoundedRect(sq, 8.0, 8.0)
                    painter.setFont(ui_font(12.5, 500 if is_cur_month else 400))
                    painter.setPen(ink if is_cur_month else other_col)

                painter.drawText(cell, Qt.AlignmentFlag.AlignCenter, str(cur_d.day))


class _CustomRangePopover(QFrame):
    """Compact PowerTools single-month calendar popover anchored to the date range pill."""

    rangeChanged = Signal(object, object)
    dismissed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            parent,
            Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint | Qt.WindowType.NoDropShadowWindowHint,
        )
        self.setObjectName("usageRangePopover")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._trigger: QWidget | None = None
        self._dismissed_by_mouse = False
        self.closed_at: float = 0.0

        m = POPUP_MARGIN
        col = QVBoxLayout(self)
        col.setContentsMargins(m + ui_px(14), m + ui_px(12), m + ui_px(14), m + ui_px(12))
        col.setSpacing(0)

        self.calendar = _SingleMonthCalendar(self)
        self.calendar.rangeChanged.connect(self.rangeChanged.emit)
        col.addWidget(self.calendar)

    def apply_theme(self) -> None:
        self.calendar.update()
        self.update()

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            surface = QRectF(self.rect()).adjusted(POPUP_MARGIN, POPUP_MARGIN, -POPUP_MARGIN, -POPUP_MARGIN)
            radius = ui_px(14)
            paint_popup_shadow(painter, surface, radius)
            if theme.paint_animation_surface(self, painter, surface, radius, backdrop=True):
                return
            fill = QColor("#131418") if theme.is_dark() else theme.token_color("sheet")
            theme.paint_surface(painter, surface, radius, fill=fill, border=popup_card_border())

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape and self.calendar.close_inline_picker():
            event.accept()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._dismissed_by_mouse = True
            surface = self.rect().adjusted(POPUP_MARGIN, POPUP_MARGIN, -POPUP_MARGIN, -POPUP_MARGIN)
            if not surface.contains(event.position().toPoint()) and self._trigger is not None:
                try:
                    if self._trigger.rect().contains(self._trigger.mapFromGlobal(event.globalPosition().toPoint())):
                        self.setAttribute(Qt.WidgetAttribute.WA_NoMouseReplay)
                        arm_trigger_replay_guard(self._trigger)
                except RuntimeError:
                    pass
        super().mousePressEvent(event)

    def showEvent(self, event) -> None:
        self.setAttribute(Qt.WidgetAttribute.WA_NoMouseReplay, False)
        self._dismissed_by_mouse = False
        super().showEvent(event)
        clamp_popup_to_screen(self)
        register_hover_popup(self, inset=POPUP_MARGIN)

    def open_for(self, anchor: QWidget, start_d: date, end_d: date) -> None:
        self._trigger = anchor
        self.calendar.set_range(start_d, end_d)
        self.apply_theme()
        self.adjustSize()

        pop_w, pop_h = self.width(), self.height()
        anchor_bl = anchor.mapToGlobal(QPoint(0, anchor.height() + ui_px(6)))
        x = anchor_bl.x() - POPUP_MARGIN
        y = anchor_bl.y() - POPUP_MARGIN
        top_win = anchor.window()
        if top_win is not None:
            bounds = top_win.frameGeometry()
            margin = ui_px(8)
            x = max(bounds.left() + margin - POPUP_MARGIN, min(x, bounds.right() - pop_w + POPUP_MARGIN - margin))
            if y + pop_h - POPUP_MARGIN > bounds.bottom() - margin:
                alt_y = anchor.mapToGlobal(QPoint(0, 0)).y() - pop_h + POPUP_MARGIN - ui_px(6)
                if alt_y + POPUP_MARGIN >= bounds.top() + margin:
                    y = alt_y
        self.move(x, y)
        self.show()
        self.raise_()
        clamp_popup_to_screen(self)

    def hideEvent(self, event) -> None:
        self.closed_at = time.monotonic()
        self.calendar.close_inline_picker()
        unregister_hover_popup(self)
        super().hideEvent(event)
        trigger = self._trigger
        if isinstance(trigger, QWidget):
            mouse_dismissed = self._dismissed_by_mouse
            QTimer.singleShot(0, trigger, lambda: settle_popup_trigger(trigger, mouse_dismissed=mouse_dismissed))
        self.dismissed.emit()


class _RangeDropdownButton(HoverTrackMixin, QPushButton):
    """PowerTools-style top-left pill range selector ('全部时间 v'), 100% QPainter-drawn."""

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._open = False
        self.setObjectName("usageRangeDropdown")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setFont(ui_font(12.5, 500))
        self.setFixedHeight(ui_px(34))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet("QPushButton { background:transparent; border:none; padding:0; }")
        self._sync_width()

    def refresh_typography(self) -> None:
        self.setFont(ui_font(12.5, 500))
        self.setFixedHeight(ui_px(34))
        self._sync_width()
        self.update()

    def set_open(self, is_open: bool) -> None:
        flag = bool(is_open)
        if flag != self._open:
            self._open = flag
            self.update()

    def setText(self, text: str) -> None:  # noqa: N802
        super().setText(text)
        self._sync_width()
        self.update()

    def _sync_width(self) -> None:
        fm = QFontMetricsF(ui_font(12.5, 500))
        text_w = fm.horizontalAdvance(self.text())
        self.setFixedWidth(max(ui_px(102), int(round(text_w)) + ui_px(44)))

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            r = rect.height() / 2.0
            hovered = self._hovered or self._open
            if theme.is_dark():
                fill = QColor("#1c1e26") if hovered else QColor("#131418")
                border = QColor("#454b5c") if self._open else (QColor("#363a47") if hovered else QColor("#252832"))
            else:
                fill = QColor("#f3f3f3") if hovered else QColor("#ffffff")
                border = QColor("#c4c4c4") if self._open else (QColor("#d6d6d6") if hovered else QColor("#e2e2e2"))
            painter.setBrush(fill)
            painter.setPen(QPen(border, 1.0))
            painter.drawRoundedRect(rect, r, r)

            painter.setFont(ui_font(12.5, 500))
            painter.setPen(theme.token_color("ink"))
            draw_text_centred(
                painter,
                QRectF(ui_px(14), rect.y(), rect.width() - ui_px(34), rect.height()),
                self.text(),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            )

            cx = self.width() - ui_px(15)
            cy = self.height() / 2.0
            pen = QPen(theme.token_color("ink" if self._open else "muted"), 1.5)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            if self._open:
                painter.drawLine(QPointF(cx - 3.5, cy + 1.5), QPointF(cx, cy - 2.0))
                painter.drawLine(QPointF(cx, cy - 2.0), QPointF(cx + 3.5, cy + 1.5))
            else:
                painter.drawLine(QPointF(cx - 3.5, cy - 1.5), QPointF(cx, cy + 2.0))
                painter.drawLine(QPointF(cx, cy + 2.0), QPointF(cx + 3.5, cy - 1.5))


class _RangeMenuItem(HoverTrackMixin, QPushButton):
    """PowerTools-style 100% QPainter dropdown row: clean text + crisp right checkmark."""

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setObjectName("usageMenuBtn")
        self.setCheckable(True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFont(ui_font(12.5, 400))
        self.setMinimumWidth(ui_px(164))
        self.setFixedHeight(ui_px(32))
        self.setStyleSheet("QPushButton { background:transparent; border:none; padding:0; }")

    def refresh_typography(self) -> None:
        self.setFont(ui_font(12.5, 400))
        self.setMinimumWidth(ui_px(164))
        self.setFixedHeight(ui_px(32))
        self.update()

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect())
            hovered = self._hovered
            checked = self.isChecked()
            dark = theme.is_dark()
            if hovered:
                bg = QColor("#222530") if dark else QColor("#efefef")
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(bg)
                painter.drawRoundedRect(rect, float(ui_px(7)), float(ui_px(7)))

            painter.setFont(ui_font(12.5, 500 if checked else 400))
            painter.setPen(theme.token_color("ink" if (checked or hovered) else "muted"))
            draw_text_centred(
                painter,
                QRectF(ui_px(12), 0.0, rect.width() - ui_px(34), rect.height()),
                self.text(),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            )

            if checked:
                cx = rect.right() - ui_px(16)
                cy = rect.center().y()
                pen = QPen(theme.token_color("ink"), 1.55)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                painter.setPen(pen)
                painter.drawLine(QPointF(cx - 4.0, cy + 0.2), QPointF(cx - 1.2, cy + 3.0))
                painter.drawLine(QPointF(cx - 1.2, cy + 3.0), QPointF(cx + 4.2, cy - 2.8))


class _RangeMenuPopover(QFrame):
    """PowerTools-style floating dropdown menu under the top-left range pill."""

    choiceSelected = Signal(str)
    closed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            parent,
            Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint | Qt.WindowType.NoDropShadowWindowHint,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._trigger: QWidget | None = None
        self._dismissed_by_mouse = False
        self.closed_at: float = 0.0

        m = POPUP_MARGIN
        col = QVBoxLayout(self)
        col.setContentsMargins(m + ui_px(6), m + ui_px(6), m + ui_px(6), m + ui_px(6))
        col.setSpacing(ui_px(2))
        self.buttons: dict[str, QPushButton] = {}
        for key, label, _days in RANGE_CHOICES:
            btn = _RangeMenuItem(label, self)
            btn.clicked.connect(lambda _=False, k=key: self._pick(k))
            col.addWidget(btn)
            self.buttons[key] = btn

    def apply_theme(self) -> None:
        for btn in self.buttons.values():
            btn.update()
        self.update()

    def showEvent(self, event) -> None:
        self.setAttribute(Qt.WidgetAttribute.WA_NoMouseReplay, False)
        self._dismissed_by_mouse = False
        super().showEvent(event)
        clamp_popup_to_screen(self)
        register_hover_popup(self, inset=POPUP_MARGIN)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._dismissed_by_mouse = True
            surface = self.rect().adjusted(POPUP_MARGIN, POPUP_MARGIN, -POPUP_MARGIN, -POPUP_MARGIN)
            if not surface.contains(event.position().toPoint()) and self._trigger is not None:
                try:
                    if self._trigger.rect().contains(self._trigger.mapFromGlobal(event.globalPosition().toPoint())):
                        self.setAttribute(Qt.WidgetAttribute.WA_NoMouseReplay)
                        arm_trigger_replay_guard(self._trigger)
                except RuntimeError:
                    pass
        super().mousePressEvent(event)

    def hideEvent(self, event) -> None:
        self.closed_at = time.monotonic()
        unregister_hover_popup(self)
        super().hideEvent(event)
        trigger = self._trigger
        if isinstance(trigger, QWidget):
            mouse_dismissed = self._dismissed_by_mouse
            QTimer.singleShot(0, trigger, lambda: settle_popup_trigger(trigger, mouse_dismissed=mouse_dismissed))
        self.closed.emit()

    def open_for(self, anchor: QWidget, active_key: str) -> None:
        self._trigger = anchor
        for k, btn in self.buttons.items():
            btn.setChecked(k == active_key)
        self.apply_theme()
        self.adjustSize()
        pos = anchor.mapToGlobal(QPoint(0, anchor.height() + ui_px(5)))
        self.move(pos.x() - POPUP_MARGIN, pos.y() - POPUP_MARGIN)
        self.show()
        self.raise_()
        clamp_popup_to_screen(self)

    def _pick(self, key: str) -> None:
        self.close()
        if key == "custom":
            QTimer.singleShot(0, self, lambda k=key: self.choiceSelected.emit(k))
        else:
            self.choiceSelected.emit(key)

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            surface = QRectF(self.rect()).adjusted(POPUP_MARGIN, POPUP_MARGIN, -POPUP_MARGIN, -POPUP_MARGIN)
            radius = ui_px(12)
            paint_popup_shadow(painter, surface, radius)
            if theme.paint_animation_surface(self, painter, surface, radius, backdrop=True):
                return
            fill = QColor("#131418") if theme.is_dark() else theme.token_color("sheet")
            theme.paint_surface(painter, surface, radius, fill=fill, border=popup_card_border())


# ── Shared Micro-Widgets ─────────────────────────────────────────────────────


class _PillSegmentButton(HoverTrackMixin, QPushButton):
    """Concentric QPainter pill toggle button (constant font weight, single active pill)."""

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setObjectName("usagePillBtn")
        self.setCheckable(True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet("QPushButton { background:transparent; border:none; padding:0; }")
        self._sync_metrics()

    def _sync_metrics(self) -> None:
        font = ui_font(12, 500)
        self.setFont(font)
        self.setProperty("_typographyControlHeight", 24)
        self.setFixedHeight(ui_px(24))
        fm = QFontMetricsF(font)
        self.setFixedWidth(max(ui_px(44), int(round(fm.horizontalAdvance(self.text()))) + ui_px(20)))

    def refresh_typography(self) -> None:
        self._sync_metrics()
        self.update()

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            r = rect.height() / 2.0
            checked = self.isChecked()
            hovered = self._hovered

            if checked:
                if theme.is_dark():
                    painter.setBrush(QColor("#282a34"))
                    painter.setPen(Qt.PenStyle.NoPen)
                    text_col = theme.token_color("ink")
                else:
                    painter.setBrush(QColor("#f0f0f0"))
                    painter.setPen(Qt.PenStyle.NoPen)
                    text_col = QColor("#18181b")
                painter.drawRoundedRect(rect, r, r)
            elif hovered:
                text_col = theme.token_color("ink_soft") if theme.is_dark() else QColor("#18181b")
            else:
                text_col = theme.token_color("muted") if theme.is_dark() else QColor("#707070")

            painter.setFont(ui_font(12, 500))
            painter.setPen(text_col)
            draw_text_centred(painter, rect, self.text(), Qt.AlignmentFlag.AlignCenter)


class _SegmentedTrack(QFrame):
    """Pill-rounded container framing a segmented toggle ('Token | 请求 | 费用')."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("usageSegmented")
        row = QHBoxLayout(self)
        row.setSpacing(2)
        self._row = row
        self.refresh_typography()

    def refresh_typography(self) -> None:
        pad = max(3, ui_px(3))
        self._row.setContentsMargins(pad, pad, pad, pad)
        self.setFixedHeight(ui_px(24) + pad * 2)
        self.update()

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            r = rect.height() / 2.0
            if theme.is_dark():
                fill, border = QColor("#0d0e12"), QColor("#252832")
            else:
                fill, border = QColor("#ffffff"), QColor("#e6e6e6")
            painter.setBrush(fill)
            painter.setPen(QPen(border, 1.0))
            painter.drawRoundedRect(rect, r, r)


class _ExternalLinkIconButton(HoverTrackMixin, QPushButton):
    """Crisp vector box-with-arrow open button for project cards (PowerTools style)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__("", parent)
        self.setObjectName("usageInlineLink")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setFixedSize(ui_px(20), ui_px(20))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet("QPushButton { background:transparent; border:none; padding:0; }")

    def refresh_typography(self) -> None:
        self.setFixedSize(ui_px(20), ui_px(20))
        self.update()

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            hovered = self._hovered
            if hovered:
                theme.paint_surface(
                    painter,
                    theme.inside_stroke_rect(painter, self.rect(), width=2.0),
                    5.0,
                    fill=theme.token_color("hover"),
                    border=None,
                )
            cx, cy = self.width() / 2.0, self.height() / 2.0
            if theme.is_dark():
                col = theme.token_color("ink" if hovered else "faint")
            else:
                col = QColor("#18181b" if hovered else "#9ca3af")
            pen = QPen(col, 1.2)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            # Open-box outline (bottom-left L + partial top/right)
            box = QPainterPath()
            box.moveTo(cx - 0.5, cy - 4.2)
            box.lineTo(cx - 4.2, cy - 4.2)
            box.lineTo(cx - 4.2, cy + 4.2)
            box.lineTo(cx + 4.2, cy + 4.2)
            box.lineTo(cx + 4.2, cy + 0.5)
            painter.drawPath(box)
            # Diagonal arrow to top-right
            painter.drawLine(QPointF(cx - 0.8, cy + 0.8), QPointF(cx + 4.4, cy - 4.4))
            painter.drawLine(QPointF(cx + 1.4, cy - 4.4), QPointF(cx + 4.4, cy - 4.4))
            painter.drawLine(QPointF(cx + 4.4, cy - 4.4), QPointF(cx + 4.4, cy - 1.4))


class _ElidedLabel(QLabel):
    """Single-line label that cleanly elides overflowing text with an ellipsis."""

    def __init__(
        self,
        text: str = "",
        objectName: str = "",
        parent: QWidget | None = None,
        *,
        compact: bool = False,
    ) -> None:
        super().__init__(parent)
        if objectName:
            self.setObjectName(objectName)
        self._full_text = str(text or "")
        self._compact = compact
        self.setMinimumWidth(0)
        self.setSizePolicy(
            QSizePolicy.Policy.Maximum if compact else QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Preferred,
        )
        self._sync_elided()

    def sizeHint(self) -> QSize:
        if self._compact:
            fm = QFontMetricsF(self.font())
            return QSize(int(round(fm.horizontalAdvance(self._full_text))) + 2, super().sizeHint().height())
        return super().sizeHint()

    def minimumSizeHint(self) -> QSize:
        return QSize(0, super().minimumSizeHint().height())

    def setText(self, text: str) -> None:  # noqa: N802
        self._full_text = str(text or "")
        self._sync_elided()

    def full_text(self) -> str:
        return self._full_text

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_elided()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._sync_elided()

    def _sync_elided(self) -> None:
        w = self.width()
        if w > 8:
            metrics = QFontMetricsF(self.font())
            shown = metrics.elidedText(self._full_text, Qt.TextElideMode.ElideRight, float(w))
        else:
            shown = self._full_text
        super().setText(shown)


class _ColorDot(QWidget):
    """Anti-aliased circular swatch aligned to the optical center of its sibling label."""

    def __init__(
        self,
        color: QColor,
        reference_label: QLabel | None = None,
        *,
        width: int = 9,
        diameter: float = 7.0,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._color = QColor(color)
        self._ref = reference_label
        self._design_width = width
        self._diameter = diameter
        self.setFixedWidth(ui_px(width))
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def sizeHint(self) -> QSize:
        return QSize(ui_px(self._design_width), ui_px(14))

    def _dot_center_y(self) -> float:
        h = float(self.height())
        if h <= 0.0:
            return 0.0
        ref = self._ref
        if ref is not None and isValid(ref) and ref.height() > 0:
            fm = QFontMetricsF(ref.font())
            dy = float(ref.y() - self.y()) if ref.parentWidget() is self.parentWidget() else 0.0
            baseline = dy + (float(ref.height()) + fm.ascent() - fm.descent()) / 2.0
            # Align to the optical center between lowercase x-height and cap/CJK height.
            return baseline - (fm.capHeight() + fm.xHeight()) / 4.0
        return h / 2.0

    def paintEvent(self, event) -> None:
        h = float(self.height())
        if h <= 0.0:
            return
        cy = self._dot_center_y()
        d = max(5.5, self._diameter * ui_scale())
        r = d / 2.0
        cx = float(self.width()) / 2.0
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._color)
            painter.drawEllipse(QPointF(cx, cy), r, r)


class _RefreshIconButton(HoverTrackMixin, QPushButton):
    """Circular icon button drawing a crisp anti-aliased refresh arrow."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__("", parent)
        self.setObjectName("usageCircleBtn")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setFixedSize(ui_px(34), ui_px(34))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet("QPushButton { background:transparent; border:none; padding:0; }")
        self.setToolTip("刷新")
        self.setAccessibleName("刷新用量")

    def refresh_typography(self) -> None:
        self.setFixedSize(ui_px(34), ui_px(34))
        self.update()

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            r_pill = rect.height() / 2.0
            hovered = self._hovered and self.isEnabled()
            if theme.is_dark():
                fill = QColor("#1c1e26") if hovered else QColor("#131418")
                border = QColor("#363a47") if hovered else QColor("#252832")
            else:
                fill = QColor("#f3f3f3") if hovered else QColor("#ffffff")
                border = QColor("#d6d6d6") if hovered else QColor("#e2e2e2")
            painter.setBrush(fill)
            painter.setPen(QPen(border, 1.0))
            painter.drawRoundedRect(rect, r_pill, r_pill)

            col = theme.token_color("ink" if hovered else "muted")
            if not self.isEnabled():
                col = theme.token_color("faint")
            dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
            icon_sz = ui_px(16)
            pix = render_svg(
                wrap_body(REFRESH_ICON_SVG, col.name(), stroke=1.85),
                dpr=dpr,
                width=icon_sz,
                height=icon_sz,
            )
            ox = (self.width() - icon_sz) / 2.0
            oy = (self.height() - icon_sz) / 2.0
            painter.drawPixmap(QPointF(ox, oy), pix)


class _KpiIconBadge(QWidget):
    """Subtle blue-tinted rounded square icon badge in the top-right of each KPI card."""

    def __init__(self, kind: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._kind = kind  # "requests" | "tokens" | "cost"
        set_ui_size(self, 28)

    def refresh_typography(self) -> None:
        set_ui_size(self, 28)

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            accent = _blue_accent()
            bg = QColor(accent)
            bg.setAlpha(34 if theme.is_dark() else 26)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(bg)
            painter.drawRoundedRect(QRectF(self.rect()), 7.0, 7.0)

            cx, cy = self.width() / 2.0, self.height() / 2.0
            pen = QPen(accent, 1.45)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)

            if self._kind == "requests":
                # Diagonal exchange arrows
                painter.drawLine(QPointF(cx - 5.0, cy - 2.0), QPointF(cx + 4.5, cy - 2.0))
                painter.drawLine(QPointF(cx + 2.0, cy - 4.5), QPointF(cx + 4.5, cy - 2.0))
                painter.drawLine(QPointF(cx + 5.0, cy + 2.5), QPointF(cx - 4.5, cy + 2.5))
                painter.drawLine(QPointF(cx - 2.0, cy + 5.0), QPointF(cx - 4.5, cy + 2.5))
            elif self._kind == "tokens":
                # Stacked diamond layers
                top = QPainterPath()
                top.moveTo(cx, cy - 5.5)
                top.lineTo(cx + 5.5, cy - 2.2)
                top.lineTo(cx, cy + 1.0)
                top.lineTo(cx - 5.5, cy - 2.2)
                top.closeSubpath()
                painter.drawPath(top)
                painter.drawLine(QPointF(cx - 5.2, cy + 1.5), QPointF(cx, cy + 4.5))
                painter.drawLine(QPointF(cx, cy + 4.5), QPointF(cx + 5.2, cy + 1.5))
            else:
                # Receipt / document outline
                painter.drawRoundedRect(QRectF(cx - 4.5, cy - 5.5, 9.0, 11.0), 1.8, 1.8)
                painter.drawLine(QPointF(cx - 2.2, cy - 1.5), QPointF(cx + 2.2, cy - 1.5))
                painter.drawLine(QPointF(cx - 2.2, cy + 1.8), QPointF(cx + 1.4, cy + 1.8))


class _SparklineWidget(QWidget):
    """Crisp PowerTools-style blue sparkline chart with soft gradient fill and hover tooltip."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._points: list[tuple[str, float, str]] = []
        self._hover_idx = -1
        set_ui_height(self, 40)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(True)

    def refresh_typography(self) -> None:
        target = self.property("_typographyControlHeight") or 40
        set_ui_height(self, int(target))
        self.update()

    def set_series(self, points: list[tuple[str, float, str]]) -> None:
        self._points = points
        self._hover_idx = -1
        self.update()

    def leaveEvent(self, event) -> None:
        if self._hover_idx != -1:
            self._hover_idx = -1
            self.update()
        QToolTip.hideText()
        super().leaveEvent(event)

    def mouseMoveEvent(self, event) -> None:
        n = len(self._points)
        if n < 1:
            return
        w = max(1.0, float(self.width()) - 4.0)
        ratio = max(0.0, min(1.0, (event.position().x() - 2.0) / w))
        idx = 0 if n == 1 else int(round(ratio * (n - 1)))
        if idx != self._hover_idx:
            self._hover_idx = idx
            self.update()
        day_lbl, _val, val_text = self._points[idx]
        QToolTip.showText(event.globalPosition().toPoint(), f"{day_lbl}\n{val_text}", self)
        super().mouseMoveEvent(event)

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            w, h = float(self.width()), float(self.height())
            if not self._points or w < 10:
                return
            vals = [v for _, v, _ in self._points]
            peak = max(vals, default=0.0)
            pad_x, pad_top, pad_bot = 2.0, 4.0, 3.0
            usable_w = max(1.0, w - pad_x * 2.0)
            usable_h = max(4.0, h - pad_top - pad_bot)
            n = len(vals)
            if n == 1:
                blue = _blue_accent()
                norm = (vals[0] / peak) if peak > 0 else 0.0
                y = pad_top + usable_h * (1.0 - norm)
                pen = QPen(blue, 1.55)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                painter.drawLine(QPointF(pad_x, y), QPointF(pad_x + usable_w, y))
                pt = QPointF(pad_x + usable_w / 2.0, y)
                card_bg = QColor("#131418") if theme.is_dark() else QColor("#ffffff")
                painter.setPen(QPen(card_bg, 1.5))
                painter.setBrush(blue)
                painter.drawEllipse(pt, 3.5 if self._hover_idx == 0 else 2.5, 3.5 if self._hover_idx == 0 else 2.5)
                return

            coords: list[QPointF] = []
            for idx, val in enumerate(vals):
                x = pad_x + usable_w * (idx / max(1, n - 1))
                norm = (val / peak) if peak > 0 else 0.0
                y = pad_top + usable_h * (1.0 - norm)
                coords.append(QPointF(x, y))

            line_path = QPainterPath()
            line_path.moveTo(coords[0])
            for pt in coords[1:]:
                line_path.lineTo(pt)

            area_path = QPainterPath(line_path)
            area_path.lineTo(QPointF(coords[-1].x(), h - pad_bot))
            area_path.lineTo(QPointF(coords[0].x(), h - pad_bot))
            area_path.closeSubpath()

            blue = _blue_accent()
            grad = QLinearGradient(0.0, pad_top, 0.0, h)
            c_top = QColor(blue)
            c_top.setAlpha(68 if theme.is_dark() else 46)
            c_bot = QColor(blue)
            c_bot.setAlpha(2)
            grad.setColorAt(0.0, c_top)
            grad.setColorAt(1.0, c_bot)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(grad)
            painter.drawPath(area_path)

            pen = QPen(blue, 1.55)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(line_path)

            if 0 <= self._hover_idx < len(coords):
                pt = coords[self._hover_idx]
                card_bg = QColor("#131418") if theme.is_dark() else QColor("#ffffff")
                painter.setPen(QPen(card_bg, 1.5))
                painter.setBrush(blue)
                painter.drawEllipse(pt, 3.5, 3.5)


class _KpiSparklineCard(_SurfaceCard):
    """PowerTools KPI card: 3-up vertical in wide mode, compact horizontal (sparkline on right) in narrow mode."""

    def __init__(self, title: str, icon_kind: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._compact = False
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        set_ui_height(self, 174)

        col = QVBoxLayout(self)
        col.setContentsMargins(ui_px(16), ui_px(14), ui_px(16), ui_px(12))
        col.setSpacing(ui_px(4))
        self._col = col

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.addWidget(QLabel(title, objectName="usageMuted"))
        head.addStretch(1)
        self._icon_badge = _KpiIconBadge(icon_kind, self)
        head.addWidget(self._icon_badge)
        col.addLayout(head)

        self._body_grid = QGridLayout()
        self._body_grid.setContentsMargins(0, 0, 0, 0)
        self._body_grid.setHorizontalSpacing(ui_px(14))
        self._body_grid.setVerticalSpacing(ui_px(6))

        self._text_box = QWidget(self)
        self._text_box.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        t_col = QVBoxLayout(self._text_box)
        t_col.setContentsMargins(0, 0, 0, 0)
        t_col.setSpacing(ui_px(3))
        self._text_col = t_col

        self.value_label = QLabel("0", objectName="usageKpiNumber")
        self.value_label.setFont(ui_font(26, 700))
        self.value_label.setMinimumWidth(0)
        self.value_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        t_col.addWidget(self.value_label)

        self.line1_label = QLabel("", objectName="usageSubRich")
        self.line1_label.setTextFormat(Qt.TextFormat.RichText)
        self.line1_label.setMinimumWidth(0)
        self.line1_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        t_col.addWidget(self.line1_label)

        self.line2_label = QLabel("", objectName="usageSubRich")
        self.line2_label.setTextFormat(Qt.TextFormat.RichText)
        self.line2_label.setMinimumWidth(0)
        self.line2_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        t_col.addWidget(self.line2_label)

        self.sparkline = _SparklineWidget(self)
        self.sparkline.setMinimumWidth(0)
        self.sparkline.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

        col.addLayout(self._body_grid, 1)
        self._apply_mode(False)

    def set_compact(self, compact: bool) -> None:
        flag = bool(compact)
        if flag == self._compact:
            return
        self._apply_mode(flag)

    def _apply_mode(self, compact: bool) -> None:
        self._compact = compact
        self._body_grid.removeWidget(self._text_box)
        self._body_grid.removeWidget(self.sparkline)
        self._body_grid.setColumnStretch(0, 0)
        self._body_grid.setColumnStretch(1, 0)
        if compact:
            set_ui_height(self, 124)
            set_ui_height(self.sparkline, 48)
            self._body_grid.addWidget(self._text_box, 0, 0, Qt.AlignmentFlag.AlignVCenter)
            self._body_grid.addWidget(self.sparkline, 0, 1, Qt.AlignmentFlag.AlignBottom)
            self._body_grid.setColumnStretch(0, 64)
            self._body_grid.setColumnStretch(1, 36)
        else:
            set_ui_height(self, 174)
            set_ui_height(self.sparkline, 40)
            self._body_grid.addWidget(self._text_box, 0, 0, 1, 2)
            self._body_grid.addWidget(self.sparkline, 1, 0, 1, 2)
            self._body_grid.setColumnStretch(0, 1)
            self._body_grid.setColumnStretch(1, 1)

    def refresh_typography(self) -> None:
        self._col.setContentsMargins(ui_px(16), ui_px(14), ui_px(16), ui_px(12))
        self._col.setSpacing(ui_px(4))
        self._body_grid.setHorizontalSpacing(ui_px(14))
        self._body_grid.setVerticalSpacing(ui_px(6))
        self._text_col.setSpacing(ui_px(3))
        self._icon_badge.refresh_typography()
        set_ui_height(self, 124 if self._compact else 174)
        set_ui_height(self.sparkline, 48 if self._compact else 40)
        self.sparkline.update()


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


# ── Main PowerTools UsagePage ────────────────────────────────────────────────


class UsagePage(QWidget):
    """PowerTools-inspired Token Usage, Health, Cost & Speed analytics page."""

    def paintEvent(self, event) -> None:
        if theme.animation_enabled():
            return
        bg = theme.token_color("canvas" if theme.is_dark() else "page")
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, bool(window_corner_radius(self)))
            painter.fillPath(window_surface_path(self), bg)

    def __init__(self, window) -> None:
        super().__init__(window)
        self.host = window
        self.setObjectName("usagePage")
        self.setProperty("_codepulseDeferredTheme", True)
        self.setProperty("_codepulseStandaloneStyle", True)
        self._rendered_theme_key = None
        self._refreshing_theme = False
        self.setFont(control_font(14))
        self._dataset: UsageDataset | None = None
        self._dataset_fingerprint: tuple[object, ...] | None = None
        self._session_cache: dict[
            tuple[str, str],
            tuple[tuple[str, tuple[tuple[int, int] | None, ...]], tuple[UsageEvent, ...], str],
        ] = {}
        self._summary: UsageSummary | None = None
        self._summary_key: tuple[object, ...] | None = None
        self._summary_cache_dataset: UsageDataset | None = None
        self._summary_cache: dict[tuple[object, ...], UsageSummary] = {}
        self._range_key = "all"
        self._heatmap_metric = "tokens"  # "tokens" | "requests" | "cost"
        self._project_metric = "tokens"  # "tokens" | "requests" | "cost"
        today = date.today()
        self._custom_start_date: date = today - timedelta(days=1)
        self._custom_end_date: date = today
        self._custom_start_minutes: int = 0
        self._custom_end_minutes: int = 1440
        self._custom_exact_ts: tuple[float, float] | None = None
        self._ticket = 0
        self._jobs: dict[int, WorkspaceJob] = {}
        self._loading = False
        self._scan_failed = False
        self._closed = False
        self._layout_mode: tuple[bool, bool, bool] | None = None
        self._table_row_count = 0
        self._last_table_row: _TableRowWidget | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        with hold_typography(self, fonts=False):
            self.scroll = QScrollArea(self)
            self.scroll.setObjectName("usageScroll")
            self.scroll.setWidgetResizable(True)
            self.scroll.setFrameShape(QScrollArea.Shape.NoFrame)
            self.scroll.viewport().setAutoFillBackground(False)
            self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            install_reveal_scrollbars(self.scroll, width=RevealScrollBar.HANDLE_WIDTH + 2, bottom_inset=8)
            outer.addWidget(self.scroll, 1)

            canvas = QWidget()
            canvas.setObjectName("usageCanvas")
            self.scroll.setWidget(canvas)

            self._canvas_layout = QVBoxLayout(canvas)
            self._canvas_layout.setContentsMargins(ui_px(28), ui_px(18), ui_px(28), ui_px(24))
            self._canvas_layout.setSpacing(0)

            self.inner = QWidget(canvas)
            self.inner.setMaximumWidth(min(1520, ui_px(1280)))
            self.inner.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            row_wrap = QHBoxLayout()
            row_wrap.setContentsMargins(0, 0, 0, 0)
            row_wrap.addStretch(1)
            row_wrap.addWidget(self.inner, 1000)
            row_wrap.addStretch(1)
            self._canvas_layout.addLayout(row_wrap)
            self._canvas_layout.addStretch(1)

            col = QVBoxLayout(self.inner)
            col.setContentsMargins(0, 0, 0, 0)
            col.setSpacing(ui_px(12))

            # ── 0. Top Controls Bar ('全部时间 v' + optional '🕒 YYYY/MM/DD - YYYY/MM/DD' + '↻') ───
            top_bar = QHBoxLayout()
            top_bar.setSpacing(ui_px(10))

            self.range_dropdown_btn = _RangeDropdownButton("全部时间", self.inner)
            self.range_dropdown_btn.clicked.connect(self._open_range_menu)
            top_bar.addWidget(self.range_dropdown_btn)

            self.custom_date_btn = _CustomDatePillButton(self._custom_date_pill_text(), self.inner)
            self.custom_date_btn.clicked.connect(self._open_custom_calendar)
            self.custom_date_btn.hide()
            top_bar.addWidget(self.custom_date_btn)

            self.subtitle = _ElidedLabel("", objectName="usageFaint", parent=self.inner)
            top_bar.addWidget(self.subtitle, 1)

            self.refresh_button = _RefreshIconButton(self.inner)
            self.refresh_button.clicked.connect(self.refresh)
            top_bar.addWidget(self.refresh_button)
            col.addLayout(top_bar)

            # Popovers
            self.range_menu = _RangeMenuPopover(self)
            self.range_menu.choiceSelected.connect(self._on_range_menu_choice)
            self.range_menu.closed.connect(self._sync_dropdown_open_state)
            self.custom_popover = _CustomRangePopover(self)
            self.custom_popover.rangeChanged.connect(self._on_custom_dates_changed)
            self.custom_popover.dismissed.connect(self._sync_dropdown_open_state)

            # ── Row 1: Responsive KPI Grid (3-col wide -> 1-col horizontal narrow) ──
            self.kpi_grid = QGridLayout()
            self.kpi_grid.setContentsMargins(0, 0, 0, 0)
            self.kpi_grid.setSpacing(ui_px(12))
            self.kpi_requests = _KpiSparklineCard("请求次数", "requests", self.inner)
            self.kpi_tokens = _KpiSparklineCard("累计 Token", "tokens", self.inner)
            self.kpi_cost = _KpiSparklineCard("费用", "cost", self.inner)
            col.addLayout(self.kpi_grid)

            # ── Row 2: Responsive Middle Grid (2x2 wide -> 4x1 stacked narrow) ──
            self.mid_grid = QGridLayout()
            self.mid_grid.setContentsMargins(0, 0, 0, 0)
            self.mid_grid.setSpacing(ui_px(12))

            self.heatmap_card = _SurfaceCard(self.inner)
            self.heatmap_card.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            set_ui_height(self.heatmap_card, 208)
            hm_col = QVBoxLayout(self.heatmap_card)
            hm_col.setContentsMargins(ui_px(16), ui_px(14), ui_px(16), ui_px(10))
            hm_col.setSpacing(ui_px(8))

            hm_head = QHBoxLayout()
            hm_head.addWidget(QLabel("用量热力图", objectName="usageSectionTitle"))
            hm_head.addStretch(1)
            self.hm_track, self.hm_buttons = self._make_metric_toggle(
                self.heatmap_card, self.set_heatmap_metric
            )
            hm_head.addWidget(self.hm_track)
            hm_col.addLayout(hm_head)

            self.heatmap = BlueUsageHeatmap(self.heatmap_card)
            hm_col.addWidget(self.heatmap)

            self.health_card = _SurfaceCard(self.inner)
            self.health_card.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            set_ui_height(self.health_card, 208)
            hl_col = QVBoxLayout(self.health_card)
            hl_col.setContentsMargins(ui_px(16), ui_px(14), ui_px(16), ui_px(10))
            hl_col.setSpacing(ui_px(8))

            hl_head = QHBoxLayout()
            hl_head.addWidget(QLabel("模型健康时间线", objectName="usageSectionTitle"))
            hl_head.addStretch(1)
            self.health_rate_label = QLabel("100% 成功", objectName="usageFaint")
            hl_head.addWidget(self.health_rate_label)
            hl_col.addLayout(hl_head)

            self.health_timeline = ModelHealthTimeline(self.health_card)
            hl_col.addWidget(self.health_timeline)

            self.token_dist_card, self.token_donut, self.token_legend = self._make_donut_card(
                "Token 分布", parent=self.inner
            )
            self.cost_dist_card, self.cost_donut, self.cost_legend = self._make_donut_card(
                "费用分布", parent=self.inner
            )
            col.addLayout(self.mid_grid)

            # ── Row 3: Responsive Project Usage Card (side-by-side wide -> donut-on-top narrow) ──
            self.project_card = _SurfaceCard(self.inner)
            pr_col = QVBoxLayout(self.project_card)
            pr_col.setContentsMargins(ui_px(18), ui_px(14), ui_px(18), ui_px(14))
            pr_col.setSpacing(ui_px(12))

            pr_head = QHBoxLayout()
            pr_head.addWidget(QLabel("项目用量统计", objectName="usageSectionTitle"))
            pr_head.addStretch(1)
            self.proj_track, self.proj_buttons = self._make_metric_toggle(
                self.project_card, self.set_project_metric
            )
            pr_head.addWidget(self.proj_track)
            pr_col.addLayout(pr_head)

            self.proj_grid = QGridLayout()
            self.proj_grid.setContentsMargins(0, 0, 0, 0)
            self.proj_grid.setHorizontalSpacing(ui_px(20))
            self.proj_grid.setVerticalSpacing(ui_px(14))

            self.proj_donut_holder = QWidget(self.project_card)
            donut_wrap = QHBoxLayout(self.proj_donut_holder)
            donut_wrap.setContentsMargins(0, 0, 0, 0)
            donut_wrap.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.project_donut = _DonutChartWidget(146, self.proj_donut_holder)
            donut_wrap.addWidget(self.project_donut)

            self.proj_list_holder = QWidget(self.project_card)
            self.proj_list_holder.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            proj_right = QVBoxLayout(self.proj_list_holder)
            proj_right.setContentsMargins(0, 0, 0, 0)
            proj_right.setSpacing(ui_px(8))
            self.project_rows_layout = QVBoxLayout()
            self.project_rows_layout.setContentsMargins(0, 0, 0, 0)
            self.project_rows_layout.setSpacing(ui_px(10))
            proj_right.addLayout(self.project_rows_layout)

            axis_row = QHBoxLayout()
            axis_row.setContentsMargins(ui_px(15), 0, ui_px(15), 0)
            self.proj_axis_left = QLabel("", objectName="usageFaint")
            self.proj_axis_mid = QLabel("", objectName="usageFaint")
            self.proj_axis_mid.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.proj_axis_right = QLabel("", objectName="usageFaint")
            self.proj_axis_right.setAlignment(Qt.AlignmentFlag.AlignRight)
            axis_row.addWidget(self.proj_axis_left, 1)
            axis_row.addWidget(self.proj_axis_mid, 1)
            axis_row.addWidget(self.proj_axis_right, 1)
            proj_right.addLayout(axis_row)
            proj_right.addStretch(1)

            pr_col.addLayout(self.proj_grid)
            col.addWidget(self.project_card)

            # ── Row 4: Model Performance Table with Edge-to-Edge Rules & Horizontal Scroll ──
            self.table_card = _SurfaceCard(self.inner)
            tb_col = QVBoxLayout(self.table_card)
            tb_col.setContentsMargins(1, ui_px(16), 1, 1)
            tb_col.setSpacing(ui_px(8))

            tb_head = QHBoxLayout()
            tb_head.setContentsMargins(ui_px(19), 0, ui_px(19), 0)
            tb_head.addWidget(QLabel("模型数据", objectName="usageSectionTitle"))
            tb_head.addStretch(1)
            tb_col.addLayout(tb_head)

            self.table_hscroll = QScrollArea(self.table_card)
            self.table_hscroll.setObjectName("usageTableScroll")
            self.table_hscroll.setWidgetResizable(True)
            self.table_hscroll.setFrameShape(QScrollArea.Shape.NoFrame)
            self.table_hscroll.viewport().setAutoFillBackground(False)
            self.table_hscroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.table_hscroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            tb_col.addWidget(self.table_hscroll)

            self.table_inner = QWidget()
            self.table_inner.setObjectName("usageCanvas")
            self.table_inner.setMinimumWidth(self._table_metrics()[3])
            self.table_hscroll.setWidget(self.table_inner)

            self.table_container = QVBoxLayout(self.table_inner)
            self.table_container.setContentsMargins(0, 0, 0, 0)
            self.table_container.setSpacing(0)
            col.addWidget(self.table_card)

            self._apply_responsive_layout(force=True)
            self._apply_styles()
            self._restore_snapshot()
            self.scroll.viewport().installEventFilter(self)
            self.table_hscroll.viewport().installEventFilter(self)

        mark_deferred_typography(self)

    def _make_metric_toggle(self, parent: QWidget, callback) -> tuple[_SegmentedTrack, dict[str, QPushButton]]:
        track = _SegmentedTrack(parent)
        group = QButtonGroup(self)
        buttons: dict[str, QPushButton] = {}
        for key, label in (("tokens", "Token"), ("requests", "请求"), ("cost", "费用")):
            btn = _PillSegmentButton(label, track)
            btn.clicked.connect(lambda _=False, k=key: callback(k))
            group.addButton(btn)
            track.layout().addWidget(btn)
            buttons[key] = btn
        buttons["tokens"].setChecked(True)
        return track, buttons

    def _make_donut_card(self, title: str, *, parent: QWidget | None = None) -> tuple[_SurfaceCard, _DonutChartWidget, QVBoxLayout]:
        card = _SurfaceCard(parent or self.inner)
        card.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        set_ui_height(card, 214)
        col = QVBoxLayout(card)
        col.setContentsMargins(ui_px(16), ui_px(14), ui_px(16), ui_px(14))
        col.setSpacing(ui_px(10))
        col.addWidget(QLabel(title, objectName="usageSectionTitle"))

        body = QHBoxLayout()
        body.setSpacing(ui_px(14))
        donut = _DonutChartWidget(112, card)
        body.addWidget(donut, 0, Qt.AlignmentFlag.AlignVCenter)

        legend = QVBoxLayout()
        legend.setContentsMargins(0, 0, 0, 0)
        legend.setSpacing(ui_px(5))
        legend.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        body.addLayout(legend, 1)
        col.addLayout(body, 1)
        return card, donut, legend

    def _theme_key(self) -> tuple[bool, bool, float]:
        return (theme.is_dark(), theme.overlay_revision(), round(float(ui_scale()), 3))

    def _apply_styles(self) -> None:
        strong_ink = theme.token("ink") if theme.is_dark() else "#18181b"
        soft_muted = theme.token("muted") if theme.is_dark() else "#71717a"
        hbar_bg = "#3f4453" if theme.is_dark() else "#c4c6cc"
        hbar_hover = "#5b6275" if theme.is_dark() else "#9ca3af"
        hbar_h = ui_px(14)
        hbar_pad_v = ui_px(4)
        hbar_pad_h = ui_px(12)
        hbar_radius = max(2, (hbar_h - hbar_pad_v * 2) // 2)
        raw_qss = (
            "QWidget#usagePage, QWidget#usageCanvas { background:transparent; }"
            "QScrollArea#usageScroll, QScrollArea#usageTableScroll { background:transparent; border:0; }"
            "QScrollArea#usageTableScroll QScrollBar:horizontal {"
            f" background:transparent; height:{hbar_h}px; margin:{hbar_pad_v}px {hbar_pad_h}px {hbar_pad_v}px {hbar_pad_h}px; }}"
            "QScrollArea#usageTableScroll QScrollBar::handle:horizontal {"
            f" background:{hbar_bg}; border-radius:{hbar_radius}px; min-width:{ui_px(36)}px; }}"
            f"QScrollArea#usageTableScroll QScrollBar::handle:horizontal:hover {{ background:{hbar_hover}; }}"
            "QScrollArea#usageTableScroll QScrollBar::add-line:horizontal,"
            "QScrollArea#usageTableScroll QScrollBar::sub-line:horizontal { width:0px; }"
            "QScrollArea#usageTableScroll QScrollBar::add-page:horizontal,"
            "QScrollArea#usageTableScroll QScrollBar::sub-page:horizontal { background:transparent; }"
            f"QLabel#usageSectionTitle {{ color:{strong_ink}; font-size:14px; font-weight:500; background:transparent; }}"
            f"QLabel#usageKpiNumber {{ color:{strong_ink}; font-size:26px; font-weight:700; background:transparent; letter-spacing:-0.4px; }}"
            "QLabel#usageSubRich { color:@muted; font-size:12px; font-weight:400; background:transparent; }"
            f"QLabel#usageMuted {{ color:{soft_muted}; font-size:12px; font-weight:400; background:transparent; }}"
            f"QLabel#usageFaint {{ color:{soft_muted}; font-size:11.5px; font-weight:400; background:transparent; }}"
            "QLabel#usageCell { color:@ink_soft; font-size:12.5px; font-weight:400; background:transparent; }"
            "QLabel#usageCellStrong { color:@ink; font-size:13px; font-weight:500; background:transparent; }"
            f"QLabel#usageProjectName {{ color:{strong_ink}; font-size:13px; font-weight:500; background:transparent; }}"
            f"QLabel#usageProjectValue {{ color:{strong_ink}; font-size:13px; font-weight:500; background:transparent; }}"
            "QFrame#usageRowRule { background:@divider; border:0; }"
        )
        # 不把随暗色三元式变化的字符串挂到 STYLE_TEMPLATE_PROPERTY 上，避免
        # refresh_widgets 先套旧模板、_refresh_theme_palette 再重写触发双倍重抛光。
        self.setProperty(theme.STYLE_TEMPLATE_PROPERTY, None)
        theme.apply_stylesheet(self, theme.css(raw_qss))
        self._rendered_theme_key = self._theme_key()
        self.range_menu.apply_theme()
        self.custom_popover.apply_theme()

    def _refresh_theme_palette(self) -> None:
        if getattr(self, "_refreshing_theme", False):
            return
        self._refreshing_theme = True
        try:
            self._apply_styles()
            theme.refresh_widgets(self)
            if self._dataset is not None:
                self._render_summary()
            self.update()
            for child in self.findChildren(QWidget):
                child.update()
        finally:
            self._refreshing_theme = False

    def showEvent(self, event) -> None:
        sync_deferred_typography_on_show(self)
        if getattr(self, "_rendered_theme_key", None) != self._theme_key():
            self._refresh_theme_palette()
        self._apply_responsive_layout()
        self._sync_table_scroll_height()
        super().showEvent(event)
        self.refresh()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_responsive_layout()
        self._sync_table_scroll_height()

    def eventFilter(self, watched, event) -> bool:
        if event.type() == QEvent.Type.Resize:
            if watched is self.scroll.viewport():
                self._apply_responsive_layout()
                self._sync_table_scroll_height()
            elif watched is self.table_hscroll.viewport():
                self._sync_table_scroll_height()
        return super().eventFilter(watched, event)

    def _apply_responsive_layout(self, *, force: bool = False) -> None:
        avail_w = self.scroll.viewport().width()
        if avail_w <= 0:
            if self.testAttribute(Qt.WidgetAttribute.WA_Resized) and self.width() > 0:
                avail_w = self.width()
            else:
                host_stack = getattr(self.host, "main_stack", None) if self.host is not None else None
                if host_stack is not None and host_stack.width() > 0:
                    avail_w = host_stack.width()
                elif self.width() > 0:
                    avail_w = self.width()
                else:
                    avail_w = ui_px(1000)
        kpi_compact = avail_w < ui_px(920)
        mid_stacked = avail_w < ui_px(960)
        proj_stacked = avail_w < ui_px(820)
        mode = (kpi_compact, mid_stacked, proj_stacked)
        if not force and mode == self._layout_mode:
            return
        self._layout_mode = mode

        # 1. KPI Cards: 3-column wide vs 1-column horizontal-sparkline narrow
        kpis = (self.kpi_requests, self.kpi_tokens, self.kpi_cost)
        for card in kpis:
            self.kpi_grid.removeWidget(card)
            card.set_compact(kpi_compact)
        for c in range(3):
            self.kpi_grid.setColumnStretch(c, 0)
        if kpi_compact:
            for r, card in enumerate(kpis):
                self.kpi_grid.addWidget(card, r, 0)
            self.kpi_grid.setColumnStretch(0, 1)
        else:
            for c, card in enumerate(kpis):
                self.kpi_grid.addWidget(card, 0, c)
                self.kpi_grid.setColumnStretch(c, 1)

        # 2. Middle 4 Cards: 2x2 wide vs 4x1 full-width stacked narrow
        mids = (self.heatmap_card, self.health_card, self.token_dist_card, self.cost_dist_card)
        for card in mids:
            self.mid_grid.removeWidget(card)
        self.mid_grid.setColumnStretch(0, 0)
        self.mid_grid.setColumnStretch(1, 0)
        if mid_stacked:
            for r, card in enumerate(mids):
                self.mid_grid.addWidget(card, r, 0)
            self.mid_grid.setColumnStretch(0, 1)
        else:
            self.mid_grid.addWidget(self.heatmap_card, 0, 0)
            self.mid_grid.addWidget(self.health_card, 0, 1)
            self.mid_grid.addWidget(self.token_dist_card, 1, 0)
            self.mid_grid.addWidget(self.cost_dist_card, 1, 1)
            self.mid_grid.setColumnStretch(0, 1)
            self.mid_grid.setColumnStretch(1, 1)

        # 3. Project Usage Card: donut-left wide vs donut-on-top narrow
        self.proj_grid.removeWidget(self.proj_donut_holder)
        self.proj_grid.removeWidget(self.proj_list_holder)
        self.proj_grid.setColumnStretch(0, 0)
        self.proj_grid.setColumnStretch(1, 0)
        if proj_stacked:
            self.proj_donut_holder.setMinimumWidth(0)
            self.proj_grid.addWidget(self.proj_donut_holder, 0, 0, Qt.AlignmentFlag.AlignHCenter)
            self.proj_grid.addWidget(self.proj_list_holder, 1, 0)
            self.proj_grid.setColumnStretch(0, 1)
        else:
            self.proj_donut_holder.setMinimumWidth(ui_px(240))
            self.proj_grid.addWidget(self.proj_donut_holder, 0, 0, Qt.AlignmentFlag.AlignVCenter)
            self.proj_grid.addWidget(self.proj_list_holder, 0, 1)
            self.proj_grid.setColumnStretch(0, 0)
            self.proj_grid.setColumnStretch(1, 1)

    def _table_metrics(self) -> tuple[tuple[int, ...], int, int, int]:
        num_widths = (
            0,
            ui_px(58),  # 请求次数
            ui_px(66),  # Token
            ui_px(58),  # 缓存命中
            ui_px(64),  # 费用
            ui_px(58),  # 平均耗时
            ui_px(80),  # 平均速度
            ui_px(80),  # 峰值速度
        )
        margin_h = ui_px(19)
        spacing = ui_px(12)
        min_model_w = ui_px(176)
        min_w = margin_h * 2 + spacing * (len(num_widths) - 1) + sum(num_widths[1:]) + min_model_w
        return num_widths, margin_h, spacing, min_w

    def _sync_table_scroll_height(self) -> None:
        header_h = ui_px(34) + 1
        if self._table_row_count > 0:
            rows_h = self._table_row_count * ui_px(44) + max(0, self._table_row_count - 1)
        else:
            rows_h = ui_px(64)
        needs_hbar = self.table_hscroll.viewport().width() < self.table_inner.minimumWidth()
        extra = (ui_px(14) + 2 * ui_px(4)) if needs_hbar else 0
        self.table_hscroll.setFixedHeight(header_h + rows_h + extra)
        last_row = getattr(self, "_last_table_row", None)
        if last_row is not None and isValid(last_row):
            last_row.set_round_bottom(not needs_hbar)

    def _cancel_pending_jobs(self) -> None:
        for job in self._jobs.values():
            job.cancelled.set()
        self._jobs.clear()
        if self._loading:
            self._ticket += 1
        self._loading = False
        self.refresh_button.setEnabled(True)

    def hideEvent(self, event) -> None:
        self.range_menu.close()
        self.custom_popover.close()
        self._cancel_pending_jobs()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:
        self._closed = True
        self.range_menu.close()
        self.custom_popover.close()
        self._cancel_pending_jobs()
        super().closeEvent(event)

    def _collect_projects(self) -> list[tuple[Path, str]]:
        return collect_usage_projects(self.host)

    def _restore_snapshot(self) -> None:
        snap_path = _snapshot_path()
        if snap_path is not None:
            projects = self._collect_projects()
            snap = load_usage_snapshot(
                snap_path,
                allowed_projects=[p for p, _ in projects],
                now=time.time(),
            )
            if snap is not None:
                self._dataset = snap
                self._render_summary()
                return
        self._show_loading_state()

    def _show_loading_state(self) -> None:
        self.subtitle.setText("正在扫描本地 Token 用量…")
        for card in (self.kpi_requests, self.kpi_tokens, self.kpi_cost):
            card.value_label.setText("—")
            card.line1_label.setText("")
            card.line2_label.setText("")
            card.sparkline.set_series([])
        self.health_rate_label.setText("加载中")
        self.health_timeline.set_loading(True)
        self.token_donut.set_data([], "—", "加载中")
        self.cost_donut.set_data([], "—", "加载中")
        self.project_donut.set_data([], "—", "加载中")
        for legend in (self.token_legend, self.cost_legend):
            self._clear_layout(legend)
            lbl = QLabel("正在加载…", objectName="usageFaint")
            legend.addWidget(lbl)
            lbl.show()
        self._clear_layout(self.project_rows_layout)
        proj_lbl = QLabel("正在加载项目空间用量…", objectName="usageFaint")
        proj_lbl.setContentsMargins(0, ui_px(24), 0, ui_px(24))
        self.project_rows_layout.addWidget(proj_lbl)
        proj_lbl.show()
        self._last_table_row = None
        self._clear_layout(self.table_container)
        self._add_model_table_row(
            ("模型", "请求次数", "Token", "缓存命中", "费用", "平均耗时", "平均速度", "峰值速度"),
            header=True,
            show_rule=True,
        )
        self._table_row_count = 0
        tbl_lbl = QLabel("正在加载模型数据…", objectName="usageFaint")
        tbl_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        tbl_lbl.setContentsMargins(0, ui_px(24), 0, ui_px(14))
        self.table_container.addWidget(tbl_lbl)
        tbl_lbl.show()
        self._sync_table_scroll_height()

    def refresh(self) -> None:
        if self._closed or self.isHidden():
            return
        for existing in self._jobs.values():
            existing.cancelled.set()
        self._ticket += 1
        ticket = self._ticket
        self._loading = True
        self.refresh_button.setEnabled(False)
        if self._dataset is None:
            self._show_loading_state()
        projects = self._collect_projects()
        cached_ds = self._dataset if self._dataset_fingerprint is not None else None
        cached_fp = self._dataset_fingerprint
        session_cache = dict(self._session_cache)
        snap_path = _snapshot_path()

        def _worker(
            cancelled,
            items=projects,
            ds=cached_ds,
            fp=cached_fp,
            sc=session_cache,
            sp=snap_path,
        ):
            res = scan_usage_dataset(
                items,
                cached_dataset=ds,
                cached_fingerprint=fp,
                session_cache=sc,
                cancelled=cancelled,
            )
            if isinstance(res, UsageScanResult) and res.changed and sp is not None and not cancelled.is_set():
                save_usage_snapshot(sp, res.dataset)
            return res

        job = WorkspaceJob("usage", ticket, _worker)
        self._jobs[ticket] = job
        job.signals.completed.connect(self._on_job_completed)
        QThreadPool.globalInstance().start(job)

    @Slot(object)
    def _on_job_completed(self, payload: object) -> None:
        _kind, ticket, result, error = payload
        self._jobs.pop(ticket, None)
        if self._closed or not isValid(self) or ticket != self._ticket:
            return
        self._loading = False
        self.refresh_button.setEnabled(True)
        if error:
            self._scan_failed = True
            self.subtitle.setText(f"读取用量失败：{error}")
            if self._dataset is None:
                self.health_rate_label.setText("—")
                self.health_timeline.set_loading(False)
            return
        if isinstance(result, UsageScanResult):
            had_error = self._scan_failed
            self._scan_failed = False
            self._dataset_fingerprint = result.fingerprint
            self._session_cache = result.session_cache
            if (
                had_error
                or result.changed
                or self._dataset is not result.dataset
                or self._summary is None
                or self._summary_key != self._summary_cache_key()
            ):
                self._dataset = result.dataset
                self._render_summary()
                rail = getattr(self.host, "left_rail", None)
                if rail is not None and hasattr(rail, "_refresh_badges"):
                    rail._refresh_badges(force=True)
        elif isinstance(result, UsageDataset):
            self._scan_failed = False
            self._dataset = result
            self._render_summary()
            rail = getattr(self.host, "left_rail", None)
            if rail is not None and hasattr(rail, "_refresh_badges"):
                rail._refresh_badges(force=True)

    def _sync_dropdown_open_state(self) -> None:
        self.range_dropdown_btn.set_open(self.range_menu.isVisible())
        self.custom_date_btn.set_open(self.custom_popover.isVisible())

    def _open_range_menu(self) -> None:
        if self.range_menu.isVisible():
            self.range_menu.close()
            return
        if self.custom_popover.isVisible():
            self.custom_popover.close()
        now_m = time.monotonic()
        if (now_m - self.range_menu.closed_at) < 0.18:
            return
        self.range_dropdown_btn.set_open(True)
        self.range_menu.open_for(self.range_dropdown_btn, self._range_key)

    def _open_custom_calendar(self) -> None:
        if self.custom_popover.isVisible():
            self.custom_popover.close()
            return
        if self.range_menu.isVisible():
            self.range_menu.close()
        now_m = time.monotonic()
        if (now_m - self.custom_popover.closed_at) < 0.18:
            return
        self.custom_date_btn.set_open(True)
        self.custom_popover.open_for(self.custom_date_btn, self._custom_start_date, self._custom_end_date)

    @Slot(str)
    def _on_range_menu_choice(self, key: str) -> None:
        if key == "custom":
            self.set_range("custom")
            QTimer.singleShot(0, self, self._open_custom_calendar)
            return
        self.set_range(key)

    def set_range(self, range_key: str) -> None:
        alias = {"week": "this_week", "month": "last_30d"}.get(range_key, range_key)
        valid = {k for k, _, _ in RANGE_CHOICES}
        if alias not in valid:
            return
        self._range_key = alias
        label = dict((k, t) for k, t, _ in RANGE_CHOICES).get(alias, "全部时间")
        self.range_dropdown_btn.setText(label)
        is_custom = alias == "custom"
        self.custom_date_btn.setText(self._custom_date_pill_text())
        self.custom_date_btn.setVisible(is_custom)
        if not is_custom and self.custom_popover.isVisible():
            self.custom_popover.close()
        if self._dataset is not None:
            self._render_summary()

    @Slot(object, object)
    def _on_custom_dates_changed(self, start_d: date, end_d: date) -> None:
        lo, hi = (start_d, end_d) if start_d <= end_d else (end_d, start_d)
        self._custom_start_date = lo
        self._custom_end_date = hi
        self._custom_start_minutes = 0
        self._custom_end_minutes = 1440
        self._custom_exact_ts = None
        self.custom_date_btn.setText(self._custom_date_pill_text())
        if self._range_key != "custom":
            self.set_range("custom")
        elif self._dataset is not None:
            self._render_summary()

    def set_custom_range(self, start_dt: datetime, end_dt: datetime) -> None:
        """Programmatically set custom start/end datetimes and activate custom view."""
        lo, hi = (start_dt, end_dt) if start_dt <= end_dt else (end_dt, start_dt)
        self._custom_start_date = lo.date()
        self._custom_start_minutes = ((lo.hour * 60 + lo.minute) // 30) * 30
        if hi.hour == 0 and hi.minute == 0 and hi.date() > lo.date():
            self._custom_end_date = hi.date() - timedelta(days=1)
            self._custom_end_minutes = 1440
        else:
            self._custom_end_date = hi.date()
            rounded = ((hi.hour * 60 + hi.minute + 29) // 30) * 30
            self._custom_end_minutes = min(1440, max(30, rounded))
        self._custom_exact_ts = (lo.timestamp(), hi.timestamp())
        self.set_range("custom")

    def _custom_timestamps(self) -> tuple[float, float]:
        if self._custom_exact_ts is not None:
            return self._custom_exact_ts
        s_ts = _date_minutes_to_ts(self._custom_start_date, self._custom_start_minutes)
        e_ts = _date_minutes_to_ts(self._custom_end_date, self._custom_end_minutes)
        return min(s_ts, e_ts), max(s_ts, e_ts)

    def _custom_date_pill_text(self) -> str:
        return f"{self._custom_start_date.strftime('%Y/%m/%d')} - {self._custom_end_date.strftime('%Y/%m/%d')}"

    def refresh_typography(self) -> None:
        self._canvas_layout.setContentsMargins(ui_px(28), ui_px(18), ui_px(28), ui_px(24))
        self.inner.setMaximumWidth(min(1520, ui_px(1280)))
        for card in (self.kpi_requests, self.kpi_tokens, self.kpi_cost):
            card.refresh_typography()
        set_ui_height(self.heatmap_card, 208)
        set_ui_height(self.health_card, 208)
        self.heatmap.refresh_typography()
        self.health_timeline.refresh_typography()
        set_ui_height(self.token_dist_card, 214)
        set_ui_height(self.cost_dist_card, 214)
        if not self._layout_mode or not self._layout_mode[2]:
            self.proj_donut_holder.setMinimumWidth(ui_px(240))
        self.table_inner.setMinimumWidth(self._table_metrics()[3])
        self._apply_styles()
        self._apply_responsive_layout(force=True)
        self._sync_table_scroll_height()
        if self._dataset is not None:
            self._render_summary()

    def set_heatmap_metric(self, metric: str) -> None:
        if metric not in {"tokens", "requests", "cost"}:
            return
        if metric == self._heatmap_metric and self.hm_buttons[metric].isChecked():
            return
        self._heatmap_metric = metric
        for k, btn in self.hm_buttons.items():
            btn.setChecked(k == metric)
        self.heatmap.set_metric(metric)

    def set_project_metric(self, metric: str) -> None:
        if metric not in {"tokens", "requests", "cost"}:
            return
        if metric == self._project_metric and self.proj_buttons[metric].isChecked():
            return
        self._project_metric = metric
        for k, btn in self.proj_buttons.items():
            btn.setChecked(k == metric)
        if self._summary is not None:
            self._render_projects(self._summary)

    def _clear_layout(self, layout: QVBoxLayout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
            elif item.layout() is not None:
                self._clear_layout(item.layout())

    def _summary_cache_key(self) -> tuple[object, ...]:
        if self._range_key == "custom":
            s_ts, e_ts = self._custom_timestamps()
            return ("custom", s_ts, e_ts)
        return (self._range_key,)

    def _summarize_cached(self, ds: UsageDataset) -> tuple[tuple[object, ...], UsageSummary]:
        if self._summary_cache_dataset is not ds:
            self._summary_cache.clear()
            self._summary_cache_dataset = ds
        key = self._summary_cache_key()
        cached = self._summary_cache.get(key)
        if cached is not None:
            return key, cached
        if self._range_key == "custom":
            _, s_ts, e_ts = key
            summary = summarize_usage(ds, "custom", start_ts=float(s_ts), end_ts=float(e_ts))
        else:
            summary = summarize_usage(ds, self._range_key)
        if len(self._summary_cache) >= 32:
            oldest = next(iter(self._summary_cache))
            self._summary_cache.pop(oldest, None)
        self._summary_cache[key] = summary
        return key, summary

    def _render_summary(self) -> None:
        ds = self._dataset
        if ds is None:
            return
        key, summary = self._summarize_cached(ds)
        self._summary = summary
        self._summary_key = key

        if ds.active_days_total > 0:
            self.subtitle.setText(f"已记录 {ds.active_days_total} 活跃天（始于 {ds.first_day}）")
        elif ds.events:
            self.subtitle.setText("已记录请求，暂无产生 Token 用量的活跃天")
        else:
            self.subtitle.setText("暂无本地用量记录，发起对话后将自动统计")
        self.subtitle.setToolTip(
            f"累计用量中有 {summary.undated_tokens:,} 个历史 Token 缺少明细，未计入分日统计和费用估算。"
            if summary.undated_tokens else "有实际 Token 用量的日期计为活跃天。"
        )

        # ── 1. Top 3 KPI Sparkline Cards ──────────────────────────────
        g_hex = _green_accent().name()
        r_hex = _red_accent().name()
        ink_hex = theme.token_color("ink").name()
        muted_hex = theme.token_color("muted").name()
        faint_hex = theme.token_color("faint").name()

        # Card 1: Requests
        self.kpi_requests.value_label.setText(format_tokens_compact(summary.requests))
        self.kpi_requests.value_label.setToolTip(f"{summary.requests:,} 次请求")
        self.kpi_requests.line1_label.setText(
            f'<span style="color:{g_hex}">● {summary.success_requests:,} 成功</span>'
            f'&nbsp;&nbsp;<span style="color:{r_hex}">● {summary.error_requests:,} 错误</span>'
            f'&nbsp;&nbsp;<span style="color:{muted_hex}">● {summary.sessions:,} 会话</span>'
        )
        ok_rate = (summary.success_requests / summary.requests * 100.0) if summary.requests > 0 else 100.0
        avg_s = f"{summary.avg_elapsed_ms / 1000.0:.1f}s" if summary.avg_elapsed_ms > 0 else "—"
        self.kpi_requests.line2_label.setText(
            f'<span style="color:{faint_hex}">成功率 {ok_rate:.1f}% · 均耗时 {avg_s}</span>'
        )
        self.kpi_requests.sparkline.set_series(
            [(r.day, float(r.requests), f"{r.requests:,} 次请求") for r in summary.trend_days]
        )

        # Card 2: Total Tokens
        self.kpi_tokens.value_label.setText(format_tokens_compact(summary.total_tokens))
        self.kpi_tokens.value_label.setToolTip(f"{format_tokens_exact(summary.total_tokens)} tokens")
        total_in_all = summary.input_tokens + summary.cached_tokens
        self.kpi_tokens.line1_label.setText(
            f'<span style="color:{muted_hex}">{format_tokens_compact(total_in_all)} 输入 / '
            f'{format_tokens_compact(summary.output_tokens)} 输出</span>'
        )
        hit_pct = summary.cache_hit_rate * 100.0
        self.kpi_tokens.line2_label.setText(
            f'<span style="color:{faint_hex}">缓存命中 </span>'
            f'<span style="color:{ink_hex}; font-weight:500;">{hit_pct:.1f}%</span>'
            f'<span style="color:{faint_hex}"> ({format_tokens_compact(summary.cached_tokens)})</span>'
        )
        self.kpi_tokens.sparkline.set_series(
            [(r.day, float(r.total_tokens), f"{format_tokens_compact(r.total_tokens)} tokens") for r in summary.trend_days]
        )

        # Card 3: Estimated Cost
        cost_txt = format_cost_usd(summary.total_cost_usd if summary.priced_requests > 0 else None)
        self.kpi_cost.value_label.setText(cost_txt)
        self.kpi_cost.value_label.setToolTip("按公开 API 单价估算")
        avg_cost = (summary.total_cost_usd / summary.priced_requests) if summary.priced_requests > 0 else None
        self.kpi_cost.line1_label.setText(
            f'<span style="color:{muted_hex}">单次均价 {format_cost_usd(avg_cost)}</span>'
        )
        self.kpi_cost.line2_label.setText(
            f'<span style="color:{faint_hex}">已定价 {summary.priced_requests:,} / {summary.requests:,} 次请求</span>'
        )
        self.kpi_cost.sparkline.set_series(
            [(r.day, float(r.cost_usd), format_cost_usd(r.cost_usd if r.cost_usd > 0 else None)) for r in summary.trend_days]
        )

        # ── 2. Blue 29x6 Heatmap ──────────────────────────────────────
        self.heatmap.set_data(summary.heatmap_dates, summary.heatmap_grid, metric=self._heatmap_metric)

        # ── 3. Model Health Timeline ──────────────────────────────────
        self.health_rate_label.setText(f"{int(round(ok_rate))}% 成功")
        self.health_timeline.set_rows(summary.model_health)

        # ── 4. Dual Donut Distributions ───────────────────────────────
        self._render_donuts(summary)

        # ── 5. Project Usage Statistics ───────────────────────────────
        self._render_projects(summary)

        # ── 6. Model Performance Table ────────────────────────────────
        self._render_model_table(summary)

    def _populate_legend(
        self,
        layout: QVBoxLayout,
        parent_card: QWidget,
        rows: list[tuple[QColor, str, str, str]],
    ) -> None:
        self._clear_layout(layout)
        if not rows:
            empty = QLabel("暂无分布数据", objectName="usageFaint")
            layout.addWidget(empty)
            empty.show()
            return
        val_fm = QFontMetricsF(ui_font(12.5, 400))
        pct_fm = QFontMetricsF(ui_font(11.5, 400))
        val_w = max(
            ui_px(40),
            max((math.ceil(val_fm.horizontalAdvance(v)) for _, _, v, _ in rows), default=0) + ui_px(6),
        )
        pct_w = max(
            ui_px(32),
            max((math.ceil(pct_fm.horizontalAdvance(p)) for _, _, _, p in rows), default=0) + ui_px(4),
        )
        for col, name, val_txt, pct_txt in rows:
            item = QWidget(parent_card)
            item.setFixedHeight(ui_px(22))
            item.setToolTip(f"{name}\n{val_txt} · {pct_txt}")
            line = QHBoxLayout(item)
            line.setContentsMargins(0, 0, 0, 0)
            line.setSpacing(ui_px(5))

            n_lbl = _ElidedLabel(name, objectName="usageCellStrong", parent=item)
            dot = _ColorDot(col, n_lbl, width=9, parent=item)
            line.addWidget(dot)
            line.addWidget(n_lbl, 1)

            v_lbl = QLabel(val_txt, objectName="usageCell")
            v_lbl.setFixedWidth(val_w)
            v_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            line.addWidget(v_lbl)

            p_lbl = QLabel(pct_txt, objectName="usageFaint")
            p_lbl.setFixedWidth(pct_w)
            p_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            line.addWidget(p_lbl)

            layout.addWidget(item)
            item.show()

    def _render_donuts(self, summary: UsageSummary) -> None:
        models = summary.models
        top5 = list(models[:5])
        rest = list(models[5:])

        # Token distribution
        tok_segs: list[tuple[float, QColor, str]] = []
        tok_rows: list[tuple[QColor, str, str, str]] = []
        for idx, m in enumerate(top5):
            col = _series_color(idx)
            tok_segs.append((float(m.total_tokens), col, m.display_name))
            tok_rows.append((col, m.display_name, format_tokens_compact(m.total_tokens), f"{m.share * 100:.1f}%"))
        if rest:
            r_tok = sum(m.total_tokens for m in rest)
            r_share = (r_tok / summary.total_tokens) if summary.total_tokens > 0 else 0.0
            col = _series_color(5)
            tok_segs.append((float(r_tok), col, "其他"))
            tok_rows.append((col, "其他", format_tokens_compact(r_tok), f"{r_share * 100:.1f}%"))
        self.token_donut.set_data(tok_segs, format_tokens_compact(summary.total_tokens), "Token")
        self._populate_legend(self.token_legend, self.token_dist_card, tok_rows)

        # Cost distribution (same model colors for visual continuity!)
        cost_total = summary.total_cost_usd
        cost_segs: list[tuple[float, QColor, str]] = []
        cost_rows: list[tuple[QColor, str, str, str]] = []
        for idx, m in enumerate(top5):
            col = _series_color(idx)
            if m.cost_usd is not None and m.cost_usd > 0 and cost_total > 0:
                cost_segs.append((m.cost_usd, col, m.display_name))
                cost_rows.append((col, m.display_name, format_cost_usd(m.cost_usd), f"{m.cost_usd / cost_total * 100:.1f}%"))
            else:
                cost_rows.append((col, m.display_name, "-", "-"))
        if rest:
            r_cost = sum(m.cost_usd for m in rest if m.cost_usd is not None)
            col = _series_color(5)
            if r_cost > 0 and cost_total > 0:
                cost_segs.append((r_cost, col, "其他"))
                cost_rows.append((col, "其他", format_cost_usd(r_cost), f"{r_cost / cost_total * 100:.1f}%"))
            else:
                cost_rows.append((col, "其他", "-", "-"))
        self.cost_donut.set_data(
            cost_segs,
            format_cost_usd(cost_total if summary.priced_requests > 0 else None),
            "费用 (USD)",
        )
        self._populate_legend(self.cost_legend, self.cost_dist_card, cost_rows)

    def _render_projects(self, summary: UsageSummary) -> None:
        self._clear_layout(self.project_rows_layout)
        metric = self._project_metric
        projects = list(summary.projects)
        if metric == "requests":
            projects.sort(key=lambda r: (-r.requests, r.project_name))
            total_val = float(sum(p.requests for p in projects))
            center_val = format_tokens_compact(int(total_val))
            center_lbl = "请求"
        elif metric == "cost":
            projects.sort(key=lambda r: (-r.cost_usd, r.project_name))
            total_val = float(sum(p.cost_usd for p in projects))
            center_val = format_cost_usd(total_val if total_val > 0 else None)
            center_lbl = "费用"
        else:
            total_val = float(sum(p.total_tokens for p in projects))
            center_val = format_tokens_compact(int(total_val))
            center_lbl = "Token"

        segs: list[tuple[float, QColor, str]] = []
        for idx, proj in enumerate(projects[:5]):
            col = _series_color(idx)
            val = float(proj.requests if metric == "requests" else (proj.cost_usd if metric == "cost" else proj.total_tokens))
            share = (val / total_val) if total_val > 0 else 0.0
            if val > 0:
                segs.append((val, col, proj.project_name))
            card = _ProjectRowCard(proj, col, summary.heatmap_dates, metric, share, self.project_card)
            card.open_btn.clicked.connect(lambda _=False, p=proj.project_path: self._open_project_space(p))
            self.project_rows_layout.addWidget(card)
            card.show()

        if len(projects) > 5:
            rest_val = float(sum(
                (p.requests if metric == "requests" else (p.cost_usd if metric == "cost" else p.total_tokens))
                for p in projects[5:]
            ))
            if rest_val > 0:
                segs.append((rest_val, _series_color(5), "其他"))

        if not projects:
            empty = QLabel("所选范围内暂无项目空间用量", objectName="usageFaint")
            empty.setContentsMargins(0, ui_px(24), 0, ui_px(24))
            self.project_rows_layout.addWidget(empty)
            empty.show()

        self.project_donut.set_data(segs, center_val, center_lbl)

        dates = summary.heatmap_dates
        if dates:
            def _md(s: str) -> str:
                return f"{s[5:7]}/{s[8:10]}" if len(s) >= 10 else s

            self.proj_axis_left.setText(_md(dates[0]))
            self.proj_axis_mid.setText(_md(dates[len(dates) // 2]))
            self.proj_axis_right.setText(_md(dates[-1]))

    def _open_project_space(self, project_path: str) -> None:
        w = self.host
        target = Path(project_path)
        if not target.exists():
            return
        close_usage(w)
        w.reference_chrome.sync()
        switcher = getattr(w, "_switch_project", None)
        if callable(switcher):
            switcher(target)

    def _open_model_settings(self) -> None:
        opener = getattr(self.host, "open_settings", None)
        if callable(opener):
            opener("models")

    def _add_model_table_row(
        self,
        columns: tuple[str, ...],
        *,
        header: bool = False,
        dot_color: QColor | None = None,
        model_id: str = "",
        green_col_idx: int = -1,
        tooltip: str = "",
        show_rule: bool = True,
    ) -> _TableRowWidget:
        num_widths, margin_h, spacing, _ = self._table_metrics()
        rw = _TableRowWidget(self.table_inner, header=header)
        if tooltip:
            rw.setToolTip(tooltip)
        hl = QHBoxLayout(rw)
        hl.setContentsMargins(margin_h, 0, margin_h, 0)
        hl.setSpacing(spacing)
        green_hex = "#5cb874" if theme.is_dark() else "#16a34a"
        for idx, text in enumerate(columns):
            if idx == 0 and dot_color is not None:
                cell_w = QWidget(rw)
                cl = QHBoxLayout(cell_w)
                cl.setContentsMargins(0, 0, 0, 0)
                cl.setSpacing(ui_px(6))
                lbl = _ElidedLabel(text, objectName="usageCellStrong", parent=cell_w, compact=True)
                dot = _ColorDot(dot_color, lbl, width=10, parent=cell_w)
                cl.addWidget(dot)
                cl.addWidget(lbl, 0)
                if model_id:
                    open_btn = _ExternalLinkIconButton(cell_w)
                    open_btn.setToolTip(f"模型设置 · {model_id}")
                    open_btn.clicked.connect(lambda _=False: self._open_model_settings())
                    cl.addWidget(open_btn, 0, Qt.AlignmentFlag.AlignVCenter)
                cl.addStretch(1)
                hl.addWidget(cell_w, 1)
                continue
            if header:
                role = "usageFaint"
            elif text == "-":
                role = "usageFaint"
            else:
                role = "usageCellStrong"
            if idx == 0:
                lbl = _ElidedLabel(text, objectName=role, parent=rw)
                hl.addWidget(lbl, 1)
            else:
                lbl = QLabel(text, rw)
                lbl.setObjectName(role)
                lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                lbl.setFixedWidth(num_widths[idx])
                if not header and idx == green_col_idx and text != "-":
                    theme.style_widget(
                        lbl,
                        f"color:{green_hex}; font-size:13px; font-weight:500; background:transparent;",
                    )
                hl.addWidget(lbl, 0)
        self.table_container.addWidget(rw)
        rw.show()

        if show_rule:
            rule = QFrame(self.table_inner)
            rule.setObjectName("usageRowRule")
            rule.setFixedHeight(1)
            self.table_container.addWidget(rule)
            rule.show()
        return rw

    def _render_model_table(self, summary: UsageSummary) -> None:
        self._last_table_row = None
        self._clear_layout(self.table_container)
        self._add_model_table_row(
            ("模型", "请求次数", "Token", "缓存命中", "费用", "平均耗时", "平均速度", "峰值速度"),
            header=True,
            show_rule=True,
        )
        if not summary.models:
            self._table_row_count = 0
            empty = QLabel("所选时间范围内暂无模型数据", objectName="usageFaint")
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty.setContentsMargins(0, ui_px(24), 0, ui_px(14))
            self.table_container.addWidget(empty)
            empty.show()
            self._sync_table_scroll_height()
            return

        shown = summary.models[:20]
        self._table_row_count = len(shown)
        for idx, m in enumerate(shown):
            avg_s = f"{m.avg_elapsed_ms / 1000.0:.1f}s" if m.avg_elapsed_ms > 0 else "-"
            avg_tps = f"{m.avg_tok_per_sec:.1f} tok/s" if m.avg_tok_per_sec > 0 else "-"
            peak_tps = f"{m.peak_tok_per_sec:.1f} tok/s" if m.peak_tok_per_sec > 0 else "-"
            hit_str = f"{m.cache_hit_rate * 100:.1f}%"
            tip = (
                f"{m.model} · {format_tokens_exact(m.total_tokens)} tokens\n"
                f"输入 {format_tokens_exact(m.input_tokens)} · 输出 {format_tokens_exact(m.output_tokens)} · 缓存 {format_tokens_exact(m.cached_tokens)}\n"
                f"{m.requests:,} 次请求 · 错误 {m.error_requests:,} · {m.sessions} 会话"
            )
            row = self._add_model_table_row(
                (
                    m.display_name,
                    format_tokens_compact(m.requests),
                    format_tokens_compact(m.total_tokens),
                    hit_str,
                    format_cost_usd(m.cost_usd),
                    avg_s,
                    avg_tps,
                    peak_tps,
                ),
                dot_color=_series_color(idx),
                model_id=m.model,
                green_col_idx=3,
                tooltip=tip,
                show_rule=(idx < len(shown) - 1),
            )
            if idx == len(shown) - 1:
                self._last_table_row = row
        self._sync_table_scroll_height()


def close_usage(window) -> None:
    window._usage_active = False
    page = getattr(window, "_usage_page", None)
    if page is not None and window.main_stack.currentWidget() is page:
        window.main_stack.setCurrentWidget(window.chat_panel)
    topbar = getattr(window, "topbar", None)
    if topbar is not None:
        topbar.update()


def open_usage(window) -> None:
    window._plugin_return = False
    window._close_settings_page()
    if hasattr(window, "_close_auxiliary_pages"):
        window._close_auxiliary_pages(exclude="usage")
    else:
        from codepulse.desktop.automation.desktop_automation import close_automation
        from codepulse.desktop.settings.desktop_plugins import close_plugins

        close_automation(window)
        close_plugins(window)
    page = getattr(window, "_usage_page", None)
    if page is None:
        with hold_typography():
            page = UsagePage(window)
            window._usage_page = page
            window.main_stack.addWidget(page)
    window._usage_active = True
    window.main_stack.setCurrentWidget(page)
    window.file_workspace.sync_visibility()
    window.reference_chrome.sync()
    topbar = getattr(window, "topbar", None)
    if topbar is not None:
        topbar.update()
