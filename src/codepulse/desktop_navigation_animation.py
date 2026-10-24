"""Height transitions for sidebar disclosures without replacing their contents."""
from PySide6.QtCore import QEasingCurve, QObject, QPropertyAnimation, Signal


class HeightDisclosure(QObject):
    changed = Signal()
    DURATION = 320

    def __init__(self, widget, *, fit_height=False):
        super().__init__(widget)
        self.widget = widget
        self.fit_height = fit_height
        self.expanded = not widget.isHidden()
        self.extent = -1
        self._start_state = None
        self._end_state = None
        self.animation = QPropertyAnimation(widget, b'maximumHeight', self)
        self.animation.setDuration(self.DURATION)
        self.animation.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self.animation.valueChanged.connect(self._height_changed)
        self.animation.finished.connect(self._finish)

    def _height_changed(self, *_):
        # Sections inside a shared scroll viewport keep their full (possibly
        # animated) height instead of shrinking into separate scrolling lists.
        if self.fit_height:
            self.widget.setMinimumHeight(self.widget.maximumHeight())
            self.widget.resize(self.widget.width(), self.widget.maximumHeight())
        self.changed.emit()

    def set_expanded(self, expanded, extent, *, animate=False):
        expanded, extent = bool(expanded), max(0, int(extent))
        if self.expanded == expanded and self.extent == extent:
            return
        running = self.animation.state() == QPropertyAnimation.State.Running
        state = (expanded, extent)
        target = extent if expanded else 0
        if running and not animate and expanded == self.expanded:
            # Layout follows a child's changing height. Keep the existing
            # timeline: stop/start here repeatedly replays the slow easing tail.
            self.extent = extent
            if self._start_state[0] != self._end_state[0]:
                # For a whole section, content height and fold progress are
                # independent. Update its open endpoint, including while
                # closing, so nested disclosures share the current progress.
                self._start_state = (self._start_state[0], extent)
                self._end_state = (self._end_state[0], extent)
                if self._start_state[0]:
                    self.animation.setStartValue(extent)
                else:
                    self.animation.setEndValue(extent)
            elif self.animation.direction() == QPropertyAnimation.Direction.Forward:
                self._end_state = state
                if self.animation.endValue() != target:
                    self.animation.setEndValue(target)
            else:
                self._start_state = state
                if self.animation.startValue() != target:
                    self.animation.setStartValue(target)
            return
        if running and state in (self._start_state, self._end_state):
            self.expanded, self.extent = state
            direction = (QPropertyAnimation.Direction.Backward if state == self._start_state
                         else QPropertyAnimation.Direction.Forward)
            # Qt reverses its current clock, preserving the easing position.
            self.animation.setDirection(direction)
            self._height_changed()
            return
        current = self.widget.height() if not self.widget.isHidden() else 0
        self.animation.stop()
        previous = (self.expanded, self.extent)
        self.expanded, self.extent = expanded, extent
        parent = self.widget.parentWidget()
        visible = parent is not None and parent.isVisible()
        if visible and (animate or running) and current != target:
            self.widget.setMaximumHeight(current)
            self.widget.show()
            self._start_state, self._end_state = previous, state
            self.animation.setDirection(QPropertyAnimation.Direction.Forward)
            self.animation.setStartValue(current)
            self.animation.setEndValue(target)
            self.animation.start()
        else:
            self.widget.setMaximumHeight(target)
            self.widget.setVisible(expanded and extent > 0)
        self._height_changed()

    def _finish(self):
        self.widget.setMaximumHeight(self.extent if self.expanded else 0)
        self.widget.setVisible(self.expanded and self.extent > 0)
        self._height_changed()
