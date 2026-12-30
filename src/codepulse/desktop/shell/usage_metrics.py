"""Usage metric labels, icons, sparklines and summary cards."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFontMetricsF, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QGridLayout, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QToolTip, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import set_ui_height, set_ui_size, ui_px, ui_scale
from codepulse.desktop.theme.desktop_ui import HoverTrackMixin, ui_font
from codepulse.desktop.theme.svg_icon import REFRESH_ICON_SVG, render_svg, wrap_body

from codepulse.desktop.shell.usage_surface import _blue_accent, _SurfaceCard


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
