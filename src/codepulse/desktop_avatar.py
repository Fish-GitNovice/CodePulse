"""Local avatar decoding and circular painting; never fetch arbitrary URLs."""
from __future__ import annotations

import base64
import io
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QPainterPath, QPixmap


@lru_cache(maxsize=16)
def avatar_pixmap(value: str) -> QPixmap:
    pixmap = QPixmap()
    # 512×512 头像的 PNG base64 最大约 2.7 MB（服务端 MAX_AVATAR_BYTES=2 MB），
    # 这里按 4 MB 留出余量；超过直接当作无效数据，不解码。
    if not value.startswith("data:image/png;base64,") or len(value) > 4 * 1024 * 1024:
        return pixmap
    try:
        pixmap.loadFromData(base64.b64decode(value.split(",", 1)[1], validate=True), "PNG")
    except (ValueError, TypeError):
        pass
    return pixmap


def paint_avatar(painter, rect, value: str) -> bool:
    pixmap = avatar_pixmap(value)
    if pixmap.isNull():
        return False
    painter.save()
    path = QPainterPath()
    path.addEllipse(QRectF(rect))
    painter.setClipPath(path)
    painter.setRenderHint(painter.RenderHint.SmoothPixmapTransform)
    painter.drawPixmap(QRectF(rect), pixmap, QRectF(pixmap.rect()))
    painter.restore()
    return True


def prepare_avatar(path: str) -> str:
    from PIL import Image, ImageOps, UnidentifiedImageError

    source = Path(path)
    if source.stat().st_size > 5 * 1024 * 1024:
        raise ValueError("请选择小于 5 MB 的图片。")
    try:
        with Image.open(source, formats=["PNG", "JPEG", "WEBP"]) as image:
            if image.width * image.height > 16_000_000 or max(image.size) > 8192:
                raise ValueError("图片尺寸过大，请选择较小的图片。")
            image = ImageOps.fit(ImageOps.exif_transpose(image).convert("RGBA"),
                                 (512, 512), method=Image.Resampling.LANCZOS)
            image.info.clear()
            output = io.BytesIO()
            image.save(output, format="PNG")
        return "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii")
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
        raise ValueError("无法读取图片，请选择 PNG、JPG 或 WebP 图片。") from exc
