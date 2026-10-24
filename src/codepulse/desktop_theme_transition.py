"""One theme action with a circular reveal over the live, updated window."""
from __future__ import annotations

import math
from dataclasses import replace

from PySide6.QtCore import QEasingCurve, QEvent, QPointF, QRectF, Qt, QVariantAnimation
from PySide6.QtGui import QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QPushButton, QWidget

from . import desktop_theme as theme


class ThemeToggleButton(QPushButton):
    def __init__(self, window):
        super().__init__(window)
        self.owner = window
        self.setObjectName('themeToggle')
        self.setFixedSize(30, 30)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.clicked.connect(lambda: toggle_theme(window))
        theme.style_widget(self, 'QPushButton { background:transparent; border:0; padding:0; }')
        self.sync_theme()

    def sync_theme(self):
        self.setToolTip('切换为浅色' if theme.is_dark() else '切换为深色')
        self.setAccessibleName(self.toolTip())
        self.update()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            # The surface is only press feedback. Mouse hover or focus retained
            # after a click must not leave a gray tile behind the theme icon.
            if self.isDown():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color('hover'))
                painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 5, 5)
            pen = QPen(theme.token_color('ink_soft' if self.underMouse() or self.hasFocus() else 'muted'), 1.6)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            center = QPointF(self.width() / 2, self.height() / 2)
            if theme.is_dark():
                painter.drawEllipse(center, 3.5, 3.5)
                for index in range(8):
                    angle = index * math.pi / 4
                    painter.drawLine(center + QPointF(math.cos(angle) * 6, math.sin(angle) * 6),
                                     center + QPointF(math.cos(angle) * 8, math.sin(angle) * 8))
            else:
                moon = QPainterPath()
                moon.addEllipse(QRectF(center.x() - 7, center.y() - 7, 14, 14))
                cut = QPainterPath()
                cut.addEllipse(QRectF(center.x() - 2, center.y() - 9, 13, 13))
                painter.drawPath(moon.subtracted(cut))


class ThemeReveal(QWidget):
    """Composite two native-resolution frames, then return to the live UI."""
    DURATION_MS = 560

    def __init__(self, window, snapshot, origin):
        super().__init__(window)
        self.setObjectName('themeReveal')
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_NoMousePropagation)
        # The overlay paints every pixel. Qt can skip repainting the whole
        # transcript/tree under it on each animation tick.
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.snapshot = snapshot
        self.target_snapshot = QPixmap()
        self.origin = QPointF(origin)
        self.radius = 0.
        self.setGeometry(window.rect())
        self.max_radius = max(math.hypot(corner.x() - self.origin.x(), corner.y() - self.origin.y())
                              for corner in (self.rect().topLeft(), self.rect().topRight(),
                                             self.rect().bottomLeft(), self.rect().bottomRight())) + 2
        self.animation = QVariantAnimation(self)
        self.animation.setDuration(self.DURATION_MS)
        self.animation.setStartValue(0.)
        self.animation.setEndValue(self.max_radius)
        self.animation.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self.animation.valueChanged.connect(self.set_radius)
        self.animation.finished.connect(self.finish)
        window.installEventFilter(self)

    def start(self):
        # No event loop runs between hide/grab/show, so the freshly styled
        # window is captured without flashing it before the reveal starts.
        self.hide()
        self.target_snapshot = self.parentWidget().grab()
        self.show()
        self.raise_()
        # Theme stylesheet polishing may reset this attribute; restore it only
        # after the new palette and the overlay's show event have settled.
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.animation.start()

    def set_radius(self, radius):
        self.radius = float(radius)
        self.update()

    def paintEvent(self, event):
        circle = QPainterPath()
        circle.addEllipse(self.origin, self.radius, self.radius)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawPixmap(0, 0, self.snapshot)
            if not self.target_snapshot.isNull():
                painter.setClipPath(circle)
                painter.drawPixmap(0, 0, self.target_snapshot)

    def mousePressEvent(self, event):
        event.accept()

    def mouseReleaseEvent(self, event):
        event.accept()

    def eventFilter(self, watched, event):
        if event.type() in {QEvent.Type.Resize, QEvent.Type.Hide, QEvent.Type.Close}:
            self.finish()
        return False

    def finish(self):
        window = self.parentWidget()
        if window is not None:
            window.removeEventFilter(self)
            if getattr(window, '_theme_reveal', None) is self:
                window._theme_reveal = None
        self.animation.stop()
        self.hide()
        self.snapshot = QPixmap()
        self.target_snapshot = QPixmap()
        self.deleteLater()


def toggle_theme(window):
    if getattr(window, '_theme_reveal', None) is not None:
        return False
    target = theme.LIGHT if theme.is_dark() else theme.DARK
    window._dismiss_topbar_menu()
    # A cached-frame reveal freezes every visible progress indicator and stream
    # for its entire duration, even though their timers keep running underneath.
    # Active turns must keep painting the live widget tree instead.
    transcript = getattr(window, 'transcript', None)
    activity = transcript.activity() if transcript is not None else None
    running = (getattr(window, 'busy', False) or getattr(transcript, 'busy', False)
               or activity is not None and activity.running)
    snapshot = window.grab() if window.isVisible() and not running else None
    reveal = None
    if snapshot is not None and not snapshot.isNull():
        origin = window.rect().topRight()
        reveal = ThemeReveal(window, snapshot, origin)
        window._theme_reveal = reveal
        reveal.show()
        reveal.raise_()
    try:
        saved = window._apply_settings(replace(window.preferences, theme=target),
                                       changed_fields={'theme'}, announce=False)
    except Exception:
        if reveal is not None:
            reveal.finish()
        raise
    if not saved:
        if reveal is not None:
            reveal.finish()
        return False
    if reveal is not None:
        reveal.start()
    return True
