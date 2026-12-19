"""Resize the navigation edge, with deliberate half-width collapse gestures."""
from dataclasses import dataclass

from PySide6.QtCore import QEvent, QPoint, Qt, QTimer
from PySide6.QtWidgets import QApplication, QWidget
from shiboken6 import isValid


@dataclass
class _EdgeDrag:
    initial_closed: bool
    initial_width: int
    closed: bool
    width: int
    anchor_x: float
    resize_x: float
    resize_width: int
    grab_offset: float
    awaiting_rejoin: bool = False


class NavigationResizeHandle(QWidget):
    DEFAULT_WIDTH = 258
    MAX_WIDTH = 400
    HIT_WIDTH = 8
    CLOSED_INSET = 4

    def __init__(self, window):
        super().__init__(window)
        self.host_window = window
        self.sidebar = window.navigation_sidebar
        collapsed = self.sidebar.is_collapsed() if hasattr(self.sidebar, "is_collapsed") else self.sidebar.isHidden()
        self.expanded_width = self.DEFAULT_WIDTH if collapsed else self.sidebar.width()
        self._drag = None
        self.setObjectName('navigationResizeHandle')
        self.setProperty('preserveEditorSelection', True)
        self.setStyleSheet('QWidget#navigationResizeHandle { background:transparent; border:0; }')
        self.setCursor(Qt.CursorShape.SplitHCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName('调整左侧面板宽度')
        self.setAccessibleDescription('拖动调整宽度；缩到默认宽度后再向左拖过一半收起；向右拖过一半展开；Esc 取消')
        self._sync_key = None
        self._live_targets = []
        self._pending_present = None
        self._present_timer = QTimer(self)
        self._present_timer.setSingleShot(True)
        self._present_timer.setInterval(0)
        self._present_timer.timeout.connect(self._flush_present)
        window.installEventFilter(self)
        self.sidebar.installEventFilter(self)
        self.sync_geometry()

    @property
    def dragging(self):
        return self._drag is not None

    @property
    def crowded_width(self):
        return 1150 + max(0, self.expanded_width - self.DEFAULT_WIDTH)

    def sync_geometry(self):
        host = getattr(self, "host_window", None)
        sidebar = getattr(self, "sidebar", None)
        if (host is None or sidebar is None or not isValid(self)
                or not isValid(host) or not isValid(sidebar)
                or getattr(host, "_closing", False)):
            return
        bar = getattr(host, 'window_bar', None)
        top = bar.geometry().bottom() + 1 if bar is not None and isValid(bar) else sidebar.y()
        hidden = sidebar.is_collapsed() if hasattr(sidebar, "is_collapsed") else sidebar.isHidden()
        edge = (self.CLOSED_INSET if (hidden and sidebar.isHidden()) else
                sidebar.mapTo(host, QPoint(sidebar.width(), 0)).x() - 1)
        rect = (edge, top, self.HIT_WIDTH, max(0, host.height() - top - 8))
        key = (rect, hidden)
        if key == self._sync_key and not self.isHidden():
            return
        self._sync_key = key
        # Leave the outer window corners free for native window resizing.
        self.setGeometry(*rect)
        self.raise_()
        self.show()

    def detach(self):
        """Remove host/sidebar filters and stop pending timers on window shutdown."""
        self._present_timer.stop()
        host = getattr(self, "host_window", None)
        if host is not None and isValid(host):
            host.removeEventFilter(self)
        sidebar = getattr(self, "sidebar", None)
        if sidebar is not None and isValid(sidebar):
            sidebar.removeEventFilter(self)
        self.host_window = None

    def eventFilter(self, watched, event):
        host = getattr(self, "host_window", None)
        if (host is None or not isValid(self) or not isValid(host)
                or getattr(host, "_closing", False)):
            return False
        kind = event.type()
        if watched is host and kind == QEvent.Type.WindowDeactivate:
            self.cancel_drag()
        if kind in (QEvent.Type.Resize, QEvent.Type.Move, QEvent.Type.Show,
                    QEvent.Type.Hide, QEvent.Type.LayoutRequest):
            self.sync_geometry()
        return False

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        closed = self.sidebar.is_collapsed() if hasattr(self.sidebar, "is_collapsed") else self.sidebar.isHidden()
        width = self.expanded_width if closed else self.sidebar.width()
        x = event.globalPosition().x()
        offset = (self.HIT_WIDTH / 2 - 1 if closed else
                  x - self.sidebar.mapToGlobal(QPoint(width, 0)).x())
        self._drag = _EdgeDrag(closed, width, closed, width, x, x, width, offset)
        self._begin_live_resize()
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        self.grabMouse()
        event.accept()

    def _begin_live_resize(self):
        self._live_targets = []
        transcript = getattr(self.host_window, 'transcript', None)
        if transcript is not None and hasattr(transcript, 'begin_live_resize'):
            transcript.begin_live_resize()
            self._live_targets.append(transcript)
        workspace = getattr(self.host_window, 'file_workspace', None)
        if workspace is not None and workspace.isVisible() and hasattr(workspace, 'begin_live_resize'):
            if workspace.begin_live_resize():
                self._live_targets.append(workspace)

    def _finish_live_resize(self):
        targets, self._live_targets = self._live_targets, []
        for target in targets:
            hook = getattr(target, 'end_live_resize', None)
            if callable(hook):
                hook()

    def _track(self, event):
        drag = self._drag
        x = event.globalPosition().x()
        previous = (drag.closed, drag.width)
        # Resize freely down to the default width. Like WorkspaceEdge, only
        # movement beyond that limit counts towards snapping the panel closed.
        if drag.closed:
            drag.anchor_x = min(drag.anchor_x, x)
            if x - drag.anchor_x > drag.width / 2:
                drag.closed = False
                drag.anchor_x = x
                # The restored edge can be ahead of the pointer. Wait for it
                # to catch up before allowing ordinary widening to resume.
                drag.resize_x = self.sidebar.mapToGlobal(QPoint(drag.width, 0)).x() + drag.grab_offset
                drag.resize_width = drag.width
                drag.awaiting_rejoin = True
        elif drag.awaiting_rejoin and x < drag.resize_x:
            # After a snap, a short reversal must not instantly close again.
            # Only the minimum-width panel supports a close pull in this gap.
            if drag.width == self.DEFAULT_WIDTH and drag.anchor_x - x > drag.width / 2:
                drag.closed = True
                drag.anchor_x = x
            else:
                drag.anchor_x = max(drag.anchor_x, x)
        else:
            drag.awaiting_rejoin = False
            extra = x - drag.resize_x
            requested = drag.resize_width + extra
            if abs(extra) >= QApplication.startDragDistance() or drag.width != drag.resize_width:
                drag.width = max(self.DEFAULT_WIDTH, min(self.MAX_WIDTH, round(requested)))
            if requested < self.DEFAULT_WIDTH / 2:
                drag.closed = True
                drag.anchor_x = x
        if previous != (drag.closed, drag.width):
            self._pending_present = (drag.closed, drag.width)
            if not self._present_timer.isActive():
                self._present_timer.start()

    def _flush_present(self):
        self._present_timer.stop()
        pending, self._pending_present = self._pending_present, None
        if pending is not None:
            self._present(*pending)

    def mouseMoveEvent(self, event):
        if not self.dragging:
            return super().mouseMoveEvent(event)
        self._track(event)
        event.accept()

    def _present(self, closed, width):
        if hasattr(self.sidebar, "set_collapsed"):
            from codepulse.desktop.shell.desktop_activity_rail import RAIL_WIDTH

            self.sidebar.set_collapsed(closed)
            self.sidebar.setFixedWidth(RAIL_WIDTH if closed else width)
            self.sidebar.setVisible(True)
        else:
            self.sidebar.setFixedWidth(width)
            self.sidebar.setVisible(not closed)
        self.host_window.layout().activate()
        layout_stage = getattr(self.host_window, '_layout_stage', None)
        if callable(layout_stage):
            layout_stage()
        self.sync_geometry()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton or not self.dragging:
            return super().mouseReleaseEvent(event)
        self._track(event)
        self._flush_present()
        drag = self._drag
        opening = not drag.closed
        self.expanded_width = drag.width
        self._end_drag()
        if drag.closed != drag.initial_closed:
            self.host_window._set_sidebar_visible(opening)
        else:
            # Failed gestures preserve both visibility and the saved preference.
            if hasattr(self.sidebar, "set_collapsed"):
                from codepulse.desktop.shell.desktop_activity_rail import RAIL_WIDTH

                self.sidebar.set_collapsed(not opening)
                self.sidebar.setFixedWidth(self.expanded_width if opening else RAIL_WIDTH)
                self.sidebar.setVisible(True)
            else:
                self.sidebar.setFixedWidth(self.expanded_width)
                self.sidebar.setVisible(opening)
            QTimer.singleShot(0, self.host_window, self.host_window._layout_stage)
        self.host_window.layout().activate()
        self.sync_geometry()
        event.accept()

    def _end_drag(self):
        self._present_timer.stop()
        self._pending_present = None
        self._drag = None
        self._finish_live_resize()
        if QWidget.mouseGrabber() is self:
            self.releaseMouse()

    def cancel_drag(self):
        if not self.dragging:
            return
        drag = self._drag
        self._end_drag()
        self._present(drag.initial_closed, drag.initial_width)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and self.dragging:
            self.cancel_drag()
            event.accept()
        else:
            super().keyPressEvent(event)

    def event(self, event):
        if event.type() == QEvent.Type.UngrabMouse:
            self.cancel_drag()
        return super().event(event)
