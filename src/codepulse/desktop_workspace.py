"""Embedded file explorer, previews and session changes beside the conversation."""
from __future__ import annotations

from pathlib import Path
from contextlib import nullcontext
from functools import lru_cache
import hashlib
import json
import shutil

from PySide6.QtCore import QByteArray, QDir, QEvent, QRectF, QSize, Qt, QThreadPool, QTimer, Slot
from PySide6.QtGui import QColor, QIcon, QKeySequence, QPainter, QPixmap, QShortcut, QSyntaxHighlighter, QTextCharFormat
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QFileDialog, QFileSystemModel, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QPlainTextEdit, QPushButton, QScrollArea,
    QSizePolicy, QSplitter, QStackedWidget, QTabBar, QTextBrowser, QTreeView, QVBoxLayout, QWidget,
)

from . import desktop_theme as theme
from . import desktop_typography as typography
from .desktop_typography import text_font
from .desktop_diff import ADDED_COLOR, REMOVED_COLOR, DiffStatsLabel
from .desktop_wallpaper import bounded_number
from .desktop_file_icons import FILE_ICONS
from .desktop_workspace_widgets import CodeFind, WorkbenchChangeDelegate, WorkbenchHome, WorkspaceCode
from .desktop_workspace_git import working_tree_changes
from .desktop_workspace_data import (
    IMAGE_SUFFIXES, WorkspaceJob, file_stamp, read_preview, search_files, session_changes,
)

WORKSPACE_MIN_WIDTH = 300
WORKSPACE_MAX_WIDTH = 720
WORKSPACE_MAX_RATIO = .5
CHAT_MIN_WIDTH = 450

ICONS = {
    "copy": '<rect x="8" y="8" width="13" height="13" rx="2"/><path d="M16 3H5a2 2 0 0 0-2 2v11"/>',
    "workspace": '<rect x="3" y="4" width="18" height="16" rx="3"/><path d="M15 4v16"/>',
    "tree": '<rect x="3" y="4" width="18" height="16" rx="3"/><path d="M9 4v16"/>',
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "minus": '<path d="M5 12h14"/>',
    "close": '<path d="M6 6l12 12M18 6 6 18"/>',
    "fit": '<path d="M8 3H4v4m12-4h4v4M4 17v4h4m12-4v4h-4"/>',
    "save": '<path d="M12 3v12m-5-5 5 5 5-5M4 18v3h16v-3"/>',
    "refresh": '<path d="M20.5 10a8.5 8.5 0 1 0-2.5 8M20.5 4.5V10H15"/>',
    "changes": '<path d="M6 4v11a4 4 0 0 0 4 4h8M6 9h6a4 4 0 0 1 4 4v6"/><circle cx="6" cy="4" r="2"/><circle cx="18" cy="19" r="2"/>',
    "search": '<circle cx="10" cy="10" r="6"/><path d="m15 15 5 5"/>',
    "list": '<path d="M9 6h12M9 12h12M9 18h12M3 6h1M3 12h1M3 18h1"/>',
    **FILE_ICONS,
}


def icon(kind, color, dpr=1.0, size=18):
    """按目标逻辑尺寸直接渲染，而不是先画 18px 再让 QIcon 缩放。

    侧栏空间行用的是 16px，缩放下采样会把细线条糊成灰边；默认值仍是 18，
    老调用点不受影响。
    """
    return _render_icon(ICONS[kind], color, float(dpr), size)


@lru_cache(maxsize=512)
def _render_icon(source, color, dpr, size):
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" '
           f'fill="none" color="{color}" stroke="{color}" stroke-width="1.6" stroke-linecap="round" '
           f'stroke-linejoin="round">{source}</svg>')
    pixmap = QPixmap(round(size * dpr), round(size * dpr))
    pixmap.setDevicePixelRatio(dpr)
    pixmap.fill(Qt.GlobalColor.transparent)
    with QPainter(pixmap) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        # Render in logical coordinates; the pixmap's DPR supplies the physical
        # scaling. An implicit viewport clips the right/bottom at 125% and up.
        QSvgRenderer(QByteArray(svg.encode())).render(painter, QRectF(0, 0, size, size))
    return QIcon(pixmap)


class WorkspaceEdge(QWidget):
    """One-pixel divider between the conversation column and the workbench.

    The outer splitter deliberately uses a zero-width handle so hidden panels
    collapse without a wallpaper strip. A zero-width handle cannot paint the
    separator itself, and the panel's own stylesheet border is covered by its
    child pages, so draw the line in a thin overlay above the panel content.
    """

    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setFixedWidth(1)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.fillRect(QRectF(0, 0, 1 / self.devicePixelRatioF(), self.height()),
                             theme.token_color("border"))


class ImageCanvas(QWidget):
    """Paint at the requested scale without allocating a scaled copy of a large image."""

    def __init__(self):
        super().__init__()
        self.image = None
        self.dark = True
        self.target = QRectF()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            if self.image is not None:
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
                painter.drawImage(self.target, self.image)


class DocumentPreview(QTextBrowser):
    """Static document rendering; embedded scripts and external resources stay inert."""

    def loadResource(self, resource_type, url):
        # The source itself is already read by the bounded workspace reader.
        # Do not fetch resources referenced by generated or imported documents.
        return None


class WorkspaceFileModel(QFileSystemModel):
    """Use the same small outline icons on every platform."""

    def __init__(self, parent):
        super().__init__(parent)
        self.dark = theme.is_dark()
        self.icons = {}

    def path_icon(self, path, directory=False, *, expanded=False):
        suffix = Path(path).suffix.lower()
        kind = ("folder_open" if expanded else "folder_closed") if directory else "image" if suffix in IMAGE_SUFFIXES else "code" if suffix in {
            ".py", ".js", ".ts", ".tsx", ".jsx", ".json", ".yaml", ".toml", ".html", ".css", ".ini"
        } else "file"
        color = theme.token("ink_soft")
        key = (kind, color, self.parent().devicePixelRatioF())
        if key not in self.icons:
            self.icons[key] = icon(kind, color, key[2], size=16)
        return self.icons[key]

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if index.isValid() and index.column() == 0 and role == Qt.ItemDataRole.DecorationRole:
            tree = getattr(self.parent(), 'tree', None)
            expanded = tree is not None and tree.isExpanded(index)
            return self.path_icon(self.filePath(index), self.isDir(index), expanded=expanded)
        return super().data(index, role)


class DiffHighlighter(QSyntaxHighlighter):
    dark = True

    def highlightBlock(self, text):
        color = (theme.token_color('muted') if text.startswith(('+++ ', '--- ')) else
                 theme.color(ADDED_COLOR) if text.startswith('+') else
                 theme.color(REMOVED_COLOR) if text.startswith('-') else
                 QColor('#a794e9' if self.dark else '#7055aa') if text.startswith('@@') else None)
        if color:
            fmt = QTextCharFormat()
            fmt.setForeground(color)
            self.setFormat(0, len(text), fmt)


class WorkspaceSplitter(QSplitter):
    """Right-hand width is remembered separately from temporary small-window clamps."""

    def __init__(self, host):
        super().__init__(Qt.Orientation.Horizontal)
        self.host = host
        self.preferred_width = bounded_number(host._settings.value("workspace/width", 0), 0, 0, 1600)
        self._adjusting = False
        self.setChildrenCollapsible(False)
        # Qt keeps an overlapping drag hit area for a zero-width handle, so
        # both surfaces can meet without exposing a strip of wallpaper.
        self.setHandleWidth(0)
        self.setOpaqueResize(True)
        self.splitterMoved.connect(self._moved)

    def createHandle(self):
        from PySide6.QtWidgets import QSplitterHandle
        handle = QSplitterHandle(self.orientation(), self)
        # Style only the handle. A stylesheet on the splitter repolishes the
        # entire conversation and every cached page when just this line changes.
        theme.style_widget(handle, 'QSplitterHandle { background:@border; } QSplitterHandle:hover { background:@focus; }')
        return handle

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.reflow()

    def reflow(self):
        if self.count() < 2 or self._adjusting:
            return
        if self.widget(1).isHidden():
            # 面板隐藏时也必须**同步**收拢。把收拢交给 QSplitter 的延迟重算，
            # 会留下一帧"面板已隐藏、会话列还没铺开"的中间态：那一帧里腾出来的
            # 竖条没人绘制，直接露出窗口背景（壁纸），看上去就是关闭面板时的闪烁。
            # 这里只改尺寸，不碰 maximumWidth / preferred_width——窗口变窄时的
            # 临时钳制不能覆盖用户记住的宽度。
            self._collapse()
            return
        self._adjusting = True
        try:
            available = max(1, self.width() - self.handleWidth())
            # A real widget constraint also applies while dragging the handle.
            # Temporary clamps must not overwrite the user's remembered width.
            maximum = max(WORKSPACE_MIN_WIDTH, min(
                WORKSPACE_MAX_WIDTH, int(available * WORKSPACE_MAX_RATIO),
                available - CHAT_MIN_WIDTH,
            ))
            self.widget(1).setMaximumWidth(maximum)
            preferred = self.preferred_width or round(self.host.width() * .51)
            width = max(WORKSPACE_MIN_WIDTH, min(int(preferred), maximum))
            self.setSizes([max(1, available - width), width])
        finally:
            self._adjusting = False

    def _collapse(self):
        """立刻把整条宽度交给会话侧，不等 QSplitter 的延迟重算。"""
        sizes = self.sizes()
        if len(sizes) < 2 or sizes[1] == 0:
            return
        self._adjusting = True
        try:
            self.setSizes([max(1, self.width() - self.handleWidth()), 0])
        finally:
            self._adjusting = False

    def _moved(self, position, index):
        if not self._adjusting and not self.widget(1).isHidden():
            self.preferred_width = self.sizes()[1]
            self.host._settings.setValue("workspace/width", self.preferred_width)
        self.host._layout_stage()


class FileWorkspace(QWidget):
    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.setObjectName("fileWorkspace")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setMinimumWidth(WORKSPACE_MIN_WIDTH)
        self.setMaximumWidth(WORKSPACE_MAX_WIDTH)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        self.dark = theme.is_dark()
        self.explorer_enabled = host._settings.value("workspace/explorer", False, type=bool)
        self._compact_explorer = False
        self._explorer_width = max(160, min(360, host._settings.value(
            "workspace/explorer_width", 200, type=int)))
        self._syncing_explorer = False
        self._root = None
        self._context = None
        self._closed = False
        self._jobs = {}
        self._tickets = {"preview": 0, "search": 0, "changes": 0, "neighbors": 0}
        self.paths = []
        self.active_path = None
        self._preview_stamp = None
        self._preview_kind = None
        self._image = None
        self.neighbors = []
        self.fit, self.zoom = True, 100
        self.change_rows = []
        self._changes_cache = {}
        self._git_cache = {}
        self._turn_changes = None
        self._turn_title = ''
        self._showing_changes = False
        self._build()
        self.apply_palette()
        self.hide()
        self.poll_timer = QTimer(self)
        self.poll_timer.setInterval(1800)
        self.poll_timer.timeout.connect(self.sync_context)
        self.search_timer = QTimer(self)
        self.search_timer.setSingleShot(True)
        self.search_timer.setInterval(180)
        self.search_timer.timeout.connect(self._search)
        self.toggle_button = QPushButton()
        self.toggle_button.setObjectName("workspaceToggle")
        self.toggle_button.setFixedSize(30, 30)
        self.toggle_button.setCheckable(True)
        self.toggle_button.toggled.connect(self.set_open)
        self.toggle_button.setToolTip("打开右侧栏 (Ctrl+B)")
        self.toggle_button.setAccessibleName("打开右侧栏")
        QShortcut(QKeySequence("Ctrl+B"), host, activated=self.toggle_button.click)
        escape = QShortcut(QKeySequence("Escape"), self, activated=self._escape)
        escape.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.refresh_toggle_icon()
        host.main_stack.currentChanged.connect(self.sync_visibility)
        self.requested_open = host._settings.value("workspace/open", False, type=bool)
        self.toggle_button.setChecked(self.requested_open)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.fillRect(self.rect(), theme.token_color("canvas"))

    def _tool(self, kind, description, callback, parent_layout):
        item = QPushButton()
        item.setFixedSize(26, 26)
        item.setToolTip(description)
        item.setAccessibleName(description)
        item.setProperty("workspaceIcon", kind)
        item.setCursor(Qt.CursorShape.PointingHandCursor)
        item.clicked.connect(callback)
        parent_layout.addWidget(item)
        return item

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        from .desktop_shell import WORKSPACE_HEADER_HEIGHT
        self.header = QWidget()
        self.header.setObjectName("workspaceHeader")
        self.header.setFixedHeight(WORKSPACE_HEADER_HEIGHT)
        row = QHBoxLayout(self.header)
        row.setContentsMargins(8, 5, 8, 5)
        row.setSpacing(3)
        self.workbench_title = QLabel('项目工作台')
        self.workbench_title.setObjectName('workspaceTitle')
        row.addWidget(self.workbench_title)
        self.view_modes = QTabBar()
        self.view_modes.setObjectName("artifactViewModes")
        self.view_modes.setDrawBase(False)
        self.view_modes.setExpanding(False)
        self.view_modes.addTab("预览")
        self.view_modes.addTab("代码")
        self.view_modes.setTabToolTip(0, "图片、Markdown 与静态 HTML 预览；不执行网页脚本")
        self.view_modes.setTabEnabled(0, False)
        self.view_modes.setTabEnabled(1, False)
        self.view_modes.currentChanged.connect(self._change_view_mode)
        self.tabs = QTabBar()
        self.tabs.setExpanding(False)
        self.tabs.setUsesScrollButtons(True)
        self.tabs.setElideMode(Qt.TextElideMode.ElideMiddle)
        self.tabs.setTabsClosable(False)
        self.tabs.setDrawBase(False)
        self.tabs.setIconSize(QSize(16, 16))
        self.tabs.setMinimumWidth(0)
        self.tabs.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.tabs.addTab("0 个文件已更改")
        self.tabs.setTabButton(0, QTabBar.ButtonPosition.RightSide, None)
        row.addWidget(self.tabs)
        self.open_button = self._tool("plus", "打开本地文件", self.choose_files, row)
        row.addStretch(1)
        self.explorer_button = self._tool("tree", "显示 / 隐藏项目目录", self.toggle_explorer, row)
        self.explorer_button.setCheckable(True)
        self.explorer_button.setObjectName("workspaceExplorerToggle")
        self.close_panel = self._tool("close", "收起右侧栏", lambda: self.set_open(False), row)
        self.close_panel.setObjectName("artifactClose")
        outer.addWidget(self.header)
        self.body = QSplitter(Qt.Orientation.Horizontal)
        self.body.setChildrenCollapsible(False)
        self.body.setHandleWidth(1)
        outer.addWidget(self.body, 1)
        self.explorer = QWidget()
        self.explorer.setObjectName("workspaceExplorer")
        self.explorer.setMinimumWidth(160)
        self.explorer.setMaximumWidth(360)
        column = QVBoxLayout(self.explorer)
        column.setContentsMargins(9, 9, 9, 7)
        column.setSpacing(7)
        project_row = QHBoxLayout()
        self.project_mark = QPushButton()
        self.project_mark.setObjectName("workspaceProjectMark")
        self.project_mark.setFixedSize(27, 27)
        self.project_mark.setCursor(Qt.CursorShape.PointingHandCursor)
        self.project_mark.setToolTip("收起文件目录")
        self.project_mark.setAccessibleName("收起文件目录")
        self.project_mark.clicked.connect(self.toggle_explorer)
        project_row.addWidget(self.project_mark)
        self.project_label = QLabel()
        self.project_label.setTextFormat(Qt.TextFormat.PlainText)
        project_row.addWidget(self.project_label, 1)
        self._tool("refresh", "刷新文件与变更", self.refresh, project_row)
        column.addLayout(project_row)
        self.search = QLineEdit()
        self.search.setPlaceholderText("筛选文件…")
        self.search.setClearButtonEnabled(True)
        self.search.addAction(icon("search", "#a3a6bc"), QLineEdit.ActionPosition.LeadingPosition)
        self.search.setAccessibleName("筛选项目文件")
        self.search.textChanged.connect(self._search_changed)
        column.addWidget(self.search)
        self.file_model = WorkspaceFileModel(self)
        self.file_model.setReadOnly(True)
        self.file_model.setOption(QFileSystemModel.Option.DontUseCustomDirectoryIcons, True)
        self.file_model.setFilter(QDir.Filter.AllEntries | QDir.Filter.NoDotAndDotDot | QDir.Filter.Hidden)
        self.file_model.directoryLoaded.connect(self._directory_loaded)
        self.tree = QTreeView()
        self.tree.setObjectName("workspaceFileTree")
        self.tree.setModel(self.file_model)
        self.tree.setHeaderHidden(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setIndentation(14)
        self.tree.setIconSize(QSize(16, 16))
        for signal in (self.tree.expanded, self.tree.collapsed):
            signal.connect(lambda index: self.file_model.dataChanged.emit(index, index, [Qt.ItemDataRole.DecorationRole]))
        self.tree.setAnimated(False)
        self.tree.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        for index in range(1, 4):
            self.tree.hideColumn(index)
        self.tree.clicked.connect(self._tree_clicked)
        self.tree.activated.connect(self._tree_clicked)
        self.results = QListWidget()
        self.results.setWordWrap(False)
        self.results.setIconSize(QSize(16, 16))
        self.results.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.results.itemClicked.connect(lambda item: self.open_file(item.data(Qt.ItemDataRole.UserRole)))
        self.results.itemActivated.connect(lambda item: self.open_file(item.data(Qt.ItemDataRole.UserRole)))
        self.file_views = QStackedWidget()
        self.file_views.addWidget(self.tree)
        self.file_views.addWidget(self.results)
        column.addWidget(self.file_views, 1)
        self.body.addWidget(self.explorer)
        self.viewer = QWidget()
        self.viewer.setMinimumWidth(0)
        self.viewer.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        view = QVBoxLayout(self.viewer)
        view.setContentsMargins(0, 0, 0, 0)
        view.setSpacing(0)
        self.viewer_bar = QWidget()
        self.viewer_bar.setObjectName("workspaceViewerBar")
        self.viewer_bar.setFixedHeight(40)
        toolbar = QHBoxLayout(self.viewer_bar)
        toolbar.setContentsMargins(10, 5, 7, 5)
        toolbar.setSpacing(2)
        self.viewer_name = QLabel("文件预览")
        self.viewer_name.setMinimumWidth(0)
        self.viewer_name.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.viewer_name.setTextFormat(Qt.TextFormat.PlainText)
        toolbar.addWidget(self.viewer_name, 1)
        toolbar.addWidget(self.view_modes)
        toolbar.addStretch(1)
        self.attach_button = QPushButton('加入对话')
        self.attach_button.setObjectName('workspaceAttach')
        self.attach_button.setProperty('preserveEditorSelection', True)
        self.attach_button.setToolTip('把当前文件或选中的代码作为附件加入当前对话')
        self.attach_button.clicked.connect(self.attach_context)
        self.attach_button.setEnabled(False)
        self.attach_button.setFixedWidth(84)
        toolbar.addWidget(self.attach_button)
        self.find_button = self._tool('search', '查找当前文件 · Ctrl+F', lambda: self.code_find.open(), toolbar)
        self.copy_artifact = self._tool("copy", "复制当前内容", self.copy_content, toolbar)
        self.metadata = QLabel()
        self.metadata.setObjectName("workspaceMuted")
        self.metadata.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        toolbar.addWidget(self.metadata)
        self.zoom_out = self._tool("minus", "缩小图片", lambda: self.alter_zoom(-25), toolbar)
        self.zoom_label = QLabel("适应")
        self.zoom_label.setFixedWidth(36)
        self.zoom_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        toolbar.addWidget(self.zoom_label)
        self.zoom_in = self._tool("plus", "放大图片", lambda: self.alter_zoom(25), toolbar)
        self.fit_button = self._tool("fit", "适应窗口 / 原始尺寸", self.toggle_fit, toolbar)
        self.save_button = self._tool("save", "图片另存为", self.save_image, toolbar)
        self.previous = QPushButton("上一张")
        self.next = QPushButton("下一张")
        self.previous.clicked.connect(lambda: self.step_image(-1))
        self.next.clicked.connect(lambda: self.step_image(1))
        toolbar.addWidget(self.previous)
        toolbar.addWidget(self.next)
        view.addWidget(self.viewer_bar)
        self.breadcrumb = QLabel()
        self.breadcrumb.setObjectName('workspaceBreadcrumb')
        self.breadcrumb.setTextFormat(Qt.TextFormat.PlainText)
        self.breadcrumb.setWordWrap(True)
        self.breadcrumb.hide()
        view.addWidget(self.breadcrumb)
        self.code_find = CodeFind(self)
        view.addWidget(self.code_find)
        self.pages = QStackedWidget()
        view.addWidget(self.pages, 1)
        self.empty = QLabel("从左侧目录选择图片或文件\n\n在这里预览，聊天可继续进行")
        self.empty.setObjectName("workspaceEmpty")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setWordWrap(True)
        self.pages.addWidget(self.empty)
        self.text = WorkspaceCode()
        self.text.setObjectName("workspaceText")
        self.text.setReadOnly(True)
        self.text.setFont(text_font(13, mono=True))
        self.text.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.pages.addWidget(self.text)
        self.image_scroll = QScrollArea()
        self.image_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.image_scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.canvas = ImageCanvas()
        self.image_scroll.setWidget(self.canvas)
        self.image_scroll.viewport().installEventFilter(self)
        self.pages.addWidget(self.image_scroll)
        self.changes_page = QWidget()
        self.changes_page.setObjectName('workspaceChanges')
        change_layout = QVBoxLayout(self.changes_page)
        change_layout.setContentsMargins(12, 0, 12, 12)
        change_layout.setSpacing(0)
        self.changes_caption = QLabel("本会话的文件变更 · 相对最早保留的检查点")
        self.changes_caption.setWordWrap(True)
        self.changes_caption.setObjectName("workspaceMuted")
        self.changes_caption.hide()
        self.change_source = QTabBar()
        self.change_source.setObjectName('workspaceChangeSource')
        self.change_source.setDrawBase(False)
        self.change_source.setExpanding(False)
        self.change_source.setUsesScrollButtons(True)
        self.change_source.addTab('本会话')
        self.change_source.addTab('Git 工作区')
        self.change_source.addTab('本轮')
        self.change_source.setTabEnabled(2, False)
        self.change_source.setTabVisible(2, False)
        self.change_source.currentChanged.connect(self._change_source)
        self.change_source.setFixedHeight(42)
        change_layout.addWidget(self.change_source)
        self.change_totals = DiffStatsLabel('暂无文件改动')
        self.change_totals.setObjectName('workspaceChangeTotals')
        change_layout.addWidget(self.change_totals)
        self.change_content = QStackedWidget()
        change_layout.addWidget(self.change_content, 1)
        self.change_empty = QWidget()
        self.change_empty.setObjectName('workspaceChangesEmpty')
        empty_layout = QVBoxLayout(self.change_empty)
        empty_layout.setContentsMargins(20, 28, 20, 28)
        empty_layout.setSpacing(0)
        empty_layout.addStretch(2)
        self.change_empty_title = QLabel('暂无文件变更')
        self.change_empty_title.setObjectName('workspaceEmptyTitle')
        self.change_empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(self.change_empty_title)
        empty_layout.addStretch(3)
        self.change_content.addWidget(self.change_empty)
        self.change_data = QWidget()
        self.change_data.setObjectName('workspaceChangeData')
        self._change_layout = QVBoxLayout(self.change_data)
        self._change_layout.setContentsMargins(0, 0, 0, 0)
        self._change_layout.setSpacing(0)
        self.change_content.addWidget(self.change_data)
        self.change_list = QListWidget()
        self.change_list.setObjectName('workspaceChangedFiles')
        self.change_list.setMaximumHeight(190)
        self.change_list.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.change_list.currentRowChanged.connect(self._select_change)
        self.change_list.itemClicked.connect(self._preview_change_item)
        self.change_list.itemActivated.connect(self._open_change_item)
        self.change_list.setItemDelegate(WorkbenchChangeDelegate(self.change_list))
        self.change_actions = QWidget()
        self.change_actions.setObjectName('workspaceChangeToolbar')
        change_actions = QHBoxLayout(self.change_actions)
        change_actions.setContentsMargins(0, 7, 0, 7)
        change_actions.setSpacing(6)
        self.open_changed = QPushButton('打开文件')
        self.open_changed.setObjectName('workspaceChangeAction')
        self.open_changed.setToolTip('在右侧打开选中的文件；也可双击文件行')
        self.open_changed.clicked.connect(self.open_selected_change)
        self.review_changed = QPushButton('加入对话')
        self.review_changed.setObjectName('workspaceChangeAction')
        self.review_changed.setToolTip('把全部变更差异加入当前对话草稿')
        self.review_changed.clicked.connect(self.attach_changes)
        self.save_changes = QPushButton('导出补丁')
        self.save_changes.setObjectName('workspaceChangeAction')
        self.save_changes.setToolTip('把当前变更另存为 .patch 文件')
        self.save_changes.clicked.connect(self.export_patch)
        self.save_changes.setEnabled(False)
        change_actions.addWidget(self.open_changed)
        change_actions.addWidget(self.review_changed)
        change_actions.addWidget(self.save_changes)
        change_actions.addStretch(1)
        self._change_layout.addWidget(self.change_list)
        self.diff = WorkspaceCode()
        self.diff.setObjectName('workspaceDiff')
        self.diff.highlighter.setDocument(None)
        self.diff.setReadOnly(True)
        self.diff.setFont(text_font(13, mono=True))
        self.diff.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.diff.setPlaceholderText("当前会话暂无文件变更")
        self.diff_highlighter = DiffHighlighter(self.diff.document())
        self._change_layout.addWidget(self.change_actions)
        self._change_layout.addWidget(self.diff, 1)
        self._update_change_state()
        self.pages.addWidget(self.changes_page)
        self.document_preview = DocumentPreview()
        self.document_preview.setObjectName("artifactDocumentPreview")
        self.document_preview.setOpenLinks(False)
        self.document_preview.setOpenExternalLinks(False)
        self.document_preview.setFont(text_font(15))
        self.document_preview.setContentsMargins(16, 12, 16, 12)
        self.pages.addWidget(self.document_preview)
        self.home = WorkbenchHome(self)
        self.pages.addWidget(self.home)
        toolbar.removeWidget(self.metadata)
        self.metadata.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.metadata.setContentsMargins(12, 4, 12, 6)
        view.addWidget(self.metadata)
        self.body.addWidget(self.viewer)
        self.body.setStretchFactor(1, 1)
        self.body.setSizes([200, 520])
        self.body.splitterMoved.connect(self._remember_explorer_width)
        self._image_controls(False)
        self.pages.setCurrentWidget(self.home)
        for control in (self.attach_button, self.view_modes, self.find_button, self.copy_artifact):
            control.hide()
        self.tabs.currentChanged.connect(self._tab_changed)
        self.tabs.tabBarClicked.connect(lambda index: self._tab_changed(0) if index == 0 else None)
        self.tabs.tabCloseRequested.connect(self.close_tab)
        self.divider = WorkspaceEdge(self)
        self.divider.setObjectName('workspaceDivider')
        self.divider.raise_()

    def apply_palette(self):
        self.dark = theme.is_dark()
        elevated, ink, muted, border, hover = (theme.token(key) for key in
                                               ("field", "ink", "muted", "border", "hover"))
        selection = theme.token("selected")
        self.setStyleSheet(f"""
            QWidget#fileWorkspace {{ background:{theme.token("canvas")}; color:{ink}; border-left:1px solid {border}; }}
            #fileWorkspace QWidget {{ color:{ink}; background:transparent; font-size:14px; font-weight:400; border:0; }}
            #fileWorkspace QPlainTextEdit {{ font-family:'Consolas','Cascadia Mono'; font-size:14px; }}
            #fileWorkspace QTextBrowser {{ background:{theme.token('sheet')}; color:{ink}; padding:16px; font-size:15px; }}
            #fileWorkspace QTabBar#artifactViewModes::tab {{ border:0; padding:5px 10px; min-width:24px; color:{muted}; background:transparent; }}
            #fileWorkspace QTabBar#artifactViewModes::tab:selected {{ background:{elevated}; color:{ink}; border-radius:6px; }}
            #fileWorkspace QTabBar#artifactViewModes::tab:disabled {{ color:{theme.token('faint')}; }}
            #fileWorkspace #workspaceHeader, #fileWorkspace #workspaceViewerBar {{ border-bottom:1px solid {border}; }}
            #fileWorkspace #workspaceExplorer {{ background:transparent; border-right:1px solid {theme.token('border_strong')}; }}
            #fileWorkspace #workspaceMuted {{ color:{muted}; font-size:12px; }}
            #fileWorkspace #workspaceEmpty {{ color:{muted}; padding:24px; font-size:14px; }}
            #fileWorkspace #workspaceProjectMark {{ background:{elevated}; border-radius:7px; color:{muted}; font-size:19px; }}
            #fileWorkspace #workspaceProjectMark:hover {{ background:{hover}; }}
            #fileWorkspace #workspaceExplorerToggle:checked {{ background:{selection}; color:{ink}; }}
            #fileWorkspace #workspaceTitle {{ font-weight:700; padding:0 5px; }}
            #fileWorkspace #workbenchProjectTitle {{ font-size:24px; font-weight:700; }}
            #fileWorkspace #workbenchEyebrow {{ color:{muted}; font-size:12px; }}
            #fileWorkspace #workbenchCard {{ border:1px solid {border}; border-radius:14px; background:{theme.token('sheet')}; }}
            #fileWorkspace #workspaceBreadcrumb {{ color:{muted}; padding:8px 14px; font-size:12px; border-bottom:1px solid {border}; }}
            #fileWorkspace #workbenchPrimary {{ color:{ink}; border:1px solid {border}; background:{elevated}; border-radius:8px; padding:7px 12px; }}
            #fileWorkspace #workbenchEntry {{ text-align:left; padding:8px 10px; border-bottom:1px solid {border}; border-radius:0; }}
            #fileWorkspace #workspaceAttach {{ color:{ink}; padding:5px 9px; border:1px solid {border}; border-radius:7px; }}
            #fileWorkspace QPushButton#workspaceChangeAction {{ color:{ink}; background:{elevated}; border:1px solid {border}; border-radius:7px; padding:5px 11px; }}
            #fileWorkspace QPushButton#workspaceChangeAction:hover {{ background:{hover}; border-color:{theme.token('border_strong')}; }}
            #fileWorkspace QPushButton#workspaceChangeAction:pressed {{ background:{selection}; }}
            #fileWorkspace QPushButton#workspaceChangeAction:disabled {{ color:{theme.token('faint')}; background:transparent; border-color:{border}; }}
            #fileWorkspace QPushButton {{ padding:3px; border-radius:6px; color:{muted}; }}
            #fileWorkspace QPushButton:hover {{ background:{hover}; color:{ink}; }}
            #fileWorkspace QPushButton:disabled {{ color:{theme.token("faint")}; }}
            #fileWorkspace QPushButton:focus {{ background:{hover}; color:{ink}; }}
            #fileWorkspace QLineEdit {{ background:{elevated}; border:1px solid {border}; border-radius:5px; padding:6px; }}
            #fileWorkspace QLineEdit:focus {{ background:{hover}; }}
            #fileWorkspace QTreeView, #fileWorkspace QListWidget {{ background:transparent; outline:0; }}
            #fileWorkspace QTreeView::item, #fileWorkspace QListWidget::item {{ height:27px; border-radius:5px; padding-right:4px; }}
            #fileWorkspace QTreeView::item:hover, #fileWorkspace QListWidget::item:hover {{ background:{hover}; }}
            #fileWorkspace QTreeView::item:selected, #fileWorkspace QListWidget::item:selected {{ background:{selection}; color:{ink}; }}
            #fileWorkspace QPlainTextEdit {{ background:transparent; color:{ink}; selection-background-color:{selection}; padding:12px; }}
            #fileWorkspace QTabBar {{ border:0; background:transparent; }}
            #fileWorkspace QTabBar::tab {{ background:transparent; color:{muted}; padding:6px 9px; border-radius:6px; max-width:180px; }}
            #fileWorkspace QTabBar::tab:selected {{ background:{selection}; color:{ink}; }}
            #fileWorkspace QTabBar::tab:hover {{ background:{hover}; }}
            #fileWorkspace QTabBar#workspaceChangeSource {{ border-bottom:1px solid {border}; }}
            #fileWorkspace QTabBar#workspaceChangeSource::tab {{
                padding:10px 12px; margin-right:4px; min-width:40px; max-width:120px;
                border:0; border-bottom:2px solid transparent; border-radius:0;
                font-size:13px; color:{muted}; background:transparent;
            }}
            #fileWorkspace QTabBar#workspaceChangeSource::tab:selected {{
                color:{ink}; border-bottom-color:{ink}; background:transparent;
            }}
            #fileWorkspace QTabBar#workspaceChangeSource::tab:hover:!selected {{ background:{hover}; }}
            #fileWorkspace QTabBar#workspaceChangeSource::tab:disabled {{ color:{theme.token('faint')}; }}
            #fileWorkspace #workspaceChanges > QLabel#workspaceMuted {{ padding:9px 0 10px; font-size:12px; color:{muted}; }}
            #fileWorkspace #workspaceChangeTotals {{ padding:0 0 10px; font-size:12px; }}
            #fileWorkspace #workspaceEmptyTitle {{ color:{muted}; font-size:13px; font-weight:400; }}
            #fileWorkspace #workspaceChangedFiles {{ background:{theme.token('sheet_alt')}; border:1px solid {border}; border-radius:7px; padding:3px; }}
            #fileWorkspace #workspaceChangedFiles::item {{ padding:0 8px; margin:0; border-radius:4px; }}
            #fileWorkspace QPushButton#workspaceChangeAction {{ background:transparent; font-size:12px; padding:5px 8px; border-radius:6px; }}
            #fileWorkspace #workspaceDiff {{ border:1px solid {border}; border-radius:7px; padding:8px; }}
            #fileWorkspace QScrollBar:vertical {{ background:transparent; width:7px; }}
            #fileWorkspace QScrollBar:horizontal {{ background:transparent; height:7px; }}
            #fileWorkspace QScrollBar::handle {{ background:{border}; border-radius:3px; min-height:22px; min-width:22px; }}
            #fileWorkspace QScrollBar::add-line, #fileWorkspace QScrollBar::sub-line {{ width:0; height:0; }}
            #fileWorkspace QScrollBar::add-page, #fileWorkspace QScrollBar::sub-page {{ background:transparent; }}
        """)
        self.canvas.dark = self.dark
        self.canvas.update()
        self.divider.update()
        self.diff_highlighter.dark = self.dark
        self.diff_highlighter.rehighlight()
        self.text.refresh_colors()
        if self._preview_kind == "text":
            self._render_document()
        self.file_model.dark = self.dark
        self.project_mark.setIcon(icon("directory", muted, self.devicePixelRatioF(), size=16))
        self.project_mark.setIconSize(QSize(16, 16))
        self.tree.viewport().update()
        self.tabs.setTabIcon(0, icon("changes", muted, self.devicePixelRatioF()))
        for index, path in enumerate(self.paths, 1):
            self.tabs.setTabIcon(index, self.file_model.path_icon(path))
        for button in self.findChildren(QPushButton):
            kind = button.property("workspaceIcon")
            if kind:
                button.setIcon(icon(kind, muted, self.devicePixelRatioF()))
                button.setIconSize(QSize(17, 17))

    def refresh_toggle_icon(self):
        self.toggle_button.setIcon(icon("workspace", theme.token("ink"), self.host.devicePixelRatioF()))
        theme.style_widget(
            self.toggle_button,
            "QPushButton { background:transparent; border:1px solid transparent; color:@ink_soft;"
            " border-radius:5px; padding:0; } "
            "QPushButton:hover { background:@hover; } "
            "QPushButton:checked { background:@selected; border-color:@border; }"
            "QPushButton:focus { background:@hover; }")

    def sync_theme(self):
        if self.dark != theme.is_dark():
            self.apply_palette()

    def toggle_explorer(self):
        # A narrow pane folds the tree automatically. An explicit click must
        # still open it, regardless of the saved preference from a wider pane.
        self.explorer_enabled = self.explorer.isHidden()
        self._compact_explorer = self.explorer_enabled and self.width() < 520
        self.host._settings.setValue("workspace/explorer", self.explorer_enabled)
        self._sync_explorer()
        if self.explorer_enabled:
            self.search.setFocus()
        else:
            self.explorer_button.setFocus()

    def _sync_explorer(self):
        if self._syncing_explorer:
            return
        self._syncing_explorer = True
        try:
            compact = self.width() < 520
            if not compact:
                self._compact_explorer = False
            visible = self.explorer_enabled and (not compact or self._compact_explorer)
            restore_width = self.explorer.isHidden() or self.viewer.isHidden()
            self.explorer.setMaximumWidth(16_777_215 if compact else 360)
            self.viewer.setVisible(not (compact and visible))
            self.explorer.setVisible(visible)
            if visible and not compact and restore_width:
                width = min(self._explorer_width, max(160, self.body.width() - 240))
                self.body.setSizes([width, max(1, self.body.width() - width - self.body.handleWidth())])
            self.explorer_button.setChecked(visible)
            description = "收起文件目录" if visible else "展开文件目录"
            self.explorer_button.setToolTip(description)
            self.explorer_button.setAccessibleName(description)
            self._place_change_list()
        finally:
            self._syncing_explorer = False

    def _remember_explorer_width(self, _position, _index):
        if not self._syncing_explorer and not self.explorer.isHidden() and not self.viewer.isHidden():
            self._explorer_width = max(160, min(360, self.body.sizes()[0]))
            self.host._settings.setValue("workspace/explorer_width", self._explorer_width)

    def _leave_compact_explorer(self):
        if self._compact_explorer:
            self._compact_explorer = False
            self._sync_explorer()

    def _escape(self):
        if not self.code_find.isHidden():
            self.code_find.close_find()
        elif self.search.hasFocus() and self.search.text():
            self.search.clear()
        elif self._compact_explorer:
            self._leave_compact_explorer()
            self.explorer_button.setFocus()
        else:
            self.set_open(False)

    def set_open(self, opened):
        self.requested_open = bool(opened)
        self.host._settings.setValue("workspace/open", self.requested_open)
        if self.toggle_button.isChecked() != self.requested_open:
            self.toggle_button.setChecked(self.requested_open)
        description = "收起右侧栏" if self.requested_open else "打开右侧栏"
        self.toggle_button.setAccessibleName(description)
        self.toggle_button.setToolTip(description + " (Ctrl+B)")
        self.sync_visibility()

    def sync_visibility(self, *_):
        if self._closed:
            return
        was_hidden = self.isHidden()
        visible = (not self._closed and self.requested_open
                   and self.host.main_stack.currentWidget() is self.host.chat_panel)
        changed = (not was_hidden) != visible
        transcript = self.host.transcript
        with transcript.relayout_batch() if changed else nullcontext():
            self.setVisible(visible)
            splitter = getattr(self.host, 'workspace_splitter', None)
            if splitter is not None:
                splitter.reflow()
            if changed:
                self._settle_panes()
            else:
                # Main-stack changes still need immediate header/sidebar state
                # even when the file pane was already hidden (e.g. settings).
                self.host._layout_stage()
        if visible:
            self.poll_timer.start()
            self.sync_context()
            if was_hidden and self.search.text().strip():
                self.search_timer.start()
            if was_hidden and self.tabs.currentIndex() > 0 and self.active_path is not None:
                self._load_preview(self.active_path)
        else:
            self.poll_timer.stop()
            self.search_timer.stop()
            for job in self._jobs.values():
                job.cancelled.set()

    def _settle_panes(self):
        """Flush only our layout hierarchy, without pumping input/network events.

        The first pass may fold the project sidebar or wrap the composer tools.
        Resolve that resulting geometry before exposing the conversation again.
        """
        host = self.host
        for _ in range(2):
            for widget in (host, host.right_column, host.workspace_splitter.parentWidget(),
                           host.workspace_column, host.main_panel, host.main_stack, host.chat_panel):
                layout = widget.layout()
                if layout is not None:
                    layout.activate()
            host.workspace_splitter.reflow()
            host._layout_stage()

    def sync_context(self):
        if self._closed or self.isHidden():
            return
        root = Path(self.host.project).resolve()
        controller = self.host.session_controller
        context = (root, controller.runtime.session_id, controller.generation)
        project_changed = root != self._root
        if project_changed:
            self._root = root
            self._invalidate("preview")
            self._invalidate("neighbors")
            self.active_path = None
            self._image = self.canvas.image = None
            self.text.clear()
            self.paths.clear()
            while self.tabs.count() > 1:
                self.tabs.removeTab(1)
            self.search.clear()
            self.project_label.setText(root.name)
            self.project_label.setToolTip(str(root))
            self.home.sync_project(root)
            self.tree.setRootIndex(self.file_model.setRootPath(str(root)))
            self._showing_changes = False
            self._image_controls(False)
            self.viewer_name.setText("文件预览")
            self.breadcrumb.hide()
            self.attach_button.setEnabled(False)
            self.empty.setText("从左侧目录选择图片或文件\n\n在这里预览，聊天可继续进行")
            self.metadata.clear()
            self.pages.setCurrentWidget(self.home)
            for control in (self.attach_button, self.view_modes, self.find_button, self.copy_artifact):
                control.hide()
        if context != self._context:
            self._context = context
            self._turn_changes = None
            self._turn_title = ''
            self.change_source.blockSignals(True)
            if self.change_source.currentIndex() == 2:
                self.change_source.setCurrentIndex(0)
            self.change_source.setTabEnabled(2, False)
            self.change_source.setTabVisible(2, False)
            self.change_source.blockSignals(False)
            self._changes_cache = {}
            self._git_cache = {}
            self._invalidate("changes")
            self.change_rows = []
            self.change_list.clear()
            self.diff.clear()
            self.change_totals.setText('暂无文件改动')
            self.open_changed.setEnabled(False)
            self.review_changed.setEnabled(False)
            self.save_changes.setEnabled(False)
            self._update_change_state()
            self.changes_caption.setText("本会话的文件变更 · 相对最早保留的检查点")
            self.tabs.setTabText(0, "0 个文件已更改")
        if project_changed:
            remembered = str(self.host._settings.value(self._preview_key(), ""))
            if remembered and Path(remembered).is_file():
                self._display_file(Path(remembered).resolve())
        if self.tabs.currentIndex() == 0:
            self._load_changes()
        elif self.active_path is not None and file_stamp(self.active_path) != self._preview_stamp:
            self._load_preview(self.active_path)

    def refresh(self):
        if self.search.text().strip():
            self._search()
        if self.active_path is not None and self.tabs.currentIndex() > 0:
            self._load_preview(self.active_path)
        self.sync_context()
        self.host._set_status('已刷新文件与变更', timeout_ms=1600)

    def _invalidate(self, kind):
        self._tickets[kind] += 1
        for (pending_kind, _), job in self._jobs.items():
            if pending_kind == kind:
                job.cancelled.set()

    def _submit(self, kind, function):
        self._invalidate(kind)
        ticket = self._tickets[kind]
        job = WorkspaceJob(kind, ticket, function)
        self._jobs[(kind, ticket)] = job
        job.signals.completed.connect(self._completed)
        QThreadPool.globalInstance().start(job)

    def _pending(self, kind):
        return (kind, self._tickets[kind]) in self._jobs

    @Slot(object)
    def _completed(self, payload):
        kind, ticket, result, error = payload
        job = self._jobs.pop((kind, ticket), None)
        if self._closed or ticket != self._tickets[kind] or (job and job.cancelled.is_set()):
            return
        controller = self.host.session_controller
        if self._root != Path(self.host.project).resolve() or (kind == "changes" and
                self._context != (self._root, controller.runtime.session_id, controller.generation)):
            self.sync_context()
            return
        if kind == "search":
            self.results.clear()
            if error:
                self.host._set_status("搜索失败：" + error)
                return
            paths, _limited = result
            for path in paths:
                item = QListWidgetItem(path.relative_to(self._root).as_posix())
                item.setIcon(self.file_model.path_icon(path))
                item.setData(Qt.ItemDataRole.UserRole, path)
                item.setToolTip(str(path))
                self.results.addItem(item)
        elif kind == "neighbors":
            self.neighbors = result or []
            self._image_controls(self._preview_kind == "image")
        elif kind == "preview":
            self.attach_button.setEnabled(not error)
            self.metadata.setVisible(not error)
            self.attach_button.setVisible(not error)
            self.view_modes.show()
            self.find_button.setVisible(not error and result['kind'] == 'text')
            self.copy_artifact.setVisible(not error)
            if error:
                self._preview_kind = None
                self.view_modes.setTabEnabled(0, False)
                self.view_modes.setTabEnabled(1, False)
                self._image_controls(False)
                self.empty.setText("无法预览\n" + error)
                self.pages.setCurrentWidget(self.empty)
                return
            self._preview_kind = result["kind"]
            self._image_controls(self._preview_kind == "image")
            if result["kind"] == "image":
                self.view_modes.setTabEnabled(0, True)
                self.view_modes.setTabEnabled(1, False)
                self.view_modes.setCurrentIndex(0)
                self._image = self.canvas.image = result["image"]
                self.pages.setCurrentWidget(self.image_scroll)
                size = result["size"]
                amount = f"{size / 1_000_000:.1f} MB" if size >= 1_000_000 else f"{size / 1000:.0f} KB"
                self.metadata.setText(f"{self._image.width()} × {self._image.height()} · {amount}")
                self.viewer_name.setToolTip(f'{self.active_path.name} · {self._image.width()} × {self._image.height()} · {result["size"]:,} 字节')
                self._size_image()
            else:
                self.text.setPlainText(result["text"])
                self.pages.setCurrentWidget(self.text)
                suffix = self.active_path.suffix.lower()
                rendered = suffix in {".md", ".markdown", ".html", ".htm"}
                self.view_modes.setTabEnabled(0, rendered)
                self.view_modes.setTabEnabled(1, True)
                if rendered:
                    self._render_document()
                self.view_modes.setCurrentIndex(0 if rendered else 1)
                self._change_view_mode(self.view_modes.currentIndex())
                self.metadata.setText(f'{result["size"]:,} 字节' + (" · 仅显示前 2 MB" if result["truncated"] else ""))
        elif kind == "changes":
            if error:
                self.changes_caption.setText("读取变更失败：" + error)
                self._update_change_state(error=error)
                return
            rows, omitted, *repository = result
            caption = (self._turn_title if self.change_source.currentIndex() == 2 else
                       'Git 工作区 · ' + repository[0] if repository else
                       "本会话的文件变更 · 相对最早保留的检查点")
            self.changes_caption.setText(caption + (f"\n{omitted} 个大文件、二进制或不可读文件未计入" if omitted else ""))
            self.tabs.setTabText(0, f"{len(rows)} 个文件已更改")
            self.change_totals.setText(f'{len(rows)} 个文件    +{sum(row[1] for row in rows)}    −{sum(row[2] for row in rows)}'
                                      if rows else '暂无文件改动')
            self.open_changed.setEnabled(bool(rows))
            self.review_changed.setEnabled(bool(rows))
            self.save_changes.setEnabled(bool(rows))
            if rows == self.change_rows:
                self._update_change_state()
                return
            selected = self.change_list.currentRow()
            self.change_rows = rows
            self._update_change_state()
            self.change_list.clear()
            self.tabs.setTabText(0, f"{len(rows)} 个文件已更改")
            for name, added, removed, _ in rows:
                item = QListWidgetItem(name)
                item.setData(Qt.ItemDataRole.UserRole,
                             ('M' if added and removed else 'A' if added else 'D', added, removed))
                item.setToolTip(name)
                self.change_list.addItem(item)
            if self._showing_changes:
                self._search_changed(self.search.text())
            if rows:
                self.change_list.setCurrentRow(min(max(0, selected), len(rows) - 1))
            else:
                self.diff.clear()

    def _tree_clicked(self, index):
        if index.isValid() and not self.file_model.isDir(index):
            self.open_file(self.file_model.filePath(index))

    def _change_view_mode(self, index):
        if not hasattr(self, "pages") or self._showing_changes:
            return
        if self._preview_kind == "image":
            self.pages.setCurrentWidget(self.image_scroll)
        elif self._preview_kind == "text":
            self.pages.setCurrentWidget(self.document_preview if index == 0 else self.text)

    def _render_document(self):
        if self.active_path is None:
            return
        suffix = self.active_path.suffix.lower()
        if suffix not in {".md", ".markdown", ".html", ".htm"}:
            return
        source = self.text.toPlainText()
        self.document_preview.document().setDefaultStyleSheet(
            f"body {{ color:{theme.token('ink')}; font-size:15px; }} "
            f"pre, code {{ font-family:Consolas; color:{theme.token('code_ink')}; }}")
        if suffix in {".md", ".markdown"}:
            self.document_preview.setMarkdown(source)
        else:
            self.document_preview.setHtml(source)

    def _search_changed(self, text):
        if self._showing_changes:
            query = text.strip().casefold()
            for index in range(self.change_list.count()):
                item = self.change_list.item(index)
                item.setHidden(query not in item.text().casefold())
            return
        self._invalidate("search")
        self.results.clear()
        self.file_views.setCurrentWidget(self.results if text.strip() else self.tree)
        if text.strip():
            self.search_timer.start()
        else:
            self.search_timer.stop()

    def _search(self):
        query = self.search.text().strip().casefold()
        if not query or self._root is None:
            return
        root = self._root
        self._submit("search", lambda cancel: search_files(root, query, cancel))

    def choose_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self.host, "在工作区打开文件", str(self.host.project))
        for path in paths:
            self.open_file(path)

    def open_file(self, path):
        path = Path(path).resolve()
        self.set_open(True)
        self._display_file(path)

    def present_tool_output(self, event):
        """Open actual successful file output, never infer it from prompt words."""
        from .agent import Phase
        if (not self.host.preferences.auto_expand_artifacts or event.phase != Phase.END
                or event.name not in {"write", "edit", "generate_image"} or event.result is None
                or event.result.is_error):
            return
        raw = event.arguments.get("path")
        if event.name == "generate_image":
            try:
                generated = json.loads(event.result.content)
                if isinstance(generated, dict) and generated.get("status") == "ok":
                    raw = generated.get("path", raw)
            except (ValueError, TypeError):
                pass
        if not isinstance(raw, str) or not raw:
            return
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = self.host.project / path
        if path.is_file():
            self.open_file(path)

    def active_editor(self):
        """The widget whose text is currently visible, not just the last tab flag."""
        page = self.pages.currentWidget()
        if page is self.changes_page:
            return self.diff
        if page is self.document_preview:
            return self.document_preview
        return self.text

    def copy_content(self):
        if self.pages.currentWidget() is self.image_scroll and self._image is not None:
            from PySide6.QtWidgets import QApplication
            QApplication.clipboard().setImage(self._image)
            self.host._set_status("已复制图片", timeout_ms=2200)
            return
        editor = self.active_editor()
        cursor = editor.textCursor()
        content = (cursor.selectedText().replace('\u2029', '\n')
                   if cursor.hasSelection() else editor.toPlainText())
        if not content:
            self.host._set_status("当前视图没有可复制的内容", timeout_ms=2600)
            return
        from PySide6.QtWidgets import QApplication
        QApplication.clipboard().setText(content)
        self.host._set_status("已复制选区" if cursor.hasSelection() else "已复制内容", timeout_ms=2200)

    def _display_file(self, path):
        if path not in self.paths:
            self.paths.append(path)
            index = self.tabs.addTab(path.name)
            self.tabs.setTabIcon(index, self.file_model.path_icon(path))
            self.tabs.setTabToolTip(index, str(path))
            close = QPushButton()
            close.setFixedSize(19, 19)
            close.setProperty("workspaceIcon", "close")
            close.setIcon(icon("close", "#a3a6bc" if self.dark else "#818995", self.devicePixelRatioF()))
            close.setIconSize(QSize(12, 12))
            close.setToolTip("关闭 " + path.name)
            close.setAccessibleName("关闭文件标签 " + path.name)
            close.clicked.connect(lambda: self.close_tab(self.paths.index(path) + 1) if path in self.paths else None)
            self.tabs.setTabButton(index, QTabBar.ButtonPosition.RightSide, close)
        index = self.paths.index(path) + 1
        if self.tabs.currentIndex() == index:
            self._load_preview(path)
        else:
            self.tabs.setCurrentIndex(index)

    def _tab_changed(self, index):
        self._invalidate("preview")
        self._invalidate("neighbors")
        self._image_controls(False)
        self.metadata.clear()
        self.metadata.hide()
        self._showing_changes = index <= 0
        self.code_find.hide()
        if index <= 0:
            self.breadcrumb.hide()
            self.attach_button.setEnabled(False)
            self.view_modes.setTabEnabled(0, False)
            self.view_modes.setTabEnabled(1, False)
            self.viewer_name.setText("工作区变更")
            self.viewer_name.show()
            self.pages.setCurrentWidget(self.changes_page)
            self.attach_button.hide()
            self.view_modes.hide()
            self.copy_artifact.show()
            self.find_button.show()
            self._place_change_list()
            self._update_change_state()
            if hasattr(self, "poll_timer") and not self.isHidden():
                self._load_changes()
        elif index <= len(self.paths):
            self._place_change_list()
            self.fit, self.zoom = True, 100
            self._load_preview(self.paths[index - 1])

    def close_tab(self, index):
        if index <= 0 or index > len(self.paths):
            return
        self.paths.pop(index - 1)
        if not self.paths:
            self.host._settings.remove(self._preview_key())
        self.tabs.removeTab(index)
        # Removing the current tab can keep its numeric index while selecting
        # a different file, so explicitly resolve the active tab again.
        self._tab_changed(self.tabs.currentIndex())

    def _load_preview(self, path):
        self._showing_changes = False
        self._leave_compact_explorer()
        self._place_change_list()
        self.active_path = path
        self.host._settings.setValue(self._preview_key(), str(path))
        self._reveal_file(path)
        self._preview_stamp = file_stamp(path)
        self._preview_kind = None
        self.view_modes.setTabEnabled(0, False)
        self.view_modes.setTabEnabled(1, False)
        self._image = self.canvas.image = None
        self.neighbors = []
        self._image_controls(False)
        self.metadata.clear()
        self.viewer_name.setText(path.name)
        self.viewer_name.hide()
        self.viewer_name.setToolTip(str(path))
        display_path = path.relative_to(self._root).as_posix() if self._root and path.is_relative_to(self._root) else str(path)
        self.breadcrumb.setText(display_path)
        self.breadcrumb.setToolTip(str(path))
        self.breadcrumb.show()
        self.attach_button.setEnabled(False)
        self.empty.setText("正在读取…")
        self.pages.setCurrentWidget(self.empty)
        self._submit("preview", lambda cancel: read_preview(path, cancel))
        if path.suffix.lower() in IMAGE_SUFFIXES:
            def siblings(cancel):
                return sorted((item for item in path.parent.iterdir()
                               if not cancel.is_set() and item.suffix.lower() in IMAGE_SUFFIXES and item.is_file()),
                              key=lambda item: item.name.casefold())[:1000]
            self._submit("neighbors", siblings)

    def _preview_key(self):
        digest = hashlib.sha256(str(self._root).encode("utf-8")).hexdigest()[:24]
        return f"workspace/projects/{digest}/preview"

    def _reveal_file(self, path):
        if self._root is None or not path.is_relative_to(self._root):
            return
        index = self.file_model.index(str(path))
        parent = index.parent()
        while parent.isValid() and parent != self.tree.rootIndex():
            self.tree.expand(parent)
            parent = parent.parent()
        if index.isValid():
            self.tree.setCurrentIndex(index)
            self.tree.scrollTo(index)

    def _directory_loaded(self, directory):
        if self.active_path is not None and self.active_path.is_relative_to(Path(directory)):
            self._reveal_file(self.active_path)

    def _load_changes(self):
        if self._root is None or self._pending("changes"):
            return
        if self.change_source.currentIndex() == 2:
            self._completed(('changes', self._tickets['changes'], (self._turn_changes or [], 0), ''))
            return
        root, session_id, _generation = self._context
        cache = self._changes_cache
        if self.change_source.currentIndex() == 1:
            cache = self._git_cache
            self._submit('changes', lambda cancel: working_tree_changes(root, cancel, cache))
        else:
            self._submit("changes", lambda cancel: session_changes(root, session_id, cancel, cache))

    def _change_source(self, index):
        self._invalidate('changes')
        self.change_rows = []
        self.change_list.clear()
        self.diff.clear()
        self.change_totals.setText('正在读取…')
        self.open_changed.setEnabled(False)
        self.review_changed.setEnabled(False)
        self.save_changes.setEnabled(False)
        self.changes_caption.setText('正在读取文件变更…')
        self._update_change_state(loading=True)
        self._load_changes()

    def show_changes(self):
        if self.tabs.currentIndex() != 0:
            self.tabs.setCurrentIndex(0)
        else:
            self._tab_changed(0)

    def show_turn_changes(self, rows, *, title):
        """Show exactly the clicked card's checkpoint, including deleted files."""
        self.set_open(True)
        self.sync_context()
        self._invalidate('changes')
        self._turn_changes = rows
        self._turn_title = title
        self.change_source.setTabEnabled(2, True)
        self.change_source.setTabVisible(2, True)
        if self.change_source.currentIndex() == 2:
            self._change_source(2)
        else:
            self.change_source.setCurrentIndex(2)
        self.show_changes()

    def _update_change_state(self, *, loading=False, error=''):
        has_rows = bool(self.change_rows) and not loading and not error
        self.change_totals.setVisible(has_rows)
        self.change_content.setCurrentWidget(self.change_data if has_rows else self.change_empty)
        self.change_empty_title.setText('正在读取变更' if loading else '无法读取变更' if error else '暂无文件变更')
        self.change_empty_title.setToolTip(error)
        self.change_source.setToolTip(self.changes_caption.text())
        if self.file_views.indexOf(self.change_list) < 0:
            self.change_list.setMaximumHeight(min(190, max(40, len(self.change_rows) * 44 + 10)))
        if self._showing_changes:
            for control in (self.copy_artifact, self.find_button):
                control.setVisible(has_rows)

    def _place_change_list(self):
        in_sidebar = self.file_views.indexOf(self.change_list) >= 0
        sidebar = self._showing_changes and self.explorer.isVisible()
        self.search.setPlaceholderText('筛选更改文件…' if sidebar else '筛选文件…')
        if sidebar:
            if not in_sidebar:
                self._change_layout.removeWidget(self.change_list)
                self.file_views.addWidget(self.change_list)
                self.change_list.setMaximumHeight(16_777_215)
            self.file_views.setCurrentWidget(self.change_list)
        else:
            if in_sidebar:
                self.file_views.removeWidget(self.change_list)
                self._change_layout.insertWidget(0, self.change_list)
                self.change_list.setMaximumHeight(min(190, max(40, len(self.change_rows) * 44 + 10)))
                self.change_list.show()
            self.file_views.setCurrentWidget(self.results if self.search.text().strip() else self.tree)

    def _open_change_item(self, item):
        row = self.change_list.row(item)
        self._open_change_row(row)

    def _preview_change_item(self, item):
        self._select_change(self.change_list.row(item))
        self._leave_compact_explorer()

    def open_selected_change(self):
        self._open_change_row(self.change_list.currentRow())

    def _open_change_row(self, index):
        if 0 <= index < len(self.change_rows):
            path = self._root / self.change_rows[index][0]
            if path.is_file():
                self.open_file(path)
            else:
                self.host._set_status('该文件已删除，仍可在变更视图查看原有内容')

    def _attach_text(self, key, content):
        host = self.host
        if host.busy or host._input_locked:
            host._set_status('等待当前任务完成后可加入下一轮对话')
            return
        other = [value for name, value in host._attached_files.items() if name != key]
        if len(other) >= 4 or len(content.encode('utf-8')) > 96_000 or sum(len(value.encode('utf-8')) for value in other) + len(content.encode('utf-8')) > 192_000:
            host._set_status('引用超出附件容量，请缩小选区或减少附件')
            return
        host._attached_files[key] = content
        host._refresh_attachments()
        host.input.setFocus()
        host._set_status('已加入当前对话，输入需求后发送', timeout_ms=2200)

    def attach_context(self):
        if self.active_path is None or self._preview_kind is None:
            return
        page = self.pages.currentWidget()
        if page is self.document_preview:
            cursor = self.document_preview.textCursor()
            if cursor.hasSelection():
                key = str(self.active_path) + ' (预览选区)'
                content = (f'文件：{self.active_path}\n来源：Markdown / HTML 预览选区\n\n'
                           + cursor.selectedText().replace('\u2029', '\n'))
                self._attach_text(key, content)
                return
        cursor = self.text.textCursor()
        if self._preview_kind == 'text' and page is self.text and cursor.hasSelection():
            document = self.text.document()
            start = document.findBlock(cursor.selectionStart()).blockNumber() + 1
            end = document.findBlock(max(cursor.selectionStart(), cursor.selectionEnd() - 1)).blockNumber() + 1
            key = str(self.active_path) + f' (L{start}–L{end})'
            content = f'文件：{self.active_path}\n行号：{start}–{end}\n\n' + cursor.selectedText().replace('\u2029', '\n')
            self._attach_text(key, content)
        elif self._preview_kind == 'text' and self.metadata.text().endswith('仅显示前 2 MB'):
            self.host._set_status('文件较大，请选取需要讨论的代码后加入对话')
        else:
            self.host._add_files([str(self.active_path)])

    def _patch_text(self):
        if not self.change_rows:
            return ''
        source = ('当前会话', 'Git 工作区', '本轮')[self.change_source.currentIndex()]
        return source + '文件变更\n\n' + '\n\n'.join(row[3] for row in self.change_rows)

    def export_patch(self):
        if not self.change_rows or self._root is None:
            self.host._set_status('当前没有可另存的变更', timeout_ms=2200)
            return
        name = ('session-changes.patch', 'git-working-tree.patch', 'turn-changes.patch')[self.change_source.currentIndex()]
        target, _ = QFileDialog.getSaveFileName(
            self.host, '另存变更补丁', str(self._root / name), 'Patch (*.patch);;所有文件 (*)')
        if not target:
            return
        try:
            Path(target).write_text(self._patch_text(), encoding='utf-8')
        except OSError as exc:
            self.host._set_status('另存补丁失败：' + str(exc))
        else:
            self.host._set_status('变更已另存为补丁', timeout_ms=2200)

    def attach_changes(self):
        content = self._patch_text()
        if not content:
            return
        source = ('当前会话', 'Git 工作区', '本轮')[self.change_source.currentIndex()]
        self._attach_text(str(self._root / (source + '变更.patch')), content)

    def _select_change(self, index):
        if 0 <= index < len(self.change_rows):
            self.diff.set_patch(self.change_rows[index][3])

    def _image_controls(self, enabled):
        for widget in (self.zoom_in, self.zoom_out, self.fit_button, self.save_button, self.zoom_label):
            widget.setVisible(enabled)
        self.previous.setVisible(enabled)
        self.next.setVisible(enabled)
        self.previous.setEnabled(enabled and len(self.neighbors) > 1)
        self.next.setEnabled(enabled and len(self.neighbors) > 1)

    def _size_image(self):
        if self._image is None:
            return
        viewport = self.image_scroll.viewport().size()
        factor = min(1.0, max(1, viewport.width() - 48) / self._image.width(),
                     max(1, viewport.height() - 48) / self._image.height()) if self.fit else 1.0
        factor *= self.zoom / 100
        width, height = round(self._image.width() * factor), round(self._image.height() * factor)
        canvas_width, canvas_height = max(viewport.width(), width + 48), max(viewport.height(), height + 48)
        self.canvas.resize(canvas_width, canvas_height)
        self.canvas.target = QRectF((canvas_width - width) / 2, (canvas_height - height) / 2, width, height)
        self.zoom_label.setText("适应" if self.fit and self.zoom == 100 else f"{self.zoom}%")
        self.canvas.update()

    def alter_zoom(self, delta):
        self.zoom = max(10, min(400, self.zoom + delta))
        self._size_image()

    def toggle_fit(self):
        self.fit, self.zoom = not self.fit, 100
        self._size_image()

    def step_image(self, direction):
        if self.active_path in self.neighbors:
            self.open_file(self.neighbors[(self.neighbors.index(self.active_path) + direction) % len(self.neighbors)])

    def save_image(self):
        if self._preview_kind != "image" or self.active_path is None:
            return
        target, _ = QFileDialog.getSaveFileName(self.host, "图片另存为", str(self.active_path))
        if not target or Path(target).resolve() == self.active_path:
            return
        try:
            shutil.copyfile(self.active_path, target)
        except OSError as exc:
            self.host._set_status("保存图片失败：" + str(exc))
        else:
            self.host._set_status("图片已保存", timeout_ms=3000)

    def eventFilter(self, watched, event):
        if watched is self.image_scroll.viewport():
            if event.type() == QEvent.Type.Resize:
                QTimer.singleShot(0, self, self._size_image)
            elif event.type() == QEvent.Type.Wheel and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                self.alter_zoom(10 if event.angleDelta().y() > 0 else -10)
                return True
        return super().eventFilter(watched, event)

    def showEvent(self, event):
        super().showEvent(event)
        self._fit_divider()

    def _fit_divider(self):
        self.divider.setGeometry(0, 0, 1, self.height())
        self.divider.raise_()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_divider()
        self._sync_explorer()
        self.metadata.setVisible(self._preview_kind is not None and not self._showing_changes)
        self.viewer_name.setVisible(self.pages.currentWidget() is self.home or self._showing_changes)
        self.workbench_title.hide()

    def shutdown(self):
        self._closed = True
        self.poll_timer.stop()
        self.search_timer.stop()
        for kind in self._tickets:
            self._invalidate(kind)
        self.hide()
