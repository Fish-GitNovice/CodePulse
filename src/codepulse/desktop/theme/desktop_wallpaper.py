"""Shared wallpaper framing and the interactive crop preview."""
import math
from contextlib import nullcontext

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QImage, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import QWidget

from codepulse.desktop.theme import desktop_theme as theme


def bounded_number(value, default, minimum, maximum):
    try:
        number = float(value)
        return max(minimum, min(maximum, number)) if math.isfinite(number) else default
    except (ValueError, TypeError):
        return default


def background_rect(picture_size, size, mode="fit", position="center", zoom=1., focus_x=.5, focus_y=.5):
    if picture_size.isEmpty() or size.isEmpty():
        return QRectF()
    scales = (size.width()/picture_size.width(), size.height()/picture_size.height())
    scale = min(scales) if mode == "fit" else max(scales)
    if mode == "custom":
        scale *= bounded_number(zoom, 1., 1., 4.)
    # Rounding up in cover modes guarantees coverage on fractional DPI displays.
    rounding = round if mode == "fit" else math.ceil
    width, height = max(1, rounding(picture_size.width()*scale)), max(1, rounding(picture_size.height()*scale))
    if mode == "custom":
        x = (size.width()-width)*bounded_number(focus_x, .5, 0., 1.)
        y = (size.height()-height)*bounded_number(focus_y, .5, 0., 1.)
    else:
        x = (size.width()-width)/2
        anchor = {"top": 0., "center": .5, "bottom": 1.}.get(position, .5) if mode == "fill" else .5
        y = (size.height()-height)*anchor
    return QRectF(x, y, width, height)


def compose_background_image(picture, size, mode="fit", position="center", zoom=1., focus_x=.5, focus_y=.5):
    """`compose_background` 的 QImage 版：不依赖 GUI 线程，可在工作线程构图。

    动态壁纸的逐帧加工（全窗重采样、留白、曝光）搬进工作线程后就地调用；
    构图输出与 QPixmap 版逐像素一致。
    """
    canvas = QImage(size, QImage.Format.Format_RGB32)
    # 衬底走主题（理由同 compose_background）：必须不透明，否则窗口边缘脏边。
    backdrop = theme.color(230, 237, 245)
    backdrop.setAlpha(255)
    canvas.fill(backdrop)
    if picture.isNull():
        return canvas
    transform = Qt.TransformationMode.SmoothTransformation
    painter = QPainter(canvas)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    if mode == "fit":
        small = picture.scaled(QSize(48, 48), Qt.AspectRatioMode.KeepAspectRatio, transform)
        extension = background_rect(small.size(), size, "fill")
        painter.drawImage(extension, small)
    rect = background_rect(picture.size(), size, mode, position, zoom, focus_x, focus_y)
    painter.drawImage(rect, picture)
    painter.end()
    return canvas


def compose_background(picture, size, mode="fit", position="center", zoom=1., focus_x=.5, focus_y=.5):
    canvas = QPixmap(size)
    # 衬底走主题：fit 模式的留白，以及"没有背景图"时那整片底色。写死浅色的话，
    # 深色档要么框着一圈浅色留白，要么整面浅灰——两头都不成立。
    # 这层在最底下，必须不透明：映射表给 230/237/245 的深色值是 248，留着那 7/255
    # 的透明会让底下的原生玻璃透出来，在窗口边缘留一圈脏边。
    backdrop = theme.color(230, 237, 245)
    backdrop.setAlpha(255)
    canvas.fill(backdrop)
    if picture.isNull():
        return canvas
    transform = Qt.TransformationMode.SmoothTransformation
    with QPainter(canvas) as painter:
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        if mode == "fit":
            small = picture.scaled(QSize(48, 48), Qt.AspectRatioMode.KeepAspectRatio, transform)
            extension = background_rect(small.size(), size, "fill")
            painter.drawPixmap(extension, small, QRectF(small.rect()))
        rect = background_rect(picture.size(), size, mode, position, zoom, focus_x, focus_y)
        # Draw through the viewport instead of allocating a potentially enormous
        # enlarged pixmap (particularly for portrait images at 400% zoom).
        painter.drawPixmap(rect, picture, QRectF(picture.rect()))
    return canvas


class WallpaperCanvas(QWidget):
    changed = Signal(float, float, float)

    def __init__(self, picture, window_size, zoom=1., focus_x=.5, focus_y=.5, parent=None):
        super().__init__(parent)
        self.picture = picture
        self.window_size = window_size
        self.zoom = bounded_number(zoom, 1., 1., 4.)
        self.focus_x = bounded_number(focus_x, .5, 0., 1.)
        self.focus_y = bounded_number(focus_y, .5, 0., 1.)
        self._drag_point = None
        self._preview_key = None
        self.setMinimumSize(200, 120)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName("壁纸预览：拖动调整位置，滚轮缩放")

    def viewport_rect(self):
        size = self.window_size.scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio)
        return QRectF((self.width()-size.width())/2, (self.height()-size.height())/2,
                      size.width(), size.height())

    def photo_rect(self):
        return background_rect(self.picture.size(), self.viewport_rect().size().toSize(),
                               "custom", zoom=self.zoom, focus_x=self.focus_x, focus_y=self.focus_y)

    def set_transform(self, zoom, focus_x, focus_y):
        self.zoom = bounded_number(zoom, 1., 1., 4.)
        self.focus_x = bounded_number(focus_x, .5, 0., 1.)
        self.focus_y = bounded_number(focus_y, .5, 0., 1.)
        self.update()
        self.changed.emit(self.zoom, self.focus_x, self.focus_y)

    def set_zoom(self, zoom, anchor=None):
        old = self.photo_rect()
        if old.width() <= 0 or old.height() <= 0 or self.picture.isNull():
            self.set_transform(zoom, self.focus_x, self.focus_y)
            return
        point = anchor or self.viewport_rect().center()
        point = point-self.viewport_rect().topLeft()
        u, v = (point.x()-old.x())/old.width(), (point.y()-old.y())/old.height()
        new = background_rect(self.picture.size(), self.viewport_rect().size().toSize(), "custom", zoom=zoom)
        self._move_to(point.x()-u*new.width(), point.y()-v*new.height(), new, zoom)

    def _move_to(self, x, y, rect, zoom):
        viewport = self.viewport_rect()
        overflow_x, overflow_y = viewport.width()-rect.width(), viewport.height()-rect.height()
        fx = x/overflow_x if overflow_x < 0 else .5
        fy = y/overflow_y if overflow_y < 0 else .5
        self.set_transform(zoom, fx, fy)

    def paintEvent(self, event):
        viewport = self.viewport_rect()
        ratio = self.devicePixelRatioF()
        # 恒白面板里的画布：取景框的衬底（以及 `compose_background` 折进预览位图的
        # 留白底色）都得按浅色档取色，否则白面板正中会挖出一块深色"取景框"。
        # `theme.light_surface()` 只包住这一次绘制，不跨事件循环。
        island = bool(self.property(theme.LIGHT_ISLAND_PROPERTY))
        # 档位要进 key：折出来的预览位图里含主题相关的衬底，不进 key 的话
        # 切到深色后 `refresh_widgets` 虽然叫了 update()，也只会把旧位图重画一遍。
        # 浅色岛同样要进 key —— 位图里折进去的衬底跟着它变。
        key = (viewport.width(), viewport.height(), ratio, self.zoom, self.focus_x, self.focus_y,
               theme.current(), island)
        with theme.light_surface() if island else nullcontext(), QPainter(self) as painter:
            if key != self._preview_key:
                size = QSize(max(1, round(viewport.width()*ratio)), max(1, round(viewport.height()*ratio)))
                self._preview = compose_background(self.picture, size, "custom", zoom=self.zoom,
                                                   focus_x=self.focus_x, focus_y=self.focus_y)
                self._preview.setDevicePixelRatio(ratio)
                self._preview_key = key
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.fillRect(self.rect(), theme.color(225, 230, 236))
            path = QPainterPath()
            path.addRoundedRect(viewport, 10, 10)
            painter.setClipPath(path)
            painter.drawPixmap(viewport.topLeft(), self._preview)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.viewport_rect().contains(event.position()):
            self._drag_point = event.position()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_point is not None:
            delta = event.position()-self._drag_point
            rect = self.photo_rect()
            self._move_to(rect.x()+delta.x(), rect.y()+delta.y(), rect, self.zoom)
            self._drag_point = event.position()
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_point = None
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            event.accept()
        else:
            super().mouseReleaseEvent(event)

    def wheelEvent(self, event):
        if self.viewport_rect().contains(event.position()) and event.angleDelta().y():
            zoom = max(1., min(4., self.zoom*1.1**(event.angleDelta().y()/120)))
            self.set_zoom(zoom, event.position())
            event.accept()
        else:
            super().wheelEvent(event)
