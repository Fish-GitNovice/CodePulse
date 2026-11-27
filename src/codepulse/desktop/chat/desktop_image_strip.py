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

from PySide6.QtCore import QRectF, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor, QFont, QImageReader, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QHBoxLayout, QPushButton, QVBoxLayout, QWidget

from codepulse.desktop.chat.desktop_attachments import (
    IMAGE_SUFFIXES, image_pixmap, preview_image, read_image as read_image_file,
)
from codepulse.desktop.chat.desktop_chat import ActivityDisclosure
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_typography import text_font, ui_px
from codepulse.toolnames import canonical_tool_name

# WorkBuddy 的 F1={viewimage} / I1={read,readfile} / 浏览器截图集合在本项目
# 的对应物：结果里带真实画面的看图工具 + 截屏留档的工具。
VIEW_TOOLS = frozenset({'read_image', 'read_document_image', 'review_ui', 'terminal_screenshot'})

# 参数里可能装图片路径的键（对应 viewImagePath 的键序，本项目统一用 path）。
PATH_KEYS = ('path', 'image_path', 'imagePath', 'file_path', 'file')

MAX_SOURCES = 12  # 单回合折叠条的来源上限，防历史回放时无限膨胀


@dataclass
class ImageViewSource:
    """一张已查看的图片：base64 优先，本地路径兜底（历史回放只有路径）。"""

    label: str
    path: str | None = None
    image: object | None = None  # ImageBlock
    _pixmap: QPixmap | bool | None = field(default=None, repr=False)

    def pixmap(self):
        """解码一次并缓存；解不出画面返回 None（缩略图画占位）。"""
        if self._pixmap is None:
            if self.image is not None:
                pixmap = image_pixmap(self.image)
            elif self.path:
                reader = QImageReader(self.path)
                reader.setAutoTransform(True)
                pixmap = QPixmap.fromImageReader(reader)
            else:
                pixmap = QPixmap()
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
    （result.image）优先；没有画面时回退参数路径。失败的看图调用不算
    "已查看"。
    """
    if canonical_tool_name(event.name) not in VIEW_TOOLS:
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
    if not sources:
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
            frame.addRoundedRect(QRectF(self.rect()), self.RADIUS, self.RADIUS)
            painter.setClipPath(frame)
            painter.fillRect(self.rect(), theme.token_color('shell_bg'))
            side = ui_px(self.THUMB) - 2
            pixmap = self.source.pixmap()
            if pixmap is not None:
                dpr = self.devicePixelRatioF()
                target_px = max(1, round(side * dpr))
                scaled = pixmap.scaled(target_px, target_px, Qt.AspectRatioMode.KeepAspectRatio,
                                       Qt.TransformationMode.SmoothTransformation)
                scaled.setDevicePixelRatio(dpr)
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
        self.row = QHBoxLayout(self.grid)
        self.row.setContentsMargins(26, 0, 0, 0)
        self.row.setSpacing(ui_px(8))
        layout.addWidget(self.grid)
        self.sources: list[ImageViewSource] = []
        self.user_toggled = False
        self._expanded = False
        self._show_all = False
        self.setVisible(False)

    # ── 状态 ──

    def _user_toggle(self, checked):
        self.user_toggled = True
        self._expanded = checked
        self.grid.setVisible(checked)
        self._rebuild()
        self.changed.emit()

    def set_expanded(self, expanded, *, from_user=False):
        """展开/收起；流式采集用（不记作用户选择）。"""
        if from_user:
            self.user_toggled = True
        expanded = bool(expanded)
        if not expanded:
            self._show_all = False
        self._expanded = expanded
        # 程序化切换不得触发 toggled → _user_toggle，否则会被误记成用户选择。
        with QSignalBlocker(self.toggle):
            self.toggle.setChecked(expanded)
        self.grid.setVisible(expanded)
        self._rebuild()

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
        if not self.user_toggled:
            # 流式中保持展开；历史回放等 running=False 的场景同走这里，
            # 由 ActivityPanel.finish() 统一收起。
            self.set_expanded(True)
        self._rebuild()

    def _rebuild(self):
        while self.row.count():
            item = self.row.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        shown = self.sources
        more = 0
        if not self._show_all and len(self.sources) > self.MAX_INLINE:
            shown = self.sources[:self.MAX_INLINE]
            more = len(self.sources) - self.MAX_INLINE
        for index, source in enumerate(shown):
            thumb = ImageThumb(source, self.grid)
            if more and index == len(shown) - 1:
                thumb.more_count = more
                thumb._show_all_request = self._show_everything
            self.row.addWidget(thumb)
        self.row.addStretch()

    def _show_everything(self):
        """对应 WorkBuddy 的 mediaGeneration.viewAll：展示全部来源。"""
        self._show_all = True
        self._rebuild()
        self.changed.emit()
