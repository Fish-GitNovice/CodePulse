"""Embedded file explorer, previews and session changes beside the conversation."""
from __future__ import annotations

from pathlib import Path
import hashlib
import shutil

from PySide6.QtCore import QByteArray, QDir, QEvent, QRectF, QSize, Qt, QThreadPool, QTimer, Slot
from PySide6.QtGui import QColor, QIcon, QKeySequence, QPainter, QPixmap, QShortcut, QSyntaxHighlighter, QTextCharFormat
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QFileDialog, QFileSystemModel, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QPlainTextEdit, QPushButton, QScrollArea,
    QSizePolicy, QSplitter, QStackedWidget, QTabBar, QTreeView, QVBoxLayout, QWidget,
)

from . import desktop_theme as theme
from . import desktop_typography as typography
from .desktop_typography import text_font
from .desktop_wallpaper import bounded_number
from .desktop_workspace_data import (
    IMAGE_SUFFIXES, WorkspaceJob, file_stamp, read_preview, search_files, session_changes,
)

WORKSPACE_MIN_WIDTH = 300
WORKSPACE_MAX_WIDTH = 720
WORKSPACE_MAX_RATIO = .5
CHAT_MIN_WIDTH = 450

ICONS = {
    "workspace": '<rect x="3" y="4" width="18" height="16" rx="3"/><path d="M15 4v16"/>',
    "tree": '<rect x="3" y="4" width="18" height="16" rx="3"/><path d="M9 4v16"/>',
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "minus": '<path d="M5 12h14"/>',
    "close": '<path d="M6 6l12 12M18 6 6 18"/>',
    "fit": '<path d="M8 3H4v4m12-4h4v4M4 17v4h4m12-4v4h-4"/>',
    "save": '<path d="M12 3v12m-5-5 5 5 5-5M4 18v3h16v-3"/>',
    "refresh": '<path d="M20 7v5h-5M4 17v-5h5M6 7a7 7 0 0 1 12-2l2 3M4 16l2 3a7 7 0 0 0 12-2"/>',
    "folder": '<path d="M3 7V5h7l2 3h9v12H3Z"/>',
    "image": '<rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="8" cy="8" r="1.5"/><path d="m4 18 5-5 3 3 3-5 6 8"/>',
    "code": '<path d="m9 7-5 5 5 5m6-10 5 5-5 5M13.5 4l-3 16"/>',
    "file": '<path d="M5 3h9l5 5v13H5zM14 3v5h5"/>',
    "changes": '<path d="M6 4v11a4 4 0 0 0 4 4h8M6 9h6a4 4 0 0 1 4 4v6"/><circle cx="6" cy="4" r="2"/><circle cx="18" cy="19" r="2"/>',
    "search": '<circle cx="10" cy="10" r="6"/><path d="m15 15 5 5"/>',
    "list": '<path d="M9 6h12M9 12h12M9 18h12M3 6h1M3 12h1M3 18h1"/>',
}


def icon(kind, color, dpr=1.0):
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" '
           f'fill="none" stroke="{color}" stroke-width="1.6" stroke-linecap="round" '
           f'stroke-linejoin="round">{ICONS[kind]}</svg>')
    pixmap = QPixmap(round(18 * dpr), round(18 * dpr))
    pixmap.setDevicePixelRatio(dpr)
    pixmap.fill(Qt.GlobalColor.transparent)
    with QPainter(pixmap) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        # Render in logical coordinates; the pixmap's DPR supplies the physical
        # scaling. An implicit viewport clips the right/bottom at 125% and up.
        QSvgRenderer(QByteArray(svg.encode())).render(painter, QRectF(0, 0, 18, 18))
    return QIcon(pixmap)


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


class WorkspaceFileModel(QFileSystemModel):
    """Use the same small outline icons on every platform."""

    def __init__(self, parent):
        super().__init__(parent)
        self.dark = theme.is_dark()
        self.icons = {}

    def path_icon(self, path, directory=False):
        suffix = Path(path).suffix.lower()
        kind = "folder" if directory else "image" if suffix in IMAGE_SUFFIXES else "code" if suffix in {
            ".py", ".js", ".ts", ".tsx", ".jsx", ".json", ".yaml", ".toml", ".html", ".css", ".md", ".ini"
        } else "file"
        color = ({"folder": "#a99acf", "image": "#cf86bc", "code": "#8c9fd6", "file": "#a3a6bc"} if self.dark else
                 {"folder": "#7a7198", "image": "#a35e98", "code": "#6b7eb2", "file": "#818995"})[kind]
        key = (kind, color, self.parent().devicePixelRatioF())
        if key not in self.icons:
            self.icons[key] = icon(kind, color, key[2])
        return self.icons[key]

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if index.isValid() and index.column() == 0 and role == Qt.ItemDataRole.DecorationRole:
            return self.path_icon(self.filePath(index), self.isDir(index))
        return super().data(index, role)


class DiffHighlighter(QSyntaxHighlighter):
    dark = True

    def highlightBlock(self, text):
        green, red, purple = (("#54cda0", "#ef8590", "#a794e9") if self.dark else
                              ("#267b50", "#b8404f", "#7055aa"))
        color = (green if text.startswith("+") else red if text.startswith("-")
                 else purple if text.startswith("@@") else None)
        if color:
            fmt = QTextCharFormat()
            fmt.setForeground(QColor(color))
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
        self.setStyleSheet("QSplitter::handle { background:transparent; } QSplitter::handle:hover { background:#aa93f2; }")
        self.splitterMoved.connect(self._moved)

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
        self.explorer_enabled = host._settings.value("workspace/explorer", True, type=bool)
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
        self.toggle_button.setToolTip("打开右侧文件工作区 (Ctrl+B)")
        self.toggle_button.setAccessibleName("打开右侧文件工作区")
        QShortcut(QKeySequence("Ctrl+B"), host, activated=self.toggle_button.click)
        escape = QShortcut(QKeySequence("Escape"), self, activated=lambda: self.set_open(False))
        escape.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.refresh_toggle_icon()
        host.main_stack.currentChanged.connect(self.sync_visibility)
        self.requested_open = host._settings.value("workspace/open", False, type=bool)
        self.toggle_button.setChecked(self.requested_open)

    def paintEvent(self, event):
        from .desktop_glass import paint_panel_surface

        with QPainter(self) as painter:
            paint_panel_surface(self, painter, "sidebar")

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
        header = QWidget()
        header.setObjectName("workspaceHeader")
        header.setFixedHeight(40)
        row = QHBoxLayout(header)
        row.setContentsMargins(5, 4, 5, 4)
        row.setSpacing(2)
        self.tabs = QTabBar()
        self.tabs.setExpanding(False)
        self.tabs.setUsesScrollButtons(True)
        self.tabs.setElideMode(Qt.TextElideMode.ElideMiddle)
        self.tabs.setTabsClosable(False)
        self.tabs.setDrawBase(False)
        self.tabs.setIconSize(QSize(14, 14))
        self.tabs.setMinimumWidth(0)
        self.tabs.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.tabs.addTab("0 个文件已更改")
        self.tabs.setTabButton(0, QTabBar.ButtonPosition.RightSide, None)
        row.addWidget(self.tabs)
        self.open_button = self._tool("plus", "打开本地文件", self.choose_files, row)
        row.addStretch(1)
        self.explorer_button = self._tool("tree", "显示 / 隐藏项目目录", self.toggle_explorer, row)
        outer.addWidget(header)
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
        self.project_mark = QLabel()
        self.project_mark.setObjectName("workspaceProjectMark")
        self.project_mark.setFixedSize(27, 27)
        self.project_mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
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
        self.tree.setIconSize(QSize(15, 15))
        self.tree.setAnimated(False)
        self.tree.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        for index in range(1, 4):
            self.tree.hideColumn(index)
        self.tree.clicked.connect(self._tree_clicked)
        self.tree.activated.connect(self._tree_clicked)
        self.results = QListWidget()
        self.results.setWordWrap(False)
        self.results.setIconSize(QSize(15, 15))
        self.results.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.results.itemClicked.connect(lambda item: self.open_file(item.data(Qt.ItemDataRole.UserRole)))
        self.results.itemActivated.connect(lambda item: self.open_file(item.data(Qt.ItemDataRole.UserRole)))
        self.file_views = QStackedWidget()
        self.file_views.addWidget(self.tree)
        self.file_views.addWidget(self.results)
        column.addWidget(self.file_views, 1)
        self.tree_status = QLabel("项目文件")
        self.tree_status.setObjectName("workspaceMuted")
        column.addWidget(self.tree_status)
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
        view.addWidget(self.viewer_bar)
        self.pages = QStackedWidget()
        view.addWidget(self.pages, 1)
        self.empty = QLabel("从左侧目录选择图片或文件\n\n在这里预览，聊天可继续进行")
        self.empty.setObjectName("workspaceEmpty")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setWordWrap(True)
        self.pages.addWidget(self.empty)
        self.text = QPlainTextEdit()
        self.text.setObjectName("workspaceText")
        self.text.setReadOnly(True)
        self.text.setFont(text_font(12, mono=True))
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
        change_layout = QVBoxLayout(self.changes_page)
        change_layout.setContentsMargins(14, 15, 14, 10)
        self.changes_caption = QLabel("本会话的文件变更 · 相对最早保留的检查点")
        self.changes_caption.setWordWrap(True)
        self.changes_caption.setObjectName("workspaceMuted")
        change_layout.addWidget(self.changes_caption)
        self.change_list = QListWidget()
        self.change_list.setMaximumHeight(190)
        self.change_list.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.change_list.currentRowChanged.connect(self._select_change)
        change_layout.addWidget(self.change_list)
        self.diff = QPlainTextEdit()
        self.diff.setReadOnly(True)
        self.diff.setFont(text_font(12, mono=True))
        self.diff.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.diff.setPlaceholderText("当前会话暂无文件变更")
        self.diff_highlighter = DiffHighlighter(self.diff.document())
        change_layout.addWidget(self.diff, 1)
        self.pages.addWidget(self.changes_page)
        footer = QWidget()
        footer.setObjectName("workspaceFooter")
        foot = QHBoxLayout(footer)
        foot.setContentsMargins(10, 4, 7, 4)
        foot.setSpacing(7)
        self.path_label = QLabel()
        self.path_label.setMinimumWidth(0)
        self.path_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.path_label.setTextFormat(Qt.TextFormat.PlainText)
        foot.addWidget(self.path_label, 1)
        self.previous = QPushButton("上一张")
        self.next = QPushButton("下一张")
        self.previous.clicked.connect(lambda: self.step_image(-1))
        self.next.clicked.connect(lambda: self.step_image(1))
        foot.addWidget(self.previous)
        foot.addWidget(self.next)
        view.addWidget(footer)
        self.body.addWidget(self.viewer)
        self.body.setStretchFactor(1, 1)
        self.body.setSizes([262, 558])
        self._image_controls(False)
        self.pages.setCurrentWidget(self.empty)
        self.tabs.currentChanged.connect(self._tab_changed)
        self.tabs.tabBarClicked.connect(lambda index: self._tab_changed(0) if index == 0 else None)
        self.tabs.tabCloseRequested.connect(self.close_tab)

    def apply_palette(self):
        self.dark = theme.is_dark()
        elevated, ink, muted, border, hover = (
            ("rgba(255,255,255,18)", "#eeedfa", "#a3a6bc", "rgba(190,194,220,45)", "rgba(255,255,255,25)") if self.dark else
            ("rgba(255,255,255,100)", "#222633", "#818995", "rgba(100,115,140,45)", "rgba(100,120,150,22)"))
        selection = "rgba(153,133,244,65)" if self.dark else "rgba(153,133,244,45)"
        accent = "#b49bea" if self.dark else "#8363ba"
        self.setStyleSheet(f"""
            QWidget#fileWorkspace {{ background:transparent; color:{ink}; border-left:1px solid {border}; }}
            #fileWorkspace QWidget {{ color:{ink}; background:transparent; font-size:12px; font-weight:400; border:0; }}
            #fileWorkspace #workspaceHeader, #fileWorkspace #workspaceViewerBar {{ border-bottom:1px solid {border}; }}
            #fileWorkspace #workspaceExplorer {{ background:transparent; border-right:1px solid {border}; }}
            #fileWorkspace #workspaceFooter {{ border-top:1px solid {border}; }}
            #fileWorkspace #workspaceMuted, #fileWorkspace #workspaceFooter QLabel {{ color:{muted}; font-size:11px; }}
            #fileWorkspace #workspaceEmpty {{ color:{muted}; padding:24px; font-size:13px; }}
            #fileWorkspace #workspaceProjectMark {{ background:{elevated}; border-radius:7px; color:{muted}; font-size:19px; }}
            #fileWorkspace QPushButton {{ padding:3px; border-radius:6px; color:{muted}; }}
            #fileWorkspace QPushButton:hover {{ background:{hover}; color:{ink}; }}
            #fileWorkspace QPushButton:disabled {{ color:{muted}; }}
            #fileWorkspace QLineEdit {{ background:{elevated}; border:1px solid {border}; border-radius:8px; padding:6px; }}
            #fileWorkspace QLineEdit:focus {{ border-color:#aa93f2; }}
            #fileWorkspace QTreeView, #fileWorkspace QListWidget {{ background:transparent; outline:0; }}
            #fileWorkspace QTreeView::item, #fileWorkspace QListWidget::item {{ height:27px; border-radius:5px; padding-right:4px; }}
            #fileWorkspace QTreeView::item:hover, #fileWorkspace QListWidget::item:hover {{ background:{hover}; }}
            #fileWorkspace QTreeView::item:selected, #fileWorkspace QListWidget::item:selected {{ background:{selection}; color:{ink}; border-left:2px solid {accent}; }}
            #fileWorkspace QPlainTextEdit {{ background:transparent; color:{ink}; selection-background-color:#6854a0; padding:12px; }}
            #fileWorkspace QTabBar {{ border:0; background:transparent; }}
            #fileWorkspace QTabBar::tab {{ background:transparent; color:{muted}; padding:6px 9px; border-radius:6px; max-width:180px; }}
            #fileWorkspace QTabBar::tab:selected {{ background:{elevated}; color:{ink}; }}
            #fileWorkspace QTabBar::tab:hover {{ background:{hover}; }}
            #fileWorkspace QScrollBar:vertical {{ background:transparent; width:7px; }}
            #fileWorkspace QScrollBar:horizontal {{ background:transparent; height:7px; }}
            #fileWorkspace QScrollBar::handle {{ background:{border}; border-radius:3px; min-height:22px; min-width:22px; }}
            #fileWorkspace QScrollBar::add-line, #fileWorkspace QScrollBar::sub-line {{ width:0; height:0; }}
            #fileWorkspace QScrollBar::add-page, #fileWorkspace QScrollBar::sub-page {{ background:transparent; }}
        """)
        self.canvas.dark = self.dark
        self.canvas.update()
        self.diff_highlighter.dark = self.dark
        self.diff_highlighter.rehighlight()
        self.file_model.dark = self.dark
        self.project_mark.setPixmap(icon("list", muted, self.devicePixelRatioF()).pixmap(QSize(16, 16)))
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
        self.toggle_button.setIcon(icon("workspace", typography.INK, self.host.devicePixelRatioF()))
        theme.style_widget(self.toggle_button,
                           "QPushButton { background:transparent; border:0; border-radius:7px; } "
                           "QPushButton:hover { background:rgba(125,125,160,35); } "
                           "QPushButton:checked { background:rgba(153,133,244,65); }")

    def sync_theme(self):
        if self.dark != theme.is_dark():
            self.apply_palette()

    def toggle_explorer(self):
        self.explorer_enabled = not self.explorer.isVisible()
        self.host._settings.setValue("workspace/explorer", self.explorer_enabled)
        self.explorer.setVisible(self.explorer_enabled)
        self.body.setSizes([min(240, self.width() // 2), max(1, self.width() - 240)])

    def set_open(self, opened):
        self.requested_open = bool(opened)
        self.host._settings.setValue("workspace/open", self.requested_open)
        if self.toggle_button.isChecked() != self.requested_open:
            self.toggle_button.setChecked(self.requested_open)
        description = "收起右侧文件工作区" if self.requested_open else "打开右侧文件工作区"
        self.toggle_button.setAccessibleName(description)
        self.toggle_button.setToolTip(description + " (Ctrl+B)")
        self.sync_visibility()

    def sync_visibility(self, *_):
        if self._closed:
            return
        was_hidden = self.isHidden()
        visible = (not self._closed and self.requested_open
                   and self.host.main_stack.currentWidget() is self.host.chat_panel)
        self.setVisible(visible)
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
        splitter = getattr(self.host, "workspace_splitter", None)
        if splitter is not None:
            splitter.reflow()
        # 面板显隐会改变会话列的宽度，输入卡片与对话区必须**同一帧**跟上。
        # 只排一次延迟重排，会先按旧几何画出一帧再跳过去——这正是收起面板时
        # 看得见的第二段闪烁。真正改变可见性时才同步排一次，避免重复劳动。
        if (not was_hidden) != visible:
            self.host._layout_stage()
        QTimer.singleShot(0, self.host, self.host._layout_stage)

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
            self.tree.setRootIndex(self.file_model.setRootPath(str(root)))
            self.tree_status.setText("项目文件 · " + root.name)
            self._showing_changes = False
            self._image_controls(False)
            self.viewer_name.setText("文件预览")
            self.empty.setText("从左侧目录选择图片或文件\n\n在这里预览，聊天可继续进行")
            self.metadata.clear()
            self.path_label.clear()
            self.pages.setCurrentWidget(self.empty)
        if context != self._context:
            self._context = context
            self._changes_cache = {}
            self._invalidate("changes")
            self.change_rows = []
            self.change_list.clear()
            self.diff.clear()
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
                self.tree_status.setText("搜索失败：" + error)
                return
            paths, limited = result
            for path in paths:
                item = QListWidgetItem(path.relative_to(self._root).as_posix())
                item.setIcon(self.file_model.path_icon(path))
                item.setData(Qt.ItemDataRole.UserRole, path)
                item.setToolTip(str(path))
                self.results.addItem(item)
            self.tree_status.setText(f"{len(paths)} 个文件" + (" · 结果已截断，请缩小范围" if limited else ""))
        elif kind == "neighbors":
            self.neighbors = result or []
            self._image_controls(self._preview_kind == "image")
        elif kind == "preview":
            if error:
                self._preview_kind = None
                self._image_controls(False)
                self.empty.setText("无法预览\n" + error)
                self.pages.setCurrentWidget(self.empty)
                return
            self._preview_kind = result["kind"]
            self._image_controls(self._preview_kind == "image")
            if result["kind"] == "image":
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
                self.metadata.setText(f'{result["size"]:,} 字节')
                self.path_label.setText(str(self.active_path) + (" · 仅显示前 2 MB" if result["truncated"] else ""))
        elif kind == "changes":
            if error:
                self.changes_caption.setText("读取变更失败：" + error)
                return
            rows, omitted = result
            caption = "本会话的文件变更 · 相对最早保留的检查点"
            self.changes_caption.setText(caption + (f"\n{omitted} 个大文件、二进制或不可读文件未计入" if omitted else ""))
            self.tabs.setTabText(0, f"{len(rows)} 个文件已更改")
            if rows == self.change_rows:
                return
            selected = self.change_list.currentRow()
            self.change_rows = rows
            self.change_list.clear()
            self.tabs.setTabText(0, f"{len(rows)} 个文件已更改")
            for name, added, removed, _ in rows:
                item = QListWidgetItem(f"{name}    +{added}  −{removed}")
                item.setToolTip(name)
                self.change_list.addItem(item)
            if rows:
                self.change_list.setCurrentRow(min(max(0, selected), len(rows) - 1))
            else:
                self.diff.clear()

    def _tree_clicked(self, index):
        if index.isValid() and not self.file_model.isDir(index):
            self.open_file(self.file_model.filePath(index))

    def _search_changed(self, text):
        self._invalidate("search")
        self.results.clear()
        self.file_views.setCurrentWidget(self.results if text.strip() else self.tree)
        self.tree_status.setText("正在搜索…" if text.strip() else "项目文件")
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
        self._showing_changes = index <= 0
        if index <= 0:
            self.viewer_name.setText("工作区变更")
            self.path_label.setText("本会话 · 项目内文件")
            self.pages.setCurrentWidget(self.changes_page)
            if hasattr(self, "poll_timer") and not self.isHidden():
                self._load_changes()
        elif index <= len(self.paths):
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
        self.active_path = path
        self.host._settings.setValue(self._preview_key(), str(path))
        self._reveal_file(path)
        self._preview_stamp = file_stamp(path)
        self._preview_kind = None
        self._image = self.canvas.image = None
        self.neighbors = []
        self._image_controls(False)
        self.metadata.clear()
        self.viewer_name.setText(path.name)
        self.viewer_name.setToolTip(str(path))
        self.path_label.setText(str(path))
        self.path_label.setToolTip(str(path))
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
        root, session_id, _generation = self._context
        cache = self._changes_cache
        self._submit("changes", lambda cancel: session_changes(root, session_id, cancel, cache))

    def _select_change(self, index):
        if 0 <= index < len(self.change_rows):
            self.diff.setPlainText(self.change_rows[index][3])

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

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.explorer.setVisible(self.explorer_enabled and self.width() >= 520)
        self.metadata.setVisible(self.viewer.width() >= 420)

    def shutdown(self):
        self._closed = True
        self.poll_timer.stop()
        self.search_timer.stop()
        for kind in self._tickets:
            self._invalidate(kind)
        self.hide()
