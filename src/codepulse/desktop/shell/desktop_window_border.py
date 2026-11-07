"""A thin window outline above wallpaper and edge-to-edge child panels."""
from math import ceil

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QRegion
from PySide6.QtWidgets import QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.shell.desktop_window_shape import ANIMATION_BORDER_COLOR, paint_window_frame


class WindowBorder(QWidget):
    def __init__(self, window):
        super().__init__(window)
        self.setObjectName("windowBorder")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        window.installEventFilter(self)
        self.sync()

    def sync(self):
        window = self.parentWidget()
        radius = window._window_corner_radius()
        self.setGeometry(window.rect())
        # Limit the overlay to the perimeter, so moving wallpaper does not
        # require an extra full-window transparent composition on every frame.
        band = ceil(radius) + 2
        self.setMask(QRegion(self.rect()).subtracted(
            QRegion(self.rect().adjusted(band, band, -band, -band))))
        self.setVisible(not window.isMaximized() and not window.isFullScreen())
        if not self.isHidden():
            self.raise_()
            self.update()

    def eventFilter(self, watched, event):
        if watched is self.parentWidget():
            kind = event.type()
            if kind in (QEvent.Type.Resize, QEvent.Type.Show, QEvent.Type.WindowStateChange,
                        QEvent.Type.DevicePixelRatioChange, QEvent.Type.PaletteChange):
                self.sync()
            elif kind == QEvent.Type.ChildAdded:
                QTimer.singleShot(0, self, self.sync)
        return False

    def paintEvent(self, event):
        window = self.parentWidget()
        if window.isMaximized() or window.isFullScreen():
            return
        color = QColor(ANIMATION_BORDER_COLOR) if theme.animation_enabled() else theme.token_color("border_strong")
        radius = window._window_corner_radius()
        with QPainter(self) as painter:
            # 先擦到**描边环的内沿**（不是外沿），再把那一圈环填上。顺序很要紧：
            #
            # 1. 环外沿 = 窗口轮廓，所以擦除边界必须和它严格重合。圆角弧线不能
            #    向外半像素（那正是 bleed 默认 0.5 的用途），否则弧线外侧会留下
            #    底下那层填色的一像素亮边——关闭按钮悬停时就是「红块 + 线 + 又
            #    一圈红 + 黑」的双线毛边（2026-11-05 截图）。
            # 2. 环底下必须先擦干净。1 物理像素的环压在 45° 的弧上时自身只有约
            #    一半覆盖率，底下那层红块会透上来把边线染成脏粉；擦掉以后环的
            #    抗锯齿混的是窗口外的桌面，颜色才是干净的。
            paint_window_frame(painter, self.rect(), radius, color,
                               ratio=self.devicePixelRatioF())
