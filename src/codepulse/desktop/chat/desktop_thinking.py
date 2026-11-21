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
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        # The sweep uses monotonic time, so fewer wakeups preserve its speed.
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)

    def sizeHint(self):
        metrics = self.fontMetrics()
        return QSize(metrics.horizontalAdvance(self.text())+4, metrics.height()+4)

    def minimumSizeHint(self):
        return QSize(0, self.sizeHint().height())

    def start(self, text):
        if not self._shimmer:
            self._started = time.monotonic()
        self._shimmer = True
        self._fade_started = None
        self.setText(text)
        self.show()
        if self.isVisible() and not self._timer.isActive():
            self._timer.start()
        self.update()

    def show_status(self, text):
        self._shimmer = False
        self._fade_started = None
        self._timer.stop()
        self.setText(text)
        self.setVisible(bool(text))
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
            # update() lets Qt coalesce repaints. No document or layout work.
            self.update()

    def showEvent(self, event):
        super().showEvent(event)
        if self._shimmer:
            self._timer.start()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def theme_live_surface(self):
        """主题揭示遮罩的挖洞钩子（见 desktop_theme_transition）。

        流光和「思考中」的旋转圆环都靠 `time.monotonic()` 相位现算：遮罩若用
        旧帧位图盖住这一行，相位还在走、像素却是定格的——用户看到的就是
        "切主题把转圈的小圈圈卡住了"。只要 shimmer 在跑就自报家门；隐藏中
        没有可挖的像素，不报。
        """
        return self._shimmer and self.isVisible()

    def paintEvent(self, event):
        now = time.monotonic()
        metrics = self.fontMetrics()
        text = metrics.elidedText(self.text(), Qt.TextElideMode.ElideRight, self.width())
        muted = theme.color(typography.MUTED)
        pen = QPen(muted)
        if self._shimmer:
            width = metrics.horizontalAdvance(text)
            band = max(24., width*.65)
            phase = ((now-self._started)/self.SWEEP_SECONDS) % 1.
            left = -band+(width+band)*phase
            gradient = QLinearGradient(left, 0, left+band, 0)
            gradient.setColorAt(0, muted)
            gradient.setColorAt(.5, theme.color(typography.INK))
            gradient.setColorAt(1, muted)
            pen = QPen(QBrush(gradient), 1)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            painter.setFont(self.font())
            if self._fade_started is not None:
                progress = min(1., max(0., (now-self._fade_started)/self.FADE_SECONDS))
                painter.setOpacity((1.-progress)**2)
            painter.setPen(pen)
            typography.draw_text_centred(painter, QRectF(self.rect()), text)
