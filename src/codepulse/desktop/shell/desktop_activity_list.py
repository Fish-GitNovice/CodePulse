"""Shared list interactions for the task page and notification popup."""
from __future__ import annotations

from PySide6.QtCore import QEvent, Qt, QRectF, QPointF
from PySide6.QtGui import QColor, QCursor, QLinearGradient, QPainter, QPainterPath, QPen, QRadialGradient
from PySide6.QtWidgets import QAbstractButton, QApplication, QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout, QWidget

from codepulse.desktop.shell.desktop_usage_kit import (
    _ElidedLabel, style_usage_label, usage_ui_font, usage_tone_color,
)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import draw_text_centred, ui_px


class ActivityRow(QAbstractButton):
    """The entire row opens the item. Reserve space for its secondary action."""

    def __init__(self, parent, title, open_item, *, compact=False):
        super().__init__(parent)
        self.setAccessibleName(title)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.clicked.connect(open_item)
        self.action = None
        self.hovered = False
        self.compact = compact
        self.highlight = False
        pad = ui_px(10 if compact else 12)
        self.line = QHBoxLayout(self)
        side = ui_px(10 if compact else 12)
        self.line.setContentsMargins(side, pad, side, pad)
        self.line.setSpacing(ui_px(10 if compact else 13))
        self.labels = QVBoxLayout()
        self.labels.setSpacing(ui_px(4))
        self.line.addLayout(self.labels, 1)
        self.add_text(title, 13.5 if compact else 14, 500, "@ink")

    def sizeHint(self):
        return self.layout().sizeHint()

    def minimumSizeHint(self):
        return self.layout().minimumSize()

    def add_text(self, text, size=12, weight=400, color="@muted"):
        label = _ElidedLabel(text, self)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        label.setToolTip(text)
        style_usage_label(label, size, weight, color=color)
        self.labels.addWidget(label)
        return label

    def add_meta(self, text, *, accent=False):
        label = QLabel(text, self)
        if accent and self.compact:
            style_usage_label(label, 12, 500, color="@warning")
        elif accent:
            style_usage_label(label, 12, 500, color="@link",
                              extra_css="background:@accent_soft; border-radius:14px; padding:0 11px;")
            label.setFixedHeight(ui_px(28))
        else:
            style_usage_label(label, 11.5 if self.compact else 12, 400, color="@muted", tnum=True)
        self.line.addWidget(label, 0, Qt.AlignmentFlag.AlignVCenter)
        return label

    def add_action(self, button):
        self.action = button
        policy = button.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        button.setSizePolicy(policy)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.line.insertWidget(2, button)
        self._sync()

    def _sync(self):
        if self.action is not None:
            self.action.setVisible(self.hovered or self.hasFocus())
        self.update()

    def _set_hovered(self, hovered: bool):
        flag = bool(hovered)
        if self.hovered != flag:
            self.hovered = flag
            self._sync()

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            self._set_hovered(True)
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            self._set_hovered(False)
        return super().event(event)

    def enterEvent(self, event):
        super().enterEvent(event)
        self._set_hovered(True)

    def mouseMoveEvent(self, event):
        if self.rect().contains(event.position().toPoint()):
            self._set_hovered(True)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self._set_hovered(False)

    def showEvent(self, event):
        super().showEvent(event)
        win = self.window()
        if win is not None and (win.isActiveWindow() or QApplication.activePopupWidget() is win):
            target = QApplication.widgetAt(QCursor.pos())
            if target is not None and (target is self or self.isAncestorOf(target)):
                self._set_hovered(True)

    def hideEvent(self, event):
        self._set_hovered(False)
        super().hideEvent(event)

    def focusInEvent(self, event):
        super().focusInEvent(event)
        self._sync()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self._sync()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.click()
        elif event.key() == Qt.Key.Key_Delete and self.action is not None:
            self.action.click()
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event):
        active = self.hovered or self.hasFocus() or self.isDown()
        if not active and not self.highlight:
            return
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(Qt.PenStyle.NoPen)
            if self.highlight:
                color = usage_tone_color("amber")
                color.setAlpha((32 if active else 21) if theme.is_dark() else (24 if active else 13))
            else:
                color = theme.token_color("session_selected" if self.isDown() else "hover")
                if not self.isDown():
                    color.setAlpha(175)
            p.setBrush(color)
            p.drawRoundedRect(QRectF(self.rect()), ui_px(10), ui_px(10))


class SectionLabel(QLabel):
    """Group heading with a quiet count aligned to the text baseline."""

    def __init__(self, parent, title, count, *, compact=False):
        super().__init__(f"{title}  {count}", parent)
        self.title = title
        self.count = str(count)
        self.compact = compact
        self.setAccessibleName(self.text())
        style_usage_label(self, 12 if compact else 13.5, 500, color="@ink_soft" if compact else "@ink")
        self.setContentsMargins(ui_px(8 if compact else 2), 0, ui_px(20), 0)
        self.setMinimumHeight(ui_px(32 if compact else 30))

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(theme.token_color("ink_soft" if self.compact else "ink"))
            bounds = QRectF(self.contentsRect())
            draw_text_centred(p, bounds, self.title, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                              font=self.font())
            x = bounds.x() + self.fontMetrics().horizontalAdvance(self.title) + ui_px(7)
            h = ui_px(16 if self.compact else 18)
            f = usage_ui_font(11, 500, tnum=True)
            p.setFont(f)
            width = max(h, p.fontMetrics().horizontalAdvance(self.count) + ui_px(10))
            badge = QRectF(x, (self.height() - h) / 2, width, h)
            p.setBrush(theme.token_color("hover"))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(badge, h / 2, h / 2)
            p.setPen(theme.token_color("ink_soft"))
            draw_text_centred(p, badge, self.count, Qt.AlignmentFlag.AlignCenter, font=f)


class ActivityArtwork(QWidget):
    """Resolution-independent empty-state drawing using the CodePulse waveform."""

    def __init__(self, parent, *, bell=False):
        super().__init__(parent)
        self.bell = bell
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.refresh_typography()

    def refresh_typography(self):
        self.setFixedSize(ui_px(126 if self.bell else 196), ui_px(68 if self.bell else 112))

    def paintEvent(self, event):
        from codepulse.desktop.shell.desktop_usage_kit import ensure_kit_icons
        from codepulse.desktop.workspace.desktop_workspace import paint_icon

        ensure_kit_icons()
        dark = theme.is_dark()
        blue = usage_tone_color("blue")
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.translate(self.width() / 2, self.height() / 2)
            p.scale(self.height() / 112, self.height() / 112)
            halo = QRadialGradient(0, 0, 55)
            for point, alpha in ((0, 40), (1, 0)):
                tint = QColor(blue)
                tint.setAlpha(alpha)
                halo.setColorAt(point, tint)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(halo)
            p.drawEllipse(QRectF(-56, -56, 112, 112))

            # Two small offset task sheets, with the front sheet in focus.
            for angle, dx, dy in ((-12, -8, -5), (6, 5, 4)):
                p.save()
                p.translate(dx, dy)
                p.rotate(angle)
                face = QLinearGradient(0, -30, 0, 30)
                face.setColorAt(0, QColor("#282e40" if dark else "#ffffff"))
                face.setColorAt(1, QColor("#171c2a" if dark else "#edf3ff"))
                p.setPen(QPen(QColor("#434d68" if dark else "#cad8f0"), 1.3))
                p.setBrush(face)
                p.drawRoundedRect(QRectF(-41, -28, 82, 56), 10, 10)
                if angle > 0:
                    p.setPen(Qt.PenStyle.NoPen)
                    p.setBrush(QColor("#3a4869" if dark else "#dbe7ff"))
                    for i, length in enumerate((48, 34)):
                        p.drawRoundedRect(QRectF(-28, -14 + i*11, length, 4), 2, 2)
                p.restore()

            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(blue)
            p.drawEllipse(QPointF(34, 21), 18, 18)
            paint_icon(p, "kit_bell" if self.bell else "kit_pulse", "#ffffff", QRectF(22, 9, 24, 24))
            p.setBrush(QColor("#7795db" if dark else "#97b5f8"))
            for x, y, size in ((-62, 14, 6), (54, -26, 7), (68, -13, 3)):
                star = QPainterPath()
                star.moveTo(x, y-size)
                for dx, dy in ((size, 0), (0, size), (-size, 0), (0, -size)):
                    star.quadTo(x, y, x+dx, y+dy)
                p.drawPath(star)
