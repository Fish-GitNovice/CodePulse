"""Embedded file explorer, previews and session changes beside the conversation."""
from __future__ import annotations

from pathlib import Path
from contextlib import nullcontext
import shutil
import time

from PySide6.QtCore import (QDir, QEvent, QPoint, QRect, QRectF, QSize, Qt,
                            QThreadPool, QTimer, Slot)
from PySide6.QtGui import (QFont, QKeySequence, QPainter, QShortcut)
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QFileSystemModel, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QPushButton, QSizePolicy, QStackedWidget, QTabBar, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_scaling import ABSOLUTE_TEXT
from codepulse.font_catalog import UI_FONT_STACK_CSS, WORKSPACE_MONO_FONT_STACK_CSS
from codepulse.desktop.theme.desktop_ui import navigation_font
from codepulse.desktop.theme.desktop_typography import set_ui_height, set_ui_size, text_font, workspace_mono_font
from codepulse.desktop.theme.svg_icon import svg_pixmap as svg_pixmap
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, PopupToggle, popup_open
from codepulse.desktop.theme.desktop_tooltip import anchored_position
from codepulse.desktop.theme.desktop_icon_spin import attach_spinner, spinner_for
from codepulse.desktop.workspace.desktop_diff import DiffStatsLabel
from codepulse.desktop.theme.desktop_scrollbars import (
    RevealListWidget, RevealPlainTextEdit, RevealScrollArea, RevealScrollBar, reveal_scrollbar_style,
)
from codepulse.desktop.workspace.desktop_file_icons import file_icon_kind
from codepulse.desktop.workspace.desktop_workspace_widgets import (
    ChangeScopeSegmentBar, CodeFind, CrispTextLabel, WorkbenchChangeDelegate, WorkbenchHome, WorkspaceBrowser, WorkspaceCode, WorkspaceResults, WorkspaceTerminal, WorkspaceTree,
    drop_item_focus_ring,
)
from codepulse.glass.surface import window_corner_radius, window_surface_path
from codepulse.glass.controls import flat_button
from codepulse.desktop.workspace.desktop_workspace_data import (
    DOCUMENT_SUFFIXES, IMAGE_SUFFIXES, INLINE_VIDEO_SUFFIXES, WorkspaceJob, file_stamp, find_git_root,
    read_preview, search_files,
)
from codepulse.desktop.workspace.desktop_workspace_changes import WorkspaceChangesController
from codepulse.desktop.workspace.desktop_workspace_panes import (
    CHAT_MIN_WIDTH as CHAT_MIN_WIDTH,
    CanvasPane as CanvasPane,
    CanvasSplitter as CanvasSplitter,
    DiffHighlighter as DiffHighlighter,
    DocumentPreview as DocumentPreview,
    EDGE_FADE_PX as EDGE_FADE_PX,
    EDGE_HOVER_KEEP as EDGE_HOVER_KEEP,
    GIT_MUTATING_TOOLS as GIT_MUTATING_TOOLS,
    HTML_SUFFIXES as HTML_SUFFIXES,
    ICONS as ICONS,
    ImageCanvas as ImageCanvas,
    LEGACY_PANEL_FLOOR as LEGACY_PANEL_FLOOR,
    MAX_RICH_MARKDOWN_CHARS as MAX_RICH_MARKDOWN_CHARS,
    PANEL_WIDTH_SCHEME as PANEL_WIDTH_SCHEME,
    SESSION_SOURCE as SESSION_SOURCE,
    TURN_SOURCE as TURN_SOURCE,
    WORKSPACE_COLLAPSE_PULL as WORKSPACE_COLLAPSE_PULL,
    WORKSPACE_CORNER_RADIUS as WORKSPACE_CORNER_RADIUS,
    WORKSPACE_DEFAULT_SHARE as WORKSPACE_DEFAULT_SHARE,
    WORKSPACE_MIN_WIDTH as WORKSPACE_MIN_WIDTH,
    WORKSPACE_RESIZE_GRIP as WORKSPACE_RESIZE_GRIP,
    WORKSPACE_SNAP_DISTANCE as WORKSPACE_SNAP_DISTANCE,
    WorkbenchTabs as WorkbenchTabs,
    WorkspaceEdge as WorkspaceEdge,
    WorkspaceFileModel as WorkspaceFileModel,
    WorkspaceFiles as WorkspaceFiles,
    WorkspaceHandle as WorkspaceHandle,
    WorkspaceSplitter as WorkspaceSplitter,
    _AccordionChevron as _AccordionChevron,
    _BAND_DARK_COLORS as _BAND_DARK_COLORS,
    _ChangeAccordionHeader as _ChangeAccordionHeader,
    _ChangesPromptPage as _ChangesPromptPage,
    _DEFAULT_READ_PREVIEW as _DEFAULT_READ_PREVIEW,
    _FilterCapsule as _FilterCapsule,
    _HairlineSplitter as _HairlineSplitter,
    _HairlineSplitterGrip as _HairlineSplitterGrip,
    _HairlineSplitterHandle as _HairlineSplitterHandle,
    _NEVER_CANCEL as _NEVER_CANCEL,
    _PREVIEW_CACHE_ENTRY_LIMIT as _PREVIEW_CACHE_ENTRY_LIMIT,
    _PREVIEW_CACHE_MAX_BYTES as _PREVIEW_CACHE_MAX_BYTES,
    _PREVIEW_CACHE_MAX_ENTRIES as _PREVIEW_CACHE_MAX_ENTRIES,
    _PREVIEW_LOADING_DELAY_MS as _PREVIEW_LOADING_DELAY_MS,
    _PaneHeaderBar as _PaneHeaderBar,
    _SYNC_FAST_TEXT_LIMIT as _SYNC_FAST_TEXT_LIMIT,
    _TabEdgeFadeOverlay as _TabEdgeFadeOverlay,
    _TabStripViewport as _TabStripViewport,
    _ViewportTransparencyGuard as _ViewportTransparencyGuard,
    _WORKSPACE_FILTER_EVENTS as _WORKSPACE_FILTER_EVENTS,
    _bounded_markdown_preview as _bounded_markdown_preview,
    _build_svg_icon as _build_svg_icon,
    _diff_band_token_formats as _diff_band_token_formats,
    _hairline_fade as _hairline_fade,
    _make_viewport_transparent as _make_viewport_transparent,
    _render_pixmap as _render_pixmap,
    default_panel_width as default_panel_width,
    icon as icon,
    icon_pixmap as icon_pixmap,
    is_html_file as is_html_file,
    paint_icon as paint_icon,
    svg_icon as svg_icon,
    workspace_outline_path as workspace_outline_path,
)


class FileWorkspace(QWidget):
    # 标签页种类。图标按种类取，所以每张标签页一眼能看出开的是什么。
    TAB_HOME = "home"          # 新标签页：空面板上的四个动作
    TAB_CHANGES = "changes"    # 本会话的改动（Git 提交进度不在这里）
    TAB_FILE = "file"          # 文件预览（载荷是 Path）
    TAB_WORKSPACE = "workspace"  # 完整项目文件树
    TAB_BROWSER = "browser"      # 内嵌浏览器
    TAB_TERMINAL = "terminal"    # 持久化 PTY 终端
    TAB_BACKGROUND = "background"  # 后台任务的只读输出（载荷是 terminal id）
    TAB_SUBAGENT = "subagent"      # 子智能体运行态与产出详情（载荷是 task id）
    # 这些页没有查看栏要维护，左侧目录默认也不展开（要展开按目录按钮）。
    PLAIN_TABS = (TAB_HOME, TAB_WORKSPACE, TAB_BROWSER, TAB_TERMINAL, TAB_BACKGROUND, TAB_SUBAGENT)

    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.setObjectName("fileWorkspace")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        # 唯一的下限：拖动、Qt 的物理最小宽度、`width_limits()` 都是同一个 360。
        self.setMinimumWidth(WORKSPACE_MIN_WIDTH)
        self.setMaximumWidth(16_777_215)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        # 主题与字号切换的延迟边界：面板藏在屏幕外时（聊天模式的常态），refresh_widgets
        # 与字号缩放不要再下钻这棵 174+ 控件的子树逐个重抛光；showEvent 里一次性补齐。
        self.setProperty('_codepulseDeferredTheme', True)
        self.dark = theme.is_dark()
        from codepulse.desktop.theme.desktop_scaling import mark_deferred_typography
        mark_deferred_typography(self)
        self.explorer_enabled = False
        self._compact_explorer = False
        self._home_tree = False
        self._explorer_width = max(160, min(360, host._settings.value(
            "workspace/explorer_width", 200, type=int)))
        self._syncing_explorer = False
        self._root = None
        self._context = None
        self._closed = False
        self._jobs = {}
        self._tickets = {"preview": 0, "search": 0, "changes": 0, "commit_menu": 0, "push": 0, "restore": 0}
        self._commit_menu_state = None
        self._pushing = False
        self._change_scope = 'session'
        self._scope_cache = {}
        self._scope_selection = {}
        self._change_ticket_scopes = {}
        self.paths = []
        self._project_previews = {}
        self.active_path = None
        # 运行中交付的成品：右栏要等这一轮说完再自动展开（见
        # `reveal_pending_output`），否则成品面板会和还挂着阶段行的对话并排出现。
        self._pending_output = None
        self._preview_stamp = None
        self._preview_kind = None
        self._preview_cache = {}
        self._preview_cache_bytes = 0
        self._pending_preview_path = None
        self._preview_loading_timer = QTimer(self)
        self._preview_loading_timer.setSingleShot(True)
        self._preview_loading_timer.setInterval(_PREVIEW_LOADING_DELAY_MS)
        self._preview_loading_timer.timeout.connect(self._show_preview_loading)
        # `.html` 的「预览」另走 Chromium（见 `_html_page`）：首个网页产物打开时
        # 才创建，没用过网页的人不必为它付启动开销；启动期 `warm_html_preview()` 可提前就位。
        self._html_preview_page = None
        self._html_warmed = False
        self._image = None
        self.fit, self.zoom = True, 100
        self.change_rows = []
        self._changes_cache = {}
        self._turn_changes = None
        self._turn_title = ''
        self._showing_changes = False
        self.expanded = False
        self._live_resizing = False
        self._changes = WorkspaceChangesController(self)
        self._build()
        self._palette_pending = True
        self._animation_palette = theme.animation_enabled()
        self.canvas.dark = self.dark
        self.diff_highlighter.dark = self.dark
        self.file_model.dark = self.dark
        self.hide()
        self.poll_timer = QTimer(self)
        self.poll_timer.setInterval(1800)
        self._last_git_changes_at = 0.0
        self.poll_timer.timeout.connect(lambda: self.sync_context(from_poll=True))
        self.search_timer = QTimer(self)
        self.search_timer.setSingleShot(True)
        self.search_timer.setInterval(180)
        self.search_timer.timeout.connect(self._search)
        self.toggle_button = flat_button('', None, 'workspaceToggle', size=28,
                                        focus_policy=Qt.FocusPolicy.TabFocus, radius=14)
        self.toggle_button.setCheckable(True)
        self.toggle_button.toggled.connect(self.set_open)
        self.toggle_button.setToolTip("右侧栏 · Ctrl+B")
        self.toggle_button.setAccessibleName("打开右侧栏")
        QShortcut(QKeySequence("Ctrl+B"), host, activated=self.toggle_button.click)
        escape = QShortcut(QKeySequence("Escape"), self, activated=self._escape)
        escape.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.refresh_toggle_icon()
        host.main_stack.currentChanged.connect(self.sync_visibility)
        # Panel visibility belongs to this window, not the next application launch.
        self.requested_open = False
        host._settings.remove("workspace/open")
        host.installEventFilter(self)

    def paintEvent(self, event):
        # 文件面板贴着窗口右缘，底边一直到窗口右下角；按矩形填充会把那个
        # 圆角盖成直角（四个角不一致的第二个来源）。
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, bool(window_corner_radius(self)))
            if theme.animation_enabled():
                painter.setClipPath(window_surface_path(self))
                # 壁纸整块只采一次，染色只铺头带以下：过去先整块铺染色、再让
                # 头部重采一遍壁纸把头带的染色"洗掉"，等于每帧多采一次样。
                # 逐像素结果与原来完全一致。
                header_height = self.header.height()
                drawn = False
                try:
                    drawn = theme.paint_animation_backdrop(self, painter, self.rect(), 0)
                except Exception:
                    # 采样失败（壁纸图还没就绪、窗口正在改尺寸）不能把整块面板留成
                    # "什么都没画"：半透明窗口会直接把桌面透出来，比底色难看一百倍。
                    drawn = False
                if drawn:
                    if header_height < self.height():
                        theme.paint_surface(painter,
                                            QRectF(0, header_height, self.width(),
                                                   self.height() - header_height), 0,
                                            fill=theme.animation_surface_color(), border=None)
                else:
                    # 没采到壁纸（动画主题但特效未激活的过渡态）：先铺一层不透明底，
                    # 再叠那层半透明染色。只铺染色的话底下是通明的，一样漏桌面。
                    painter.fillRect(self.rect(), theme.token_color("canvas"))
                    theme.paint_surface(painter, QRectF(self.rect()), 0,
                                        fill=theme.animation_surface_color(), border=None)
                # 轮廓单独画：左上角圆角（对话列那侧），其余三角直角。走
                # `paint_surface(radius=0)` 会把左上角也画成直角——用户截的就是它。
                painter.setPen(theme.border_pen('border_strong'))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawPath(workspace_outline_path(painter, self.rect()))
                # The tab strip continues the same wallpaper as the title bar;
                # keep the card tint in the content pane below that shared row.
                from codepulse.glass.surface import paint_effects_header
                paint_effects_header(self, painter, height=header_height,
                                     sample_ground=False)
                return
            header_height = self.header.height() if self.header.isVisible() else 0
            header_bg = theme.token_color("topbar")
            body_bg = theme.token_color("canvas")
            if window_corner_radius(self) == 0:
                if header_bg == body_bg or header_height <= 0:
                    painter.fillRect(event.rect(), body_bg)
                else:
                    header_rect = event.rect().intersected(QRect(0, 0, self.width(), header_height))
                    if not header_rect.isEmpty():
                        painter.fillRect(header_rect, header_bg)
                    body_rect = event.rect().intersected(
                        QRect(0, header_height, self.width(), max(0, self.height() - header_height))
                    )
                    if not body_rect.isEmpty():
                        painter.fillRect(body_rect, body_bg)
            else:
                surface = window_surface_path(self)
                painter.fillPath(surface, body_bg)
                if header_bg != body_bg and header_height > 0:
                    painter.save()
                    painter.setClipPath(surface)
                    painter.fillRect(QRectF(0, 0, self.width(), header_height), header_bg)
                    painter.restore()

    def _sync_surface_opacity(self):
        # Rectangular/maximized panes paint every pixel themselves; avoid Qt
        # clearing their backing store to transparent while Chromium resizes.
        # Rounded window corners still need the normal clipped paint path.
        opaque = window_corner_radius(self) == 0
        if self.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent) != opaque:
            self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, opaque)

    def _tool(self, kind, description, callback, parent_layout, *, scaled=False, radius=13, icon_size=18, size=26):
        item = flat_button('', callback, 'workspaceTool', size=size,
                           focus_policy=Qt.FocusPolicy.TabFocus, radius=radius)
        item.setToolTip(description)
        item.setAccessibleName(description)
        item.setProperty("workspaceIcon", kind)
        item.setProperty("circleTool", True)
        if size != 28:
            item.setProperty("circleSize", str(size))
        item.setIcon(icon(kind, theme.token("muted"), self.devicePixelRatioF(), size=icon_size))
        item.setIconSize(QSize(icon_size, icon_size))
        if kind == "refresh":
            # 刷新类按钮都挂旋转器：按下就转，任务真的结束才落定；静态时图标仍然是
            # 那份多档位 QIcon（`restore` 负责把逐帧动画留下的单档位位图换回去）。
            attach_spinner(
                item, ICONS["refresh"], icon_size=icon_size,
                restore=lambda b=item, k=kind, s=icon_size: b.setIcon(
                    icon(k, theme.token("muted"), b.devicePixelRatioF(), size=s)),
            )
        if scaled:
            # viewer_bar 这类随字号档收缩的条里的按钮（同 attach_button 的
            # 注释）：26 设计 px 写死会在字号 12 时溢出内容区。header 里的
            # 按钮不缩——36 设计 px 的条在最小档（31px）仍装得下 28px 按钮。
            item.setProperty("circleScaled", True)
            set_ui_size(item, size)
        # Clicks should not leave the keyboard-focus grey fill behind. These
        # toolbar actions remain reachable by Tab, like the adjacent controls.
        # 固定 26px 的按钮放进随字号收缩的条里（header 36 / viewer_bar 36），
        # 字号 12 时内容区放不下；无对齐标记时布局把它顶格摆在格顶，中心偏下。
        # 垂直居中在格大于按钮时就是布局默认重心，格小于按钮时也不会顶格——
        # 与 header 里显式 setAlignment(AlignVCenter) 的口径一致（幂等）。
        parent_layout.addWidget(item, 0, Qt.AlignmentFlag.AlignVCenter)
        return item

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        from codepulse.desktop.shell.desktop_shell import WORKSPACE_HEADER_HEIGHT
        self.header = _PaneHeaderBar(height=None, token='hairline', dark_alpha=150, light_alpha=95, bg_token='topbar')
        self.header.setObjectName("workspaceHeader")
        set_ui_height(self.header, WORKSPACE_HEADER_HEIGHT)
        row = QHBoxLayout(self.header)
        row.setContentsMargins(6, 0, 8, 0)
        row.setSpacing(8)
        self.workbench_title = QLabel('项目工作台')
        self.workbench_title.setObjectName('workspaceTitle')
        row.addWidget(self.workbench_title)
        # 展开态（会话列整列收起）的唯一回头路。之前只有最右侧那枚 ⤢，
        # 和「新建标签页」「收起右侧栏」挤在一起，分隔条又已经贴到侧栏右缘
        # （只剩 1px 线）——2026-11-18 录屏里用户把对话拖没了却找不到怎么回来。
        # 展开时才出现，位置就是标题栏最左边：离开的方向和进来的方向一致。
        self.back_button = self._tool('back', '返回对话 · Esc', self.toggle_expanded, row, size=28, radius=14)
        self.back_button.setObjectName('workspaceBack')
        self.back_button.hide()
        row.insertWidget(0, self.back_button)
        self.view_modes = QTabBar()
        self.view_modes.setObjectName("artifactViewModes")
        self.view_modes.setDrawBase(False)
        self.view_modes.setExpanding(False)
        self.view_modes.addTab("预览")
        self.view_modes.addTab("代码")
        self.view_modes.setTabToolTip(0, "静态预览")
        self.view_modes.blockSignals(True)
        self.view_modes.setTabEnabled(0, False)
        self.view_modes.setTabEnabled(1, False)
        self.view_modes.blockSignals(False)
        self.view_modes.currentChanged.connect(self._change_view_mode)
        self.tabs = WorkbenchTabs()
        self.tabs.setObjectName('workbenchTabs')
        self.tabs.setExpanding(False)
        self.tabs.setUsesScrollButtons(False)
        self.tabs.setElideMode(Qt.TextElideMode.ElideMiddle)
        self.tabs.setTabsClosable(False)
        self.tabs.setDrawBase(False)
        self.tabs.setIconSize(QSize(16, 16))
        self.tabs.setMinimumWidth(0)
        self.tabs.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        # 每张标签页的种类与载荷（文件标签带 Path），与 QTabBar 的下标一一对应。
        self._tab_kinds = []
        self._tab_serial = 0
        self.tab_strip = _TabStripViewport(self.tabs)
        self.tab_strip.setObjectName('workbenchTabStrip')
        # QTabBar lays its tabs against its top edge. Stretching the bar to the
        # toolbar's available height leaves all spare pixels below the tabs.
        tabs_group = QHBoxLayout()
        tabs_group.setContentsMargins(0, 0, 0, 0)
        tabs_group.setSpacing(4)
        self.tabs_overflow_button = self._tool(
            'more_vert', '所有标签页', self._show_tabs_menu, tabs_group, size=28, radius=14, icon_size=15
        )
        self.tabs_overflow_button.setObjectName('workbenchTabsOverflow')
        self.tabs_overflow_button.hide()
        self.tabs_menu_popup = None
        PopupToggle.attach(self.tabs_overflow_button, lambda: popup_open(self.tabs_menu_popup),
                           self._close_tabs_menu)
        tabs_group.addWidget(self.tab_strip, 0, Qt.AlignmentFlag.AlignVCenter)
        self.open_button = self._tool("plus", "新建标签页", self.new_tab, tabs_group, size=28, radius=14)
        self.tab_strip.set_overflow_callback(self._sync_tabs_overflow_button)
        row.addLayout(tabs_group)
        row.addStretch(1)
        self.expand_button = self._tool('expand', '展开工作台', self.toggle_expanded, row, size=28, radius=14)
        self.close_panel = self._tool("workspace", "收起右侧栏", lambda: self.set_open(False), row, size=28, radius=14)
        self.close_panel.setObjectName("artifactClose")
        tabs_group.setAlignment(self.tabs_overflow_button, Qt.AlignmentFlag.AlignVCenter)
        tabs_group.setAlignment(self.open_button, Qt.AlignmentFlag.AlignVCenter)
        for control in (self.expand_button, self.close_panel):
            row.setAlignment(control, Qt.AlignmentFlag.AlignVCenter)
        outer.addWidget(self.header)
        self.body = CanvasSplitter(Qt.Orientation.Horizontal)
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
        self.project_mark.setToolTip("收起目录")
        self.project_mark.setAccessibleName("收起文件目录")
        self.project_mark.clicked.connect(self.toggle_explorer)
        project_row.addWidget(self.project_mark)
        self.project_label = QLabel()
        self.project_label.setTextFormat(Qt.TextFormat.PlainText)
        project_row.addWidget(self.project_label, 1)
        self._tool("refresh", "刷新", self.refresh, project_row)
        column.addLayout(project_row)
        self.search = QLineEdit()
        self.search.setObjectName("workspaceExplorerFilter")
        self.search.setPlaceholderText("筛选文件…")
        self.search.setAccessibleName("筛选项目文件")
        self.search.textChanged.connect(self._search_changed)
        self._explorer_search_box = _FilterCapsule(None, self.search, self.explorer, scaled=True)
        self._explorer_search_box.setObjectName("workspaceExplorerFilterBox")
        column.addWidget(self._explorer_search_box)
        self.file_model = WorkspaceFileModel(self)
        self.file_model.setReadOnly(True)
        self.file_model.setOption(QFileSystemModel.Option.DontUseCustomDirectoryIcons, True)
        self.file_model.setFilter(QDir.Filter.AllEntries | QDir.Filter.NoDotAndDotDot | QDir.Filter.Hidden)
        self.file_model.directoryLoaded.connect(self._directory_loaded)
        # 产物列表反映“现在还能打开的东西”：本地增删文件时让工作台首页重过滤。
        self.file_model.rowsRemoved.connect(self._artifacts_maybe_changed)
        self.tree = WorkspaceTree()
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
        self.results = WorkspaceResults()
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
        self.viewer = CanvasPane()
        self.viewer.setMinimumWidth(0)
        self.viewer.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        view = QVBoxLayout(self.viewer)
        view.setContentsMargins(0, 0, 0, 0)
        view.setSpacing(0)
        self.viewer_bar = _PaneHeaderBar(self.viewer, height=None)
        self.viewer_bar.setObjectName("workspaceViewerBar")
        set_ui_height(self.viewer_bar, 36)
        toolbar = QHBoxLayout(self.viewer_bar)
        toolbar.setContentsMargins(14, 4, 12, 4)
        toolbar.setSpacing(6)
        self._viewer_file_icon = QLabel(self.viewer_bar)
        self._viewer_file_icon.setFixedSize(16, 16)
        self._viewer_file_icon.hide()
        toolbar.addWidget(self._viewer_file_icon, 0, Qt.AlignmentFlag.AlignVCenter)
        self.viewer_name = QLabel("文件预览")
        self.viewer_name.setObjectName("workspaceFileTitle")
        self.viewer_name.setMinimumWidth(0)
        self.viewer_name.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.viewer_name.setTextFormat(Qt.TextFormat.PlainText)
        self.viewer_name.installEventFilter(self)
        self._viewer_file_dir = QLabel('', self.viewer_bar)
        self._viewer_file_dir.setObjectName('workspaceChangeFileDir')
        self._viewer_file_dir.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._viewer_file_dir.setTextFormat(Qt.TextFormat.PlainText)
        title_group = QWidget()
        title_group.setMinimumWidth(0)
        title_group.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        title_layout = QHBoxLayout(title_group)
        title_layout.setContentsMargins(0, 0, 0, 0)
        title_layout.setSpacing(6)
        # 标题按 stretch 吃掉整行余量，不靠自身的 sizeHint 定宽。反过来（标签先给
        # 自己算好宽度）会连锁：某次量到 0 宽 → 文本被省略成「…」→ sizeHint 跟着
        # 变窄 → 布局再也不给它空间，文件名就永远只剩一个「…」。
        title_layout.addWidget(self.viewer_name, 0)
        title_layout.addWidget(self._viewer_file_dir, 1)
        toolbar.addWidget(title_group, 1)
        # Secondary actions live in the menu; keep their state for shortcuts
        # and the Markdown / HTML renderer without occupying the header.
        self.secondary_controls = QWidget(self.viewer_bar)
        self.secondary_controls.hide()
        secondary = QHBoxLayout(self.secondary_controls)
        secondary.addWidget(self.view_modes, 0, Qt.AlignmentFlag.AlignVCenter)
        self.attach_button = flat_button('', None, 'workspaceAttach', size=26,
                                         focus_policy=Qt.FocusPolicy.TabFocus, radius=13)
        self.attach_button.setProperty('preserveEditorSelection', True)
        self.attach_button.setToolTip('加入对话')
        self.attach_button.clicked.connect(self.attach_context)
        self.attach_button.setEnabled(False)
        self.attach_button.setProperty('workspaceIcon', 'chat_add')
        self.attach_button.setProperty('circleTool', True)
        self.attach_button.setProperty('circleSize', '26')
        self.attach_button.setProperty('circleScaled', True)
        set_ui_size(self.attach_button, 26)
        self.attach_button.setAccessibleName('加入对话')
        secondary.addWidget(self.attach_button, 0, Qt.AlignmentFlag.AlignVCenter)
        self.viewer_refresh_button = self._tool('refresh', '刷新', self.refresh_preview, toolbar, scaled=True)
        self.viewer_refresh_button.setObjectName('workspaceRefresh')
        self.viewer_refresh_button.setEnabled(False)
        self.find_button = self._tool('search', '查找 · Ctrl+F', lambda: self.code_find.open(), secondary, scaled=True)
        self.copy_artifact = self._tool("copy", "复制", self.copy_content, secondary, scaled=True)
        self.metadata = QLabel()
        self.metadata.setObjectName("workspaceMuted")
        self.metadata.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        secondary.addWidget(self.metadata)
        self.zoom_out = self._tool("minus", "缩小图片", lambda: self.alter_zoom(-25), secondary, scaled=True)
        self.zoom_label = QLabel("适应")
        self.zoom_label.setFixedWidth(36)
        self.zoom_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        secondary.addWidget(self.zoom_label)
        self.zoom_in = self._tool("plus", "放大图片", lambda: self.alter_zoom(25), secondary, scaled=True)
        self.fit_button = self._tool("fit", "适应窗口", self.toggle_fit, secondary, scaled=True)
        self.save_button = self._tool("save", "另存为", self.save_image, toolbar, scaled=True)
        self.more_button = self._tool('more', '更多', self._file_menu, toolbar, scaled=True)
        # ⋯ 是开关不是单向触发：再点一次收起交给 PopupToggle（它认 press 和 dblclick，
        # 判开关统一走 popup_open）。只挂一次，弹层每次重建不用重挂。
        self.file_menu_popup = None
        PopupToggle.attach(self.more_button, lambda: popup_open(self.file_menu_popup),
                           self._close_file_menu)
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
        self.text.setFont(workspace_mono_font(WorkspaceCode.CODE_FONT_SIZE))
        self.pages.addWidget(self.text)
        self.image_scroll = RevealScrollArea()
        self.image_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.image_scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.canvas = ImageCanvas()
        self.image_scroll.setWidget(self.canvas)
        self.image_scroll.viewport().installEventFilter(self)
        self.pages.addWidget(self.image_scroll)
        self.changes_page = QWidget()
        self.changes_page.setObjectName('workspaceChanges')
        change_layout = QVBoxLayout(self.changes_page)
        change_layout.setContentsMargins(0, 0, 0, 0)
        change_layout.setSpacing(0)
        self.changes_caption = QLabel("本会话的文件变更 · 相对最早保留的检查点")
        self.changes_caption.setWordWrap(True)
        self.changes_caption.setObjectName("workspaceMuted")
        self.changes_caption.hide()
        # 「变更」页聚焦查看改动、筛选与快速提交，来源切换由左侧下拉菜单控制。
        self.change_source = QTabBar(self.changes_page)
        self.change_source.setObjectName('workspaceChangeSource')
        self.change_source.setDrawBase(False)
        self.change_source.setExpanding(False)
        self.change_source.setUsesScrollButtons(True)
        self.change_source.addTab('本会话')
        self.change_source.addTab('本轮')
        self.change_source.setTabEnabled(1, False)
        self.change_source.setTabVisible(1, False)
        self.change_source.setCurrentIndex(0)
        self.change_source.currentChanged.connect(self._change_source)
        self.change_source.setFixedHeight(42)
        self.change_source.hide()
        self.change_totals = DiffStatsLabel('暂无文件改动')
        self.change_totals.setObjectName('workspaceChangeTotals')
        self.change_totals.setFont(navigation_font(12.5, 500))
        self.change_totals.setFixedHeight(28)
        self.change_totals.setMinimumWidth(0)
        self.change_totals.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

        self._change_topbar = _PaneHeaderBar(self.changes_page, height=44)
        self._change_topbar.setObjectName('workspaceChangeTopBar')
        top_row = QHBoxLayout(self._change_topbar)
        top_row.setContentsMargins(12, 0, 10, 0)
        top_row.setSpacing(8)
        self.change_scope_bar = ChangeScopeSegmentBar(self.set_change_scope, self._change_topbar)
        top_row.addWidget(self.change_scope_bar, 0, Qt.AlignmentFlag.AlignVCenter)
        summary_group = QHBoxLayout()
        summary_group.setContentsMargins(2, 0, 0, 0)
        summary_group.setSpacing(6)
        self._change_files_pill = CrispTextLabel('', self._change_topbar, role='muted')
        self._change_files_pill.setObjectName('workspaceChangeFilesPill')
        self._change_files_pill.setFont(navigation_font(12.5, 500))
        self._change_files_pill.setFixedHeight(28)
        self._change_files_pill.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._change_files_pill.hide()
        summary_group.addWidget(self._change_files_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        summary_group.addWidget(self.change_totals, 0, Qt.AlignmentFlag.AlignVCenter)
        top_row.addLayout(summary_group)
        top_row.addStretch(1)
        from codepulse.desktop.workspace.desktop_commit_dialog import CommitSplitButton
        self.change_commit_button = CommitSplitButton(
            self.open_commit_dialog,
            lambda: self._commit_dropdown_menu(self.change_commit_button),
            self._change_topbar,
        )
        self.commit_menu_popup = None
        PopupToggle.attach(self.change_commit_button.dropdown_button, lambda: popup_open(self.commit_menu_popup),
                           self._close_commit_menu)
        top_row.addWidget(self.change_commit_button, 0, Qt.AlignmentFlag.AlignVCenter)
        self._change_topbar_divider = QFrame(self._change_topbar)
        self._change_topbar_divider.setObjectName('workspaceChangeDivider')
        self._change_topbar_divider.setFixedSize(1, 16)
        top_row.addWidget(self._change_topbar_divider, 0, Qt.AlignmentFlag.AlignVCenter)
        tools_row = QHBoxLayout()
        tools_row.setContentsMargins(0, 0, 0, 0)
        tools_row.setSpacing(2)
        self.change_filter_button = self._tool('search', '筛选变更文件', self._toggle_change_filter, tools_row)
        self.change_filter_button.setObjectName('workspaceChangeFilterBtn')
        self.change_filter_button.setCheckable(True)
        self.change_refresh_button = self._tool('refresh', '刷新变更状态', self.refresh, tools_row)
        top_row.addLayout(tools_row)
        change_layout.addWidget(self._change_topbar)

        self.change_data = QWidget()
        self.change_data.setObjectName('workspaceChangeData')
        split_layout = QHBoxLayout(self.change_data)
        split_layout.setContentsMargins(0, 0, 0, 0)
        self.change_splitter = _HairlineSplitter(Qt.Orientation.Horizontal)
        self.change_splitter.setChildrenCollapsible(False)
        split_layout.addWidget(self.change_splitter)
        self.change_detail = QStackedWidget()
        self.change_detail.setMinimumWidth(160)
        self.change_prompt = _ChangesPromptPage(self, self.change_detail)
        self.change_prompt.setObjectName('workspaceChangePrompt')
        self.change_detail.addWidget(self.change_prompt)
        self.change_detail_body = QWidget()
        self.change_detail.addWidget(self.change_detail_body)
        self.change_sidebar = QWidget()
        self.change_sidebar.setObjectName('workspaceChangeSidebar')
        self.change_sidebar.setMinimumWidth(140)
        right_col = QVBoxLayout(self.change_sidebar)
        right_col.setContentsMargins(0, 0, 0, 0)
        right_col.setSpacing(0)
        self._change_filter_wrap = _PaneHeaderBar(self.change_sidebar, height=None, token='sidebar_border',
                                                  dark_alpha=115, light_alpha=140)
        self._change_filter_wrap.setObjectName('workspaceChangeFilterWrap')
        filter_row = QHBoxLayout(self._change_filter_wrap)
        filter_row.setContentsMargins(10, 7, 10, 7)
        filter_row.setSpacing(0)
        self.change_filter = QLineEdit()
        self.change_filter.setObjectName('workspaceChangeFilter')
        self.change_filter.setPlaceholderText('筛选文件名或路径…')
        self.change_filter.textChanged.connect(self._search_changed)
        self._change_filter_box = _FilterCapsule(
            None,
            self.change_filter,
            self._change_filter_wrap,
            scaled=False,
        )
        self._change_filter_icon = self._change_filter_box.icon_label
        self._change_filter_box.setObjectName('workspaceChangeFilterBox')
        filter_row.addWidget(self._change_filter_box, 1)
        self._change_filter_wrap.hide()
        right_col.addWidget(self._change_filter_wrap)
        self._change_filter_empty = QLabel('没有匹配的变更文件', self.change_sidebar)
        self._change_filter_empty.setObjectName('workspaceChangeFilterEmpty')
        self._change_filter_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._change_filter_empty.hide()
        right_col.addWidget(self._change_filter_empty)
        self.change_splitter.addWidget(self.change_sidebar)
        self.change_splitter.addWidget(self.change_detail)
        self.change_splitter.setStretchFactor(0, 0)
        self.change_splitter.setStretchFactor(1, 1)
        self.change_splitter.setSizes([340, 460])
        self._change_layout = QVBoxLayout(self.change_detail_body)
        self._change_layout.setContentsMargins(0, 0, 0, 0)
        self._change_layout.setSpacing(0)
        change_layout.addWidget(self.change_data, 1)
        self._active_diff_expanded = True
        self._active_diff_path = None
        self._user_sized_change_splitter = False
        self._syncing_change_splitter = False
        self.change_splitter.splitterMoved.connect(self._on_change_splitter_moved)
        self.change_list = RevealListWidget(self.change_sidebar)
        self.change_list.setObjectName('workspaceChangedFiles')
        self.change_list.setMinimumWidth(0)
        self.change_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.change_list.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.change_list.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.change_list.currentRowChanged.connect(self._select_change)
        self.change_list.itemClicked.connect(self._preview_change_item)
        self.change_list.itemActivated.connect(self._open_change_item)
        self.change_list.setItemDelegate(WorkbenchChangeDelegate(self.change_list))
        self.change_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.change_list.customContextMenuRequested.connect(self._change_list_context_menu)
        self.change_context_menu_popup = None
        right_col.addWidget(self.change_list, 1)

        self.change_actions = _ChangeAccordionHeader(
            self._toggle_active_diff, self.change_detail_body, on_resize=self._elide_change_header
        )
        self.change_actions.setObjectName('workspaceChangeToolbar')
        self.change_actions.setProperty(ABSOLUTE_TEXT, True)
        change_actions = QHBoxLayout(self.change_actions)
        change_actions.setContentsMargins(12, 0, 12, 0)
        change_actions.setSpacing(6)
        self._change_file_icon = QLabel(self.change_actions)
        self._change_file_icon.setFixedSize(16, 16)
        change_actions.addWidget(self._change_file_icon, 0, Qt.AlignmentFlag.AlignVCenter)
        self._change_file_title = CrispTextLabel('', self.change_actions)
        self._change_file_title.setObjectName('workspaceChangeFileTitle')
        self._change_file_title.setProperty(ABSOLUTE_TEXT, True)
        header_families = ('Google Sans Code', 'Segoe UI', 'Microsoft YaHei UI', 'PingFang SC', 'Resource Han Rounded CN')
        header_title_font = text_font(14, family=header_families[0], families=header_families, scaled=False)
        typography.apply_font_weight(header_title_font, 500)
        header_title_font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        self._change_file_title.setFont(header_title_font)
        self._change_file_title.setMinimumWidth(0)
        self._change_file_title.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        change_actions.addWidget(self._change_file_title, 0, Qt.AlignmentFlag.AlignVCenter)
        self._change_file_dir = CrispTextLabel(
            '', self.change_actions, role='muted', elide_mode=Qt.TextElideMode.ElideLeft
        )
        self._change_file_dir.setObjectName('workspaceChangeFileDir')
        self._change_file_dir.setProperty(ABSOLUTE_TEXT, True)
        header_dir_font = text_font(12, family=header_families[0], families=header_families, scaled=False)
        header_dir_font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        self._change_file_dir.setFont(header_dir_font)
        self._change_file_dir.setMinimumWidth(0)
        self._change_file_dir.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        change_actions.addWidget(self._change_file_dir, 1, Qt.AlignmentFlag.AlignVCenter)
        change_actions.addSpacing(4)
        self._change_file_stats = DiffStatsLabel('', self.change_actions)
        self._change_file_stats.setObjectName('workspaceChangeFileStats')
        self._change_file_stats.setProperty(ABSOLUTE_TEXT, True)
        header_stats_font = workspace_mono_font(12, scaled=False)
        header_stats_font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        self._change_file_stats.setFont(header_stats_font)
        self._change_file_stats.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        change_actions.addWidget(self._change_file_stats, 0, Qt.AlignmentFlag.AlignVCenter)
        change_actions.addSpacing(4)
        self._change_file_chevron = _AccordionChevron(True, self.change_actions)
        change_actions.addWidget(self._change_file_chevron, 0, Qt.AlignmentFlag.AlignVCenter)

        secondary_layout = self.secondary_controls.layout()
        self.open_changed = self._tool('open_file', '打开文件', self.open_selected_change, secondary_layout)
        self.review_changed = self._tool('chat_add', '加入对话', self.attach_changes, secondary_layout)
        self.save_changes = self._tool('save', '导出补丁', self.export_patch, secondary_layout)
        self.save_changes.setEnabled(False)

        self.diff = WorkspaceCode()
        self.diff.setObjectName('workspaceDiff')
        self.diff.set_diff_bands(True, round_bottom=False)
        self.diff.highlighter.setDocument(None)
        self.diff.setReadOnly(True)
        self.diff.setPlaceholderText("这个会话还没有改动过的文件")
        self.diff_highlighter = DiffHighlighter(self.diff.document())
        self.diff_highlighter.band_mode = True
        self._change_layout.addWidget(self.change_actions)
        self._change_layout.addWidget(self.diff, 1)
        self._change_collapsed_spacer = QWidget(self.change_detail_body)
        self._change_collapsed_spacer.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        self._change_collapsed_spacer.hide()
        self._change_layout.addWidget(self._change_collapsed_spacer, 1)
        self._update_change_state()
        self.pages.addWidget(self.changes_page)
        self.document_preview = DocumentPreview()
        self.document_preview.setObjectName("artifactDocumentPreview")
        self.document_preview.setOpenLinks(False)
        self.document_preview.setOpenExternalLinks(False)
        self.document_preview.anchorClicked.connect(lambda url: self.open_url(url.toString()))
        self.document_preview.setFont(text_font(16))
        self.document_preview.setContentsMargins(0, 0, 0, 0)
        self.document_preview.document().setDocumentMargin(16)
        self.pages.addWidget(self.document_preview)
        self.document_text = RevealPlainTextEdit()
        self.document_text.setObjectName('workspaceDocumentText')
        self.document_text.setReadOnly(True)
        self.document_text.setFont(text_font(16))
        self.pages.addWidget(self.document_text)
        self.home = WorkbenchHome(self, self._action_icon)
        self.pages.addWidget(self.home)
        self.workspace_page = WorkspaceFiles(self)
        self.pages.addWidget(self.workspace_page)
        self._browser_use_seq = 0
        self.browser_page = WorkspaceBrowser(self)
        self._browser_pages = [self.browser_page]
        self.pages.addWidget(self.browser_page)
        self.terminal_page = WorkspaceTerminal(self)
        self._terminal_pages = [self.terminal_page]
        self.pages.addWidget(self.terminal_page)
        # 后台任务详情按 terminal id 缓存：关掉标签页就随页面一起销毁，
        # 但**不**终止进程——那是「后台任务」面板的取消按钮的职责。
        self._background_pages = {}
        self._subagent_pages = {}
        toolbar.removeWidget(self.metadata)
        self.metadata.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.metadata.setContentsMargins(12, 4, 12, 6)
        view.addWidget(self.metadata)
        self.metadata.hide()
        self.body.addWidget(self.viewer)
        self.body.setStretchFactor(1, 1)
        self.body.setSizes([200, 520])
        self.body.splitterMoved.connect(self._remember_explorer_width)
        self._image_controls(False)
        self.pages.setCurrentWidget(self.home)
        for control in (self.attach_button, self.viewer_refresh_button, self.view_modes, self.find_button, self.copy_artifact):
            control.hide()
        self.tabs.currentChanged.connect(self._tab_changed)
        self.tabs.tabCloseRequested.connect(self.close_tab)
        self._add_tab(self.TAB_HOME, None, "新标签页", "新标签页")
        self.tabs.setCurrentIndex(0)
        self._tab_changed(0)
        for view_widget in (
            self.text,
            self.diff,
            self.document_preview,
            self.document_text,
            self.tree,
            self.results,
            self.change_list,
            self.workspace_page.tree,
            self.home.artifact_list,
        ):
            _make_viewport_transparent(view_widget)
        self._terminal_warmed = False
        self.divider = WorkspaceEdge(self)
        self.divider.setObjectName('workspaceDivider')
        self.divider.raise_()

    def apply_palette(self):
        self._palette_pending = False
        self.dark = theme.is_dark()
        self._animation_palette = theme.animation_enabled()
        ui_sans_css = UI_FONT_STACK_CSS
        nav_px = typography.ui_px(13)
        scaled_r26 = max(13, typography.ui_px(26) // 2)
        dpr = round(float(self.devicePixelRatioF() or 1.0), 3)
        palette_key = (
            self.dark,
            self._animation_palette,
            nav_px,
            scaled_r26,
            typography.font_css(),
            theme.current(),
            dpr,
            len(self._tab_kinds),
            self._preview_kind,
            str(self.active_path or ""),
            str(getattr(self, "_root", "") or ""),
        )
        if getattr(self, "_applied_palette_key", None) == palette_key:
            return
        self._applied_palette_key = palette_key
        elevated, ink, muted, border, hover = (theme.token(key) for key in
                                               ("field", "ink", "muted", "border", "hover"))
        selection = theme.token("selected")
        # 文字选区单独取色：`selection` 是列表行/页签那层"面上的选中态"，
        # 拿它画文字选区在中性面上读不出来（也盖不住行内代码的灰底）。
        text_selection = theme.token("text_selection")
        text_selection_ink = theme.token("text_selection_ink")
        divider = theme.token("sidebar_border")
        if self._animation_palette:
            elevated = theme.token('glass_bg')
            hover = 'rgba(36,73,94,120)'
            selection = 'rgba(36,73,94,140)'
            divider = theme.token('border_strong')
        close_hover = 'rgba(255,255,255,20)' if self.dark else 'rgba(0,0,0,15)'
        close_pressed = 'rgba(255,255,255,32)' if self.dark else 'rgba(0,0,0,24)'
        code_mono_css = WORKSPACE_MONO_FONT_STACK_CSS
        theme.apply_stylesheet(self, f"""
            QWidget#fileWorkspace {{ background:transparent; color:{ink}; border:0; font-family:{ui_sans_css}; }}
            #fileWorkspace QWidget {{ color:{ink}; background:transparent; font-family:{ui_sans_css}; font-size:12.5px; font-weight:500; border:0; }}
            #fileWorkspace QPlainTextEdit {{ font-family:{code_mono_css}; font-size:13px; font-weight:400; }}
            #fileWorkspace QTextBrowser {{ background:transparent; color:{ink}; selection-background-color:{text_selection}; selection-color:{text_selection_ink}; padding:0; font-size:16px; }}
            #fileWorkspace QPlainTextEdit#workspaceDocumentText {{ font-family:{typography.font_css()}; font-size:16px; }}
            #fileWorkspace QTabBar#artifactViewModes::tab {{ border:0; padding:4px 10px 6px 10px; min-width:24px; color:{muted}; background:transparent; }}
            #fileWorkspace QTabBar#artifactViewModes::tab:selected {{ background:{elevated}; color:{ink}; border-radius:6px; }}
            #fileWorkspace QTabBar#artifactViewModes::tab:disabled {{ color:{theme.token('faint')}; }}
            #fileWorkspace #workspaceHeader {{ border:0; }}
            #fileWorkspace #workspaceViewerBar {{ border:0; }}
            #fileWorkspace #workspaceExplorer {{ background:transparent; border-right:1px solid {divider}; }}
            #fileWorkspace #workspaceMuted {{ color:{muted}; font-size:12px; }}
            #fileWorkspace #workspaceEmpty {{ color:{muted}; padding:24px; font-size:14px; }}
            #fileWorkspace #workspaceProjectMark {{ background:{elevated}; border-radius:7px; color:{muted}; font-size:19px; }}
            #fileWorkspace #workspaceProjectMark:hover {{ background:{hover}; }}
            #fileWorkspace #workspaceExplorerToggle:checked {{ background:{selection}; color:{ink}; }}
            #fileWorkspace #workspaceTitle {{ font-weight:700; padding:0 5px; }}
            #fileWorkspace #workspaceFileTitle {{ font-weight:500; font-size:12.5px; color:{ink}; }}
            #fileWorkspace #workbenchActions {{ background:transparent; }}
            #fileWorkspace QPushButton#workbenchAction {{ background:transparent; border:0; padding:0; }}
            #fileWorkspace #workspaceBrowserBar, #fileWorkspace #workspaceTerminalBar {{ border:0; }}
            #fileWorkspace #workspaceBrowserUrl {{ background:transparent; border:0; border-radius:0; padding:0; color:{ink}; }}
            #fileWorkspace #workspaceBrowserUrl:focus {{ background:transparent; }}
            #fileWorkspace #workspaceBrowserBody {{ background:transparent; }}
            #fileWorkspace #workspaceTerminalOutput {{ font-family:{code_mono_css}; background:transparent; padding:0; font-size:14px; }}
            #fileWorkspace #workspaceTerminalShell {{ font-family:{code_mono_css}; font-size:11px; }}
            #fileWorkspace #workspaceTerminalWhere {{ color:{muted}; font-size:12px; }}
            #fileWorkspace #workspaceTerminalMark {{ color:{muted}; }}
            #fileWorkspace #workspaceTerminalPrompt {{ background:transparent; border-top:1px solid {divider}; }}
            #fileWorkspace #workspaceTerminalInput {{ background:transparent; border:0; border-radius:0; padding:2px 0; }}
            #fileWorkspace QPushButton#workspaceBrowserAction, #fileWorkspace QPushButton#workspaceTerminalAction {{ color:{theme.token('ink_soft')}; padding:4px 12px; border:1px solid {border}; border-radius:7px; background:{elevated}; }}
            #fileWorkspace QPushButton#workspaceBrowserAction:hover, #fileWorkspace QPushButton#workspaceTerminalAction:hover {{ background:{hover}; color:{ink}; }}
            #fileWorkspace QPushButton#workbenchEntry {{ text-align:left; color:{ink}; padding:7px 10px; border-bottom:1px solid {theme.token('hairline')}; border-radius:0; }}
            #fileWorkspace #workspaceBreadcrumb {{ color:{muted}; padding:8px 14px; font-size:12px; border-bottom:1px solid {divider}; }}
            #fileWorkspace #workspaceAttach {{ color:{ink}; padding:0; border:0; border-radius:{scaled_r26}px; }}
            #fileWorkspace #workbenchArtifactHeading {{ text-align:left; color:{muted}; padding:0 8px; }}
            #fileWorkspace #workspaceFilesTitle {{ color:{ink}; font-family:{ui_sans_css}; font-size:{nav_px}px; font-weight:500; }}
            #fileWorkspace #workspaceChangesEmptyTitle {{ color:{muted}; font-size:13px; font-weight:400; }}
            #fileWorkspace #workspaceChangeFileTitle {{ color:{ink}; }}
            #fileWorkspace #workspaceChangeFileDir {{ color:{muted}; }}
            #fileWorkspace #workspaceChangeFileStats {{ font-family:{code_mono_css}; }}
            #fileWorkspace QPushButton {{ padding:3px; border-radius:6px; color:{muted}; }}
            #fileWorkspace QPushButton[circleTool="true"] {{ padding:0; border-radius:14px; }}
            #fileWorkspace QPushButton[circleTool="true"][circleSize="26"] {{ border-radius:13px; }}
            #fileWorkspace QPushButton[circleTool="true"][circleSize="26"][circleScaled="true"] {{ border-radius:{scaled_r26}px; }}
            #fileWorkspace QPushButton:hover {{ background:{hover}; color:{ink}; }}
            #fileWorkspace QPushButton:disabled {{ color:{theme.token("faint")}; }}
            #fileWorkspace QPushButton:focus {{ background:{hover}; color:{ink}; }}
            #fileWorkspace QPushButton:pressed {{ background:{selection}; }}
            /* 页签关闭按钮：仅在悬停于关闭按钮时铺一枚圆形浅底（border-radius 为尺寸一半），
               其余状态下透明；focus 同样透明，避免键盘回落残留底色。 */
            #fileWorkspace QPushButton[workspaceTabClose="true"] {{ background:transparent; border:0; border-radius:11px; padding:0; }}
            #fileWorkspace QPushButton[workspaceTabClose="true"]:hover,
            #fileWorkspace QPushButton[workspaceTabClose="true"][tabCloseHover="true"] {{ background:{close_hover}; }}
            #fileWorkspace QPushButton[workspaceTabClose="true"]:focus {{ background:transparent; }}
            #fileWorkspace QPushButton[workspaceTabClose="true"]:pressed {{ background:{close_pressed}; }}
            #fileWorkspace QLineEdit {{ background:{elevated}; border:1px solid {border}; border-radius:5px; padding:6px; }}
            #fileWorkspace QLineEdit:focus {{ background:{hover}; }}
            #fileWorkspace QTreeView, #fileWorkspace QListWidget {{ background:transparent; outline:0; }}
            #fileWorkspace QTreeView::item, #fileWorkspace QListWidget::item {{ height:27px; border-radius:5px; padding-right:4px; }}
            #fileWorkspace QTreeView::item:hover:!selected, #fileWorkspace QListWidget::item:hover:!selected {{ background:{hover}; }}
            #fileWorkspace QTreeView::item:selected, #fileWorkspace QListWidget::item:selected {{ background:{selection}; color:{ink}; }}
            #fileWorkspace QTreeView::branch {{ image:none; }}
            #fileWorkspace QTreeView::branch:selected {{ background:{selection}; border-radius:0; }}
            #fileWorkspace QTreeView::item:selected {{ border-top-left-radius:0; border-bottom-left-radius:0; }}
            #fileWorkspace QPlainTextEdit {{ background:transparent; color:{ink}; selection-background-color:{text_selection}; selection-color:{text_selection_ink}; padding:12px; }}
            #fileWorkspace QTabBar {{ border:0; background:transparent; }}
            #fileWorkspace QTabBar::tab {{ background:transparent; color:{muted}; padding:6px 9px; border-radius:6px; max-width:180px; }}
            #fileWorkspace QTabBar::tab:selected {{ background:{selection}; color:{ink}; }}
            #fileWorkspace QTabBar::tab:hover {{ background:{hover}; }}
            #fileWorkspace QTabBar#workspaceChangeSource {{ border-bottom:1px solid {divider}; }}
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
            #fileWorkspace #workspaceEmptyTitle {{ color:{muted}; font-size:13px; font-weight:400; }}
            #fileWorkspace #workspaceChangedFiles {{ border:0; background:transparent; padding:4px 0; }}
            #fileWorkspace #workspaceChangedFiles::item,
            #fileWorkspace #workspaceChangedFiles::item:hover:!selected,
            #fileWorkspace #workspaceChangedFiles::item:selected {{ background:transparent; border:0; padding:0; margin:0; }}
            #fileWorkspace #workbenchArtifacts {{ border:0; background:transparent; }}
            #fileWorkspace #workbenchArtifacts::item,
            #fileWorkspace #workbenchArtifacts::item:hover:!selected,
            #fileWorkspace #workbenchArtifacts::item:selected {{ background:transparent; border:0; padding:0; margin:0; }}
            #fileWorkspace QAbstractScrollArea::corner {{ background:transparent; border:0; }}
            #fileWorkspace QTabBar#workbenchTabs::tab {{ padding:0 12px; border-radius:14px; color:{ink}; }}
            #fileWorkspace QTabBar#workbenchTabs::tab:selected {{ background:{selection if self._animation_palette else '#29292e' if self.dark else selection}; font-weight:700; }}
            #fileWorkspace #workspaceBrowserTitle {{ font-size:13px; font-weight:400; color:{muted}; }}
            #fileWorkspace #workspaceBrowserHint {{ font-size:12.5px; color:{muted}; }}
            #fileWorkspace #workspaceBrowserProgress {{ border:0; background:transparent; }}
            #fileWorkspace #workspaceBrowserProgress::chunk {{ background:{muted}; }}
            #fileWorkspace QTreeView#workspaceFullTree,
            #fileWorkspace QTreeView#workspaceFullTree::item {{ font-family:{ui_sans_css}; font-size:{nav_px}px; font-weight:500; }}
            #fileWorkspace #workspaceFullTree::item {{ height:30px; font-size:{nav_px}px; padding-left:2px; background:transparent; border:0; }}
            #fileWorkspace #workspaceFullTree::item:hover:!selected,
            #fileWorkspace #workspaceFullTree::item:selected,
            #fileWorkspace #workspaceFullTree::branch,
            #fileWorkspace #workspaceFullTree::branch:selected {{ background:transparent; border:0; }}
            #fileWorkspace #workspaceFindBar {{ background:transparent; border:0; }}
            #fileWorkspace #workspaceFindQuery {{ background:{elevated}; border:1px solid {border}; border-radius:8px; padding:4px 10px; font-size:12.5px; }}
            #fileWorkspace #workspaceFindQuery:focus {{ border-color:{theme.token('border_strong')}; background:{theme.token('sheet')}; }}
            #fileWorkspace QPushButton#workspaceFindNext {{ background:{elevated}; border:1px solid {border}; border-radius:7px; padding:4px 10px; font-size:12px; color:{ink}; }}
            #fileWorkspace QPushButton#workspaceFindNext:hover {{ background:{hover}; }}
            #fileWorkspace QPushButton#workspaceFindClose {{ background:transparent; border:0; border-radius:13px; padding:0; color:{muted}; }}
            #fileWorkspace QPushButton#workspaceFindClose:hover {{ background:{hover}; color:{ink}; }}
            #fileWorkspace QLineEdit[filterCapsuleInput="true"] {{ background:transparent; border:0; border-radius:0; padding:0; }}
            #fileWorkspace #workspaceChangeFilterEmpty {{ color:{muted}; font-size:12.5px; font-weight:400; padding:24px 12px; }}
            #fileWorkspace #workspaceChangeSidebar {{ border:0; background:transparent; }}
            #fileWorkspace #workspaceChangeDivider {{ background:{divider}; }}
            #fileWorkspace #workspaceChangeFilesPill {{ color:{muted}; background:transparent; border:0; padding:0; font-size:12px; font-weight:500; }}
            #fileWorkspace QPushButton#workspaceChangeFilterBtn:checked {{ background:{'rgba(74, 144, 226, 0.22)' if self.dark else 'rgba(47, 117, 195, 0.13)'}; color:{'#79b8ff' if self.dark else '#2f75c3'}; }}
            #fileWorkspace #workspaceCommitBtn {{ background:transparent; border:0; padding:0; }}
            #fileWorkspace #workspaceChangeTotals {{ color:{ink}; font-size:12px; font-weight:500; padding:0; }}
            #fileWorkspace #workspaceChangePrompt {{ color:{theme.token('muted')}; font-size:13px; padding:24px; }}
            #fileWorkspace #workspaceChangeToolbar {{ padding:0; }}
            #fileWorkspace QPlainTextEdit#workspaceDiff {{ border:0; border-radius:0; padding:0; }}
            #fileWorkspace #workspaceTerminalOutput {{ font-family:{code_mono_css}; padding:0; font-size:14px; background:transparent; }}
        """)
        self.sync_scrollbars()
        self.change_scope_bar.sync_theme()
        self.canvas.dark = self.dark
        self.canvas.update()
        self.divider.update()
        self.diff_highlighter.dark = self.dark
        self.diff_highlighter.rehighlight()
        self.diff.viewport().update()
        self.change_actions.setStyleSheet(
            f"#workspaceChangeToolbar {{ padding:0; }}"
            f"#workspaceChangeFileTitle {{ color:{ink}; font-family:{ui_sans_css}; font-size:14px; font-weight:500; }}"
            f"#workspaceChangeFileDir {{ color:{muted}; font-family:{ui_sans_css}; font-size:12px; font-weight:400; }}"
            f"#workspaceChangeFileStats {{ font-family:{code_mono_css}; font-size:12px; font-weight:400; }}"
        )
        self.change_actions.update()
        self.change_splitter._grip.update()
        self._change_file_chevron.update()
        self.text.refresh_colors()
        if self._preview_kind == "text":
            self._render_document()
            self.document_preview.refresh_markdown_colors()
        if self._html_preview_page is not None:
            self._html_preview_page.sync_theme()
        self._icon_dpr = self.devicePixelRatioF()
        self.file_model.dark = self.dark
        self.project_mark.setIcon(icon("directory", muted, self._icon_dpr, size=16))
        self.project_mark.setIconSize(QSize(16, 16))
        self.tree.viewport().update()
        self.workspace_page.sync_theme()
        self.change_prompt.sync_theme()
        self._explorer_search_box.sync_theme()
        self._change_filter_box.sync_theme()
        if self.active_path is not None:
            self._update_file_title()
        if hasattr(self, '_project_icon') and getattr(self, '_root', None) is not None:
            self._project_icon.setPixmap(
                icon_pixmap('folder_open', theme.token('ink_soft'), self._icon_dpr, size=15))
        for index, (kind, payload) in enumerate(self._tab_kinds):
            self.tabs.setTabIcon(index, self._tab_icon(kind, payload))
        if hasattr(self, 'tab_strip'):
            self.tab_strip.sync_layout(ensure_current=False)
        for button in self.findChildren(QPushButton):
            kind = button.property("workspaceIcon")
            if button.property('workspaceTabClose'):
                self._refresh_tab_close_icon(button)
            elif kind:
                icon_size = button.iconSize().width()
                if icon_size <= 0:
                    icon_size = 18
                button.setIcon(icon(kind, muted, self._icon_dpr, size=icon_size))
                button.setIconSize(QSize(icon_size, icon_size))
        drop_item_focus_ring(self.tree)
        drop_item_focus_ring(self.results)
        drop_item_focus_ring(self.change_list)
        self.change_list.viewport().update()
        self.home.sync_theme()
        for browser in self._browser_pages:
            browser.sync_theme()
        if hasattr(self, "paginated_preview"):
            # 分页预览在延迟边界的子树里，样式模板得在这里补一次。
            self.paginated_preview.sync_theme()
        if hasattr(self, "video_preview"):
            # 播放器同理：卡片描边色是按主题现取的，延后边界里没人替它标脏。
            self.video_preview.apply_theme()
        self.workspace_page.tree.viewport().update()
        for terminal in self._terminal_pages:
            terminal._render()
        for page in self._background_pages.values():
            page.sync_theme()
        for page in self._subagent_pages.values():
            page.sync_theme()

    def warm_terminal(self):
        """启动画面期间先把终端页的视口和样式初始化一次。

        终端页第一次真正上屏时，QPlainTextEdit 要建视口、滚动条和字体度量，
        会多发一次窗口级 LayoutRequest；主窗口是逐像素透明窗，那一下被 DWM
        重新合成，用户点「打开终端」时看到对话区闪一下（重启后第一次必现）。
        只在面板还没上屏时预热，避免提前把 PTY 拉起来。
        """
        if self._terminal_warmed or self._closed or not self.isHidden():
            return
        self._terminal_warmed = True
        from codepulse.desktop.workspace.desktop_workspace_terminal import ensure_hidden_console
        ensure_hidden_console()
        page = self.terminal_page
        current = self.pages.currentWidget()
        self.pages.setCurrentWidget(page)
        self.sync_scrollbars()
        page.ensurePolished()
        page.output.ensurePolished()
        layout = page.layout()
        if layout is not None:
            layout.activate()
        # 强制渲染一帧：视口、字体度量、backing store 在这里全部就位，
        # 用户第一次切到终端页时不再有任何首次初始化。
        page.output.grab()
        self.pages.setCurrentWidget(current)
        if (current is not None and current is self._html_preview_page
                and not getattr(current, "_unloaded", False) and current.view is not None):
            from codepulse.desktop.workspace.desktop_workspace_browser import _set_page_lifecycle
            _set_page_lifecycle(current.view, active=True)

    def warm_html_preview(self):
        """Pre-attach HtmlPreview's Chromium RHI surface while the main window is hidden.

        Creating a QQuickWidget-backed QWebEngineView after the translucent desktop window
        is visible forces DWM / Qt RHI recomposition, flashing the whole interface once on
        the first HTML preview click after launch.
        """
        if self._html_warmed or self._closed or not self.isHidden():
            return False
        top = self.window()
        if top is not None and top.isVisible():
            return False
        self._html_warmed = True
        page = self._html_page()
        view = page._ensure_view()
        if view is None:
            return False
        from PySide6.QtCore import QUrl
        from codepulse.desktop.workspace.desktop_workspace_browser import _set_page_lifecycle

        current = self.pages.currentWidget()
        self.pages.setCurrentWidget(page)
        page.ensurePolished()
        view.show()
        layout = page.layout()
        if layout is not None:
            layout.activate()
        view.setUrl(QUrl('about:blank'))
        page.grab()
        _set_page_lifecycle(view, active=False)
        self.pages.setCurrentWidget(current)
        return True

    def sync_scrollbars(self, width=None):
        if width is None:
            preferences = (getattr(self.host, '_appearance_preferences', None)
                           or getattr(self.host, 'preferences', None))
            width = getattr(preferences, 'scrollbar_width', 10)
        for bar in self.findChildren(RevealScrollBar):
            style = reveal_scrollbar_style(width, bar.orientation())
            if bar.styleSheet() != style:
                theme.style_widget(bar, style)

    def _action_icon(self, kind):
        """工作台动作行的字形：自绘，所以直接给 pixmap 而不是 QIcon。"""
        return icon_pixmap(kind, theme.token("muted"), self.devicePixelRatioF(), size=17)

    def refresh_toggle_icon(self):
        self.toggle_button.setIcon(icon("workspace", theme.token("ink"), self.host.devicePixelRatioF(), size=18))
        self.toggle_button.setIconSize(QSize(18, 18))

    def sync_theme(self, *, yield_ms=None, update_widgets=True):
        if (not getattr(self, "_palette_pending", False)
                and self.dark == theme.is_dark()
                and getattr(self, '_animation_palette', None) == theme.animation_enabled()):
            return
        # 面板不可见时整份重贴纯属白烧：apply_palette 是一次全子树样式重抛光
        # （实测 ~75ms），聊天模式下面板本来就藏在屏幕外，用户一步都看不到。
        # 留着过期的 self.dark 当"待办"标记，showEvent 里再补贴。
        if not self.isVisible():
            return
        # 面板本身是 `_codepulseDeferredTheme` 边界，主窗口的 `refresh_widgets`
        # 会跳过这棵子树；可见状态下切主题时必须先重贴内部用 `style_widget`
        # 登记的模板（顶栏 `+`/放大按钮 hover、后台任务详情页等），否则这些
        # 控件会停在旧主题颜色上。
        self.apply_palette()
        theme.refresh_widgets(self, yield_ms=yield_ms, update_widgets=update_widgets)

    def toggle_explorer(self):
        self.reveal_workspace()

    def _sync_explorer(self):
        # The project tree has its own workspace tab. File previews always use
        # the whole pane, including when an old directory preference was saved.
        self._compact_explorer = False
        if not self.explorer.isHidden():
            self.explorer.hide()
        if self.viewer.isHidden():
            self.viewer.show()
        narrow = self.width() < 420
        if self._showing_changes or narrow != getattr(self, '_last_change_narrow', None):
            self._place_change_list()

    def _remember_explorer_width(self, _position, _index):
        if not self._syncing_explorer and not self.explorer.isHidden() and not self.viewer.isHidden():
            self._explorer_width = max(160, min(360, self.body.sizes()[0]))
            self.host._settings.setValue("workspace/explorer_width", self._explorer_width)

    def _leave_compact_explorer(self):
        if self._compact_explorer:
            self._compact_explorer = False
            self._sync_explorer()

    def _escape(self):
        # 展开态先还原面板：整列会话都没了的时候，Esc 是唯一不用瞄准的退路。
        if self.expanded:
            self.toggle_expanded()
            return
        if self.pages.currentWidget() is self.terminal_page:
            self.terminal_page.write('\x1b')
            return
        if not self.code_find.isHidden():
            self.code_find.close_find()
        elif self.search.hasFocus() and self.search.text():
            self.search.clear()
        elif self._compact_explorer:
            self._leave_compact_explorer()
            self.tabs.setFocus()
        else:
            self.set_open(False)

    def toggle_expanded(self):
        self.host.workspace_splitter.cancel_resize()
        page = self.pages.currentWidget()
        begin_expand = getattr(page, 'begin_expand_transition', None)
        finish_expand = getattr(page, 'finish_expand_transition', None)
        if callable(begin_expand):
            begin_expand()
        with self.host.transcript.relayout_batch():
            self.expanded = not self.expanded
            self.host.workspace_column.setVisible(not self.expanded)
            self.expand_button.setToolTip('还原工作台' if self.expanded else '展开工作台')
            self.back_button.setVisible(self.expanded)
            self.host.workspace_splitter.reflow()
            self._sync_explorer()
            self._settle_panes()
            if callable(finish_expand):
                finish_expand()
            # 收起/展开是整块面板换几何：自己再标脏一次，底和内容在同一帧里落定
            # （录屏里 4.2s / 4.7~4.9s 那两段空白就是过渡帧没画到底）。
            self.update()
        # 同上，而且这一下必须同步：窗口是半透明的，几何变了却还没画的那一帧
        # 会直接透到桌面上。
        self.repaint()
        motion = getattr(self.host, '_wallpaper_motion', None)
        if motion is not None and hasattr(motion, 'note_live_media_changed'):
            motion.note_live_media_changed()

    def begin_live_resize(self):
        """分隔条拖动开始：当前页进入轻量拖动模式（网页冻帧、代码与变更延迟重排/着色）。"""
        self._live_resizing = True
        page = self.pages.currentWidget()
        if page is self.changes_page:
            self.diff.begin_live_resize()
            return True
        hook = getattr(page, 'begin_live_resize', None)
        if hook is not None:
            hook()
        # 始终返回 True，保证拖动结束时 `_thaw_panel` 必定配对调用 `end_live_resize()`，
        # 不会把 `self._live_resizing` 卡死在 True 导致后续轮询刷新被长期屏蔽。
        return True

    def end_live_resize(self):
        self._live_resizing = False
        page = self.pages.currentWidget()
        if page is self.changes_page:
            self.diff.end_live_resize()
            self._elide_change_header()
        else:
            hook = getattr(page, 'end_live_resize', None)
            if hook is not None:
                hook()
        motion = getattr(self.host, '_wallpaper_motion', None)
        if motion is not None and hasattr(motion, '_sync_playback'):
            motion._sync_playback()

    def set_open(self, opened):
        if not opened and self.expanded:
            self.host.workspace_splitter.cancel_resize()
            self.expanded = False
            self.host.workspace_column.setVisible(True)
            self.expand_button.setToolTip('展开工作台')
            self.back_button.setVisible(False)
        self.requested_open = bool(opened)
        if self.toggle_button.isChecked() != self.requested_open:
            self.toggle_button.setChecked(self.requested_open)
        if self.requested_open and not self.tabs.count():
            self._add_home_tab()
        description = "收起右侧栏" if self.requested_open else "打开右侧栏"
        self.toggle_button.setAccessibleName(description)
        self.toggle_button.setToolTip("右侧栏 · Ctrl+B")
        self.sync_visibility()

    def sync_toggle_visibility(self, visible=None):
        """顶栏那枚面板开关只在面板**收起**时留着。

        面板打开后，收起入口已经在面板自己的标题栏里（`close_panel`）——太阳
        旁边再挂一枚同样的开关就是重复件，还占掉对话标题的横向空间（截图反馈）。
        收起时必须把它放回来：这是除 Ctrl+B / 视图菜单之外，鼠标唯一能点到的
        重新打开入口。`visible` 由 `sync_visibility` 算好后传入，避免重复推导。
        """
        if visible is None:
            visible = not self.isHidden()
        button = getattr(self, "toggle_button", None)
        if button is None:
            return
        # 已经一致就别动：`setVisible` 会触发一次布局，顶栏每 500ms 同步一次。
        if button.isHidden() == bool(visible):
            return
        button.setVisible(not visible)

    def sync_visibility(self, *_):
        if self._closed:
            return
        was_hidden = self.isHidden()
        visible = (not self._closed and self.requested_open
                   and self.host.main_stack.currentWidget() is self.host.chat_panel)
        changed = (not was_hidden) != visible
        transcript = self.host.transcript
        updates = self.updatesEnabled()
        if changed and updates:
            self.setUpdatesEnabled(False)
        try:
            with transcript.relayout_batch(defer_offscreen=True) if changed else nullcontext():
                if visible and was_hidden:
                    if getattr(self, "_palette_pending", False):
                        theme.refresh_widgets(self)
                        self.apply_palette()
                    if not self._terminal_warmed:
                        self.warm_terminal()
                if changed:
                    self.setVisible(visible)
                splitter = getattr(self.host, 'workspace_splitter', None)
                if splitter is not None:
                    splitter.reflow()
                self.sync_toggle_visibility(visible)
                if changed:
                    self._settle_panes()
                else:
                    # Main-stack changes still need immediate header/sidebar state
                    # even when the file pane was already hidden (e.g. settings).
                    self.host._layout_stage()
            if visible:
                active_kind = self._tab_kind(self.tabs.currentIndex())
                if active_kind in (self.TAB_BROWSER, self.TAB_BACKGROUND, self.TAB_SUBAGENT):
                    self.poll_timer.stop()
                else:
                    self.poll_timer.start()
                self.sync_context()
                if was_hidden and self.search.text().strip():
                    self.search_timer.start()
                if (was_hidden and self.active_path is not None
                        and self._tab_kind(self.tabs.currentIndex()) == self.TAB_FILE):
                    preview_in_flight = (
                        self._pending("preview")
                        and getattr(self, "_pending_preview_path", None) == self.active_path
                    )
                    html_ready = (
                        not is_html_file(self.active_path)
                        or (
                            self._html_preview_page is not None
                            and not self._html_preview_page._unloaded
                            and self._html_preview_page.path == Path(self.active_path)
                        )
                    )
                    unchanged = (
                        preview_in_flight
                        or (
                            self._preview_kind is not None
                            and html_ready
                            and self._preview_stamp is not None
                            and self._preview_stamp == file_stamp(self.active_path)
                        )
                    )
                    if not unchanged:
                        self._load_preview(self.active_path)
            else:
                self.poll_timer.stop()
                self.search_timer.stop()
                for (pending_kind, _), job in self._jobs.items():
                    if pending_kind not in ('push', 'restore'):
                        job.cancelled.set()
        finally:
            if changed and updates:
                self.setUpdatesEnabled(True)

    def _settle_panes(self):
        """Flush only our layout hierarchy, without pumping input/network events.

        The first pass may fold the project sidebar or wrap the composer tools.
        Resolve that resulting geometry before exposing the conversation again.
        """
        host = self.host
        for _ in range(2):
            for widget in (host, host.right_column, host.workspace_splitter.parentWidget(),
                           host.main_panel_shell, host.main_card, host.workspace_column, host.main_panel, host.main_stack, host.chat_panel):
                layout = widget.layout()
                if layout is not None:
                    layout.activate()
            host.workspace_splitter.reflow()
            host._layout_stage()

    def _ensure_context_root(self):
        if self._closed:
            return
        raw_project = str(self.host.project)
        root = self._root if raw_project == getattr(self, "_last_raw_project", None) and self._root is not None else Path(raw_project).resolve()
        controller = self.host.session_controller
        context = (root, controller.runtime.session_id, controller.generation)
        if root != self._root or context != self._context:
            self.sync_context(force=True)

    def _open_with_tab(self, prepare_fn):
        was_open = self.requested_open
        updates = self.updatesEnabled()
        if updates:
            self.setUpdatesEnabled(False)
        try:
            self._ensure_context_root()
            if hasattr(self, "toggle_button") and not self.requested_open and not self._terminal_warmed:
                self.warm_terminal()
            result = prepare_fn(was_open)
            if hasattr(self, "toggle_button") and not self.requested_open:
                self.set_open(True)
            return result
        finally:
            if updates:
                self.setUpdatesEnabled(True)

    def sync_context(self, from_poll: bool = False, *, force: bool = False):
        if self._closed or (self.isHidden() and not force) or getattr(self, '_live_resizing', False):
            return
        raw_project = str(self.host.project)
        if raw_project == getattr(self, "_last_raw_project", None) and self._root is not None:
            root = self._root
        else:
            root = Path(raw_project).resolve()
            self._last_raw_project = raw_project
        controller = self.host.session_controller
        context = (root, controller.runtime.session_id, controller.generation)
        project_changed = root != self._root
        if project_changed:
            self._root = root
            self._invalidate("preview")
            self._pending_preview_path = None
            self._preview_loading_timer.stop()
            self._clear_preview_cache()
            self.active_path = None
            self._image = self.canvas.image = None
            self.text.clear()
            self.paths.clear()
            # 换项目等于换一整套文件与变更：标签页全部作废，只留一张新的空面板。
            self.tabs.blockSignals(True)
            while self.tabs.count():
                self.tabs.removeTab(0)
            self.tabs.blockSignals(False)
            self._tab_kinds.clear()
            self.search.clear()
            self.project_label.setText(root.name)
            self.project_label.setToolTip(str(root))
            self.tree.setRootIndex(self.file_model.setRootPath(str(root)))
            self._showing_changes = False
            self._image_controls(False)
            self.save_button.hide()
            self._elided_title_key = None
            self.viewer_name.setText("文件预览")
            self.breadcrumb.hide()
            self.attach_button.setEnabled(False)
            self.viewer_refresh_button.setEnabled(False)
            self.empty.setText("从左侧目录选择图片或文件\n\n在这里预览，聊天可继续进行")
            self.metadata.clear()
            self.pages.setCurrentWidget(self.home)
            for control in (self.attach_button, self.viewer_refresh_button, self.view_modes, self.find_button, self.copy_artifact):
                control.hide()
            # 三个工具页跟着换项目：概览/入口重算，终端回到新项目根目录。
            self.workspace_page.sync_project(root)
            for browser in self._browser_pages:
                browser.sync_project(root)
            for terminal in self._terminal_pages:
                terminal.reset(root)
            self._add_tab(self.TAB_HOME, None, "新标签页", "新标签页")
            self.tabs.setCurrentIndex(0)
            self._tab_changed(0)
        git_root = find_git_root(root) if (context != self._context or project_changed) else None
        if context != self._context:
            self._context = context
            self._artifact_override = None
            self._artifact_signature = None
            self.home.set_artifacts([])
            self._turn_changes = None
            self._turn_title = ''
            self._change_scope = 'session'
            self._scope_cache = {}
            self._scope_selection = {}
            self._change_ticket_scopes = {}
            self._commit_menu_state = None
            self.change_scope_bar.set_scope('session')
            self.change_scope_bar.set_turn_state(False)
            self.change_scope_bar.set_git_enabled(git_root is not None)
            self.change_source.blockSignals(True)
            if self.change_source.currentIndex() == TURN_SOURCE:
                self.change_source.setCurrentIndex(SESSION_SOURCE)
            self.change_source.setTabEnabled(TURN_SOURCE, False)
            self.change_source.setTabVisible(TURN_SOURCE, False)
            self.change_source.blockSignals(False)
            self._changes_cache = {}
            self._invalidate("changes")
            self.change_rows = []
            self.change_list.clear()
            self.diff.clear()
            self._sync_change_totals_and_pill([])
            self.open_changed.setEnabled(False)
            self.review_changed.setEnabled(False)
            self.save_changes.setEnabled(False)
            self._update_change_state()
            self.changes_caption.setText("本会话的文件变更 · 相对最早保留的检查点")
            self._set_change_title(0)
        if project_changed:
            self.change_scope_bar.set_git_enabled(git_root is not None)
            if not (force and self.isHidden()):
                remembered = self._project_previews.get(root)
                if remembered is not None and remembered.is_file():
                    self._display_file(remembered)
        if force and self.isHidden():
            return
        kind = self._tab_kind(self.tabs.currentIndex())
        if kind == self.TAB_HOME:
            self._refresh_artifacts()
        if kind == self.TAB_CHANGES:
            if not (from_poll and self._change_scope == 'git'
                    and time.monotonic() - getattr(self, '_last_git_changes_at', 0.0) < 6.0):
                if self._change_scope == 'git':
                    self._last_git_changes_at = time.monotonic()
                self._load_changes()
        elif (kind == self.TAB_FILE and self.active_path is not None
                and not (self._pending("preview") and getattr(self, "_pending_preview_path", None) == self.active_path)
                and file_stamp(self.active_path) != self._preview_stamp):
            self._load_preview(self.active_path)

    def refresh_preview(self):
        """手动刷新当前文件预览（HTML 预览绕过缓存重载，其余文件重读磁盘）。"""
        if self._tab_kind(self.tabs.currentIndex()) != self.TAB_FILE or self.active_path is None:
            return
        self._preview_cache_pop(self.active_path)
        self._load_preview(self.active_path, force_reload=True)
        self._spin_refresh()

    def refresh(self):
        if self.search.text().strip():
            self._search()
        if self._tab_kind(self.tabs.currentIndex()) == self.TAB_FILE and self.active_path is not None:
            self._preview_cache_pop(self.active_path)
            self._load_preview(self.active_path, force_reload=True)
        self._scope_cache.pop('session', None)
        self._scope_cache.pop('git', None)
        self._changes_cache = {}
        self._commit_menu_state = None
        self.sync_context()
        self._refresh_commit_menu_state()
        # 刷新按钮对变更页也必须是"重读一遍"：以前这里只刷新 Git 面板，本会话
        # 的改动要等 1.8s 轮询或者重开标签才更新。
        if self._showing_changes:
            self._invalidate('changes')
            self._load_changes()
        # 回执挂在旋转器落定那一刻：读盘/git 真完了才说"已刷新"，而不是按下去就喊。
        self._spin_refresh(lambda: self.host._set_status('已刷新文件与变更', timeout_ms=1600))

    def _refresh_ready(self):
        """刷新真的完成了：后台的读文件 / 读变更都收工，网页预览也不再重排。"""
        if self._pending('preview') or self._pending('changes'):
            return False
        page = getattr(self, '_html_preview_page', None)
        view = getattr(page, 'view', None) if page is not None else None
        if view is not None and self.pages.currentWidget() is page:
            try:
                return not view.page().isLoading()
            except RuntimeError:
                # 预览页已经在 Chromium 侧拆掉了：没有还要等的加载。
                return True
        return True

    def _spin_refresh(self, on_settle=None):
        """让被点的那颗刷新按钮转圈，程序化调用（没有 sender）不转。"""
        spinner = spinner_for(self.sender())
        if spinner is None:
            if on_settle is not None:
                on_settle()
            return
        spinner.start(self._refresh_ready, on_settle=on_settle)

    def _invalidate(self, kind):
        self._tickets[kind] += 1
        if kind == "preview":
            self._pending_preview_path = None
            self._preview_loading_timer.stop()
        for (pending_kind, _), job in self._jobs.items():
            if pending_kind == kind:
                job.cancelled.set()

    def _clear_preview_cache(self):
        self._preview_cache.clear()
        self._preview_cache_bytes = 0

    @staticmethod
    def _preview_cache_size(result) -> int | None:
        if not isinstance(result, dict):
            return None
        kind = result.get("kind")
        if kind == "text":
            return len(str(result.get("text", "")).encode("utf-8", "replace"))
        if kind == "image":
            img = result.get("image")
            return int(img.sizeInBytes()) if img is not None else None
        if kind == "pdf":
            pdf = result.get("pdf") or b""
            txt = result.get("text") or ""
            return len(pdf) + len(txt.encode("utf-8", "replace"))
        return None

    def _preview_cache_get(self, path: Path, stamp):
        if stamp is None:
            return None
        key = str(path)
        entry = self._preview_cache.get(key)
        if entry is None:
            return None
        cached_stamp, result, _size = entry
        if cached_stamp != stamp:
            self._preview_cache_pop(path)
            return None
        # Move to MRU end.
        del self._preview_cache[key]
        self._preview_cache[key] = entry
        return result

    def _preview_cache_pop(self, path: Path):
        key = str(path)
        entry = self._preview_cache.pop(key, None)
        if entry is not None:
            self._preview_cache_bytes = max(0, self._preview_cache_bytes - entry[2])

    def _preview_cache_put(self, path: Path, stamp, result):
        if stamp is None:
            return
        approx = self._preview_cache_size(result)
        if approx is None or approx > _PREVIEW_CACHE_ENTRY_LIMIT:
            return
        key = str(path)
        self._preview_cache_pop(path)
        while self._preview_cache and (
            len(self._preview_cache) >= _PREVIEW_CACHE_MAX_ENTRIES
            or self._preview_cache_bytes + approx > _PREVIEW_CACHE_MAX_BYTES
        ):
            oldest_key = next(iter(self._preview_cache))
            _, _, oldest_size = self._preview_cache.pop(oldest_key)
            self._preview_cache_bytes = max(0, self._preview_cache_bytes - oldest_size)
        self._preview_cache[key] = (stamp, result, approx)
        self._preview_cache_bytes += approx

    def _show_preview_loading(self):
        if (self._closed or not self._pending("preview")
                or self._tab_kind(self.tabs.currentIndex()) != self.TAB_FILE):
            return
        if self.pages.currentWidget() is self.empty and not self.empty.text():
            self.empty.setText("正在读取…")

    def _apply_preview_error(self, error: str):
        self._force_reload_preview = False
        self._reload_view_mode = None
        self._pending_preview_path = None
        self._preview_loading_timer.stop()
        viewer_updates = self.viewer.updatesEnabled()
        if viewer_updates:
            self.viewer.setUpdatesEnabled(False)
        try:
            self.attach_button.setEnabled(False)
            self.viewer_refresh_button.setEnabled(self.active_path is not None)
            self.viewer_refresh_button.setVisible(self.active_path is not None)
            self.metadata.hide()
            self.attach_button.setVisible(False)
            self.view_modes.show()
            self.find_button.setVisible(False)
            self.copy_artifact.setVisible(False)
            self._preview_kind = None
            self.view_modes.blockSignals(True)
            self.view_modes.setTabEnabled(0, False)
            self.view_modes.setTabEnabled(1, False)
            self.view_modes.blockSignals(False)
            self._image_controls(False)
            self.save_button.hide()
            self.empty.setText("无法预览\n" + error)
            self.pages.setCurrentWidget(self.empty)
        finally:
            if viewer_updates:
                self.viewer.setUpdatesEnabled(True)

    def _apply_preview_result(self, result, *, force_reload=False, preferred_mode=None):
        self._force_reload_preview = False
        self._reload_view_mode = None
        self._pending_preview_path = None
        self._preview_loading_timer.stop()
        viewer_updates = self.viewer.updatesEnabled()
        if viewer_updates:
            self.viewer.setUpdatesEnabled(False)
        try:
            self.attach_button.setEnabled(True)
            self.viewer_refresh_button.setEnabled(self.active_path is not None)
            self.viewer_refresh_button.setVisible(self.active_path is not None)
            self.metadata.hide()
            self.attach_button.setVisible(True)
            self.view_modes.show()
            self.find_button.setVisible(result['kind'] == 'text')
            self.copy_artifact.setVisible(True)
            self._preview_kind = result["kind"]
            self._textual_document = bool(result.get('extracted_document'))
            self.view_modes.setTabText(1, '文字' if result.get('extracted_document') else '代码')
            self._image_controls(self._preview_kind == "image")
            self._sync_save_button()
            if result["kind"] == "pdf":
                self.metadata.setText(f'{result["size"]:,} 字节')
                self.document_text.setPlainText(result['text'])
                self.view_modes.setTabEnabled(0, True)
                self.view_modes.setTabEnabled(1, bool(result['text']))
                try:
                    if not hasattr(self, 'paginated_preview'):
                        from codepulse.desktop.workspace.desktop_document_preview import PaginatedPreview
                        self.paginated_preview = PaginatedPreview(self.pages)
                        self.paginated_preview.failed.connect(self._pagination_failed)
                        self.pages.addWidget(self.paginated_preview)
                        self.sync_scrollbars()
                    if result.get('page_sizes') is not None:
                        self.paginated_preview._prefetched_sizes = (result['pdf'], result['page_sizes'])
                    self.paginated_preview.load(result['pdf'])
                    # 版面页是位图，页面上选不中字：复制时退回到整份提取文本。
                    self.paginated_preview.fallback_text = result['text']
                    self.view_modes.setCurrentIndex(0)
                    self._change_view_mode(0)
                except (ImportError, OSError, ValueError, RuntimeError) as exc:
                    self._pagination_failed(str(exc))
            elif result["kind"] == "video":
                self.view_modes.setTabEnabled(0, True)
                self.view_modes.setTabEnabled(1, False)
                self.view_modes.setCurrentIndex(0)
                self.attach_button.setEnabled(False)
                self.attach_button.hide()
                self.copy_artifact.hide()
                if not hasattr(self, "video_preview"):
                    from codepulse.desktop.workspace.desktop_video import VideoPreview
                    self.video_preview = VideoPreview(self.pages)
                    self.pages.addWidget(self.video_preview)
                self.pages.setCurrentWidget(self.video_preview)
                self.video_preview.load(result["path"])
                self.metadata.setText(f'{self.active_path.suffix[1:].upper()} · {result["size"] / 1_000_000:.1f} MB')
                self.metadata.hide()
            elif result["kind"] == "image":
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
                editor = self.document_text if self._textual_document else self.text
                editor.setPlainText(result["text"])
                suffix = self.active_path.suffix.lower()
                rendered = suffix in {".md", ".markdown", ".html", ".htm"}
                if not rendered:
                    self.pages.setCurrentWidget(editor)
                self.view_modes.setTabEnabled(0, rendered)
                self.view_modes.setTabEnabled(1, True)
                if suffix in {".md", ".markdown"}:
                    if force_reload:
                        self._document_render_signature = None
                    self._render_document()
                target_mode = (preferred_mode
                               if (force_reload and preferred_mode in (0, 1)
                                   and self.view_modes.isTabEnabled(preferred_mode))
                               else (0 if rendered else 1))
                self.view_modes.blockSignals(True)
                self.view_modes.setCurrentIndex(target_mode)
                self.view_modes.blockSignals(False)
                self._change_view_mode(target_mode, force_reload=force_reload)
                if result.get('extracted_document'):
                    self.metadata.setText(f'{result["size"]:,} 字节 · 文档文字提取（不含完整排版）'
                                          + (' · 内容已截取' if result['truncated'] else ''))
                    if result.get('layout_error'):
                        self.host._set_status('排版预览不可用，已显示文字：' + result['layout_error'])
                else:
                    md_notice = (
                        " · 排版仅预览前段，完整内容见「代码」"
                        if suffix in {".md", ".markdown"} and getattr(self, "_markdown_preview_truncated", False)
                        else ""
                    )
                    self.metadata.setText(
                        f'{result["size"]:,} 字节'
                        + (" · 仅显示前 2 MB" if result["truncated"] else "")
                        + md_notice
                    )
        finally:
            if viewer_updates:
                self.viewer.setUpdatesEnabled(True)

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
        if kind == "push" and ticket == self._tickets[kind]:
            self._pushing = False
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
        elif kind == "preview":
            force_reload = getattr(self, "_force_reload_preview", False)
            preferred_mode = getattr(self, "_reload_view_mode", None)
            if error:
                if self.active_path is not None:
                    self._preview_cache_pop(self.active_path)
                self._apply_preview_error(error)
                return
            if self.active_path is not None and read_preview is _DEFAULT_READ_PREVIEW:
                self._preview_cache_put(self.active_path, self._preview_stamp, result)
            self._apply_preview_result(result, force_reload=force_reload, preferred_mode=preferred_mode)
        elif kind == "commit_menu":
            if error or not isinstance(result, dict):
                return
            self._commit_menu_state = result
            self._sync_scope_bar()
            if self._change_scope == 'git' and self.change_rows:
                branch = self._active_git_branch()
                caption = f'Git 工作区未提交更改 · 相对 {branch} HEAD' if branch else 'Git 工作区未提交更改 · 相对当前 HEAD'
                cached = self._scope_cache.get('git')
                omitted = cached[1] if cached else 0
                self.changes_caption.setText(caption + (f"\n{omitted} 个大文件、二进制或不可读文件未计入" if omitted else ""))
            menu = getattr(self, 'commit_menu_popup', None)
            if popup_open(menu):
                self._sync_commit_popup_rows(menu, result)
        elif kind == "push":
            self._pushing = False
            if error:
                self.host._set_status(f'推送失败：{error}', timeout_ms=4000)
            else:
                target = result.get('target') if isinstance(result, dict) else ''
                self.host._set_status(f'已推送到 {target}' if target else '推送完成', timeout_ms=3000)
            self.on_git_mutated(refresh_changes=True)
        elif kind == "restore":
            if error:
                self.host._set_status(f'撤销更改失败：{error}', timeout_ms=4000)
                return
            self.host._set_status(str(result or '已撤销文件更改'), timeout_ms=2600)
            if self._tab_kind(self.tabs.currentIndex()) == self.TAB_FILE and self.active_path is not None:
                self._preview_cache_pop(self.active_path)
                self._load_preview(self.active_path)
            self.on_git_mutated(refresh_changes=True)
        elif kind == "changes":
            ticket_scope = self._change_ticket_scopes.pop(ticket, self._change_scope)
            if ticket_scope != self._change_scope:
                return
            if error:
                self._scope_cache.pop(ticket_scope, None)
                self.changes_caption.setText("读取变更失败：" + error)
                self._update_change_state(error=error)
                return
            rows, omitted, *repository = result
            self._scope_cache[ticket_scope] = (list(rows), int(omitted or 0), repository)
            self._apply_change_rows(ticket_scope, list(rows), int(omitted or 0))
            overview = getattr(self.host, "overview_store", None)
            if overview is not None:
                overview.ingest_workspace_changes(ticket_scope, list(rows))

    def _tree_clicked(self, index):
        if index.isValid() and not self.file_model.isDir(index):
            self.open_file(self.file_model.filePath(index))

    def _change_view_mode(self, index, *, force_reload=False):
        if not hasattr(self, "pages") or self._showing_changes:
            return
        if self._preview_kind == "image":
            self.pages.setCurrentWidget(self.image_scroll)
        elif self._preview_kind == "video" and hasattr(self, "video_preview"):
            self.pages.setCurrentWidget(self.video_preview)
        elif self._preview_kind == "text":
            if is_html_file(self.active_path):
                # `.html` 的「预览」是 Chromium：QTextDocument 不执行脚本，
                # canvas / 模块脚本页面在那里只剩一张空页（见 `HtmlPreview`）。
                if index == 0:
                    page = self._html_page()
                    if force_reload and page.path == Path(self.active_path):
                        page.reload()
                    else:
                        page.load(self.active_path)
                    self.pages.setCurrentWidget(page)
                else:
                    self.pages.setCurrentWidget(self.text)
                    if self._html_preview_page is not None:
                        self._html_preview_page.stop(freeze=True)
                return
            self.pages.setCurrentWidget(self.document_text if getattr(self, '_textual_document', False) else
                                        self.document_preview if index == 0 else self.text)
        elif self._preview_kind == 'pdf' and hasattr(self, 'paginated_preview'):
            self.pages.setCurrentWidget(self.paginated_preview if index == 0 else self.document_text)
            self.find_button.setVisible(index == 1)

    def _pagination_failed(self, error):
        if self._preview_kind != 'pdf':
            return
        self.view_modes.setTabEnabled(0, False)
        if self.document_text.toPlainText():
            self.view_modes.setCurrentIndex(1)
            self.pages.setCurrentWidget(self.document_text)
            self.find_button.show()
        else:
            self.empty.setText('无法显示文档排版\n' + error)
            self.pages.setCurrentWidget(self.empty)
        self.host._set_status('排版预览不可用：' + error)

    def _render_document(self):
        """把 Markdown 贴进 QTextDocument。

        `.html` 不在这里渲染：QTextDocument 只贴静态文字，脚本不跑、canvas 是空的，
        单文件网页产物在那边就是一张空页。网页走 `_change_view_mode` 里的 Chromium。
        """
        if self.active_path is None:
            return
        suffix = self.active_path.suffix.lower()
        if suffix not in {".md", ".markdown"}:
            return
        # QTextDocument.revision also changes when a theme updates formatting.
        # Compare the source itself so style-only changes cannot trigger parsing.
        source = self.text.toPlainText()
        signature = (self.active_path, source)
        if signature == getattr(self, '_document_render_signature', None):
            return
        # Theme colors come from the browser's palette. Baking them into the
        # document forced a full Markdown/HTML parse on every theme change.
        default_css = f"body {{ font-size:16px; }} pre, code {{ font-family:{WORKSPACE_MONO_FONT_STACK_CSS}; }}"
        if self.document_preview.document().defaultStyleSheet() != default_css:
            self.document_preview.document().setDefaultStyleSheet(default_css)
        preview_source, self._markdown_preview_truncated = _bounded_markdown_preview(source)
        # `![](./fig.png)` 是 README 的标准写法：没有 baseUrl 时这些相对路径
        # 解析不到任何东西，整张图是空白。基准目录取当前文件所在目录，
        # 网络地址仍然被 `DocumentPreview.loadResource` 挡在外面。
        from PySide6.QtCore import QUrl
        self.document_preview.document().setBaseUrl(QUrl.fromLocalFile(str(self.active_path.parent)))
        self.document_preview.setMarkdown(preview_source)
        self._document_render_signature = signature

    def _html_page(self):
        """按需创建的 Chromium 预览页；`HtmlPreview` 自己管组件缺失与加载失败。"""
        if self._html_preview_page is None:
            from codepulse.desktop.workspace.desktop_workspace_browser import HtmlPreview
            self._html_preview_page = HtmlPreview(self.pages)
            # 项目根传给预览页：静态服务只暴露项目内目录（见 HtmlPreview.page_url）。
            self._html_preview_page.root = self._root
            self.pages.addWidget(self._html_preview_page)
        return self._html_preview_page

    def _search_changed(self, text):
        if self._showing_changes:
            query = text.strip().casefold()
            visible_count = 0
            for index in range(self.change_list.count()):
                item = self.change_list.item(index)
                hidden = query not in item.text().casefold()
                item.setHidden(hidden)
                if not hidden:
                    visible_count += 1
            self._change_filter_empty.setVisible(bool(query) and self.change_list.count() > 0 and visible_count == 0)
            self._sync_change_sidebar_size()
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

    # ── 空面板上的四个动作 ───────────────────────────────────────
    #
    # 首页选择在当前标签内打开；浏览器和终端各自持有独立页面。
    def _replace_tab(self, index, kind, payload, title, tooltip=""):
        """就地替换指定标签页的类型与展示元数据（用于复用空的新标签页）。"""
        self._tab_kinds[index] = (kind, payload)
        self.tabs.setTabText(index, title)
        self.tabs.setTabToolTip(index, tooltip or title)
        self.tabs.setTabIcon(index, self._tab_icon(kind, payload))
        close = self.tabs.tabButton(index, QTabBar.ButtonPosition.RightSide)
        if close is not None:
            close.setToolTip('关闭')
            close.setAccessibleName('关闭标签页 ' + title)

    def _open_action_tab(self, kind, payload, title, tooltip):
        index = self.tabs.currentIndex()
        if self._tab_kind(index) == self.TAB_HOME:
            self._replace_tab(index, kind, payload, title, tooltip)
        else:
            index = self._add_tab(kind, payload, title, tooltip)
        if self.tabs.currentIndex() != index:
            self.tabs.setCurrentIndex(index)
        else:
            self._tab_changed(index)
        return index

    def _ensure_tab(self, kind, title, tooltip="", on_create=None):
        if kind != self.TAB_HOME and self._tab_kind(self.tabs.currentIndex()) == self.TAB_HOME:
            index = self._open_action_tab(kind, None, title, tooltip or title)
            if on_create is not None:
                on_create()
            return index
        index = self._find_tab(kind)
        if index < 0:
            index = self._add_tab(kind, None, title, tooltip or title)
            if on_create is not None:
                on_create()
        if self.tabs.currentIndex() != index:
            self.tabs.setCurrentIndex(index)
        else:
            self._tab_changed(index)
        return index

    def _touch_browser(self, browser):
        if browser is not None:
            self._browser_use_seq += 1
            browser._last_used_seq = self._browser_use_seq

    def _find_matching_browser_tab(self, target):
        current = self.tabs.currentIndex()
        if self._tab_kind(current) == self.TAB_BROWSER:
            page = self._tab_payload(current)
            if page is not None and page.matches_url(target):
                return current
        for index, (kind, page) in enumerate(self._tab_kinds):
            if kind == self.TAB_BROWSER and page is not None and page.matches_url(target):
                return index
        return -1

    def _find_blank_browser_tab(self):
        for index, (kind, page) in enumerate(self._tab_kinds):
            if kind == self.TAB_BROWSER and page is not None and page.is_blank():
                return index
        return -1

    def _select_browser_tab_for_reuse(self):
        open_browsers = [
            (index, page) for index, (kind, page) in enumerate(self._tab_kinds)
            if kind == self.TAB_BROWSER and page is not None
        ]
        if not open_browsers:
            return -1, None
        return min(
            open_browsers,
            key=lambda item: (0 if item[1].is_blank() else 1, item[1]._last_used_seq),
        )

    def open_url(self, url):
        """打开链接：本机文件进文件预览，其余进浏览器。

        本地的 txt/json/md/py 一旦交给浏览器，读法就变成 Chromium 自己的：
        JSON 会被它的查看器接管，在地址栏下面插一条自带样式的「Pretty-print」
        工具条和白底内容区——跟 `TAB_FILE` 的等宽高亮、行号、主题底色完全两套。
        所以本地文件统一转 `open_file`（html 也走那条路，里面有网页预览页），
        浏览器标签只留给网址与手动输入的地址。
        """
        from PySide6.QtCore import QUrl
        from codepulse.desktop.workspace.desktop_workspace_browser import browser_url, local_file_path
        self._ensure_context_root()
        raw = url.toString() if isinstance(url, QUrl) else str(url)
        local = local_file_path(raw, self._root)
        if local is not None:
            self.open_file(local)
            return
        if raw.lower().startswith('file:'):
            # 聊天里的文件名链接是渲染那一刻解析成绝对地址的，文件可能在
            # 点之前就被移走/删掉了。这时交给浏览器只会铺一页 Chromium 的
            # 白屏，不如在状态栏说清楚。
            self.set_open(True)
            missing = QUrl(raw).toLocalFile() or raw
            # 措辞里带「不存在」：状态栏本身是隐藏的，真正的可见反馈是浮层
            # 提示，而它只认 "失败/无法/错误/不存在/…" 这组词。
            self.host._set_status('文件不存在或已被移动：' + missing)
            return
        try:
            target = browser_url(raw, self._root)
        except ValueError as exc:
            self.set_open(True)
            self.host._set_status(str(exc))
            return
        if target.isEmpty():
            return

        def _prepare(_was_open):
            matched_index = self._find_matching_browser_tab(target)
            if matched_index >= 0:
                browser = self._tab_payload(matched_index)
                if self.tabs.currentIndex() != matched_index:
                    self.tabs.setCurrentIndex(matched_index)
                else:
                    self._touch_browser(browser)
                if browser is not None and browser.needs_reload():
                    browser.open_path(raw)
                return
            current_index = self.tabs.currentIndex()
            current_kind = self._tab_kind(current_index)
            current_browser = self._tab_payload(current_index) if current_kind == self.TAB_BROWSER else None
            if current_browser is not None and current_browser.is_blank():
                self._touch_browser(current_browser)
                current_browser.open_path(raw)
                return
            if current_kind != self.TAB_HOME:
                blank_index = self._find_blank_browser_tab()
                if blank_index >= 0:
                    blank_browser = self._tab_payload(blank_index)
                    self.tabs.setCurrentIndex(blank_index)
                    blank_browser.open_path(raw)
                    return
            self._prepare_browser_tab()
            self.browser_page.open_path(raw)

        self._open_with_tab(_prepare)

    def open_preview(self, request):
        """A worker can request navigation, but only the GUI owns this surface."""
        if request.future.done():
            return

        def _prepare(_was_open):
            if self._tab_kind(self.tabs.currentIndex()) != self.TAB_BROWSER:
                self._prepare_browser_tab()
            self.browser_page.open_preview(request)

        self._open_with_tab(_prepare)

    def _prepare_browser_tab(self):
        browser = next((page for page in self._browser_pages
                        if self._find_tab(self.TAB_BROWSER, page) < 0), None)
        if browser is None:
            if len(self._browser_pages) >= 4:
                tab_index, browser = self._select_browser_tab_for_reuse()
                if tab_index >= 0 and browser is not None:
                    self.tabs.setCurrentIndex(tab_index)
                    self._touch_browser(browser)
                    self.host._set_status("浏览器标签已达上限（4 个），已复用现有标签页。", timeout_ms=2400)
                    return tab_index, browser
            else:
                browser = WorkspaceBrowser(self)
                self._browser_pages.append(browser)
                self.pages.addWidget(browser)
        index = self._open_action_tab(self.TAB_BROWSER, browser, '新标签页', '浏览器')
        self._touch_browser(browser)
        return index, browser

    def _open_browser_tab(self, *, focus_url=True):
        """将首页变成独立浏览器，或新增一个独立浏览器标签（上限 4 个以限制 Chromium profile 内存）。"""
        index, browser = self._open_with_tab(lambda _was_open: self._prepare_browser_tab())
        if focus_url and browser is not None:
            browser.setFocus_url()
        return index

    def open_in_browser(self):
        """将首页变成独立浏览器，或新增一个独立浏览器标签（上限 4 个以限制 Chromium profile 内存）。"""
        return self._open_browser_tab(focus_url=True)

    def reveal_workspace(self):
        """打开完整项目文件树。"""
        return self._open_with_tab(
            lambda _was_open: self._ensure_tab(self.TAB_WORKSPACE, '文件', '工作空间')
        )

    def open_terminal(self):
        """终端标签页：在项目目录里执行命令的控制台。"""
        def _prepare(_was_open):
            if self._tab_kind(self.tabs.currentIndex()) != self.TAB_HOME:
                index = self._find_tab(self.TAB_TERMINAL)
                if index >= 0:
                    self.tabs.setCurrentIndex(index)
                    return index
            terminal = next((page for page in self._terminal_pages
                             if self._find_tab(self.TAB_TERMINAL, page) < 0), None)
            if terminal is None:
                terminal = WorkspaceTerminal(self)
                self._terminal_pages.append(terminal)
                self.pages.addWidget(terminal)
                self.sync_scrollbars()
            return self._open_action_tab(self.TAB_TERMINAL, terminal, 'xterm-256color', '终端')

        index = self._open_with_tab(_prepare)
        if not self.isHidden() and self._tab_kind(index) == self.TAB_TERMINAL:
            self.terminal_page.focus_input()
        return index

    def open_background_task(self, terminal_id: str):
        """后台任务详情：只读输出，按 terminal id 复用同一张标签页。"""
        from codepulse.desktop.shell.desktop_background_tasks import BackgroundTaskDetail, short_title

        def _prepare(_was_open):
            board = getattr(self.host, "background_board", None)
            view = board.view_of(terminal_id) if board is not None else None
            title = short_title(view, 18) if view is not None else "后台任务"
            index = self._find_tab(self.TAB_BACKGROUND, terminal_id)
            if index < 0:
                page = BackgroundTaskDetail(self, terminal_id)
                self._background_pages[terminal_id] = page
                self.pages.addWidget(page)
                return self._open_action_tab(self.TAB_BACKGROUND, terminal_id, title,
                                             short_title(view, 40) if view is not None else "后台任务")
            if self.tabs.currentIndex() != index:
                self.tabs.setCurrentIndex(index)
            else:
                self._tab_changed(index)
            return index

        return self._open_with_tab(_prepare)

    def open_subagent_detail(self, task_id: str):
        """子智能体详情：只读模型/上下文/任务产出，按 task id 复用同一张标签页。"""
        from codepulse.desktop.workspace.desktop_subagent_detail import SubagentDetail

        def _prepare(_was_open):
            store = getattr(self.host, "overview_store", None)
            snap = store.subagent_snapshot(task_id) if store is not None else None
            raw_title = snap.display_title if snap is not None else "子智能体"
            title = raw_title if len(raw_title) <= 18 else raw_title[:17] + "…"
            index = self._find_tab(self.TAB_SUBAGENT, task_id)
            if index < 0:
                page = SubagentDetail(self, task_id)
                self._subagent_pages[task_id] = page
                self.pages.addWidget(page)
                return self._open_action_tab(self.TAB_SUBAGENT, task_id, title, raw_title)
            if self.tabs.currentIndex() != index:
                self.tabs.setCurrentIndex(index)
            else:
                self._tab_changed(index)
            return index

        return self._open_with_tab(_prepare)

    def open_file(self, path):
        path = Path(path).resolve()
        self._open_with_tab(lambda was_open: self._display_file(path, replace_home=not was_open))

    def present_tool_output(self, event):
        """Open declared deliverables, never infer them from prompt words.

        write/edit 是过程修改，不再触发自动展开——否则写一个中间脚本就把
        右侧面板顶开。只有交付声明（deliver）和媒体生成这类“天生是成品”的
        输出才值得打断用户。
        """
        from codepulse.agent import ToolPhase
        from codepulse.desktop.workspace.desktop_artifacts import artifact_path
        # Agent 自己提交/切换/推送后，及时失效提交菜单与变更缓存并刷新当前视图。
        if (event.phase == ToolPhase.END and event.name in GIT_MUTATING_TOOLS
                and event.result is not None and not event.result.is_error):
            self.on_git_mutated(refresh_changes=True)
        # 判定与路径解析只有 artifact_path 一份：这里以前又写了一遍 expanduser /
        # 项目相对路径，和产物卡片各算各的。失败的结果不打断用户，所以仍然早退。
        if (not self.host.preferences.auto_expand_artifacts or event.phase != ToolPhase.END
                or event.result is None or event.result.is_error):
            return
        path = artifact_path(event.name, event.arguments, event.result.content,
                             event.result.is_error, self.host.project)
        if path is not None and path.is_file():
            if getattr(self.host, 'busy', False):
                # 本轮还没说完：只记下最后一个成品，收尾时统一展开。运行中就把
                # 面板顶开，读起来像「结果已经出来了」，顶栏却还在跑工具。
                self._pending_output = path
                return
            self.open_file(path)

    def reveal_pending_output(self):
        """本轮结束：把运行中攒下的自动展开落到实处（取最后一个成品）。"""
        path, self._pending_output = self._pending_output, None
        if path is not None and Path(path).is_file():
            self.open_file(path)

    def active_editor(self):
        """The widget whose text is currently visible, not just the last tab flag."""
        page = self.pages.currentWidget()
        if page is self.changes_page:
            return self.diff
        if self._html_preview_page is not None and page is self._html_preview_page:
            # 网页预览页里没有可选文字（渲染结果不是文本）：复制退回到源码。
            return self.text
        if page is self.document_preview:
            return self.document_preview
        if page is self.text:
            return self.text
        if page is self.document_text:
            return self.document_text
        return None

    def copy_content(self):
        if (self._preview_kind == 'pdf' and hasattr(self, 'paginated_preview')
                and self.pages.currentWidget() is self.paginated_preview):
            self.paginated_preview.copy_selection()
            return
        if self.pages.currentWidget() is self.image_scroll and self._image is not None:
            from PySide6.QtWidgets import QApplication
            QApplication.clipboard().setImage(self._image)
            self.host._set_status("已复制图片", timeout_ms=2200)
            return
        editor = self.active_editor()
        if editor is None:
            self.host._set_status("当前视图没有可复制的内容", timeout_ms=2600)
            return
        cursor = editor.textCursor()
        content = (cursor.selectedText().replace('\u2029', '\n')
                   if cursor.hasSelection() else editor.toPlainText())
        if not content:
            self.host._set_status("当前视图没有可复制的内容", timeout_ms=2600)
            return
        from PySide6.QtWidgets import QApplication
        QApplication.clipboard().setText(content)
        self.host._set_status("已复制选区" if cursor.hasSelection() else "已复制内容", timeout_ms=2200)

    # ── 标签页 ───────────────────────────────────────────────────
    #
    # 右侧栏是浏览器式标签栏：种类决定图标与页面，`_tab_kinds` 与 QTabBar 的
    # 下标严格一一对应。文件标签可以同时开多张，变更页与「新标签页」也是标签，
    # 浏览器与终端载荷为各自页面，独立保存导航与进程状态。
    def _tab_kind(self, index):
        return self._tab_kinds[index][0] if 0 <= index < len(self._tab_kinds) else None

    def _tab_payload(self, index):
        return self._tab_kinds[index][1] if 0 <= index < len(self._tab_kinds) else None

    def _find_tab(self, kind, payload=None):
        for index, (current, value) in enumerate(self._tab_kinds):
            if current == kind and (payload is None or value == payload):
                return index
        return -1

    def _tab_icon(self, kind, payload=None):
        dpr, muted = self.devicePixelRatioF(), theme.token("muted")
        if kind == self.TAB_FILE and payload is not None:
            return icon(file_icon_kind(payload), muted, dpr, size=16)
        return icon({self.TAB_CHANGES: "tab", self.TAB_HOME: "tab",
                     self.TAB_WORKSPACE: "folder", self.TAB_BROWSER: "browser",
                     self.TAB_TERMINAL: "terminal", self.TAB_BACKGROUND: "history",
                     self.TAB_SUBAGENT: "tool_team"}.get(kind, "workspace"),
                    muted, dpr, size=16)

    def _add_tab(self, kind, payload=None, title="", tooltip=""):
        if kind == self.TAB_HOME and payload is None:
            self._tab_serial += 1
            payload = self._tab_serial
        index = self.tabs.addTab(title)
        self._tab_kinds.append((kind, payload))
        self.tabs.setTabIcon(index, self._tab_icon(kind, payload))
        self.tabs.setTabToolTip(index, tooltip or title)
        close = QPushButton()
        close.setFixedSize(22, 22)
        # 关掉焦点：不接键盘焦点，也就不吃 `QPushButton:focus` 那块底色，
        # 鼠标移开后会自己回到与页签同底的样子。
        close.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        close.setProperty("workspaceIcon", "close")
        close.setProperty('workspaceTabClose', True)
        self._refresh_tab_close_icon(close, hovered=False)
        close.installEventFilter(self)
        close.setToolTip("关闭")
        close.setAccessibleName("关闭标签页 " + title)
        # 首页可变为其他种类；按关闭按钮身份寻找当前标签，避免捕获过期种类。
        close.clicked.connect(lambda _checked=False, button=close: self._close_tab_button(button))
        self.tabs.setTabButton(index, QTabBar.ButtonPosition.RightSide, close)
        # 属性选择器（[workspaceTabClose="true"]）按 polish 时的属性值匹配，
        # 所以在挂到页签栏之后再让样式重算一次，常驻底色才会被清掉。
        close.style().unpolish(close)
        close.style().polish(close)
        self.tabs.sync_close_buttons()
        return index

    def _refresh_tab_close_icon(self, button, hovered=None):
        if hovered is None:
            hovered = button.underMouse()
        color = theme.token('ink') if hovered else ('#a3a6bc' if self.dark else theme.token('muted'))
        button.setIcon(icon('close', color, self.devicePixelRatioF(), size=12))
        button.setIconSize(QSize(12, 12))
        # 悬停只换 × 本身的颜色（灰 → 正文色），不铺底色；属性留着给测试和
        # 样式钩子用，也方便以后要加别的悬停效果。只有真换了状态才重算。
        hovered = bool(hovered)
        if button.property('tabCloseHover') != hovered:
            button.setProperty('tabCloseHover', hovered)
            button.style().unpolish(button)
            button.style().polish(button)
            button.update()

    def _close_tab_button(self, button):
        for index in range(self.tabs.count()):
            if self.tabs.tabButton(index, QTabBar.ButtonPosition.RightSide) is button:
                self.close_tab(index)
                return

    def _add_home_tab(self):
        """加一张「新标签页」并切到它，不改动面板开关状态。"""
        index = self._add_tab(self.TAB_HOME, None, "新标签页", "新标签页")
        if self.tabs.currentIndex() != index:
            self.tabs.setCurrentIndex(index)
        else:
            self._tab_changed(index)
        return index

    def new_tab(self):
        """「+」：加一张新标签页，内容是空面板上的四个动作。"""
        self._artifact_override = None
        index = self._add_home_tab()
        if hasattr(self, "toggle_button") and not self.requested_open:
            self.set_open(True)
        return index

    def show_artifacts(self, paths):
        def _prepare(_was_open):
            self._artifact_override = list(paths)
            self._ensure_tab(self.TAB_HOME, '新标签页')
            self.home.set_artifacts(self._artifact_override)

        self._open_with_tab(_prepare)
        self.sync_context()

    def _refresh_artifacts(self):
        from codepulse.desktop.workspace.desktop_artifacts import history_artifacts
        history = self.host.conversation.history
        signature = (self._context, id(history), len(history),
                     sum(len(message.tool_results) for message in history[-2:]))
        if signature != getattr(self, '_artifact_signature', None):
            self._artifact_signature = signature
            self._session_artifacts = history_artifacts(history, self.host.project)
        paths = getattr(self, '_artifact_override', None)
        self.home.set_artifacts(paths if paths is not None else getattr(self, '_session_artifacts', []))

    def _artifacts_maybe_changed(self, *_):
        """文件树报外部增删时，让首页产物列表重过一遍存在性；没变化就原样早退。"""
        if self._closed or self._tab_kind(self.tabs.currentIndex()) != self.TAB_HOME:
            return
        if self.home.artifact_paths and self.home.isVisible():
            self.home.set_artifacts(self.home.artifact_paths)

    def _display_file(self, path, *, replace_home=False):
        index = self._find_tab(self.TAB_FILE, path)
        replaced = False
        if index < 0:
            if path not in self.paths:
                self.paths.append(path)
            if replace_home and self.tabs.count() == 1 and self._tab_kind(0) == self.TAB_HOME:
                index = 0
                self._replace_tab(index, self.TAB_FILE, path, path.name, str(path))
                replaced = True
            else:
                index = self._add_tab(self.TAB_FILE, path, path.name, str(path))
        if self.tabs.currentIndex() != index:
            self.tabs.setCurrentIndex(index)
        elif replaced:
            self._tab_changed(index)
        else:
            stamp = file_stamp(path)
            html_ready = (
                not is_html_file(path)
                or (
                    self._html_preview_page is not None
                    and not self._html_preview_page._unloaded
                    and self._html_preview_page.path == Path(path)
                )
            )
            already_showing = (
                self.active_path == path
                and self._preview_kind is not None
                and self._preview_stamp == stamp
                and html_ready
            )
            if not already_showing:
                self._load_preview(path)

    def _tab_changed(self, index):
        kind = self._tab_kind(index)
        if kind is None:
            return
        viewer_updates = self.viewer.updatesEnabled()
        if viewer_updates:
            self.viewer.setUpdatesEnabled(False)
        try:
            self.tabs.sync_close_buttons()
            self._invalidate("preview")
            self._image_controls(False)
            self.metadata.clear()
            self.metadata.hide()
            self.breadcrumb.hide()
            self.code_find.hide()
            self._showing_changes = kind == self.TAB_CHANGES
            if self._html_preview_page is not None and kind != self.TAB_FILE:
                self._html_preview_page.stop(freeze=True)
            self._sync_viewer_bar(kind)
            self.attach_button.setEnabled(False)
            self.viewer_refresh_button.setEnabled(False)
            self._preview_kind = None
            self.view_modes.blockSignals(True)
            self.view_modes.setTabEnabled(0, False)
            self.view_modes.setTabEnabled(1, False)
            self.view_modes.blockSignals(False)
            if kind == self.TAB_CHANGES:
                self.attach_button.hide()
                self.viewer_refresh_button.hide()
                self.view_modes.hide()
                self._elided_title_key = None
                self._viewer_file_icon.hide()
                self._viewer_file_dir.setText("")
                self._viewer_file_dir.hide()
                self.viewer_name.setText("工作区变更")
                self.viewer_name.show()
                self.pages.setCurrentWidget(self.changes_page)
                self.copy_artifact.show()
                self.find_button.show()
                self._place_change_list()
                self._update_change_state()
                if hasattr(self, "poll_timer") and not self.isHidden():
                    self._load_changes()
            elif kind == self.TAB_FILE:
                self._place_change_list()
                self.fit, self.zoom = True, 100
                self._load_preview(self._tab_payload(index))
            else:
                # 新标签页 / 工作空间 / 浏览器 / 终端 / 后台任务：各自的页面，没有查看栏要维护。
                if kind == self.TAB_BROWSER:
                    self.browser_page = self._tab_payload(index)
                    self._touch_browser(self.browser_page)
                elif kind == self.TAB_TERMINAL:
                    self.terminal_page = self._tab_payload(index)
                page = {self.TAB_HOME: self.home,
                        self.TAB_WORKSPACE: self.workspace_page,
                        self.TAB_BROWSER: self.browser_page,
                        self.TAB_TERMINAL: self.terminal_page,
                        self.TAB_BACKGROUND: self._background_pages.get(self._tab_payload(index)),
                        self.TAB_SUBAGENT: self._subagent_pages.get(self._tab_payload(index))}[kind]
                self._place_change_list()
                self.attach_button.hide()
                self.viewer_refresh_button.hide()
                self.view_modes.hide()
                self.copy_artifact.hide()
                self.find_button.hide()
                self.pages.setCurrentWidget(page if page is not None else self.home)
                # 这些页默认不带左侧目录；上一页临时展开的目录也收回去。
                self._home_tree = False
                if kind == self.TAB_HOME:
                    self._refresh_artifacts()
            self._sync_explorer()
        finally:
            if viewer_updates:
                self.viewer.setUpdatesEnabled(True)
        if hasattr(self, "poll_timer"):
            if self.isHidden() or kind in (self.TAB_BROWSER, self.TAB_BACKGROUND, self.TAB_SUBAGENT):
                self.poll_timer.stop()
            elif not self.poll_timer.isActive():
                self.poll_timer.start()
        if kind == self.TAB_TERMINAL:
            self.terminal_page.focus_input()

    def _sync_viewer_bar(self, kind):
        """查看栏只属于文件与变更页；其余页不该有「加入对话 / 预览」这些按钮。"""
        self.viewer_bar.setVisible(kind == self.TAB_FILE)

    def close_tab(self, index):
        if not 0 <= index < len(self._tab_kinds):
            return
        kind, payload = self._tab_kinds[index]
        if kind == self.TAB_FILE:
            if payload in self.paths:
                self.paths.remove(payload)
            if not self.paths:
                self._project_previews.pop(self._root, None)
        elif kind == self.TAB_TERMINAL:
            # 关终端标签页就得停掉还在跑的命令，不能让它挂着孤儿进程。
            payload.reset(self._root or self.host.project)
        elif kind == self.TAB_BACKGROUND:
            # 关的只是"看输出"的窗口，后台进程继续跑；取消要在胶囊面板里点。
            page = self._background_pages.pop(payload, None)
            if page is not None:
                self.pages.removeWidget(page)
                page.deleteLater()
        elif kind == self.TAB_SUBAGENT:
            page = self._subagent_pages.pop(payload, None)
            if page is not None:
                self.pages.removeWidget(page)
                page.deleteLater()
        elif kind == self.TAB_BROWSER:
            payload.sync_project(self._root or self.host.project)
        self._tab_kinds.pop(index)
        # 先静音再删：removeTab 会顺手把 currentChanged 发出来，那时下标已经对不上。
        self.tabs.blockSignals(True)
        self.tabs.removeTab(index)
        self.tabs.blockSignals(False)
        if not self.tabs.count():
            if kind == self.TAB_FILE:
                self.active_path = None
                if is_html_file(payload) and self._html_preview_page is not None:
                    self._html_preview_page.unload()
            self._artifact_override = None
            self.set_open(False)
            return
        # Removing the current tab can keep its numeric index while selecting
        # a different file, so explicitly resolve the active tab again.
        self._tab_changed(self.tabs.currentIndex())
        if kind == self.TAB_FILE and is_html_file(payload) and self._html_preview_page is not None:
            current_kind = self._tab_kind(self.tabs.currentIndex())
            current_payload = self._tab_payload(self.tabs.currentIndex())
            if current_kind != self.TAB_FILE or not is_html_file(current_payload):
                self._html_preview_page.unload()

    def _load_preview(self, path, *, force_reload=False):
        self._showing_changes = False
        preferred_mode = (self.view_modes.currentIndex()
                          if force_reload and self.active_path == path else None)
        self._force_reload_preview = bool(force_reload)
        self._reload_view_mode = preferred_mode
        self._pending_preview_path = None
        self._preview_loading_timer.stop()
        if self._html_preview_page is not None and not is_html_file(path):
            # 换到别的文件：网页预览页要停下，页面里的动画循环不该在后台继续跑。
            self._html_preview_page.stop(freeze=True)
        self._leave_compact_explorer()
        self._place_change_list()
        self.active_path = path
        self._project_previews[self._root] = path
        self._reveal_file(path)
        stamp = file_stamp(path)
        self._preview_stamp = stamp
        self._preview_kind = None
        self._update_file_title()
        # 视频页不摆标题：名字已经在页签上，打开文件夹与另存为都在右侧 ⋯ 菜单里，
        # 查看栏留一行空白只会把播放器往下压。
        self.viewer_name.setVisible(path.suffix.lower() not in INLINE_VIDEO_SUFFIXES)
        self.viewer_name.setToolTip(str(path))
        display_path = path.relative_to(self._root).as_posix() if self._root and path.is_relative_to(self._root) else str(path)
        self.breadcrumb.setText(display_path)
        self.breadcrumb.setToolTip(str(path))
        self.breadcrumb.hide()
        if not force_reload and read_preview is _DEFAULT_READ_PREVIEW:
            cached = self._preview_cache_get(path, stamp)
            if cached is not None:
                self._invalidate("preview")
                self._apply_preview_result(cached)
                return
            suffix = path.suffix.lower()
            can_sync_fast = (
                stamp is not None
                and (
                    suffix in INLINE_VIDEO_SUFFIXES
                    or (suffix not in IMAGE_SUFFIXES
                        and suffix not in DOCUMENT_SUFFIXES
                        and stamp[1] <= _SYNC_FAST_TEXT_LIMIT)
                )
            )
            if can_sync_fast:
                self._invalidate("preview")
                try:
                    result = _DEFAULT_READ_PREVIEW(path, _NEVER_CANCEL)
                except (OSError, ValueError) as exc:
                    self._apply_preview_error(str(exc))
                else:
                    self._preview_cache_put(path, stamp, result)
                    self._apply_preview_result(result)
                return
        self.view_modes.blockSignals(True)
        self.view_modes.setTabEnabled(0, False)
        self.view_modes.setTabEnabled(1, False)
        self.view_modes.blockSignals(False)
        self._image = self.canvas.image = None
        self._image_controls(False)
        self.save_button.hide()
        self.metadata.clear()
        self.attach_button.setEnabled(False)
        self.viewer_refresh_button.setEnabled(True)
        self.viewer_refresh_button.show()
        self._pending_preview_path = path
        if (is_html_file(path) and self._html_preview_page is not None
                and self._html_preview_page.view is not None
                and (force_reload or self._html_preview_page.path is None or self._html_preview_page._unloaded)):
            if not force_reload and read_preview is _DEFAULT_READ_PREVIEW and preferred_mode != 1:
                self._html_preview_page.root = self._root
                self._html_preview_page.load(path)
            self.pages.setCurrentWidget(self._html_preview_page)
        elif (is_html_file(path) and not force_reload and read_preview is _DEFAULT_READ_PREVIEW
                and preferred_mode != 1):
            html_page = self._html_page()
            html_page.root = self._root
            html_page.load(path)
            self.pages.setCurrentWidget(html_page)
        else:
            # 异步读盘未超时前先保持当前干净底色，超过 140ms 才温和显示「正在读取…」，
            # 避免本地小文件/切页时固定白闪一帧提示文字。
            self.empty.setText("")
            self.pages.setCurrentWidget(self.empty)
            self._preview_loading_timer.start()
        self._submit("preview", lambda cancel: read_preview(path, cancel))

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

    def _active_git_branch(self) -> str: return self._changes._active_git_branch()
    def _sync_change_totals_and_pill(self, rows): return self._changes._sync_change_totals_and_pill(rows)
    def _apply_change_rows(self, scope: str, rows, omitted: int): return self._changes._apply_change_rows(scope, rows, omitted)
    def on_git_mutated(self, *, refresh_changes: bool = True): return self._changes.on_git_mutated(refresh_changes=refresh_changes)
    def _activate_change_scope(self): return self._changes._activate_change_scope()
    def _sync_scope_bar(self): return self._changes._sync_scope_bar()
    def _remember_change_selection(self): return self._changes._remember_change_selection()
    def set_change_scope(self, scope: str): return self._changes.set_change_scope(scope)
    def _load_changes(self): return self._changes._load_changes()
    def _change_source(self, index, *, restore_selection=True): return self._changes._change_source(index, restore_selection=restore_selection)
    def _set_change_title(self, count): return self._changes._set_change_title(count)
    def show_changes(self): return self._changes.show_changes()
    def _close_commit_menu(self): return self._changes._close_commit_menu()
    def _refresh_commit_menu_state(self): return self._changes._refresh_commit_menu_state()
    def _sync_commit_popup_rows(self, menu, state: dict): return self._changes._sync_commit_popup_rows(menu, state)
    def _commit_dropdown_menu(self, anchor_widget=None): return self._changes._commit_dropdown_menu(anchor_widget)
    def open_commit_dialog(self, *, amend: bool = False): return self._changes.open_commit_dialog(amend=amend)
    def push_commits(self): return self._changes.push_commits()
    def show_turn_changes(self, rows, *, title): return self._changes.show_turn_changes(rows, title=title)
    def _sync_change_filter_icon(self, focused: bool = False): return self._changes._sync_change_filter_icon(focused=focused)
    def _toggle_change_filter(self): return self._changes._toggle_change_filter()
    def _update_change_state(self, *, loading=False, error=''): return self._changes._update_change_state(loading=loading, error=error)
    def _on_change_splitter_moved(self, *_): return self._changes._on_change_splitter_moved()
    def _sync_change_sidebar_size(self, *, force=False): return self._changes._sync_change_sidebar_size(force=force)
    def _place_change_list(self): return self._changes._place_change_list()
    def _change_list_context_menu(self, point): return self._changes._change_list_context_menu(point)
    def reveal_selected_change(self, index=None): return self._changes.reveal_selected_change(index)
    def copy_all_patches(self): return self._changes.copy_all_patches()
    def copy_selected_change_path(self, index=None): return self._changes.copy_selected_change_path(index)
    def copy_selected_change_patch(self, index=None): return self._changes.copy_selected_change_patch(index)
    def discard_selected_change(self, index=None): return self._changes.discard_selected_change(index)
    def _open_change_item(self, item): return self._changes._open_change_item(item)
    def _preview_change_item(self, item): return self._changes._preview_change_item(item)
    def open_selected_change(self): return self._changes.open_selected_change()
    def _open_change_row(self, index): return self._changes._open_change_row(index)
    def _attach_text(self, key, content): return self._changes._attach_text(key, content)
    def attach_context(self): return self._changes.attach_context()
    def _change_source_name(self): return self._changes._change_source_name()
    def _patch_text(self): return self._changes._patch_text()
    def export_patch(self): return self._changes.export_patch()
    def attach_changes(self): return self._changes.attach_changes()
    def _elide_change_header(self): return self._changes._elide_change_header()
    def _toggle_active_diff(self): return self._changes._toggle_active_diff()
    def _select_change(self, index): return self._changes._select_change(index)
    def _image_controls(self, enabled):
        for widget in (self.zoom_in, self.zoom_out, self.fit_button, self.zoom_label):
            widget.setVisible(enabled)

    def _sync_save_button(self):
        """Only previews worth exporting keep a first-class「另存为」.

        A source file already lives in the project, so copying it to another
        path is a low-frequency action and belongs in ⋯. Images, PDFs and
        Office documents (whose preview may only carry extracted text) still
        need the original bytes, so they keep the button. Video already lives
        in the ⋯ menu.
        """
        kind = self._preview_kind
        useful = kind in {"image", "pdf"} or (
            kind == "text" and getattr(self, "_textual_document", False))
        self.save_button.setVisible(self.active_path is not None and useful)

    def _update_file_title(self):
        if self.active_path is not None:
            self._viewer_file_icon.setPixmap(
                icon_pixmap(file_icon_kind(self.active_path), theme.token('ink_soft'),
                            self.devicePixelRatioF(), size=15)
            )
            self._viewer_file_icon.setVisible(self.viewer_name.isVisible())
            root = self._root or (Path(self.host.project).resolve() if getattr(self.host, 'project', None) else None)
            if root and self.active_path.is_relative_to(root):
                rel_parent = self.active_path.relative_to(root).parent
                dir_text = '' if rel_parent == Path('.') else f'{rel_parent.as_posix()}/'
            else:
                dir_text = ''
            self._viewer_file_dir.setText(dir_text)
            self._viewer_file_dir.setVisible(self.viewer_name.isVisible() and bool(dir_text))
            available = max(24, self.viewer_name.parentWidget().width() - (80 if dir_text else 0))
            key = (self.active_path, dir_text, available)
            if getattr(self, '_elided_title_key', None) == key:
                return
            self._elided_title_key = key
            self.viewer_name.setText(self.viewer_name.fontMetrics().elidedText(
                self.active_path.name, Qt.TextElideMode.ElideMiddle, available))
        else:
            self._elided_title_key = None
            self._viewer_file_icon.hide()
            self._viewer_file_dir.setText('')
            self._viewer_file_dir.hide()

    def build_file_menu(self):
        """文件预览的 ⋯ 菜单。

        用应用统一的白色圆角弹层（`GlassSessionPopup`），不再用原生 `QMenu`：
        原生菜单在深色工作台里是黑底直角，跟其它弹层完全两套，而且再点一次 ⋯
        收不起来（`QMenu.exec` 是一次性阻塞调用，没有"开关"语义）。
        """
        path = self.active_path
        if path is None:
            return None
        from codepulse.desktop.workspace.desktop_artifacts import open_artifact_folder
        from codepulse.glass.controls import GlassSessionPopup
        open_folder = lambda: open_artifact_folder(self, path)   # noqa: E731
        if self._preview_kind == 'video':
            dpr = self.devicePixelRatioF()
            entries = [
                {'title': '打开文件夹', 'callback': open_folder,
                 'icon': icon('folder_menu', theme.token('ink_soft'), dpr, size=15)},
                {'title': '另存为…', 'callback': self.save_image, 'enabled': path.is_file(),
                 'icon': icon('save', theme.token('ink_soft'), dpr, size=15)},
            ]
        else:
            entries = [
                {'title': '打开文件夹', 'callback': open_folder},
                {'title': '加入对话', 'callback': self.attach_context,
                 'enabled': self.attach_button.isEnabled()},
                {'title': '复制文件路径', 'callback': lambda: self._copy_file_path(path)},
                {'title': '复制图片' if self._preview_kind == 'image' else '复制内容',
                 'callback': self.copy_content},
                {'title': '另存为…', 'callback': self.save_image, 'enabled': path.is_file()},
            ]
            if self._preview_kind == 'image':
                entries += [
                    (None, None),
                    {'title': '放大 · Ctrl+滚轮', 'callback': lambda: self.alter_zoom(25)},
                    {'title': '缩小 · Ctrl+滚轮', 'callback': lambda: self.alter_zoom(-25)},
                    {'title': '适应窗口 / 原始尺寸', 'callback': self.toggle_fit},
                ]
            elif self._preview_kind == 'pdf':
                current = self.view_modes.currentIndex()
                entries += [(None, None)]
                entries += [{'title': name, 'checked': current == index,
                             'enabled': self.view_modes.isTabEnabled(index),
                             'callback': lambda i=index: self.view_modes.setCurrentIndex(i)}
                            for index, name in enumerate(('原文排版', '文字'))]
                if current == 1:
                    entries.append({'title': '查找 · Ctrl+F', 'callback': self.code_find.open})
            elif self._preview_kind == 'text':
                entries += [(None, None),
                            {'title': '查找 · Ctrl+F', 'callback': self.code_find.open}]
                if self.view_modes.isTabEnabled(0):
                    current = self.view_modes.currentIndex()
                    entries += [{'title': name, 'checked': current == index,
                                 'callback': lambda i=index: self.view_modes.setCurrentIndex(i)}
                                for index, name in enumerate(('预览', '代码'))]
                    if is_html_file(path) and current == 0 and self._html_preview_page is not None:
                        html_page = self._html_preview_page
                        entries += [(None, None)]
                        # 显式缩放要有读数：不然按了 Ctrl+= 只能靠感觉。
                        level = int(round(html_page.zoom_factor() * 100))
                        if level != 100:
                            entries.append({'title': f'当前缩放 {level}%', 'info': True})
                        entries += [
                            {'title': '放大 · Ctrl+=', 'callback': html_page.zoom_in},
                            {'title': '缩小 · Ctrl+-', 'callback': html_page.zoom_out},
                            {'title': '重置缩放 · Ctrl+0', 'callback': html_page.reset_zoom},
                        ]
            if self.metadata.text():
                entries += [(None, None), {'title': self.metadata.text(), 'info': True}]
        menu = GlassSessionPopup(self, entries, width=None, compact=True)
        menu.setObjectName('workspaceFileMenu')
        menu.trigger = self.more_button
        return menu

    def _copy_file_path(self, path):
        QApplication.clipboard().setText(str(path))

    def _close_file_menu(self):
        if popup_open(self.file_menu_popup):
            self.file_menu_popup.close()

    def _sync_tabs_overflow_button(self, overflowing: bool):
        if hasattr(self, 'tabs_overflow_button'):
            self.tabs_overflow_button.setVisible(bool(overflowing and self.tabs.count() > 1))

    def _close_tabs_menu(self):
        if popup_open(self.tabs_menu_popup):
            self.tabs_menu_popup.close()

    def _select_tab_from_menu(self, index: int):
        if 0 <= index < self.tabs.count():
            self.tabs.setCurrentIndex(index)
            self.tab_strip.ensure_tab_visible(index)

    def _show_tabs_menu(self):
        if popup_open(self.tabs_menu_popup):
            self.tabs_menu_popup.close()
            return
        from codepulse.glass.controls import GlassSessionPopup
        current = self.tabs.currentIndex()
        entries = [
            {
                'title': self.tabs.tabText(i),
                'checked': i == current,
                'callback': lambda idx=i: self._select_tab_from_menu(idx),
            }
            for i in range(self.tabs.count())
        ]
        if not entries:
            return
        menu = GlassSessionPopup(self, entries, width=None, compact=True)
        menu.setObjectName('workbenchTabsMenu')
        menu.trigger = self.tabs_overflow_button
        self.tabs_menu_popup = menu
        self._move_card_anchored(menu, self.tabs_overflow_button, align='start')
        menu.show()

    def _move_card_anchored(self, menu, anchor_btn: QWidget, *, align: str = 'end') -> None:
        """按卡面边界对齐触发器并夹紧在主窗口内（与概览「自定义显示项」一致）。"""
        anchor = QRect(anchor_btn.mapToGlobal(QPoint(0, 0)), anchor_btn.size())
        aligned = anchor.adjusted(-POPUP_MARGIN, 0, POPUP_MARGIN, 0)
        screen = QApplication.screenAt(anchor.center()) or QApplication.primaryScreen()
        screen_bounds = screen.availableGeometry()
        host = getattr(self, 'host', None)
        if host is not None and host.isVisible():
            win_rect = QRect(host.mapToGlobal(QPoint(0, 0)), host.size())
            bounds = win_rect.adjusted(
                -POPUP_MARGIN + typography.ui_px(6), 0, POPUP_MARGIN - typography.ui_px(6), POPUP_MARGIN
            ).intersected(screen_bounds)
            if bounds.width() < menu.width() or bounds.height() < menu.height():
                bounds = screen_bounds
        else:
            bounds = screen_bounds
        menu.move(anchored_position(menu.size(), aligned, 'below', align=align,
                                    gap=6 - POPUP_MARGIN, bounds=bounds))

    def _file_menu(self):
        if popup_open(self.file_menu_popup):
            self.file_menu_popup.close()
            return
        menu = self.build_file_menu()
        if menu is None:
            return
        self.file_menu_popup = menu
        self._move_card_anchored(menu, self.more_button, align='end')
        menu.show()

    def _size_image(self):
        if self._image is None or getattr(self, '_sizing_image', False):
            return
        self._sizing_image = True
        try:
            viewport = self.image_scroll.viewport().size()
            max_w = max(1, viewport.width() - 16)
            max_h = max(1, viewport.height() - 16)
            factor = min(1.0, max_w / self._image.width(), max_h / self._image.height()) if self.fit else 1.0
            factor *= self.zoom / 100
            width, height = round(self._image.width() * factor), round(self._image.height() * factor)
            if self.fit and self.zoom <= 100:
                width, height = min(width, max_w), min(height, max_h)
                canvas_width, canvas_height = viewport.width(), viewport.height()
            else:
                canvas_width, canvas_height = max(viewport.width(), width + 16), max(viewport.height(), height + 16)
            if self.canvas.size() != QSize(canvas_width, canvas_height):
                self.canvas.resize(canvas_width, canvas_height)
            self.canvas.target = QRectF((canvas_width - width) / 2, (canvas_height - height) / 2, width, height)
            self.zoom_label.setText("适应" if self.fit and self.zoom == 100 else f"{self.zoom}%")
            self.canvas.update()
        finally:
            self._sizing_image = False

    def alter_zoom(self, delta):
        self.zoom = max(10, min(400, self.zoom + delta))
        self._size_image()

    def toggle_fit(self):
        self.fit, self.zoom = not self.fit, 100
        self._size_image()

    def save_image(self):
        if self.active_path is None or not self.active_path.is_file():
            return
        target, _ = QFileDialog.getSaveFileName(self.host, "文件另存为", str(self.active_path))
        if not target or Path(target).resolve() == self.active_path:
            return
        try:
            shutil.copyfile(self.active_path, target)
        except OSError as exc:
            self.host._set_status("保存文件失败：" + str(exc))
        else:
            self.host._set_status("文件已保存", timeout_ms=3000)

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind not in _WORKSPACE_FILTER_EVENTS:
            return False
        if watched is self.host:
            if kind == QEvent.Type.WindowStateChange:
                self._sync_surface_opacity()
                self.update()
            elif kind == QEvent.Type.WindowDeactivate:
                self.divider._end_drag()
            return False
        if watched.property('workspaceTabClose') and kind in (
                QEvent.Type.Enter, QEvent.Type.Leave, QEvent.Type.Hide):
            # 隐藏（切走页签）时收不到 Leave，得在 Hide 上把悬停块收回来，
            # 否则这张页签再出现时会带着别人留下的深色块。
            entering = kind == QEvent.Type.Enter
            self._refresh_tab_close_icon(watched, hovered=entering)
            if entering:
                for idx in range(self.tabs.count()):
                    if self.tabs.tabButton(idx, QTabBar.ButtonPosition.RightSide) is watched:
                        if self.tabs._hovered_tab != idx:
                            self.tabs._hovered_tab = idx
                            self.tabs.sync_close_buttons()
                            self.tabs.update(self.tabs.tabRect(idx))
                        break
            elif kind == QEvent.Type.Leave:
                next_hover = self.tabs._hover_tab_from_cursor()
                if next_hover != self.tabs._hovered_tab:
                    previous, self.tabs._hovered_tab = self.tabs._hovered_tab, next_hover
                    self.tabs.sync_close_buttons()
                    for idx in (previous, next_hover):
                        if 0 <= idx < self.tabs.count():
                            self.tabs.update(self.tabs.tabRect(idx))
        if watched is self.viewer_name:
            if kind == QEvent.Type.Resize:
                self._update_file_title()
            return super().eventFilter(watched, event)
        if watched is self.image_scroll.viewport():
            if kind == QEvent.Type.Resize:
                self._size_image()
            elif kind == QEvent.Type.Wheel and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                self.alter_zoom(10 if event.angleDelta().y() > 0 else -10)
                return True
        return super().eventFilter(watched, event)

    def showEvent(self, event):
        self._sync_surface_opacity()
        super().showEvent(event)
        # 隐藏期间错过了主题或字号切换（见 sync_theme / _codepulseDeferredTheme）：
        # 上屏前把登记过的样式模板、调色板和字号一次性补齐，否则面板会以旧档位
        # 闪一帧。refresh_widgets 以 self 为根时不会跳过自己。
        if (getattr(self, "_palette_pending", False)
                or self.dark != theme.is_dark()
                or getattr(self, '_animation_palette', None) != theme.animation_enabled()):
            theme.refresh_widgets(self)
            self.apply_palette()
        elif self.devicePixelRatioF() != getattr(self, '_icon_dpr', None):
            self.apply_palette()
        from codepulse.desktop.theme.desktop_scaling import sync_deferred_typography_on_show
        sync_deferred_typography_on_show(self)
        self._fit_divider()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.DevicePixelRatioChange, QEvent.Type.ScreenChangeInternal):
            if self.devicePixelRatioF() != getattr(self, '_icon_dpr', None):
                self.apply_palette()

    def _fit_divider(self):
        target = QRect(0, 0, WORKSPACE_RESIZE_GRIP, self.height())
        if self.divider.geometry() != target:
            self.divider.setGeometry(target)
            self.divider.raise_()

    def resizeEvent(self, event):
        self._sync_surface_opacity()
        super().resizeEvent(event)
        self._fit_divider()
        self._sync_explorer()
        if not self._showing_changes:
            self._update_file_title()
        show_file_title = (
            self._tab_kind(self.tabs.currentIndex()) == self.TAB_FILE
            and (self.active_path is None or self.active_path.suffix.lower() not in INLINE_VIDEO_SUFFIXES)
        )
        if self.viewer_name.isVisible() != show_file_title:
            self.viewer_name.setVisible(show_file_title)
        if not self.workbench_title.isHidden():
            self.workbench_title.hide()
        host_w = max(1, self.host.width()) if hasattr(self.host, 'width') else 1
        dominant = bool(self.expanded or self.width() >= host_w * 0.45)
        if dominant != getattr(self, '_last_dominant_width', False):
            self._last_dominant_width = dominant
            motion = getattr(self.host, '_wallpaper_motion', None)
            if motion is not None and hasattr(motion, '_sync_playback'):
                motion._sync_playback()

    def shutdown(self):
        self._closed = True
        dialog = getattr(self, '_commit_dialog', None)
        if dialog is not None and isValid(dialog):
            dialog.close()
        self._commit_dialog = None
        if self._html_preview_page is not None:
            self._html_preview_page.unload()
        if hasattr(self, 'paginated_preview'):
            self.paginated_preview.shutdown()
        if hasattr(self, "video_preview"):
            from PySide6.QtCore import QUrl
            self.video_preview.player.stop()
            self.video_preview.player.setSource(QUrl())
        for terminal in self._terminal_pages:
            terminal.shutdown(wait=True)
        for browser in self._browser_pages:
            browser.shutdown()
        self._preview_loading_timer.stop()
        self._clear_preview_cache()
        self.poll_timer.stop()
        self.search_timer.stop()
        for kind in self._tickets:
            self._invalidate(kind)
        self.hide()
