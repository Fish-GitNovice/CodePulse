"""Usage range dropdown and segmented switches."""
from __future__ import annotations

import time

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFontMetricsF, QPainter, QPen
from PySide6.QtWidgets import QFrame, QHBoxLayout, QPushButton, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import (
    arm_trigger_replay_guard, clamp_popup_to_screen, paint_popup_shadow, popup_card_border,
    POPUP_MARGIN, register_hover_popup, settle_popup_trigger, unregister_hover_popup,
)
from codepulse.desktop.theme.desktop_typography import draw_text_centred, ui_px
from codepulse.desktop.theme.desktop_ui import HoverTrackMixin, ui_font
from codepulse.usage_stats import RANGE_CHOICES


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
