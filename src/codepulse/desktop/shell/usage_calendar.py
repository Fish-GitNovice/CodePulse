"""Custom date range selection for the usage dashboard."""
from __future__ import annotations

from datetime import date, datetime, timedelta
import time

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFontMetricsF, QPainter, QPen
from PySide6.QtWidgets import QFrame, QPushButton, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import (
    arm_trigger_replay_guard, clamp_popup_to_screen, paint_popup_shadow, popup_card_border,
    POPUP_MARGIN, register_hover_popup, settle_popup_trigger, unregister_hover_popup,
)
from codepulse.desktop.theme.desktop_typography import draw_text_centred, ui_px
from codepulse.desktop.theme.desktop_ui import HoverTrackMixin, ui_font

from codepulse.desktop.shell.usage_surface import _blue_accent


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
