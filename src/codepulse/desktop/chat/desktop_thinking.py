"""A small, paint-only waiting indicator for streamed responses."""
from __future__ import annotations

import time

from PySide6.QtCore import QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import QLabel, QSizePolicy

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography


class ThinkingLabel(QLabel):
    """Sweep a highlight over text without relaying out the message each frame."""

    dismissed = Signal()
    SWEEP_SECONDS = 1.8
    FADE_SECONDS = .18

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(0)
        self._shimmer = False
        self._fade_started = None
        self._started = time.monotonic()
        self._text_metrics_cache = None
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.CoarseTimer)
        # The sweep uses monotonic time, so fewer wakeups preserve its speed.
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)

    def sizeHint(self):
        metrics = self.fontMetrics()
        return QSize(metrics.horizontalAdvance(self.text())+4, metrics.height()+4)

    def minimumSizeHint(self):
        return QSize(0, self.sizeHint().height())

    def start(self, text):
        text = text or ""
        if (
            self._shimmer
            and self._fade_started is None
            and self.text() == text
            and not self.isHidden()
        ):
            if self.isVisible() and not self._timer.isActive():
                self._timer.start()
            return
        if not self._shimmer:
            self._started = time.monotonic()
        self._shimmer = True
        self._fade_started = None
        if self.text() != text:
            self.setText(text)
        if self.isHidden():
            self.show()
        if self.isVisible() and not self._timer.isActive():
            self._timer.start()
        self.update()

    def show_status(self, text):
        text = text or ""
        want_visible = bool(text)
        if (
            not self._shimmer
            and self._fade_started is None
            and not self._timer.isActive()
            and self.text() == text
            and (not self.isHidden()) == want_visible
        ):
            return
        self._shimmer = False
        self._fade_started = None
        self._timer.stop()
        if self.text() != text:
            self.setText(text)
        if (not self.isHidden()) != want_visible:
            self.setVisible(want_visible)
        self.update()

    def dismiss(self, *, animated=True):
        if animated and self._shimmer and self.isVisible():
            # More deltas must not restart the fade or delay the first text.
            if self._fade_started is None:
                self._fade_started = time.monotonic()
            return
        self._complete_dismiss()

    def _complete_dismiss(self):
        self._shimmer = False
        self._fade_started = None
        self._timer.stop()
        self.hide()
        self.dismissed.emit()

    def _tick(self):
        if self._fade_started is not None and time.monotonic()-self._fade_started >= self.FADE_SECONDS:
            self._complete_dismiss()
        else:
            win = self.window()
            if win is not None and win is not self and win.isMinimized():
                return
            # update() lets Qt coalesce repaints. No document or layout work.
            self.update()

    def showEvent(self, event):
        super().showEvent(event)
        if self._shimmer:
            self._timer.start()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            self._paint_contents(painter)

    def theme_shimmer_active(self) -> bool:
        return bool(self._shimmer)

    def theme_paint_shimmer(self, painter, *, muted, ink) -> None:
        self._paint_contents(painter, muted=muted, ink=ink)

    def _shaped_text(self, raw_text: str, avail_width: int) -> tuple[str, float]:
        font = self.font()
        key = (raw_text, avail_width, font.key())
        cached = getattr(self, "_text_metrics_cache", None)
        if cached is not None and cached[0] == key:
            return cached[1], cached[2]
        metrics = self.fontMetrics()
        elided = metrics.elidedText(raw_text, Qt.TextElideMode.ElideRight, max(0, avail_width))
        advance = float(metrics.horizontalAdvance(elided))
        self._text_metrics_cache = (key, elided, advance)
        return elided, advance

    def _paint_contents(self, painter, *, muted=None, ink=None):
        now = time.monotonic()
        text, width = self._shaped_text(self.text(), self.width())
        muted_color = muted if muted is not None else theme.color(typography.MUTED)
        ink_color = ink if ink is not None else theme.color(typography.INK)
        pen = QPen(muted_color)
        if self._shimmer:
            band = max(24., width*.65)
            phase = ((now-self._started)/self.SWEEP_SECONDS) % 1.
            left = -band+(width+band)*phase
            gradient = QLinearGradient(left, 0, left+band, 0)
            gradient.setColorAt(0, muted_color)
            gradient.setColorAt(.5, ink_color)
            gradient.setColorAt(1, muted_color)
            pen = QPen(QBrush(gradient), 1)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        painter.setFont(self.font())
        if self._fade_started is not None:
            progress = min(1., max(0., (now-self._fade_started)/self.FADE_SECONDS))
            painter.setOpacity((1.-progress)**2)
        painter.setPen(pen)
        typography.draw_text_centred(painter, QRectF(self.rect()), text)
