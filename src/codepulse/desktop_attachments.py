"""Validated, bounded vision attachments; no temporary clipboard files required."""
from __future__ import annotations

import base64
from pathlib import Path

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QSize, Qt
from PySide6.QtGui import QImage, QImageReader, QPixmap
from PySide6.QtWidgets import QDialog, QLabel, QVBoxLayout

from .llm import ImageBlock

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


def preview_image(image: ImageBlock, parent) -> QDialog:
    from .desktop_glass import GlassDialog, button, label

    dialog = GlassDialog(parent.window())
    dialog.setWindowTitle(image.name + " · 图片预览")
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(20, 20, 20, 20)
    layout.addWidget(label(image.name))
    pixmap = image_pixmap(image)
    bounds = parent.screen().availableGeometry()
    canvas = QLabel()
    canvas.setAlignment(Qt.AlignmentFlag.AlignCenter)
    canvas.setPixmap(pixmap.scaled(min(960, bounds.width()-100), min(650, bounds.height()-180),
                                   Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
    layout.addWidget(canvas, 1)
    layout.addWidget(button("关闭", dialog.accept), alignment=Qt.AlignmentFlag.AlignRight)
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    dialog.show()
    return dialog
