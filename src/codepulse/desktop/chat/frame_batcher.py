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
        self.window = QTimer(self)
        self.frame = QTimer(self)
        for timer in (self.window, self.frame):
            timer.setSingleShot(True)
            timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.window.setInterval(10)
        self.window.timeout.connect(self._request_frame)
        self.frame.timeout.connect(self._commit)

    def schedule(self):
        if not self.window.isActive() and not self.frame.isActive():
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
        self.window.stop()
        self.frame.stop()

    def isActive(self):
        return self.window.isActive() or self.frame.isActive()

    start = schedule


__all__ = ["FrameBatcher"]
