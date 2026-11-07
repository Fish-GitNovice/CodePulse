"""Validated, bounded vision attachments; no temporary clipboard files required."""
from __future__ import annotations

import base64
from pathlib import Path

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QPointF, QRectF, QSize, Qt, QVariantAnimation, Signal
from PySide6.QtCore import QEasingCurve
from PySide6.QtGui import QColor, QImage, QImageReader, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QPushButton

from codepulse.llm import ImageBlock
from codepulse.desktop.theme import desktop_theme as theme

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
MAX_IMAGES = 4


def encode_image(image: QImage, name="截图.png") -> ImageBlock:
    if image.isNull():
        raise ValueError("暂不支持损坏或无法识别的图片")
    if image.width() * image.height() > 40_000_000:
        raise ValueError("图片尺寸过大（最多 4000 万像素）")
    if max(image.width(), image.height()) > 2048:
        image = image.scaled(QSize(2048, 2048), Qt.AspectRatioMode.KeepAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, "PNG"):
        raise ValueError("无法转换图片")
    buffer.close()
    if data.size() > 5_000_000:
        raise ValueError("图片转换后超过 5 MB，请缩小图片后再添加")
    return ImageBlock("image/png", base64.b64encode(bytes(data)).decode("ascii"), name)


def read_image(path: Path) -> ImageBlock:
    if path.stat().st_size > 20_000_000:
        raise ValueError("图片超过 20 MB")
    reader = QImageReader(str(path))
    reader.setAutoTransform(True)
    size = reader.size()
    if size.width() * size.height() > 40_000_000:
        raise ValueError("图片尺寸过大（最多 4000 万像素）")
    return encode_image(reader.read(), path.name)


def image_pixmap(image: ImageBlock) -> QPixmap:
    pixmap = QPixmap()
    try:
        pixmap.loadFromData(base64.b64decode(image.data, validate=True))
    except (ValueError, TypeError):
        pass
    return pixmap


def preview_image(image: ImageBlock, parent):
    """打开图片灯箱（实现见 :mod:`desktop_lightbox`）。

    保留这个入口：缩略图点击处只关心"看大图"，不该知道浮层挂在哪一层。
    """
    from codepulse.desktop.workspace.desktop_lightbox import preview_image as open_lightbox

    return open_lightbox(image, parent)


THUMB_SIZE = QSize(48, 48)   # 正方形缩略图：方图不裁成横条，圆角矩形跟参考样式一致
THUMB_RADIUS = 9.0
BADGE_SIZE = 15        # 叉号圆片直径：小巧但留得住点击热区
BADGE_INSET = 2        # 圆片右上角离缩略图边的距离
APPEAR_MS = 200        # 贴图后的生长动画时长；OutCubic 与全应用动画一致
APPEAR_FROM = .35      # 起始比例：从 0 长会闪一帧空白，从 1/3 长起最自然


class ImageAttachmentThumb(QPushButton):
    """输入框里的图片附件缩略图。

    悬停时右上角浮出一枚小叉号（半透明深色圆片 + 白色 ×），点叉号移除附件、
    点其余区域进灯箱预览。叉号不再像旧版那样在图片旁边常驻一枚按钮。
    """

    remove_requested = Signal()

    def __init__(self, pixmap: QPixmap, parent=None):
        super().__init__(parent)
        self._source = pixmap
        self._cover = QPixmap()
        self._badge_hovered = False
        self._appear = None
        self.setFixedSize(THUMB_SIZE)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMouseTracking(True)   # 不按键也要收 move，才能感知叉号悬停
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def appear(self, on_frame=None):
        """贴上时从 35% 平滑长到全尺寸，别「啪」地撑满输入卡。

        每帧改 fixedSize，外层芯片（垂直 Fixed 策略）跟着一起长高；
        ``on_frame`` 供宿主在每帧后重排外层布局，否则长高会被裁掉。
        """
        if self._appear is not None:
            try:
                if self._appear.state() == QVariantAnimation.State.Running:
                    return
            except RuntimeError:   # 上一轮动画已被 DeleteWhenStopped 删除
                pass
        animation = QVariantAnimation(self)
        animation.setStartValue(APPEAR_FROM)
        animation.setEndValue(1.0)
        animation.setDuration(APPEAR_MS)
        animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        animation.valueChanged.connect(self._apply_appear)
        if on_frame is not None:
            animation.valueChanged.connect(lambda _value, callback=on_frame: callback())
        animation.finished.connect(lambda: self._apply_appear(1.0))
        animation.finished.connect(lambda: setattr(self, "_appear", None))
        self._appear = animation
        self._apply_appear(APPEAR_FROM)   # 先落一帧小尺寸，动画首回调没来也不闪全尺寸
        animation.start(QVariantAnimation.DeletionPolicy.DeleteWhenStopped)

    def _apply_appear(self, progress):
        side = max(1, round(THUMB_SIZE.width() * progress))
        self.setFixedSize(side, side)

    def _badge_rect(self):
        return QRectF(self.width() - BADGE_SIZE - BADGE_INSET, BADGE_INSET, BADGE_SIZE, BADGE_SIZE)

    def _cover_pixmap(self):
        """按全尺寸裁好封面并缓存；生长动画里每帧只靠 painter 缩放，不重算。"""
        if self._cover.isNull():
            dpr = self.devicePixelRatioF()
            target = QSize(max(1, round(THUMB_SIZE.width() * dpr)),
                           max(1, round(THUMB_SIZE.height() * dpr)))
            self._cover = self._source.scaled(
                target, Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation)
            self._cover.setDevicePixelRatio(dpr)
        return self._cover

    def mouseMoveEvent(self, event):
        hovered = self._badge_rect().contains(event.position())
        if hovered != self._badge_hovered:
            self._badge_hovered = hovered
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        if self._badge_hovered:
            self._badge_hovered = False
            self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):
        if (event.button() == Qt.MouseButton.LeftButton
                and self._badge_rect().contains(event.position())):
            self.remove_requested.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        super().paintEvent(event)   # 样式表底色垫底：透明图片不透出花屏
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        frame = QPainterPath()
        frame.addRoundedRect(QRectF(self.rect()), THUMB_RADIUS, THUMB_RADIUS)
        painter.setClipPath(frame)
        if self._source.isNull():
            painter.fillRect(self.rect(), QColor(127, 127, 127, 60))
        else:
            cover = self._cover_pixmap()
            painter.drawPixmap(QRectF(0, 0, self.width(), self.height()), cover,
                               QRectF(0, 0, cover.width(), cover.height()))
        # 叉号压在圆角外的角尖上，先解除裁剪再画。
        painter.setClipping(False)
        if self.underMouse():
            self._draw_badge(painter)

    def _draw_badge(self, painter):
        rect = self._badge_rect()
        painter.setPen(Qt.PenStyle.NoPen)
        # 移除附件：圆片用 danger 红而不是中性深灰——它是这张缩略图上唯一
        # 会"弄丢东西"的动作，和整窗其它删除/移除入口同一套颜色语义。
        badge = theme.token_color("danger_ink")
        badge.setAlpha(205 if self._badge_hovered else 165)
        painter.setBrush(badge)
        painter.drawEllipse(rect)
        pen = QPen(QColor(255, 255, 255, 255 if self._badge_hovered else 235), 1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        inset = BADGE_SIZE * 0.31
        painter.drawLine(QPointF(rect.left() + inset, rect.top() + inset),
                         QPointF(rect.right() - inset, rect.bottom() - inset))
        painter.drawLine(QPointF(rect.right() - inset, rect.top() + inset),
                         QPointF(rect.left() + inset, rect.bottom() - inset))
