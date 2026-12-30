"""Validated, bounded vision attachments; no temporary clipboard files required."""
from __future__ import annotations

import atexit
import base64
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
import hashlib
import json
import threading
import weakref
from pathlib import Path

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QObject, QPointF, QRectF, QSize, Qt, QUrl, QVariantAnimation, Signal
from PySide6.QtCore import QEasingCurve
from PySide6.QtGui import QColor, QDesktopServices, QFont, QFontMetricsF, QImage, QImageReader, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from codepulse.llm import ImageBlock
from codepulse.mutations import win_long_path
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_ui import HoverTrackMixin, mark_hover_passthrough
from codepulse.font_catalog import UI_FONT_STACK_CSS

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
MAX_IMAGES = 8
_MAX_DIM = 2048
_MAX_PIXELS = 40_000_000
_MAX_PNG_BYTES = 5_000_000
_MAX_FILE_BYTES = 20_000_000
_THUMB_CACHE_LIMIT = 64

_IMAGE_EXECUTOR: ThreadPoolExecutor | None = None
_EXECUTOR_LOCK = threading.Lock()
_EXECUTOR_ATEXIT_REGISTERED = False
_THUMB_LOCK = threading.Lock()
_THUMB_CACHE: OrderedDict[tuple[int, int], QPixmap] = OrderedDict()
_THUMB_FINALIZERS: dict[int, weakref.finalize] = {}


class ImageEncodeRelay(QObject):
    """Marshals background image encoding results onto the Qt GUI thread."""

    completed = Signal(str, object, object, object)


def _image_executor() -> ThreadPoolExecutor:
    global _IMAGE_EXECUTOR, _EXECUTOR_ATEXIT_REGISTERED
    with _EXECUTOR_LOCK:
        if _IMAGE_EXECUTOR is None:
            _IMAGE_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="codepulse-img")
        if not _EXECUTOR_ATEXIT_REGISTERED:
            atexit.register(shutdown_image_executor, wait=False)
            _EXECUTOR_ATEXIT_REGISTERED = True
        return _IMAGE_EXECUTOR


def shutdown_image_executor(*, wait: bool = False) -> None:
    """Shut down the background image encoding executor during application exit."""
    global _IMAGE_EXECUTOR
    with _EXECUTOR_LOCK:
        executor, _IMAGE_EXECUTOR = _IMAGE_EXECUTOR, None
    if executor is not None:
        executor.shutdown(wait=wait, cancel_futures=True)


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
    """Fast 2-step cover thumbnail scaling with center crop so non-square images never squash."""
    if source.isNull():
        return QPixmap()
    if source.width() > target.width() * 3 and source.height() > target.height() * 3:
        coarse = QSize(target.width() * 2, target.height() * 2)
        source = source.scaled(coarse, Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                               Qt.TransformationMode.FastTransformation)
    scaled = source.scaled(target, Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                           Qt.TransformationMode.SmoothTransformation)
    if scaled.width() > target.width() or scaled.height() > target.height():
        crop_w = min(target.width(), scaled.width())
        crop_h = min(target.height(), scaled.height())
        crop_x = max(0, (scaled.width() - crop_w) // 2)
        crop_y = max(0, (scaled.height() - crop_h) // 2)
        scaled = scaled.copy(crop_x, crop_y, crop_w, crop_h)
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

    def resolve(self, timeout: float = 30.0) -> ImageBlock:
        with self._lock:
            if self._resolved is not None:
                return self._resolved
        result = self._future.result(timeout=timeout)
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

    __hash__ = None  # type: ignore[assignment]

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
    target = win_long_path(path)
    if target.stat().st_size > _MAX_FILE_BYTES:
        raise ValueError("图片超过 20 MB")
    reader = QImageReader(str(target))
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
        self._pressed_on_badge = False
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

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed_on_badge = self._badge_rect().contains(event.position())
            if self._pressed_on_badge:
                event.accept()
                return
        else:
            self._pressed_on_badge = False
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._pressed_on_badge:
            self._pressed_on_badge = False
            if self._badge_rect().contains(event.position()):
                self.remove_requested.emit()
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton and self._badge_rect().contains(event.position()):
            self.setDown(False)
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
                cw, ch = cover.width(), cover.height()
                if cw > 0 and ch > 0 and self.width() > 0 and self.height() > 0:
                    target_ratio = self.width() / self.height()
                    src_ratio = cw / ch
                    if src_ratio > target_ratio:
                        src_w = ch * target_ratio
                        src_rect = QRectF((cw - src_w) / 2, 0, src_w, ch)
                    else:
                        src_h = cw / target_ratio
                        src_rect = QRectF(0, (ch - src_h) / 2, cw, src_h)
                    painter.drawPixmap(QRectF(0, 0, self.width(), self.height()), cover, src_rect)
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


# ---- 输入框文件附件卡片（对标 ChatGPT / 飞书 / macOS 折角实色文档图标） ------

FILE_CARD_HEIGHT = 44
FILE_CARD_RADIUS = 11.0
FILE_CARD_MAX_NAME_W = 160
FILE_CARD_MULTI_WIDTH = 198

_FILE_KIND_STYLES: dict[str, tuple[str, str, str, str]] = {
    # suffix -> (short_tag, kind, grad_top, grad_bottom)
    ".docx": ("DOCX", "word", "#3b82f6", "#1d56d8"),
    ".doc": ("DOC", "word", "#3b82f6", "#1d56d8"),
    ".pdf": ("PDF", "pdf", "#f25555", "#d42626"),
    ".xlsx": ("XLSX", "sheet", "#22b573", "#128050"),
    ".xls": ("XLS", "sheet", "#22b573", "#128050"),
    ".csv": ("CSV", "sheet", "#22b573", "#128050"),
    ".pptx": ("PPTX", "slide", "#fb7c37", "#dc4c14"),
    ".ppt": ("PPT", "slide", "#fb7c37", "#dc4c14"),
    ".md": ("MD", "text", "#64748b", "#475569"),
    ".txt": ("TXT", "text", "#64748b", "#475569"),
    ".log": ("LOG", "text", "#64748b", "#475569"),
    ".json": ("JSON", "data", "#8b5cf6", "#6d28d9"),
    ".yaml": ("YAML", "data", "#8b5cf6", "#6d28d9"),
    ".yml": ("YAML", "data", "#8b5cf6", "#6d28d9"),
    ".toml": ("TOML", "data", "#8b5cf6", "#6d28d9"),
    ".xml": ("XML", "data", "#8b5cf6", "#6d28d9"),
    ".sql": ("SQL", "data", "#0ea5e9", "#0369a1"),
    ".py": ("PY", "code", "#4f6ef7", "#2e48c8"),
    ".ts": ("TS", "code", "#0ea5e9", "#0369a1"),
    ".tsx": ("TSX", "code", "#0ea5e9", "#0369a1"),
    ".js": ("JS", "code", "#eab308", "#c2820a"),
    ".jsx": ("JSX", "code", "#eab308", "#c2820a"),
    ".html": ("HTML", "code", "#f97316", "#c2410c"),
    ".css": ("CSS", "code", "#0ea5e9", "#0284c7"),
    ".go": ("GO", "code", "#14b8a6", "#0f766e"),
    ".rs": ("RS", "code", "#f97316", "#c2410c"),
    ".java": ("JAVA", "code", "#ef4444", "#b91c1c"),
    ".c": ("C", "code", "#64748b", "#334155"),
    ".cpp": ("CPP", "code", "#64748b", "#334155"),
    ".sh": ("SH", "code", "#22b573", "#15803d"),
    ".ps1": ("PS1", "code", "#3b82f6", "#1d4ed8"),
    ".zip": ("ZIP", "archive", "#e5961c", "#b4690e"),
    ".tar": ("TAR", "archive", "#e5961c", "#b4690e"),
    ".gz": ("GZ", "archive", "#e5961c", "#b4690e"),
    ".7z": ("7Z", "archive", "#e5961c", "#b4690e"),
    ".rar": ("RAR", "archive", "#e5961c", "#b4690e"),
}


def _file_kind_meta(path: Path) -> tuple[str, str, str, str]:
    suffix = path.suffix.lower()
    if suffix in _FILE_KIND_STYLES:
        return _FILE_KIND_STYLES[suffix]
    tag = suffix.lstrip(".").upper()[:5] or "FILE"
    return (tag, "text", "#64748b", "#475569")


def _human_file_size(path: Path) -> str:
    try:
        size = path.stat().st_size
    except OSError:
        return ""
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def extract_attached_files(attachment_context: str | None) -> dict[str, str]:
    """从消息的 attachment_context 中提取 `{path: content}` 文档字典。"""
    raw = str(attachment_context or "").strip()
    if not raw:
        return {}
    candidates: list[str] = []
    marker = "用户添加的文件：\n"
    if marker in raw:
        after = raw.split(marker, 1)[1].strip()
        candidates.append(after.split("\n\n", 1)[0].strip())
    if raw.startswith("["):
        candidates.append(raw)

    files: dict[str, str] = {}
    decoder = json.JSONDecoder()
    for text in candidates:
        if not text.startswith("["):
            continue
        try:
            items, _ = decoder.raw_decode(text)
        except ValueError:
            continue
        if not isinstance(items, list):
            continue
        for entry in items:
            if not isinstance(entry, dict):
                continue
            path = str(entry.get("path") or "").strip()
            content = entry.get("content")
            if path and isinstance(content, str) and path not in files:
                files[path] = content
        if files:
            break
    return files


def strip_attached_files_context(attachment_context: str | None) -> str:
    """移除 `用户添加的文件` 段，保留其他附加段落（如长期目标、额外提示）。"""
    raw = str(attachment_context or "").strip()
    if not raw:
        return ""
    if raw.startswith("["):
        try:
            items, end = json.JSONDecoder().raw_decode(raw)
            if isinstance(items, list):
                return raw[end:].strip()
        except ValueError:
            return raw
    marker = "用户添加的文件：\n"
    if marker not in raw:
        return raw
    head, tail = raw.split(marker, 1)
    parts = [head.strip()] if head.strip() else []
    tail_stripped = tail.lstrip()
    if tail_stripped.startswith("["):
        try:
            _, end = json.JSONDecoder().raw_decode(tail_stripped)
            rest = tail_stripped[end:].strip()
            if rest:
                parts.append(rest)
        except ValueError:
            pass
    return "\n\n".join(parts)


def extract_attached_file_paths(attachment_context: str | None) -> list[str]:
    """从消息的 attachment_context 中提取用户附带的文档路径列表（兼容纯 JSON 与带标题分段）。"""
    return list(extract_attached_files(attachment_context).keys()) or _extract_paths_fallback(attachment_context)


def _extract_paths_fallback(attachment_context: str | None) -> list[str]:
    raw = str(attachment_context or "").strip()
    if not raw:
        return []
    candidates: list[str] = []
    marker = "用户添加的文件：\n"
    if marker in raw:
        after = raw.split(marker, 1)[1].strip()
        # 紧随其后可能还有 "\n\n..." 的 extra_context，取 JSON 数组主体
        candidates.append(after.split("\n\n", 1)[0].strip())
    if raw.startswith("["):
        candidates.append(raw)

    paths: list[str] = []
    seen: set[str] = set()
    decoder = json.JSONDecoder()
    for text in candidates:
        if not text.startswith("["):
            continue
        try:
            items, _ = decoder.raw_decode(text)
        except ValueError:
            continue
        if not isinstance(items, list):
            continue
        for entry in items:
            if not isinstance(entry, dict):
                continue
            path = str(entry.get("path") or "").strip()
            if path and path not in seen:
                seen.add(path)
                paths.append(path)
        if paths:
            break
    return paths


class _FileTypeBadge(QWidget):
    """市面主流实色折角文档图标（22 × 27 精致竖页比例 + 右上真实折角 + 纯白标识）。"""

    def __init__(self, kind: str, grad_top: str, grad_bottom: str, *, pending: bool = False, parent=None):
        super().__init__(parent)
        self._kind = kind
        self._grad_top = grad_top
        self._grad_bottom = grad_bottom
        self._pending = pending
        self.setFixedSize(24, 28)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def paintEvent(self, event):
        # 精致竖向折角纸张几何：22 × 27 居中于 24 × 28
        x0, y0 = 1.0, 0.5
        w, h = 22.0, 27.0
        r = 4.0
        fold = 6.8

        # 1. 主体纸张轮廓（右上角斜切出折角）
        body = QPainterPath()
        body.moveTo(x0 + r, y0)
        body.lineTo(x0 + w - fold, y0)
        body.lineTo(x0 + w, y0 + fold)
        body.lineTo(x0 + w, y0 + h - r)
        body.quadTo(x0 + w, y0 + h, x0 + w - r, y0 + h)
        body.lineTo(x0 + r, y0 + h)
        body.quadTo(x0, y0 + h, x0, y0 + h - r)
        body.lineTo(x0, y0 + r)
        body.quadTo(x0, y0, x0 + r, y0)
        body.closeSubpath()

        # 2. 折角内翻折片（带柔和圆角）
        flap = QPainterPath()
        flap.moveTo(x0 + w - fold, y0)
        flap.lineTo(x0 + w - fold, y0 + fold - 1.8)
        flap.quadTo(x0 + w - fold, y0 + fold, x0 + w - fold + 1.8, y0 + fold)
        flap.lineTo(x0 + w, y0 + fold)
        flap.closeSubpath()

        # 3. 折片下方极轻投影楔形（赋予真实纸张立体感）
        shadow_wedge = QPainterPath()
        shadow_wedge.moveTo(x0 + w - fold + 1.0, y0 + fold)
        shadow_wedge.lineTo(x0 + w, y0 + fold)
        shadow_wedge.lineTo(x0 + w, y0 + fold + 2.8)
        shadow_wedge.closeSubpath()

        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

            grad = QLinearGradient(x0, y0, x0 + w, y0 + h)
            grad.setColorAt(0.0, QColor(self._grad_top))
            grad.setColorAt(1.0, QColor(self._grad_bottom))
            p.fillPath(body, grad)

            p.save()
            p.setClipPath(body)
            p.fillPath(shadow_wedge, QColor(0, 0, 0, 44))
            p.fillPath(flap, QColor(255, 255, 255, 96))
            p.restore()

            glyph_rect = QRectF(x0, y0 + 7.5, w, h - 8.5)
            white = QColor(255, 255, 255, 246)

            if self._kind in {"word", "sheet", "slide"}:
                letter = {"word": "W", "sheet": "X", "slide": "P"}[self._kind]
                f = QFont()
                f.setFamilies(["Google Sans", "Segoe UI", "Arial"])
                f.setPixelSize(11)
                f.setWeight(QFont.Weight.Bold)
                p.setFont(f)
                p.setPen(white)
                p.drawText(glyph_rect, Qt.AlignmentFlag.AlignCenter, letter)
            elif self._kind == "pdf":
                f = QFont()
                f.setFamilies(["Google Sans", "Segoe UI", "Arial"])
                f.setPixelSize(7)
                f.setWeight(QFont.Weight.Bold)
                f.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
                p.setFont(f)
                p.setPen(white)
                p.drawText(glyph_rect.adjusted(-1.0, 0.0, 1.0, 0.0), Qt.AlignmentFlag.AlignCenter, "PDF")
            elif self._kind == "archive":
                f = QFont()
                f.setFamilies(["Google Sans", "Segoe UI", "Arial"])
                f.setPixelSize(7)
                f.setWeight(QFont.Weight.Bold)
                f.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
                p.setFont(f)
                p.setPen(white)
                p.drawText(glyph_rect.adjusted(-1.0, 0.0, 1.0, 0.0), Qt.AlignmentFlag.AlignCenter, "ZIP")
            elif self._kind == "code":
                pen = QPen(white, 1.45, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
                p.setPen(pen)
                cy = glyph_rect.center().y()
                cx = glyph_rect.center().x()
                p.drawPolyline([QPointF(cx - 2.8, cy - 2.6), QPointF(cx - 5.5, cy), QPointF(cx - 2.8, cy + 2.6)])
                p.drawPolyline([QPointF(cx + 2.8, cy - 2.6), QPointF(cx + 5.5, cy), QPointF(cx + 2.8, cy + 2.6)])
                p.drawLine(QPointF(cx + 1.0, cy - 3.5), QPointF(cx - 1.0, cy + 3.5))
            elif self._kind == "data":
                f = QFont()
                f.setFamilies(["Google Sans", "Segoe UI", "Consolas"])
                f.setPixelSize(10)
                f.setWeight(QFont.Weight.Bold)
                p.setFont(f)
                p.setPen(white)
                p.drawText(glyph_rect.adjusted(0, -1, 0, 0), Qt.AlignmentFlag.AlignCenter, "{ }")
            else:
                pen = QPen(white, 1.45, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
                p.setPen(pen)
                lx = x0 + 5.2
                p.drawLine(QPointF(lx, y0 + 13.0), QPointF(x0 + w - 5.2, y0 + 13.0))
                p.drawLine(QPointF(lx, y0 + 16.6), QPointF(x0 + w - 5.2, y0 + 16.6))
                p.drawLine(QPointF(lx, y0 + 20.2), QPointF(x0 + w - 8.8, y0 + 20.2))


class _FileMetaSubtitle(QWidget):
    """独立绘制的副标题行（如 DOCX · 42 KB / 正在读取…），柔和低饱和度不干扰文件名。"""

    def __init__(self, text: str, *, pending: bool = False, parent=None):
        super().__init__(parent)
        self._text = text
        self._pending = pending
        self.setFixedHeight(typography.ui_px(14))
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def sizeHint(self) -> QSize:
        font = self._meta_font()
        width = int(QFontMetricsF(font).horizontalAdvance(self._text)) + typography.ui_px(4)
        return QSize(max(typography.ui_px(24), min(typography.ui_px(FILE_CARD_MAX_NAME_W), width)), typography.ui_px(14))

    @staticmethod
    def _meta_font() -> QFont:
        font = typography.control_font(11)
        font.setWeight(QFont.Weight.Normal)
        return font

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
            font = self._meta_font()
            p.setFont(font)
            color = theme.token_color("accent" if self._pending else "faint")
            p.setPen(color)
            typography.draw_text_centred(
                p, QRectF(0.0, 0.0, float(self.width()), float(self.height())),
                self._text,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            )


class _FileRemoveButton(HoverTrackMixin, QWidget):
    """精致的 20 × 20 圆形移除按钮：常态低存在感，悬停浮出轻柔红晕与矢量细叉。"""

    clicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._hovered = False
        self.setFixedSize(20, 20)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setToolTip("移除")

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            if self._hovered:
                bg = theme.token_color("danger_ink")
                bg.setAlpha(38 if theme.is_dark() else 28)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(bg)
                p.drawEllipse(QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0))
                fg = theme.token_color("danger_ink")
            else:
                fg = theme.token_color("faint")
            pen = QPen(fg, 1.45, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            cx, cy = self.width() / 2.0, self.height() / 2.0
            d = 3.4
            p.drawLine(QPointF(cx - d, cy - d), QPointF(cx + d, cy + d))
            p.drawLine(QPointF(cx + d, cy - d), QPointF(cx - d, cy + d))


def _open_safe_attachment(widget, path: Path) -> None:
    from codepulse.permission.rule import is_safe_local_open_target

    parent = widget
    while parent is not None:
        workspace = getattr(parent, "file_workspace", None)
        if workspace is not None:
            workspace.open_url(str(path))
            return
        parent = parent.parentWidget()
    if not is_safe_local_open_target(path):
        return
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


class FileAttachmentCard(HoverTrackMixin, QWidget):
    """输入框与已发送消息共用的精雕文档附件卡片（44px 高）：类型徽章 + 清晰双行信息。"""

    remove_requested = Signal()

    def __init__(self, path: Path, *, pending: bool = False, removable: bool = True,
                 fixed_width: int | None = None, parent=None):
        super().__init__(parent)
        self._path = Path(path)
        self._pending = pending
        self._removable = removable
        self._fixed_width = fixed_width
        self._hovered = False
        self.setObjectName("fileAttachmentChip")
        self.setProperty("lightIsland", False)
        self.setFixedHeight(typography.ui_px(FILE_CARD_HEIGHT))
        if fixed_width is not None:
            self.setFixedWidth(fixed_width)
            self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        else:
            self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        if not removable:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(str(self._path))

        tag, kind, accent_dark, accent_light = _file_kind_meta(self._path)
        size_text = _human_file_size(self._path)
        meta_text = f"{tag} · 读取中…" if pending else (f"{tag} · {size_text}" if size_text else tag)

        row = QHBoxLayout(self)
        right_margin = typography.ui_px(6 if removable else 11)
        row.setContentsMargins(typography.ui_px(8), typography.ui_px(4), right_margin, typography.ui_px(4))
        row.setSpacing(typography.ui_px(8))

        self.badge = _FileTypeBadge(kind, accent_dark, accent_light, pending=pending, parent=self)
        row.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignVCenter)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(typography.ui_px(1))

        name_font = typography.control_font(12)
        name_font.setWeight(QFont.Weight.Medium)
        fm = QFontMetricsF(name_font)
        if fixed_width is not None:
            chrome_w = (typography.ui_px(8) + self.badge.width() + typography.ui_px(8)
                        + right_margin + (typography.ui_px(28) if removable else 0))
            max_name_w = max(typography.ui_px(72), fixed_width - chrome_w)
        else:
            max_name_w = typography.ui_px(FILE_CARD_MAX_NAME_W)
        elided = fm.elidedText(self._path.name, Qt.TextElideMode.ElideMiddle, max_name_w)

        self.name_label = QLabel(elided, self)
        self.name_label.setObjectName("fileAttachmentName")
        self.name_label.setFont(name_font)
        self.name_label.setFixedHeight(typography.ui_px(18))
        self.name_label.setContentsMargins(0, 0, 0, 0)
        self.name_label.setToolTip(str(self._path))
        self.refresh_theme()
        text_col.addWidget(self.name_label)

        self.meta_label = _FileMetaSubtitle(meta_text, pending=pending, parent=self)
        text_col.addWidget(self.meta_label)
        row.addLayout(text_col, 1)
        mark_hover_passthrough(self.badge, self.name_label, self.meta_label)

        self.remove_button = None
        if removable:
            self.remove_button = _FileRemoveButton(self)
            self.remove_button.clicked.connect(self.remove_requested.emit)
            row.addWidget(self.remove_button, 0, Qt.AlignmentFlag.AlignVCenter)

    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        width = self._fixed_width if self._fixed_width is not None else hint.width()
        return QSize(width, typography.ui_px(FILE_CARD_HEIGHT))

    def refresh_theme(self) -> None:
        name_px = typography.ui_px(12)
        name_font = typography.control_font(12)
        name_font.setWeight(QFont.Weight.Medium)
        self.name_label.setFont(name_font)
        theme.style_widget(
            self.name_label,
            'QLabel { color: @ink; background: transparent; border: none; padding: 0; margin: 0;'
            f' font-family: {UI_FONT_STACK_CSS}; font-size: {name_px}px; font-weight: 500; }}',
        )
        self.update()
        if hasattr(self, "meta_label"):
            self.meta_label.update()
        if hasattr(self, "badge"):
            self.badge.update()
        if getattr(self, "remove_button", None) is not None:
            self.remove_button.update()

    def mouseReleaseEvent(self, event):
        if (not self._removable
                and event.button() == Qt.MouseButton.LeftButton
                and self.rect().contains(event.position().toPoint())
                and self._path.exists()):
            _open_safe_attachment(self, self._path)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        dark = theme.is_dark()
        if dark:
            fill = QColor(0x2B, 0x2B, 0x31) if self._hovered else QColor(0x23, 0x23, 0x28)
            border = QColor(255, 255, 255, 38 if self._hovered else 22)
        else:
            fill = QColor(0xEF, 0xEF, 0xEF) if self._hovered else QColor(0xF7, 0xF7, 0xF7)
            border = QColor(0xD8, 0xD8, 0xDC) if self._hovered else QColor(0xE6, 0xE6, 0xE6)

        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
            card = QPainterPath()
            card.addRoundedRect(rect, FILE_CARD_RADIUS, FILE_CARD_RADIUS)
            p.fillPath(card, fill)
            p.setPen(QPen(border, 1.0))
            p.drawPath(card)


SENT_CHIP_HEIGHT = 28
SENT_CHIP_RADIUS = 8.0
SENT_CHIP_MAX_NAME_W = 168

# 迷你双色线性图标的克制色板：(浅色主题描边, 深色主题描边)
_MINI_ICON_ACCENTS: dict[str, tuple[str, str]] = {
    "word": ("#2563eb", "#60a5fa"),
    "pdf": ("#dc2626", "#f87171"),
    "sheet": ("#15803d", "#4ade80"),
    "slide": ("#ea580c", "#fb923c"),
    "code": ("#4f46e5", "#818cf8"),
    "data": ("#7c3aed", "#a78bfa"),
    "archive": ("#b45309", "#fbbf24"),
    "text": ("#64748b", "#94a3b8"),
}


class _MiniFileBadge(QWidget):
    """Cursor / Linear 风格 14 × 16 极简双色矢量文档图标：干净折角 + 清晰几何符号，无糊字。"""

    def __init__(self, kind: str, grad_top: str, grad_bottom: str, parent=None):
        super().__init__(parent)
        self._kind = kind
        self._light_accent, self._dark_accent = _MINI_ICON_ACCENTS.get(kind, ("#64748b", "#94a3b8"))
        self.setFixedSize(16, 18)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def paintEvent(self, event):
        accent = QColor(self._dark_accent if theme.is_dark() else self._light_accent)
        tint = QColor(accent)
        tint.setAlpha(38 if theme.is_dark() else 28)

        # 13 × 15.5 折角纸张居中于 16 × 18
        x0, y0 = 1.5, 1.25
        w, h = 13.0, 15.5
        r = 2.4
        fold = 4.2

        body = QPainterPath()
        body.moveTo(x0 + r, y0)
        body.lineTo(x0 + w - fold, y0)
        body.lineTo(x0 + w, y0 + fold)
        body.lineTo(x0 + w, y0 + h - r)
        body.quadTo(x0 + w, y0 + h, x0 + w - r, y0 + h)
        body.lineTo(x0 + r, y0 + h)
        body.quadTo(x0, y0 + h, x0, y0 + h - r)
        body.lineTo(x0, y0 + r)
        body.quadTo(x0, y0, x0 + r, y0)
        body.closeSubpath()

        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.fillPath(body, tint)

            stroke = QPen(accent, 1.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            p.setPen(stroke)
            p.drawPath(body)

            # 右上角折痕
            p.drawPolyline([
                QPointF(x0 + w - fold, y0 + 0.3),
                QPointF(x0 + w - fold, y0 + fold - 0.3),
                QPointF(x0 + w - 0.3, y0 + fold - 0.3),
            ])

            # 内部极简几何识别符（纯矢量，任意缩放均清晰）
            inner = QPen(accent, 1.15, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            p.setPen(inner)
            cx = x0 + w * 0.5
            if self._kind == "code":
                cy = y0 + 10.2
                p.drawPolyline([QPointF(cx - 1.6, cy - 2.0), QPointF(cx - 3.4, cy), QPointF(cx - 1.6, cy + 2.0)])
                p.drawPolyline([QPointF(cx + 1.6, cy - 2.0), QPointF(cx + 3.4, cy), QPointF(cx + 1.6, cy + 2.0)])
            elif self._kind == "sheet":
                gx, gy, gw, gh = x0 + 3.0, y0 + 7.6, 7.0, 5.2
                p.drawRoundedRect(QRectF(gx, gy, gw, gh), 0.8, 0.8)
                p.drawLine(QPointF(gx, gy + gh * 0.5), QPointF(gx + gw, gy + gh * 0.5))
                p.drawLine(QPointF(gx + gw * 0.5, gy), QPointF(gx + gw * 0.5, gy + gh))
            elif self._kind == "pdf":
                # PDF 标志性底色横条 + 细线，干净利落绝不糊字
                bar_color = QColor(accent)
                bar_color.setAlpha(210)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(bar_color)
                p.drawRoundedRect(QRectF(x0 + 2.6, y0 + 8.6, w - 5.2, 3.2), 1.0, 1.0)
            elif self._kind == "slide":
                p.drawRoundedRect(QRectF(x0 + 3.0, y0 + 7.8, 7.0, 4.6), 0.9, 0.9)
            elif self._kind == "archive":
                p.drawLine(QPointF(cx, y0 + 6.8), QPointF(cx, y0 + 12.6))
                p.drawLine(QPointF(cx - 1.6, y0 + 8.4), QPointF(cx + 1.6, y0 + 8.4))
                p.drawLine(QPointF(cx - 1.6, y0 + 10.6), QPointF(cx + 1.6, y0 + 10.6))
            elif self._kind == "data":
                p.drawLine(QPointF(x0 + 3.2, y0 + 8.4), QPointF(x0 + w - 3.2, y0 + 8.4))
                p.drawLine(QPointF(x0 + 4.4, y0 + 11.2), QPointF(x0 + w - 4.4, y0 + 11.2))
            else:
                # word / text：干净双行文档线
                p.drawLine(QPointF(x0 + 3.0, y0 + 8.4), QPointF(x0 + w - 3.0, y0 + 8.4))
                p.drawLine(QPointF(x0 + 3.0, y0 + 11.4), QPointF(x0 + w - 5.2, y0 + 11.4))


class SentFileChip(HoverTrackMixin, QWidget):
    """Cursor / Codex 风格单行紧凑文件标签（28px 高），嵌于用户气泡顶部流式排列。"""

    def __init__(self, path: Path, parent=None):
        super().__init__(parent)
        self._path = Path(path)
        self._hovered = False
        self.remove_button = None
        self.setObjectName("sentFileChip")
        self.setFixedHeight(SENT_CHIP_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        tag, kind, grad_top, grad_bottom = _file_kind_meta(self._path)
        size_text = _human_file_size(self._path)
        detail = f"{tag} · {size_text}" if size_text else tag
        tip = f"{self._path.name} ({detail})\n{self._path}"
        self.setToolTip(tip)

        row = QHBoxLayout(self)
        row.setContentsMargins(7, 0, 10, 0)
        row.setSpacing(6)

        self.badge = _MiniFileBadge(kind, grad_top, grad_bottom, parent=self)
        row.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignVCenter)

        name_font = typography.control_font(13)
        name_font.setWeight(QFont.Weight.Normal)
        fm = QFontMetricsF(name_font)
        elided = fm.elidedText(self._path.name, Qt.TextElideMode.ElideMiddle, typography.ui_px(SENT_CHIP_MAX_NAME_W))

        self.name_label = QLabel(elided, self)
        self.name_label.setObjectName("sentFileChipName")
        self.name_label.setFont(name_font)
        self.name_label.setFixedHeight(typography.ui_px(20))
        self.name_label.setContentsMargins(0, 0, 0, 0)
        self.name_label.setToolTip(tip)
        self.refresh_theme()
        row.addWidget(self.name_label, 0, Qt.AlignmentFlag.AlignVCenter)
        mark_hover_passthrough(self.badge, self.name_label)

    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        return QSize(hint.width(), typography.ui_px(SENT_CHIP_HEIGHT))

    def refresh_theme(self) -> None:
        family_css = typography.font_css(typography.UI_FONT_STACK)
        chip_px = typography.ui_px(13)
        name_font = typography.control_font(13)
        name_font.setWeight(QFont.Weight.Normal)
        self.name_label.setFont(name_font)
        theme.style_widget(
            self.name_label,
            f'QLabel {{ color: @ink; background: transparent; border: none; padding: 0; margin: 0;'
            f' font-family: {family_css}; font-size: {chip_px}px; font-weight: 400; }}',
        )
        self.update()
        if hasattr(self, "badge"):
            self.badge.update()

    def mouseReleaseEvent(self, event):
        if (event.button() == Qt.MouseButton.LeftButton
                and self.rect().contains(event.position().toPoint())
                and self._path.exists()):
            _open_safe_attachment(self, self._path)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        dark = theme.is_dark()
        if dark:
            fill = QColor(255, 255, 255, 28 if self._hovered else 16)
            border = QColor(255, 255, 255, 36 if self._hovered else 18)
        else:
            # 浅色气泡底 #f0f0f0 上用克制同色系浅灰底，避免“白框套灰框”的割裂与噪点
            fill = QColor(0, 0, 0, 22 if self._hovered else 12)
            border = QColor(0, 0, 0, 24 if self._hovered else 10)

        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
            chip = QPainterPath()
            chip.addRoundedRect(rect, SENT_CHIP_RADIUS, SENT_CHIP_RADIUS)
            p.fillPath(chip, fill)
            p.setPen(QPen(border, 1.0))
            p.drawPath(chip)
