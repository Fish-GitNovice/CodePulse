"""Short wheel easing for chat; drag, keyboard and touchpad input remain direct."""
from __future__ import annotations

from time import monotonic

from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtWidgets import QApplication


class TranscriptWheelScroll(QObject):
    DURATION = .14

    def __init__(self, view):
        super().__init__(view)
        self.view = view
        self.bar = view.verticalScrollBar()
        self.target = float(self.bar.value())
        self.applying = False
        self.timer = QTimer(self)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.setInterval(16)
        self.timer.timeout.connect(self.advance)
        view.installEventFilter(self)
        self.bar.installEventFilter(self)
        self.bar.sliderPressed.connect(self.stop)
        self.bar.valueChanged.connect(self.external_change)

    def stop(self):
        self.timer.stop()
        self.target = float(self.bar.value())

    def external_change(self, _value):
        if not self.applying:
            self.stop()

    def eventFilter(self, watched, event):
        kind = event.type()
        if watched is self.bar and kind == QEvent.Type.Wheel:
            return self.wheel(event)
        if kind in (QEvent.Type.Hide, QEvent.Type.MouseButtonPress, QEvent.Type.KeyPress):
            self.stop()
        return False

    def wheel(self, event):
        # Pixel deltas already contain the device's own smooth motion. Never
        # add a second inertia layer or intercept horizontal/modified gestures.
        if (not event.pixelDelta().isNull() or event.phase() == Qt.ScrollPhase.ScrollMomentum
                or not event.angleDelta().y()
                or event.angleDelta().x() or event.modifiers() != Qt.KeyboardModifier.NoModifier
                or self.bar.isSliderDown()):
            self.stop()
            return False
        distance = -event.angleDelta().y() / 120 * QApplication.wheelScrollLines() * self.bar.singleStep()
        if not distance:
            return False
        current = self.bar.value()
        remaining = self.target - current
        continuing = self.timer.isActive() and remaining * distance > 0
        base = self.target if continuing else current
        target = max(self.bar.minimum(), min(self.bar.maximum(), base + distance))
        if target == current:
            self.stop()
            return False
        # Retarget from the current position so reversing direction takes effect
        # immediately, instead of finishing a stale queue of wheel notches.
        self.start = float(current)
        self.target = target
        self.started = monotonic()
        self.view.follow_bottom = False
        self.view._scroll_timer.stop()
        self.timer.start()
        event.accept()
        return True

    def advance(self):
        progress = min(1., (monotonic() - self.started) / self.DURATION)
        position = self.start + (self.target - self.start) * (1 - (1 - progress) ** 3)
        self.applying = True
        try:
            self.bar.setValue(round(position))
        finally:
            self.applying = False
        if progress >= 1:
            self.stop()
