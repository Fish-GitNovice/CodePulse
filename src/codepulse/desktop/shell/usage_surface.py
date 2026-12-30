"""Shared colors, surfaces and card painting for usage views."""
from __future__ import annotations

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QFrame, QSizePolicy, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import ui_px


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
