"""Height transitions for sidebar disclosures without replacing their contents."""
from PySide6.QtCore import QEasingCurve, QObject, QVariantAnimation, Signal


class HeightDisclosure(QObject):
    changed = Signal()
    DURATION = 320
    # 半透明窗口上每帧重排+重绘整列实测会丢帧（真实屏幕探针：大列表折叠
    # 每轮丢 2-4 帧，最大停顿 73ms）。缓动两端的位移小到看不清：位移小于
    # 阈值的 tick 直接跳过应用，把重绘预算留给动作最快的中段；终态由
    # _finish 无条件落位，时钟语义（反转保进度、改端点不停表）不受影响。
    #
    # 因此这里用 QVariantAnimation 而不是 QPropertyAnimation：后者每个 tick
    # 都在改 maximumHeight 属性本身，重排重绘躲不掉；前者把「何时把数值
    # 落到布局上」留给本类决定。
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
        self.animation.setEasingCurve(QEasingCurve.Type.InOutCubic)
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
