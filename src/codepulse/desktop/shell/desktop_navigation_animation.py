"""Height transitions for sidebar disclosures without replacing their contents."""
from PySide6.QtCore import QObject, QVariantAnimation, Signal

from codepulse.desktop.theme.desktop_ui import DISCLOSURE_DURATION, DISCLOSURE_EASING


class HeightDisclosure(QObject):
    changed = Signal()
    DURATION = DISCLOSURE_DURATION
    EASING = DISCLOSURE_EASING
    # Start moving immediately, then settle quickly. Skip subpixel/small tail
    # changes to avoid redundant column layouts; _finish always snaps to the
    # exact endpoint. QVariantAnimation lets us skip those property writes.
    APPLY_MIN_DELTA = 3.0

    def __init__(self, widget, *, fit_height=False):
        super().__init__(widget)
        self.widget = widget
        self.fit_height = fit_height
        self.expanded = not widget.isHidden()
        self.extent = -1
        self._applied = -1.0
        self._min_delta = self.APPLY_MIN_DELTA
        self.animation = QVariantAnimation(self)
        self.animation.setDuration(self.DURATION)
        self.animation.setEasingCurve(self.EASING)
        self.animation.valueChanged.connect(self._tick)
        self.animation.finished.connect(self._finish)

    def _tick(self, value):
        if abs(float(value) - self._applied) >= self._min_delta:
            self._apply(value)

    def _apply(self, value):
        height = max(0, round(float(value)))
        self._applied = float(height)
        self.widget.setMaximumHeight(height)
        # Sections inside a shared scroll viewport keep their full (possibly
        # animated) height instead of shrinking into separate scrolling lists.
        if self.fit_height:
            self.widget.setMinimumHeight(height)
            self.widget.resize(self.widget.width(), height)
        self.changed.emit()

    def _height_changed(self, *_):
        self._apply(float(self.widget.maximumHeight()))

    def set_expanded(self, expanded, extent, *, animate=False):
        expanded, extent = bool(expanded), max(0, int(extent))
        self._min_delta = max(1.0, extent / 100)
        if self.expanded == expanded and self.extent == extent:
            return
        running = self.animation.state() == QVariantAnimation.State.Running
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
            elif self.animation.direction() == QVariantAnimation.Direction.Forward:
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
            direction = (QVariantAnimation.Direction.Backward if state == self._start_state
                         else QVariantAnimation.Direction.Forward)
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
            self.animation.setDirection(QVariantAnimation.Direction.Forward)
            self.animation.setStartValue(current)
            self.animation.setEndValue(target)
            self.animation.start()
        else:
            self.widget.setMaximumHeight(target)
            if parent is None:
                # 还没挂进布局的控件一旦 setVisible(True) 就会变成一个独立的
                # 顶层窗口：侧栏每次刷新会话组，屏幕上就会闪出几个带标题栏的
                # 空白小窗（用户反馈的「首次对话弹一堆窗口一闪而过」）。
                # 可见性交给挂载之后再决定。
                self.widget.setVisible(False)
            else:
                self.widget.setVisible(expanded and extent > 0)
        self._height_changed()

    def _finish(self):
        height = self.extent if self.expanded else 0
        self.widget.setMaximumHeight(height)
        self.widget.setVisible(self.expanded and self.extent > 0)
        if self.fit_height:
            self.widget.setMinimumHeight(height)
            self.widget.resize(self.widget.width(), height)
        self._applied = float(height)
        self.changed.emit()
