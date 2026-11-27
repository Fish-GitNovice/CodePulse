"""Validated, bounded vision attachments; no temporary clipboard files required."""
from __future__ import annotations

import base64
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
import hashlib
import threading
import weakref
from pathlib import Path

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QObject, QPointF, QRectF, QSize, Qt, QVariantAnimation, Signal
from PySide6.QtCore import QEasingCurve
from PySide6.QtGui import QColor, QImage, QImageReader, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QPushButton

from codepulse.llm import ImageBlock
from codepulse.desktop.theme import desktop_theme as theme

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
MAX_IMAGES = 4
_MAX_DIM = 2048
_MAX_PIXELS = 40_000_000
_MAX_PNG_BYTES = 5_000_000
_MAX_FILE_BYTES = 20_000_000
_THUMB_CACHE_LIMIT = 64

_IMAGE_EXECUTOR: ThreadPoolExecutor | None = None
_EXECUTOR_LOCK = threading.Lock()
_THUMB_LOCK = threading.Lock()
_THUMB_CACHE: OrderedDict[tuple[int, int], QPixmap] = OrderedDict()
_THUMB_FINALIZERS: dict[int, weakref.finalize] = {}


class ImageEncodeRelay(QObject):
    """Marshals background image encoding results onto the Qt GUI thread."""

    completed = Signal(str, object, object, object)


def _image_executor() -> ThreadPoolExecutor:
    global _IMAGE_EXECUTOR
    with _EXECUTOR_LOCK:
        if _IMAGE_EXECUTOR is None:
            _IMAGE_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="codepulse-img")
        return _IMAGE_EXECUTOR


def _bound_qimage(image: QImage) -> QImage:
    if max(image.width(), image.height()) > _MAX_DIM:
        return image.scaled(QSize(_MAX_DIM, _MAX_DIM), Qt.AspectRatioMode.KeepAspectRatio,
                            Qt.TransformationMode.SmoothTransformation)
    return image


def _validate_qimage(image: QImage) -> None:
    if image.isNull():
        raise ValueError("暂不支持损坏或无法识别的图片")
    if image.width() * image.height() > _MAX_PIXELS:
        raise ValueError("图片尺寸过大（最多 4000 万像素）")


def _dpr_key(dpr: float) -> int:
    return max(100, round(max(1.0, float(dpr)) * 100))


def _thumb_target(dpr: float) -> QSize:
    scale = max(1.0, float(dpr))
    return QSize(max(1, round(THUMB_SIZE.width() * scale)),
                 max(1, round(THUMB_SIZE.height() * scale)))


def _make_cover_pixmap(source: QImage | QPixmap, target: QSize, dpr: float) -> QPixmap:
    """Fast 2-step thumbnail scaling: avoids full SmoothTransformation over 4K images."""
    if source.isNull():
        return QPixmap()
    if source.width() > target.width() * 3 and source.height() > target.height() * 3:
        coarse = QSize(target.width() * 2, target.height() * 2)
        source = source.scaled(coarse, Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                               Qt.TransformationMode.FastTransformation)
    scaled = source.scaled(target, Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                           Qt.TransformationMode.SmoothTransformation)
    pixmap = QPixmap.fromImage(scaled) if isinstance(scaled, QImage) else scaled
    pixmap.setDevicePixelRatio(max(1.0, float(dpr)))
    return pixmap


def _evict_thumb_id(obj_id: int) -> None:
    with _THUMB_LOCK:
        _THUMB_FINALIZERS.pop(obj_id, None)
        for cache_key in [k for k in _THUMB_CACHE if k[0] == obj_id]:
            _THUMB_CACHE.pop(cache_key, None)


def cache_thumb_pixmap(block: ImageBlock, pixmap: QPixmap, dpr: float = 1.0) -> None:
    if pixmap.isNull():
        return
    obj_id = id(block)
    cache_key = (obj_id, _dpr_key(dpr))
    with _THUMB_LOCK:
        _THUMB_CACHE[cache_key] = pixmap
        _THUMB_CACHE.move_to_end(cache_key)
        while len(_THUMB_CACHE) > _THUMB_CACHE_LIMIT:
            _THUMB_CACHE.popitem(last=False)
        if obj_id not in _THUMB_FINALIZERS:
            try:
                _THUMB_FINALIZERS[obj_id] = weakref.finalize(block, _evict_thumb_id, obj_id)
            except TypeError:
                pass


def transfer_thumb_cache(source_block: ImageBlock, target_block: ImageBlock) -> None:
    src_id = id(source_block)
    with _THUMB_LOCK:
        entries = [(dpr_k, pm) for (oid, dpr_k), pm in list(_THUMB_CACHE.items()) if oid == src_id]
    for dpr_k, pm in entries:
        cache_thumb_pixmap(target_block, pm, dpr_k / 100.0)


def prepare_clipboard_image(image: QImage) -> tuple[QImage, str]:
    """Validate and snapshot a pasted QImage with a fast raw-pixel dedup key.

    Runs in a few milliseconds on the GUI thread without PNG compression, so
    streaming chat animations do not stall when pasting large screenshots.
    """
    _validate_qimage(image)
    snapshot = image.copy()
    hasher = hashlib.sha256()
    hasher.update(f"{snapshot.width()}x{snapshot.height()}:{int(snapshot.format().value)}:{snapshot.bytesPerLine()}:".encode("ascii"))
    hasher.update(snapshot.constBits())
    return snapshot, "clipboard:" + hasher.hexdigest()


class DeferredImageBlock(ImageBlock):
    """ImageBlock whose PNG/base64 encoding runs off the GUI thread.

    Subclasses ``ImageBlock`` without modifying dataclass fields so
    ``isinstance(block, ImageBlock)`` and schema signatures stay unchanged.
    Accessing ``.data`` or calling ``resolve()`` awaits the background future
    transparently if encoding is still in flight.
    """

    def __init__(self, name: str, future: Future[ImageBlock], *, source: QImage | None = None):
        self.media_type = "image/png"
        self.name = name
        self._future: Future[ImageBlock] = future
        self._source: QImage | None = source
        self._resolved: ImageBlock | None = None
        self._lock = threading.Lock()

    def is_ready(self) -> bool:
        return self._resolved is not None or self._future.done()

    def resolve(self) -> ImageBlock:
        with self._lock:
            if self._resolved is not None:
                return self._resolved
        result = self._future.result()
        with self._lock:
            if self._resolved is None:
                self._resolved = result
                self._source = None
                transfer_thumb_cache(self, result)
            return self._resolved

    @property
    def data(self) -> str:  # type: ignore[override]
        return self.resolve().data

    @data.setter
    def data(self, value: str) -> None:  # type: ignore[override]
        with self._lock:
            self._resolved = ImageBlock(self.media_type, value, self.name)
            self._source = None

    def source_image(self) -> QImage | None:
        with self._lock:
            return self._source

    def __eq__(self, other: object) -> bool:
        if self is other:
            return True
        if isinstance(other, ImageBlock):
            return (self.media_type, self.data, self.name) == (other.media_type, other.data, other.name)
        return NotImplemented

    def __repr__(self) -> str:
        state = "ready" if self.is_ready() else "encoding"
        return f"DeferredImageBlock(name={self.name!r}, state={state})"


def resolve_image_block(image: ImageBlock) -> ImageBlock:
    """Return a plain ImageBlock, waiting for background encoding if needed."""
    if isinstance(image, DeferredImageBlock):
        return image.resolve()
    return image


def encode_image(image: QImage, name="截图.png") -> ImageBlock:
    _validate_qimage(image)
    image = _bound_qimage(image)
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, "PNG"):
        raise ValueError("无法转换图片")
    buffer.close()
    if data.size() > _MAX_PNG_BYTES:
        raise ValueError("图片转换后超过 5 MB，请缩小图片后再添加")
    return ImageBlock("image/png", base64.b64encode(bytes(data)).decode("ascii"), name)


def encode_image_async(
    snapshot: QImage,
    name: str = "截图.png",
    *,
    dpr: float = 1.0,
    on_done=None,
) -> DeferredImageBlock:
    """Encode an already-validated QImage snapshot on a background worker thread."""
    future = _image_executor().submit(encode_image, snapshot, name)
    block = DeferredImageBlock(name, future, source=snapshot)
    thumb = _make_cover_pixmap(snapshot, _thumb_target(dpr), dpr)
    cache_thumb_pixmap(block, thumb, dpr)
    if on_done is not None:
        def _notify(done_future: Future[ImageBlock]) -> None:
            try:
                resolved = done_future.result()
            except Exception as exc:
                on_done(block, None, exc)
                return
            with block._lock:
                if block._resolved is None:
                    block._resolved = resolved
                    block._source = None
            on_done(block, resolved, None)
        future.add_done_callback(_notify)
    return block


def read_image(path: Path) -> ImageBlock:
    if path.stat().st_size > _MAX_FILE_BYTES:
        raise ValueError("图片超过 20 MB")
    reader = QImageReader(str(path))
    reader.setAutoTransform(True)
    size = reader.size()
    if size.width() * size.height() > _MAX_PIXELS:
        raise ValueError("图片尺寸过大（最多 4000 万像素）")
    return encode_image(reader.read(), path.name)


def read_image_async(path: Path, *, dpr: float = 1.0, on_done=None) -> DeferredImageBlock:
    """Validate an image file header synchronously, then encode off the GUI thread."""
    if path.stat().st_size > _MAX_FILE_BYTES:
        raise ValueError("图片超过 20 MB")
    reader = QImageReader(str(path))
    reader.setAutoTransform(True)
    size = reader.size()
    if not size.isValid() or not reader.canRead():
        raise ValueError("暂不支持损坏或无法识别的图片")
    if size.width() * size.height() > _MAX_PIXELS:
        raise ValueError("图片尺寸过大（最多 4000 万像素）")
    target = _thumb_target(dpr)
    scaled_hint = size.scaled(target, Qt.AspectRatioMode.KeepAspectRatioByExpanding)
    reader.setScaledSize(scaled_hint)
    thumb_image = reader.read()
    if thumb_image.isNull():
        raise ValueError("暂不支持损坏或无法识别的图片")
    future = _image_executor().submit(read_image, path)
    block = DeferredImageBlock(path.name, future)
    thumb = _make_cover_pixmap(thumb_image, target, dpr)
    cache_thumb_pixmap(block, thumb, dpr)
    if on_done is not None:
        def _notify(done_future: Future[ImageBlock]) -> None:
            try:
                resolved = done_future.result()
            except Exception as exc:
                on_done(block, None, exc)
                return
            with block._lock:
                if block._resolved is None:
                    block._resolved = resolved
            on_done(block, resolved, None)
        future.add_done_callback(_notify)
    return block


def image_pixmap(image: ImageBlock) -> QPixmap:
    if isinstance(image, DeferredImageBlock):
        source = image.source_image()
        if source is not None and not source.isNull():
            return QPixmap.fromImage(_bound_qimage(source))
    pixmap = QPixmap()
    try:
        pixmap.loadFromData(base64.b64decode(image.data, validate=True))
    except (ValueError, TypeError):
        pass
    return pixmap


def image_thumb_pixmap(image: ImageBlock, dpr: float = 1.0) -> QPixmap:
    """Return a cached small cover QPixmap for composer chips without re-decoding PNGs."""
    cache_key = (id(image), _dpr_key(dpr))
    with _THUMB_LOCK:
        cached = _THUMB_CACHE.get(cache_key)
        if cached is not None and not cached.isNull():
            _THUMB_CACHE.move_to_end(cache_key)
            return cached
    target = _thumb_target(dpr)
    if isinstance(image, DeferredImageBlock):
        source = image.source_image()
        if source is not None and not source.isNull():
            pixmap = _make_cover_pixmap(source, target, dpr)
            cache_thumb_pixmap(image, pixmap, dpr)
            return pixmap
    full = image_pixmap(image)
    if full.isNull():
        return full
    pixmap = _make_cover_pixmap(full, target, dpr)
    cache_thumb_pixmap(image, pixmap, dpr)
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
        if on_frame is not None:
            animation.finished.connect(on_frame)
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
            src = self._source
            if (not src.isNull()
                    and abs(src.devicePixelRatioF() - dpr) < 0.01
                    and min(src.width(), src.height()) == min(target.width(), target.height())
                    and src.width() >= target.width() and src.height() >= target.height()):
                self._cover = src
            else:
                self._cover = _make_cover_pixmap(src, target, dpr)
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
        with QPainter(self) as painter:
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
