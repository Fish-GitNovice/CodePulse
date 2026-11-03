"""Movable settings shell; category pages keep their existing layouts."""
from PySide6.QtCore import QEvent, QPoint, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QFrame, QHBoxLayout, QPushButton, QVBoxLayout
from shiboken6 import isValid

from .desktop_settings_backdrop import present_backdrop
from .glass.dialog import DIALOG_EDGE, GlassDialog, fit_dialog_to_screen, visible_dialog_area


class SettingsTitleBar(QFrame):
    def __init__(self, dialog):
        super().__init__(dialog)
        self.setObjectName("settingsTitleBar")
        self.setFixedHeight(36)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self._drag_origin = None
        self._window_origin = None
        row = QHBoxLayout(self)
        row.setContentsMargins(18, 0, 10, 0)
        row.addStretch()
        close = QPushButton("×")
        close.setObjectName("settingsClose")
        close.setFixedSize(30, 30)
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.setToolTip("关闭设置 · Esc")
        close.setAccessibleName("关闭设置")
        close.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        close.setAutoDefault(False)
        close.clicked.connect(dialog.reject)
        row.addWidget(close)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_origin = event.globalPosition().toPoint()
            self._window_origin = self.window().pos()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_origin is not None and event.buttons() & Qt.MouseButton.LeftButton:
            delta = event.globalPosition().toPoint() - self._drag_origin
            self.window().move(self._window_origin + delta)
            fit_dialog_to_screen(self.window())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_origin = self._window_origin = None
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            event.accept()
            return
        super().mouseReleaseEvent(event)


class FloatingSettingsWindow(GlassDialog):
    """An owned, nonmodal window that stays within the app's visible area."""

    corner_radius = 12

    def __init__(self, parent):
        super().__init__(parent, acrylic=False)
        self.setObjectName("settingsPage")
        self.setWindowModality(Qt.WindowModality.NonModal)
        QShortcut(QKeySequence("Ctrl+,"), self, activated=self.close)
        self.setMinimumSize(560, 360)
        self.resize(1040, 760)
        self._placed = False
        self.backdrop = None
        self._host = parent.window()
        self._host_position = self._host.pos()
        self._host.installEventFilter(self)
        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.timeout.connect(lambda: fit_dialog_to_screen(self))
        self.window_layout = QVBoxLayout(self)
        self.window_layout.setContentsMargins(1, 1, 1, 1)
        self.window_layout.setSpacing(0)
        self.title_bar = SettingsTitleBar(self)
        self.window_layout.addWidget(self.title_bar)
        from .desktop_settings_style import finish_surface
        finish_surface(self, sheet=True)

    def showEvent(self, event):
        super().showEvent(event)
        self.backdrop = present_backdrop(self, self._host)
        if not self._placed:
            area = visible_dialog_area(self)
            if area is not None:
                self.move(area.center() - QPoint(self.width() // 2, self.height() // 2))
                fit_dialog_to_screen(self, edge=DIALOG_EDGE)
            self._placed = True

    def hideEvent(self, event):
        if self.backdrop is not None and isValid(self.backdrop):
            self.backdrop.dismiss(id(self))
        super().hideEvent(event)

    def eventFilter(self, watched, event):
        if watched is self._host:
            if event.type() == QEvent.Type.Move:
                position = self._host.pos()
                if self.isVisible():
                    self.move(self.pos() + position - self._host_position)
                    self._fit_timer.start(0)
                self._host_position = position
            elif event.type() == QEvent.Type.Resize and self.isVisible():
                self._fit_timer.start(0)
        return super().eventFilter(watched, event)
