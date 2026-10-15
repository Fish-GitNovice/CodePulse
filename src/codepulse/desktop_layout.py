"""Resizable navigation boundary with a window-relative width constraint."""
from __future__ import annotations

import math

from PySide6.QtCore import QEvent, QPointF, Qt, QTimer
from PySide6.QtGui import QPainter, QPen
from PySide6.QtWidgets import QSplitter, QSplitterHandle

from . import desktop_theme as theme
from .desktop_wallpaper import bounded_number


class NavigationHandle(QSplitterHandle):
    def __init__(self, orientation, parent):
        super().__init__(orientation, parent)
        self.setCursor(Qt.CursorShape.SplitHCursor)
        self.setToolTip("左右拖动调整侧栏宽度（20%～40%）")
        self.setAccessibleName("调整侧栏宽度")

    def paintEvent(self, event):
        # The dark surfaces provide the separation. Keep the drag target
        # transparent so it adds neither a stroke nor a gap over the wallpaper.
        if theme.is_dark():
            return
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(QPen(theme.color(165, 171, 179, 190), 1.5))
            x = self.width()/2
            painter.drawLine(QPointF(x, 0), QPointF(x, self.height()))


class NavigationSplitter(QSplitter):
    def __init__(self, settings, parent=None):
        super().__init__(Qt.Orientation.Horizontal, parent)
        self.settings = settings
        self.ratio = bounded_number(settings.value("sidebar_ratio", .20), .20, .20, .40)
        self._applying = False
        self._layout_timer = QTimer(self)
        self._layout_timer.setSingleShot(True)
        self._layout_timer.timeout.connect(self.apply_ratio)
        self.setChildrenCollapsible(False)
        self.setOpaqueResize(True)
        # Qt expands a zero-width handle's hit area over both neighbours,
        # so the boundary doesn't need a stroke or empty gutter to be draggable.
        self.setHandleWidth(0)
        self.splitterMoved.connect(self._remember_ratio)

    def createHandle(self):
        return NavigationHandle(self.orientation(), self)

    def addWidget(self, widget):
        super().addWidget(widget)
        if self.count() == 1:
            widget.installEventFilter(self)
        self.apply_ratio()

    def eventFilter(self, watched, event):
        if watched is self.widget(0) and event.type() in {QEvent.Type.Show, QEvent.Type.Hide}:
            self._layout_timer.start(0)
        return super().eventFilter(watched, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.apply_ratio()

    def apply_ratio(self):
        if self.count() < 2 or self._applying:
            return
        self._applying = True
        try:
            total = self.window().width()
            side = self.widget(0)
            side.setMinimumWidth(math.ceil(total*.20))
            side.setMaximumWidth(math.floor(total*.40))
            if not side.isHidden():
                width = max(side.minimumWidth(), min(side.maximumWidth(), round(total*self.ratio)))
                self.setSizes([width, max(0, self.width()-width)])
        finally:
            self._applying = False

    def _remember_ratio(self, position, index):
        if self._applying or self.widget(0).isHidden():
            return
        self.ratio = bounded_number(self.widget(0).width()/max(1, self.window().width()), .20, .20, .40)
        self.settings.setValue("sidebar_ratio", self.ratio)
