"""流式输出中的「已查看 N 张图像」折叠条。

逆向自 WorkBuddy 5.11.3 renderer 的 toolImagePreview 方案
（``transformToolImagePreviewUnits`` → ``tool-image-preview`` 块 →
``ToolImageGallery`` 组件），对齐后的口径：

- **触发时机**：图片查看类工具的 END 事件到达即采集，流式过程中即时出现，
  不等回合结束；失败 / 取消的看图调用不进折叠条（对应 WorkBuddy 里
  ``view-image`` + ``failed/cancelled/skipped`` 的排除规则）。
- **来源判定**：结果自带 ``ImageBlock``（base64 data URL）优先（对应
  ``collectStructuredImages``）；否则回退参数里的本地图片路径（对应
  ``viewImagePath`` 的 args 兜底），扩展名白名单与 WorkBuddy 的
  ``resolveObservedImageSource`` 一致（png/jpeg/webp/gif/bmp）。
- **合并**：同一条助手消息（同一 ActivityPanel）内所有看图调用合并为一个
  折叠条，计数为来源总数（对应 WorkBuddy 把连续工具单元并进同一个
  ``tool-image-preview`` 块）。
- **展示**：流式进行中默认展开缩略图网格；回合结束自动折叠成标题行
  （对应 ``useState(!isFinished)`` + ``isFinished`` 翻转时重挂载）；
  用户手动切换过就以用户为准。点击缩略图进灯箱看大图
  （对应 ``tool.image.preview`` 渲染事件打开的查看器）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QSize, QRectF, QSignalBlocker, Qt, QThreadPool, Signal
from PySide6.QtGui import QColor, QFont, QImage, QImageReader, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QGridLayout, QPushButton, QVBoxLayout, QWidget

from codepulse.desktop.chat.desktop_attachments import (
    IMAGE_SUFFIXES, image_pixmap, preview_image, read_image as read_image_file,
)
from codepulse.desktop.chat.desktop_chat import ActivityDisclosure
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_typography import text_font, ui_px
from codepulse.desktop.workspace.desktop_workspace_data import WorkspaceJob
from codepulse.toolnames import canonical_tool_name

# WorkBuddy 的 F1={viewimage} / I1={read,readfile} / 浏览器截图集合在本项目
# 的对应物：结果里带真实画面的看图工具 + 截屏留档的工具。
VIEW_TOOLS = frozenset({'read_image', 'read_document_image', 'review_ui', 'terminal_screenshot'})

# 参数里可能装图片路径的键（对应 viewImagePath 的键序，本项目统一用 path）。
PATH_KEYS = ('path', 'image_path', 'imagePath', 'file_path', 'file')

MAX_SOURCES = 12  # 单回合折叠条的来源上限，防历史回放时无限膨胀
# 路径来源解码的像素上限（与 desktop_attachments 的附件上限同数量级）：
# 超限时按比例降采样解码，避免 4K 截图在缩略图上原尺寸占 100 MB 内存。
MAX_DECODE_PIXELS = 40_000_000


@dataclass
class ImageViewSource:
    """一张已查看的图片：base64 优先，本地路径兜底（历史回放只有路径）。"""

    label: str
    path: str | None = None
    image: object | None = None  # ImageBlock
    _pixmap: QPixmap | bool | None = field(default=None, repr=False)

    def pixmap(self):
        """返回已就绪的画面；解不出/还没解完返回 None（缩略图画占位）。

        base64 来源就地解码一次；路径来源由折叠条在工作线程解码
        （见 ImagePreviewStrip._ensure_decoded），这里只做缓存持有者，
        不再在首次绘制时同步读盘卡 UI。
        """
        if self._pixmap is None and self.image is not None:
            pixmap = image_pixmap(self.image)
            self._pixmap = pixmap if not pixmap.isNull() else False
        return self._pixmap or None

    def block(self):
        """灯箱用的 ImageBlock；路径来源在点击时才读盘。"""
        if self.image is not None:
            return self.image
        if self.path:
            try:
                return read_image_file(Path(self.path))
            except (OSError, ValueError):
                return None
        return None


def decode_image(path: str) -> QImage | None:
    """工作线程入口：把本地图片读成 QImage；超过像素上限先降采样。

    返回 QImage（而非 QPixmap）：QPixmap 属于 GUI 线程的资源，转换留在
    GUI 线程做。解不出返回 None，由调用方按“无画面”处理。
    """
    reader = QImageReader(path)
    reader.setAutoTransform(True)
    size = reader.size()
    if size.isValid() and size.width() > 0 and size.height() > 0 \
            and size.width() * size.height() > MAX_DECODE_PIXELS:
        scale = (MAX_DECODE_PIXELS / (size.width() * size.height())) ** 0.5
        reader.setScaledSize(QSize(max(1, round(size.width() * scale)),
                                   max(1, round(size.height() * scale))))
    image = reader.read()
    return image if not image.isNull() else None


def _resolve_local_source(value):
    """路径转绝对路径并按扩展名过滤（对应 resolveObservedImageSource）。"""
    text = str(value).strip().strip('"\'')
    if not text or text.startswith(('data:', 'http://', 'https://', 'agent:', 'blob:')):
        return None
    try:
        path = Path(text).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
    except (OSError, ValueError):
        return None
    if path.suffix.lower() not in IMAGE_SUFFIXES:
        return None
    return str(path)


def view_tool_sources(event):
    """图片查看类工具的 END 事件 → 折叠条来源；其余返回空列表。

    对应 WorkBuddy 的 ``collectObservedImageSources``：结果自带画面的
    （result.image）优先；已知看图工具没有画面时回退参数路径。`mcp__*`
    工具仅在返回了真实 ``result.image`` 时纳入折叠条。失败的调用不算"已查看"。
    """
    canonical = canonical_tool_name(event.name)
    is_mcp = canonical.startswith('mcp__')
    if canonical not in VIEW_TOOLS and not is_mcp:
        return []
    if event.phase.value != 'end':
        return []
    result = event.result
    if result is None or result.is_error:
        return []
    sources = []
    if result.image is not None:
        label = getattr(result.image, 'name', '') or '图片'
        sources.append(ImageViewSource(label=label, image=result.image))
    if not sources and not is_mcp:
        for key in PATH_KEYS:
            value = event.arguments.get(key)
            if isinstance(value, str) and value.strip():
                path = _resolve_local_source(value)
                if path:
                    sources.append(ImageViewSource(label=Path(path).name, path=path))
                    break
    return sources


class ImageThumb(QPushButton):
    """缩略图；点击进灯箱。超过内联上限的最后一枚画「查看全部」浮层。"""

    THUMB = 64
    RADIUS = 10.0

    def __init__(self, source, parent=None):
        super().__init__(parent)
        self.source = source
        self.more_count = 0
        # 缩放缓存：{目标像素: 已缩放的 QPixmap}。paintEvent 每帧都进，原图
        # （可能是 4K 截图）不缓存就会每次重绘都做一次 SmoothTransformation
        # 全幅重采样。来源内容不可变（解码一次后固定），按尺寸键即安全。
        self._scaled: dict[int, QPixmap] = {}
        self.setFixedSize(ui_px(self.THUMB), ui_px(self.THUMB))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(f'查看图片 {source.label}')
        self.setToolTip(source.label)
        self.clicked.connect(self._open)

    def _open(self):
        if self.more_count:
            # 对应 WorkBuddy 的 mediaGeneration.viewAll 覆层：点击展开全部，
            # 不进灯箱（覆层文字只留「查看全部」）。
            self._show_all_request()
            return
        block = self.source.block()
        if block is not None:
            preview_image(block, self.window())

    _show_all_request = None  # 由宿主折叠条注入回调

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            frame = QPainterPath()
            radius = ui_px(self.RADIUS)
            frame.addRoundedRect(QRectF(self.rect()), radius, radius)
            painter.setClipPath(frame)
            painter.fillRect(self.rect(), theme.token_color('shell_bg'))
            side = ui_px(self.THUMB) - 2
            pixmap = self.source.pixmap()
            if pixmap is not None:
                dpr = self.devicePixelRatioF()
                target_px = max(1, round(side * dpr))
                scaled = self._scaled.get(target_px)
                if scaled is None:
                    scaled = pixmap.scaled(target_px, target_px, Qt.AspectRatioMode.KeepAspectRatio,
                                           Qt.TransformationMode.SmoothTransformation)
                    scaled.setDevicePixelRatio(dpr)
                    self._scaled[target_px] = scaled
                width = scaled.width() / dpr
                height = scaled.height() / dpr
                painter.drawPixmap(QRectF((self.width() - width) / 2, (self.height() - height) / 2, width, height),
                                   scaled, QRectF(scaled.rect()))
            else:
                painter.setPen(QPen(theme.token_color('muted'), 1.1))
                painter.setFont(text_font(typography.BODY_SIZE))
                typography.draw_text_centred(painter, self.rect(), '文件不存在', Qt.AlignmentFlag.AlignCenter)
            if self.more_count:
                painter.fillRect(self.rect(), QColor(0, 0, 0, 145))
                painter.setClipping(False)
                painter.setPen(QPen(QColor(255, 255, 255)))
                # 只画「查看全部」四个字：数字（+N）去掉，文字独占整块居中。
                label_font = text_font(12)
                label_font.setWeight(QFont.Weight.Medium)
                painter.setFont(label_font)
                typography.draw_text_centred(painter, self.rect(), '查看全部', Qt.AlignmentFlag.AlignCenter)


class ImagePreviewStrip(QWidget):
    """「已查看 N 张图像」折叠条：标题行 + 缩略图网格。

    流式中默认展开，回合结束自动折叠；用户点过标题就以用户的选择为准。
    """

    changed = Signal()

    MAX_INLINE = 4

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 2, 0, 4)
        layout.setSpacing(6)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.toggle = ActivityDisclosure(self)
        self.toggle.leading_symbol = 'image'
        self.toggle.setProperty('persistentDisclosure', True)
        self.toggle.label_font = text_font(13)
        self.toggle.label_font.setWeight(QFont.Weight.Normal)
        self.toggle.setFont(self.toggle.label_font)
        self.toggle.setChecked(True)
        self.toggle.toggled.connect(self._user_toggle)
        layout.addWidget(self.toggle)
        self.grid = QWidget(self)
        self.row = QGridLayout(self.grid)
        self.row.setContentsMargins(ui_px(26), 0, 0, 0)
        self.row.setHorizontalSpacing(ui_px(8))
        self.row.setVerticalSpacing(ui_px(8))
        self.row.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        layout.addWidget(self.grid)
        self.sources: list[ImageViewSource] = []
        self._thumbs: list[ImageThumb] = []
        self._cols = 0
        self.user_toggled = False
        self._expanded = False
        self._show_all = False
        self._decodes: dict[int, WorkspaceJob] = {}  # id(source) → 在跑的解码任务
        self.setVisible(False)

    # ── 状态 ──

    def _user_toggle(self, checked):
        from codepulse.desktop.theme import desktop_ui as ui
        with ui.disclosure_batch(self, anchor=self.toggle, expanding=bool(checked)):
            self.user_toggled = True
            self._expanded = checked
            self.grid.setVisible(checked)
            self._sync_thumbs()
            self.changed.emit()

    def set_expanded(self, expanded, *, from_user=False):
        """展开/收起；流式采集用（不记作用户选择）。"""
        if from_user:
            self.user_toggled = True
        expanded = bool(expanded)
        should_batch = self.isVisible() and expanded != self._expanded
        from contextlib import nullcontext
        from codepulse.desktop.theme import desktop_ui as ui
        ctx = ui.disclosure_batch(self, anchor=self.toggle, expanding=expanded) if should_batch else nullcontext()
        with ctx:
            if not expanded:
                self._show_all = False
            self._expanded = expanded
            # 程序化切换不得触发 toggled → _user_toggle，否则会被误记成用户选择。
            with QSignalBlocker(self.toggle):
                self.toggle.setChecked(expanded)
            self.grid.setVisible(expanded)
            self._sync_thumbs()

    def set_streaming(self, active):
        """回合收尾（active=False）自动折叠，除非用户手动切换过。"""
        if not active and not self.user_toggled:
            self.set_expanded(False)

    # ── 内容 ──

    def add_source(self, source):
        self.sources.append(source)
        self.toggle.setText(f'已查看 {len(self.sources)} 张图像')
        self.toggle.setAccessibleName(self.toggle.text())
        self.setVisible(True)
        self._ensure_decoded(source)
        if not self.user_toggled:
            # 流式中保持展开；历史回放等 running=False 的场景同走这里，
            # 由 ActivityPanel.finish() 统一收起。
            self.set_expanded(True)
        self._sync_thumbs()

    def _visible_sources(self) -> tuple[list[ImageViewSource], int]:
        if not self._show_all and len(self.sources) > self.MAX_INLINE:
            return self.sources[:self.MAX_INLINE], len(self.sources) - self.MAX_INLINE
        return self.sources, 0

    def _column_count(self) -> int:
        avail = self.grid.width() if self.grid.width() > 0 else self.width()
        if avail <= 0:
            return self.MAX_INLINE
        left = ui_px(26)
        thumb = ui_px(ImageThumb.THUMB)
        gap = ui_px(8)
        usable = max(thumb, avail - left)
        return max(1, (usable + gap) // (thumb + gap))

    def _sync_thumbs(self):
        """把缩略图网格同步到当前来源序列，尽量只动尾部并在超宽时自动换行。

        复用公共前缀以保留每枚缩略图已解码的缩放缓存；列数随可用宽度变化时
        重新排布行列位置，避免展开全部时单行溢出阅读栏宽度。
        """
        shown, more = self._visible_sources()
        cols = self._column_count()
        self.row.setContentsMargins(ui_px(26), 0, 0, 0)
        self.row.setHorizontalSpacing(ui_px(8))
        self.row.setVerticalSpacing(ui_px(8))
        common = 0
        for thumb, source in zip(self._thumbs, shown):
            if thumb.source is not source:
                break
            common += 1
        relayout = cols != self._cols or common != len(self._thumbs) or len(shown) != len(self._thumbs)
        for index in range(len(self._thumbs) - 1, common - 1, -1):
            widget = self._thumbs.pop(index)
            self.row.removeWidget(widget)
            widget.deleteLater()
        for source in shown[common:]:
            self._thumbs.append(ImageThumb(source, self.grid))
        if relayout:
            for thumb in self._thumbs:
                self.row.removeWidget(thumb)
            for index, thumb in enumerate(self._thumbs):
                self.row.addWidget(thumb, index // cols, index % cols)
            self._cols = cols
        for index, thumb in enumerate(self._thumbs):
            overlay = more and index == len(shown) - 1
            want = more if overlay else 0
            if thumb.more_count != want:
                thumb.more_count = want
                thumb._show_all_request = self._show_everything if overlay else None
                thumb.update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._expanded and self._thumbs and self._column_count() != self._cols:
            self._sync_thumbs()

    def _ensure_decoded(self, source):
        """路径来源交给工作线程解码；base64 来源与已就绪的跳过。"""
        if source.image is not None or not source.path or source._pixmap is not None:
            return
        ticket = id(source)
        if ticket in self._decodes:
            return
        path = source.path
        job = WorkspaceJob('image_decode', ticket, lambda cancelled: decode_image(path))
        job.signals.completed.connect(self._decode_finished, Qt.ConnectionType.QueuedConnection)
        self._decodes[ticket] = job
        QThreadPool.globalInstance().start(job)

    def _decode_finished(self, payload):
        _kind, ticket, image, error = payload
        if self._decodes.pop(ticket, None) is None:
            return
        source = next((s for s in self.sources if id(s) == ticket), None)
        if source is None:
            return
        if error or image is None or image.isNull():
            source._pixmap = False
        else:
            source._pixmap = QPixmap.fromImage(image)
        for i in range(self.row.count()):
            widget = self.row.itemAt(i).widget()
            if isinstance(widget, ImageThumb) and widget.source is source:
                widget.update()

    def _show_everything(self):
        """对应 WorkBuddy 的 mediaGeneration.viewAll：展示全部来源。"""
        self._show_all = True
        self._sync_thumbs()
        self.changed.emit()
