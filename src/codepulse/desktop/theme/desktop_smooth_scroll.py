"""Short wheel easing for scroll views; drag, keyboard and touchpad input remain direct."""
from __future__ import annotations

import gc
from time import monotonic

from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtWidgets import QAbstractItemView, QApplication, QPlainTextEdit

MAX_GC_HOLD_SECONDS = 1.5
_SCROLL_GC_HOLDERS: dict[int, float] = {}
_SCROLL_GC_PRIOR_ENABLED: bool | None = None
_SMOOTH_SCROLL_ENABLED: bool = True


def set_smooth_scroll_enabled(enabled: bool) -> None:
    """开启或关闭全应用平滑滚轮缓动。"""
    global _SMOOTH_SCROLL_ENABLED
    _SMOOTH_SCROLL_ENABLED = bool(enabled)


def smooth_scroll_enabled() -> bool:
    """返回当前是否启用平滑滚轮缓动。"""
    return _SMOOTH_SCROLL_ENABLED


def _prune_expired_scroll_gc_holds(now: float | None = None) -> None:
    if not _SCROLL_GC_HOLDERS:
        return
    current = monotonic() if now is None else now
    expired = [hid for hid, started in _SCROLL_GC_HOLDERS.items() if current - started >= MAX_GC_HOLD_SECONDS]
    for hid in expired:
        _release_scroll_gc_hold(hid)


def _acquire_scroll_gc_hold(holder_id: int) -> None:
    """Pause cyclic GC across a brief smooth-scroll burst without leaking state."""
    global _SCROLL_GC_PRIOR_ENABLED
    now = monotonic()
    _prune_expired_scroll_gc_holds(now)
    if holder_id in _SCROLL_GC_HOLDERS:
        return
    if not _SCROLL_GC_HOLDERS:
        _SCROLL_GC_PRIOR_ENABLED = gc.isenabled()
        if _SCROLL_GC_PRIOR_ENABLED:
            gc.disable()
    _SCROLL_GC_HOLDERS[holder_id] = now


def _release_scroll_gc_hold(holder_id: int) -> None:
    global _SCROLL_GC_PRIOR_ENABLED
    if holder_id not in _SCROLL_GC_HOLDERS:
        return
    _SCROLL_GC_HOLDERS.pop(holder_id, None)
    if not _SCROLL_GC_HOLDERS:
        if _SCROLL_GC_PRIOR_ENABLED and not gc.isenabled():
            gc.enable()
        _SCROLL_GC_PRIOR_ENABLED = None


def _scroll_step_quantum(view) -> int:
    """Return the smallest logical pixel step that maps to whole physical pixels.

    On fractional Windows DPI scales (e.g. 125%, 150%, 175%), scrolling by a
    step whose ``dy * dpr`` is non-integer makes Qt's backing-store scroll-blit
    bail out and fall back to a 100% full-viewport repaint. Aligning
    intermediate easing steps keeps every frame on the fast blit path while
    the final settle tick still lands on the exact target value.
    """
    dpr_fn = getattr(view, "devicePixelRatioF", None)
    dpr = float(dpr_fn()) if callable(dpr_fn) else 1.0
    if dpr <= 0.0:
        return 1
    for q in (1, 2, 4):
        if abs(q * dpr - round(q * dpr)) < 1e-3:
            return q
    return 1


class SmoothWheelScroll(QObject):
    """Smooth, refresh-rate-adaptive wheel easing with velocity-preserving continuation."""

    DURATION = .14

    def __init__(self, view, *, immediate_first_step: bool = False):
        super().__init__(view)
        self.view = view
        self.bar = view.verticalScrollBar()
        self.immediate_first_step = immediate_first_step
        self.start = float(self.bar.value())
        self.target = float(self.bar.value())
        self._position = float(self.bar.value())
        self._velocity = 0.0
        self._m0 = 3.0
        self._step_quantum = 1
        self.started = 0.0
        self.applying = False
        self.timer = QTimer(self)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.setInterval(self._frame_interval())
        self.timer.timeout.connect(self.advance)
        view.installEventFilter(self)
        viewport = view.viewport() if callable(getattr(view, "viewport", None)) else None
        if viewport is not None and viewport is not view:
            viewport.installEventFilter(self)
        self.bar.installEventFilter(self)
        self.bar.sliderPressed.connect(self.stop)
        self.bar.valueChanged.connect(self.external_change)
        self.bar.rangeChanged.connect(self._clamp_target)
        hold_id = id(self)
        self.destroyed.connect(lambda _obj=None, hid=hold_id: _release_scroll_gc_hold(hid))

    def _clamp_target(self, minimum: int, maximum: int) -> None:
        if not self.timer.isActive():
            self.target = float(self.bar.value())
            return
        clamped = max(float(minimum), min(float(maximum), self.target))
        if clamped != self.target:
            self.target = clamped
            if round(self.target) == self.bar.value():
                self.stop()

    def _frame_interval(self) -> int:
        screen = self.view.screen() or QApplication.primaryScreen()
        rate = float(screen.refreshRate()) if screen is not None else 60.0
        if rate <= 0:
            rate = 60.0
        return max(8, min(16, round(1000.0 / rate)))

    def stop(self):
        self.timer.stop()
        _release_scroll_gc_hold(id(self))
        self.target = float(self.bar.value())
        self.start = self.target
        self._position = self.target
        self._velocity = 0.0
        self._m0 = 3.0

    def external_change(self, _value):
        if not self.applying:
            self.stop()

    def adjust_by(self, delta: float):
        """Shift active wheel interpolation bounds together without cancelling motion."""
        if not delta:
            return
        self.start += delta
        self.target += delta
        self._position += delta

    def eventFilter(self, watched, event):
        bar = getattr(self, "bar", None)
        if bar is None:
            return False
        kind = event.type()
        if watched is bar and kind == QEvent.Type.Wheel:
            return self.wheel(event)
        if kind in (QEvent.Type.Hide, QEvent.Type.MouseButtonPress, QEvent.Type.KeyPress):
            self.stop()
        return False

    def _before_start(self):
        pass

    def wheel(self, event):
        if not _SMOOTH_SCROLL_ENABLED:
            self.stop()
            return False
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
        if continuing and abs(self._position - current) <= 1.0:
            start_pos = self._position
        else:
            start_pos = float(current)
        delta = target - start_pos
        if continuing and delta:
            m0 = max(0.5, min(3.0, self._velocity * self.DURATION / delta))
        else:
            m0 = 3.0
        self.start = start_pos
        self._position = start_pos
        self.target = target
        self._m0 = m0
        self._step_quantum = _scroll_step_quantum(self.view)
        interval = self._frame_interval()
        if self.timer.interval() != interval:
            self.timer.setInterval(interval)
        self.started = monotonic()
        self._before_start()
        if not self.timer.isActive():
            _acquire_scroll_gc_hold(id(self))
        self.timer.start()
        if self.immediate_first_step and not continuing:
            self.started -= interval / 1000.0
            self.advance()
        event.accept()
        return True

    def advance(self):
        _prune_expired_scroll_gc_holds()
        u = min(1.0, max(0.0, (monotonic() - self.started) / self.DURATION))
        u2 = u * u
        u3 = u2 * u
        m0 = self._m0
        h = (u3 - 2.0 * u2 + u) * m0 + (-2.0 * u3 + 3.0 * u2)
        dh_du = (3.0 * u2 - 4.0 * u + 1.0) * m0 + (-6.0 * u2 + 6.0 * u)
        delta = self.target - self.start
        position = self.start + delta * h
        self._position = position
        self._velocity = (delta * dh_du) / self.DURATION
        rounded = round(position)
        current = self.bar.value()
        if u < 1.0:
            quantum = self._step_quantum
            if quantum > 1:
                step_delta = rounded - current
                if step_delta > 0:
                    snapped = (step_delta // quantum) * quantum
                elif step_delta < 0:
                    snapped = -((-step_delta) // quantum) * quantum
                else:
                    snapped = 0
                rounded = current + snapped
        if rounded != current:
            self.applying = True
            try:
                self.bar.setValue(rounded)
            finally:
                self.applying = False
        if u >= 1.0:
            self.stop()


__all__ = [
    "MAX_GC_HOLD_SECONDS",
    "QAbstractItemView",
    "QPlainTextEdit",
    "SmoothWheelScroll",
    "_SCROLL_GC_HOLDERS",
    "_acquire_scroll_gc_hold",
    "_prune_expired_scroll_gc_holds",
    "_release_scroll_gc_hold",
]
