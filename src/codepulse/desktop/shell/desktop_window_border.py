"""A thin window outline above wallpaper and edge-to-edge child panels."""
from math import ceil

from PySide6.QtCore import QEvent, QRectF, Qt, QTimer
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
        # 关闭钮的悬停/按下会改变「谁构成右上角那条边」，这一层要跟着重画。
        self._caption = getattr(window, "close_button", None)
        if self._caption is not None:
            self._caption.installEventFilter(self)
        self.sync()

    def _frame_hole(self):
        """悬停中的关闭钮：描边在它底下让开一格。

        红块自己按窗口圆角收边（见 `CaptionButton._window_corner_fill_path`），
        再让描边压上去只会在弧线里多一条深线；让开以后，右上角就是红块自己
        的那条圆边，和另外三个角一样干净。
        """
        button = self._caption
        if button is None or not button.isVisible():
            return None
        if not (button.underMouse() or button.isDown()):
            return None
        origin = button.mapTo(self.parentWidget(), button.rect().topLeft())
        return QRectF(origin.x(), origin.y(), button.width(), button.height())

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
            self._stay_under_theme_reveal()
            self.update()

    def _stay_under_theme_reveal(self):
        """主题切换的圆形揭示必须压在描边**之上**。

        `sync()` 会在任何子控件加入窗口后（ChildAdded）延后一拍把自己抬到最上层，
        而揭示层正是"新加的子控件"——于是圆还没扫到窗口边缘，这一圈 1px 描边就已经
        按新主题上色了：黑变白时窗口四周先亮起一圈白线，浅变深时反过来先黑一圈。
        揭示层的旧帧截图里本来就画着旧描边，让位即可，不需要额外遮罩。
        """
        reveal = getattr(self.parentWidget(), '_theme_reveal', None)
        if reveal is not None:
            reveal.raise_()

    def eventFilter(self, watched, event):
        if watched is self._caption:
            if event.type() in (QEvent.Type.Enter, QEvent.Type.Leave,
                                QEvent.Type.HoverEnter, QEvent.Type.HoverLeave,
                                QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
                                QEvent.Type.Hide, QEvent.Type.Show, QEvent.Type.EnabledChange):
                self.update()
            return False
        if watched is self.parentWidget():
            kind = event.type()
            if kind in (QEvent.Type.Resize, QEvent.Type.Show, QEvent.Type.WindowStateChange,
                        QEvent.Type.DevicePixelRatioChange, QEvent.Type.PaletteChange):
                self.sync()
            elif kind == QEvent.Type.WindowDeactivate and self._caption is not None:
                self.update()
            elif kind == QEvent.Type.ChildAdded:
                QTimer.singleShot(0, self, self.sync)
        return False

    def paintEvent(self, event):
        window = self.parentWidget()
        if window.isMaximized() or window.isFullScreen():
            return
        # 这一层只画窗口最外那一圈描边（外加擦四角）。正文滚动暴露出来的是
        # **中间一条带**，它压根不在环上，没必要时隔一步就重建整条圆角路径并擦
        # 四个角——实测 5.5ms/步，占一次滚动重绘的五分之一。
        margin = max(3, round(4 * self.devicePixelRatioF()))
        inner = self.rect().adjusted(margin, margin, -margin, -margin)
        if inner.isValid() and inner.contains(event.rect()):
            return
        # 颜色单开一条 `window_frame`：这圈线的活儿是"把窗口从壁纸上勾出来"，
        # 和卡片轮廓（`border_strong`）不是一回事——沿用后者时深色档差 20 个
        # 灰阶，压在亮壁纸边界上等于没画（2026-11-20 用户两张截图）。
        color = QColor(ANIMATION_BORDER_COLOR) if theme.animation_enabled() else theme.token_color("window_frame")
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
                               ratio=self.devicePixelRatioF(), hole=self._frame_hole())
