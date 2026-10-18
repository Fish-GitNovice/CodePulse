"""10 ms collection window followed by a coalesced native frame callback."""
import time

from PySide6.QtCore import QObject, Qt, QTimer


class FrameBatcher(QObject):
    def __init__(self, parent, commit):
        super().__init__(parent)
        self.commit = commit
        self.last_frame = 0.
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
        remaining = max(0., 1/60-(time.monotonic()-self.last_frame))
        self.frame.start(round(remaining*1000))

    def _commit(self):
        self.last_frame = time.monotonic()
        self.commit(animate=True)

    def stop(self):
        self.window.stop()
        self.frame.stop()

    def isActive(self):
        return self.window.isActive() or self.frame.isActive()

    start = schedule
