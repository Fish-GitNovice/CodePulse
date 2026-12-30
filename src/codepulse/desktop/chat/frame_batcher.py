"""Coalesce stream updates while reserving UI time for input and painting."""
from __future__ import annotations

import math
import sys
import time

from PySide6.QtCore import QObject, Qt, QTimer


def _monotonic() -> float:
    compat = sys.modules.get("codepulse.render.batcher")
    if compat is not None:
        compat_time = getattr(compat, "time", None)
        if compat_time is not None and compat_time is not time:
            return float(compat_time.monotonic())
    return float(time.monotonic())


class FrameBatcher(QObject):
    def __init__(self, parent, commit):
        super().__init__(parent)
        self.commit = commit
        self.last_frame = 0.0
        self.last_finished = 0.0
        self.last_cost = 0.0
        self._window: QTimer | None = None
        self._frame: QTimer | None = None

    @property
    def window(self) -> QTimer:
        timer = self._window
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setTimerType(Qt.TimerType.PreciseTimer)
            timer.setInterval(10)
            timer.timeout.connect(self._request_frame)
            self._window = timer
        return timer

    @property
    def frame(self) -> QTimer:
        timer = self._frame
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setTimerType(Qt.TimerType.PreciseTimer)
            timer.timeout.connect(self._commit)
            self._frame = timer
        return timer

    def schedule(self):
        if not self.isActive():
            self.window.start()

    def _request_frame(self):
        # Text does not need 60 layout passes a second. Expensive commits also
        # need breathing room afterwards, otherwise ready timers monopolize
        # the GUI thread even though the producer itself runs in a worker.
        next_frame = max(
            self.last_frame + 1 / 30,
            self.last_finished + min(0.100, self.last_cost * 2),
        )
        remaining = max(0.0, next_frame - _monotonic())
        self.frame.start(math.ceil(remaining * 1000))

    def _commit(self):
        self.last_frame = _monotonic()
        try:
            self.commit(animate=True)
        finally:
            self.last_finished = _monotonic()
            self.last_cost = max(0.0, self.last_finished - self.last_frame)

    def stop(self):
        if self._window is not None:
            self._window.stop()
        if self._frame is not None:
            self._frame.stop()

    def isActive(self):
        return bool(
            (self._window is not None and self._window.isActive())
            or (self._frame is not None and self._frame.isActive())
        )

    start = schedule


__all__ = ["FrameBatcher"]
