"""Mouse resize borders for the translucent, frameless desktop window."""
from PySide6.QtCore import QEvent, QRect, Qt
from PySide6.QtGui import QRegion
from PySide6.QtWidgets import QWidget


def resized_geometry(original, edges, delta, minimum, maximum):
    """Resize from the pressed edges, keeping the opposite edges anchored."""
    rect = QRect(original)
    if edges & (Qt.Edge.LeftEdge | Qt.Edge.RightEdge):
        width = original.width() + (-delta.x() if edges & Qt.Edge.LeftEdge else delta.x())
        width = max(minimum.width(), min(maximum.width(), width))
        rect.setWidth(width)
        if edges & Qt.Edge.LeftEdge:
            rect.moveLeft(original.x() + original.width() - width)
    if edges & (Qt.Edge.TopEdge | Qt.Edge.BottomEdge):
        height = original.height() + (-delta.y() if edges & Qt.Edge.TopEdge else delta.y())
        height = max(minimum.height(), min(maximum.height(), height))
        rect.setHeight(height)
        if edges & Qt.Edge.TopEdge:
            rect.moveTop(original.y() + original.height() - height)
    return rect


class WindowResizeFrame(QWidget):
    BORDER = 6
    CORNER = 12

    def __init__(self, window):
        super().__init__(window)
        self.host = window
        self._edges = Qt.Edge(0)
        self._origin = None
        self.setObjectName('windowResizeFrame')
        self.setProperty('preserveEditorSelection', True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setStyleSheet('QWidget#windowResizeFrame { background:transparent; border:0; }')
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._sync_key = None
        self._live_targets = []
        window.installEventFilter(self)
        self.sync_geometry()

    def sync_geometry(self):
        if self.host.isMaximized() or self.host.isFullScreen():
            self._end_drag()
            self._sync_key = None
            self.hide()
            return
        bounds = self.host.rect()
        navigation = getattr(self.host, 'navigation_resize', None)
        nav_rect = (navigation.geometry().getRect()
                    if navigation is not None and not navigation.isHidden() else None)
        key = (bounds.getRect(), nav_rect)
        if key == self._sync_key and not self.isHidden():
            return
        self._sync_key = key
        self.setGeometry(bounds)
        # Only the outer ring takes mouse events. Menus, editors and panel
        # splitters in the interior remain ordinary child-widget targets.
        border = self.BORDER
        region = QRegion(bounds).subtracted(QRegion(bounds.adjusted(border, border, -border, -border)))
        if nav_rect is not None:
            region = region.subtracted(QRegion(*nav_rect))
        self.setMask(region)
        self.show()
        self.raise_()

    def edges_at(self, point):
        x, y = point.x(), point.y()
        width, height = self.width(), self.height()
        if not self.rect().contains(point):
            return Qt.Edge(0)
        left, right = x < self.BORDER, x >= width - self.BORDER
        top, bottom = y < self.BORDER, y >= height - self.BORDER
        edges = Qt.Edge(0)
        if left or top and x < self.CORNER or bottom and x < self.CORNER:
            edges |= Qt.Edge.LeftEdge
        elif right or top and x >= width - self.CORNER or bottom and x >= width - self.CORNER:
            edges |= Qt.Edge.RightEdge
        if top or left and y < self.CORNER or right and y < self.CORNER:
            edges |= Qt.Edge.TopEdge
        elif bottom or left and y >= height - self.CORNER or right and y >= height - self.CORNER:
            edges |= Qt.Edge.BottomEdge
        return edges

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind in (QEvent.Type.Resize, QEvent.Type.Show, QEvent.Type.WindowStateChange):
            self.sync_geometry()
        elif kind in (QEvent.Type.Hide, QEvent.Type.WindowDeactivate):
            self._end_drag()
        return False

    def event(self, event):
        if event.type() in (QEvent.Type.UngrabMouse, QEvent.Type.Hide) and (self._edges or self._live_targets):
            self._end_drag()
        return super().event(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            edges = self.edges_at(event.position().toPoint())
            if edges:
                if self._edges or self._live_targets:
                    self._end_drag()
                self._edges = edges
                self._origin = QRect(self.host.geometry())
                self._press = event.globalPosition().toPoint()
                self._begin_live_resize()
                self.setFocus(Qt.FocusReason.MouseFocusReason)
                self.grabMouse()
                event.accept()
                return
        super().mousePressEvent(event)

    def _track(self, event):
        delta = event.globalPosition().toPoint() - self._press
        self.host.setGeometry(resized_geometry(self._origin, self._edges, delta,
                                               self.host.minimumSize(), self.host.maximumSize()))

    def mouseMoveEvent(self, event):
        if self._edges:
            self._track(event)
            event.accept()
            return
        edges = self.edges_at(event.position().toPoint())
        horizontal = bool(edges & (Qt.Edge.LeftEdge | Qt.Edge.RightEdge))
        vertical = bool(edges & (Qt.Edge.TopEdge | Qt.Edge.BottomEdge))
        if horizontal and vertical:
            forward = edges in (Qt.Edge.LeftEdge | Qt.Edge.TopEdge, Qt.Edge.RightEdge | Qt.Edge.BottomEdge)
            cursor = Qt.CursorShape.SizeFDiagCursor if forward else Qt.CursorShape.SizeBDiagCursor
        else:
            cursor = Qt.CursorShape.SizeHorCursor if horizontal else Qt.CursorShape.SizeVerCursor
        self.setCursor(cursor)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._edges:
            self._track(event)
            self._end_drag()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and self._edges:
            self.host.setGeometry(self._origin)
            self._end_drag()
            event.accept()
            return
        super().keyPressEvent(event)

    def _begin_live_resize(self):
        self._live_targets = []
        transcript = getattr(self.host, 'transcript', None)
        if transcript is not None and hasattr(transcript, 'begin_live_resize'):
            transcript.begin_live_resize()
            self._live_targets.append(transcript)
        workspace = getattr(self.host, 'file_workspace', None)
        if workspace is not None and workspace.isVisible() and hasattr(workspace, 'begin_live_resize'):
            if workspace.begin_live_resize():
                self._live_targets.append(workspace)

    def _end_drag(self):
        self._edges = Qt.Edge(0)
        targets, self._live_targets = self._live_targets, []
        for target in targets:
            hook = getattr(target, 'end_live_resize', None)
            if callable(hook):
                hook()
        if QWidget.mouseGrabber() is self:
            self.releaseMouse()
