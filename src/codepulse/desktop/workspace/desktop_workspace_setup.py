"""项目工作台（FileWorkspace）界面搭建与主题样式应用 Mixin。"""
from __future__ import annotations

from PySide6.QtCore import QDir, QSize, Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QFileSystemModel,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QTabBar,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_popup import PopupToggle, popup_open
from codepulse.desktop.theme.desktop_scaling import ABSOLUTE_TEXT
from codepulse.desktop.theme.desktop_scrollbars import RevealListWidget, RevealPlainTextEdit, RevealScrollArea
from codepulse.desktop.theme.desktop_typography import set_ui_height, set_ui_size, text_font, workspace_mono_font
from codepulse.desktop.theme.desktop_ui import navigation_font
from codepulse.desktop.workspace.desktop_diff import DiffRatioBar, DiffStatsLabel
from codepulse.desktop.workspace.desktop_workspace_palette import build_workspace_stylesheet, workspace_bg_token
from codepulse.desktop.workspace.desktop_workspace_panes import (
    CanvasPane,
    CanvasSplitter,
    DiffHighlighter,
    DocumentPreview,
    ImageCanvas,
    WorkbenchTabs,
    WorkspaceEdge,
    WorkspaceFileModel,
    WorkspaceFiles,
    _AccordionChevron,
    _ChangeAccordionHeader,
    _ChangesPromptPage,
    _FilterCapsule,
    _HairlineSplitter,
    _PaneHeaderBar,
    _TabStripViewport,
    _make_viewport_transparent,
    icon,
    icon_pixmap,
)
from codepulse.desktop.workspace.desktop_workspace_widgets import (
    ChangeScopeSegmentBar,
    CodeFind,
    CrispTextLabel,
    WorkbenchChangeDelegate,
    WorkbenchHome,
    WorkspaceBrowser,
    WorkspaceCode,
    WorkspaceResults,
    WorkspaceTerminal,
    WorkspaceTree,
    drop_item_focus_ring,
)
from codepulse.glass.controls import flat_button


class _WorkspaceSetupMixin:
    """封装 FileWorkspace 的控件树装配与主题配色同步逻辑。"""

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self._build_header_bar(outer)
        self.body = CanvasSplitter(Qt.Orientation.Horizontal)
        self.body.setChildrenCollapsible(False)
        self.body.setHandleWidth(1)
        outer.addWidget(self.body, 1)
        self._build_explorer_pane()
        self._build_viewer_area()
        self._finalize_workspace_build()

    def _build_header_bar(self, outer: QVBoxLayout) -> None:
        """构建工作台顶栏、页签栏与右侧操作按钮。"""
        from codepulse.desktop.shell.desktop_shell import WORKSPACE_HEADER_HEIGHT
        self.header = _PaneHeaderBar(height=None, token='hairline', dark_alpha=150, light_alpha=95, bg_token=workspace_bg_token)
        self.header.setObjectName("workspaceHeader")
        set_ui_height(self.header, WORKSPACE_HEADER_HEIGHT)
        row = QHBoxLayout(self.header)
        # 右边距 3px + 主面板外边距 8px + 按钮半宽 14px = 25px，与窗口关闭按钮（8px 右留白 + 34px/2）对齐。
        row.setContentsMargins(6, 0, 3, 0)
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
        actions_row = QHBoxLayout()
        actions_row.setContentsMargins(0, 0, 0, 0)
        # 按钮间距 6px + 按钮宽 28px = 34px，使右侧两枚图标与 □ / × 紧凑逐列居中对齐。
        actions_row.setSpacing(6)
        self.expand_button = self._tool('expand', '展开工作台', self.toggle_expanded, actions_row, size=28, radius=14)
        self.close_panel = self._tool("workspace", "收起右侧栏", lambda: self.set_open(False), actions_row, size=28, radius=14)
        self.close_panel.setObjectName("artifactClose")
        tabs_group.setAlignment(self.tabs_overflow_button, Qt.AlignmentFlag.AlignVCenter)
        tabs_group.setAlignment(self.open_button, Qt.AlignmentFlag.AlignVCenter)
        row.addLayout(actions_row)
        outer.addWidget(self.header)

    def _build_explorer_pane(self) -> None:
        """构建左侧文件目录与搜索结果面板。"""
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

    def _build_viewer_area(self) -> None:
        """构建右侧主内容区：工具栏、面包屑、查找条与多页面栈。"""
        self.viewer = CanvasPane()
        self.viewer.setMinimumWidth(0)
        self.viewer.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        view = QVBoxLayout(self.viewer)
        view.setContentsMargins(0, 0, 0, 0)
        view.setSpacing(0)
        toolbar = self._build_viewer_header(view)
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
        self._build_basic_viewer_pages()
        self._build_changes_page()
        self._build_workbench_subpages(toolbar, view)

    def _build_viewer_header(self, view: QVBoxLayout) -> QHBoxLayout:
        """构建文件查看器顶部标题栏与工具按钮。"""
        self.viewer_bar = _PaneHeaderBar(
            self.viewer, height=None, token='hairline', dark_alpha=150, light_alpha=110
        )
        self.viewer_bar.setObjectName("workspaceViewerBar")
        set_ui_height(self.viewer_bar, 28)
        toolbar = QHBoxLayout(self.viewer_bar)
        toolbar.setContentsMargins(12, 0, 8, 0)
        toolbar.setSpacing(6)
        self._viewer_file_icon = QLabel(self.viewer_bar)
        set_ui_size(self._viewer_file_icon, 14)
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
        actions_row = QHBoxLayout()
        actions_row.setContentsMargins(0, 0, 0, 0)
        actions_row.setSpacing(2)
        self.viewer_refresh_button = self._tool(
            'refresh', '刷新', self.refresh_preview, actions_row,
            scaled=True, size=22, radius=11, icon_size=18,
        )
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
        self.save_button = self._tool(
            "save", "另存为", self.save_image, actions_row,
            scaled=True, size=22, radius=11, icon_size=16,
        )
        self.more_button = self._tool(
            'more', '更多', self._file_menu, actions_row,
            scaled=True, size=22, radius=11, icon_size=16,
        )
        toolbar.addLayout(actions_row)
        # ⋯ 是开关不是单向触发：再点一次收起交给 PopupToggle（它认 press 和 dblclick，
        # 判开关统一走 popup_open）。只挂一次，弹层每次重建不用重挂。
        self.file_menu_popup = None
        PopupToggle.attach(self.more_button, lambda: popup_open(self.file_menu_popup),
                           self._close_file_menu)
        view.addWidget(self.viewer_bar)
        return toolbar

    def _build_basic_viewer_pages(self) -> None:
        """构建空白占位页、纯文本代码页与图片画布页。"""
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

    def _build_changes_page(self) -> None:
        """构建会话变更页（顶部范围条、左侧文件列表、右侧 diff 详情与折叠标题）。"""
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
        self._build_changes_topbar(change_layout)
        self._build_changes_splitter(change_layout)
        self._build_changes_diff_header()

        self.diff = WorkspaceCode()
        self.diff.setObjectName('workspaceDiff')
        self.diff.set_diff_bands(True, round_bottom=False)
        self.diff.highlighter.setDocument(None)
        self.diff.setReadOnly(True)
        self.diff.setPlaceholderText("这个会话还没有改动过的文件")
        self.diff_highlighter = DiffHighlighter(self.diff.document())
        self.diff_highlighter.band_mode = True
        self.diff_highlighter.visible_blocks = (0, 0)
        # 让 WorkspaceCode 的行内着色节流/滚动重刷驱动真正挂着的那只着色器。
        self.diff.highlighter = self.diff_highlighter
        self._change_layout.addWidget(self.change_actions)
        self._change_layout.addWidget(self.diff, 1)
        self._change_collapsed_spacer = QWidget(self.change_detail_body)
        self._change_collapsed_spacer.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        self._change_collapsed_spacer.hide()
        self._change_layout.addWidget(self._change_collapsed_spacer, 1)
        self._update_change_state()
        self.pages.addWidget(self.changes_page)

    def _build_changes_topbar(self, change_layout: QVBoxLayout) -> None:
        """构建变更页顶部范围分段栏、统计胶囊与提交按钮。"""
        self.change_totals = DiffStatsLabel('暂无文件改动')
        self.change_totals.setObjectName('workspaceChangeTotals')
        totals_font = workspace_mono_font(12, scaled=False)
        typography.apply_font_weight(totals_font, 500)
        self.change_totals.setFont(totals_font)
        set_ui_height(self.change_totals, 28)
        self.change_totals.setMinimumWidth(0)
        self.change_totals.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

        self._change_topbar = _PaneHeaderBar(
            self.changes_page,
            height=None,
            on_resize=self._changes._sync_topbar_density,
        )
        self._change_topbar.setObjectName('workspaceChangeTopBar')
        set_ui_height(self._change_topbar, 42)
        top_row = QHBoxLayout(self._change_topbar)
        top_row.setContentsMargins(12, 0, 10, 0)
        top_row.setSpacing(10)
        self.change_scope_bar = ChangeScopeSegmentBar(self.set_change_scope, self._change_topbar)
        top_row.addWidget(self.change_scope_bar, 0, Qt.AlignmentFlag.AlignVCenter)
        self._change_stats_divider = QFrame(self._change_topbar)
        self._change_stats_divider.setObjectName('workspaceChangeDivider')
        self._change_stats_divider.setFixedSize(1, 14)
        self._change_stats_divider.hide()
        top_row.addWidget(self._change_stats_divider, 0, Qt.AlignmentFlag.AlignVCenter)
        summary_group = QHBoxLayout()
        summary_group.setContentsMargins(0, 0, 0, 0)
        summary_group.setSpacing(7)
        self._change_files_pill = CrispTextLabel('', self._change_topbar, role='muted')
        self._change_files_pill.setObjectName('workspaceChangeFilesPill')
        self._change_files_pill.setFont(navigation_font(12, 500))
        set_ui_height(self._change_files_pill, 28)
        self._change_files_pill.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._change_files_pill.hide()
        summary_group.addWidget(self._change_files_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        summary_group.addWidget(self.change_totals, 0, Qt.AlignmentFlag.AlignVCenter)
        self._change_ratio_bar = DiffRatioBar(self._change_topbar, width=32, height=4)
        self._change_ratio_bar.hide()
        summary_group.addWidget(self._change_ratio_bar, 0, Qt.AlignmentFlag.AlignVCenter)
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
        self._change_topbar_divider.setFixedSize(1, 14)
        top_row.addWidget(self._change_topbar_divider, 0, Qt.AlignmentFlag.AlignVCenter)
        tools_row = QHBoxLayout()
        tools_row.setContentsMargins(0, 0, 0, 0)
        tools_row.setSpacing(2)
        self.change_filter_button = self._tool('search', '筛选变更', self._toggle_change_filter, tools_row,
                                               size=28, radius=14, icon_size=15)
        self.change_filter_button.setObjectName('workspaceChangeFilterBtn')
        self.change_filter_button.setCheckable(True)
        self.change_refresh_button = self._tool('refresh', '刷新变更', self.refresh, tools_row,
                                                size=28, radius=14, icon_size=15)
        top_row.addLayout(tools_row)
        change_layout.addWidget(self._change_topbar)

    def _build_changes_splitter(self, change_layout: QVBoxLayout) -> None:
        """构建变更页左右分栏（变更文件筛选列表 + diff 详情容器）。"""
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
        self._change_filter_wrap = _PaneHeaderBar(self.change_sidebar, height=34, token='sidebar_border',
                                                  dark_alpha=155, light_alpha=180)
        self._change_filter_wrap.setObjectName('workspaceChangeFilterWrap')
        filter_row = QHBoxLayout(self._change_filter_wrap)
        filter_row.setContentsMargins(10, 2, 10, 2)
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

    def _build_changes_diff_header(self) -> None:
        """构建当前选中变更文件的折叠标题条与二次操作动作。"""
        from codepulse.font_catalog import UI_FONT_STACK
        self._change_file_chevron = _AccordionChevron(True)
        self.change_actions = _ChangeAccordionHeader(
            self._toggle_active_diff,
            self.change_detail_body,
            on_resize=self._elide_change_header,
            on_hover=self._change_file_chevron.set_hovered,
        )
        self._change_file_chevron.setParent(self.change_actions)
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
        # Keep the diff header filename on the exact same Inter + Noto Sans SC stack
        # as WorkbenchChangeDelegate so both sides of the splitter read as one UI.
        header_families = tuple(dict.fromkeys((UI_FONT_STACK[0], 'Segoe UI', 'Noto Sans SC', 'Microsoft YaHei UI', *UI_FONT_STACK)))
        header_title_font = text_font(13, family=header_families[0], families=header_families, scaled=False)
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
        header_dir_font = text_font(11.5, family=header_families[0], families=header_families, scaled=False)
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
        typography.apply_font_weight(header_stats_font, 500)
        header_stats_font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        self._change_file_stats.setFont(header_stats_font)
        self._change_file_stats.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        change_actions.addWidget(self._change_file_stats, 0, Qt.AlignmentFlag.AlignVCenter)
        change_actions.addSpacing(4)
        change_actions.addWidget(self._change_file_chevron, 0, Qt.AlignmentFlag.AlignVCenter)
        from codepulse.desktop.theme.desktop_ui import mark_hover_passthrough
        mark_hover_passthrough(
            self._change_file_icon,
            self._change_file_title,
            self._change_file_dir,
            self._change_file_stats,
            self._change_file_chevron,
        )

        secondary_layout = self.secondary_controls.layout()
        self.open_changed = self._tool('open_file', '打开文件', self.open_selected_change, secondary_layout)
        self.review_changed = self._tool('chat_add', '加入对话', self.attach_changes, secondary_layout)
        self.save_changes = self._tool('save', '导出补丁', self.export_patch, secondary_layout)
        self.save_changes.setEnabled(False)

    def _build_workbench_subpages(self, toolbar: QHBoxLayout, view: QVBoxLayout) -> None:
        """构建文档预览、工作台首页、全量目录、浏览器与终端子页。"""
        self.document_preview = DocumentPreview()
        self.document_preview.setObjectName("artifactDocumentPreview")
        self.document_preview.setOpenLinks(False)
        self.document_preview.setOpenExternalLinks(False)
        self.document_preview.anchorClicked.connect(lambda url: self.open_url(url.toString()))
        self.document_preview.setContentsMargins(0, 0, 0, 0)
        self.document_preview.document().setDocumentMargin(16)
        self.pages.addWidget(self.document_preview)
        self.document_text = RevealPlainTextEdit()
        self.document_text.setObjectName('workspaceDocumentText')
        self.document_text.setReadOnly(True)
        self.sync_reading_preferences(typography.BODY_SIZE, typography.FONT_FAMILY)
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

    def _finalize_workspace_build(self) -> None:
        """完成工作台分栏比例、初始标签页、透明视口与边界线初始化。"""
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

    def sync_reading_preferences(self, size, family):
        """Keep both reading surfaces independent of sidebar and toolbar scaling."""
        if (size, family) == getattr(self, "_reading_preferences", None):
            return
        self._reading_preferences = (size, family)
        font = text_font(size, family=family, scaled=False)
        sheet = (f"font-family:{typography.font_css(family)}; font-size:{size}px;"
                 f" font-weight:{typography.font_weight(family)};")
        for widget in (self.document_preview, self.document_text):
            widget.setProperty("codepulseAbsoluteTypography", True)
            widget.setFont(font)
            widget.setStyleSheet(sheet)
        self.document_preview.set_reading_font(size, family)

    def apply_palette(self):
        self._palette_pending = False
        self.dark = theme.is_dark()
        self._animation_palette = theme.animation_enabled()
        self._overlay_revision = theme.overlay_revision()
        nav_px = typography.ui_px(13)
        scaled_r26 = max(13, typography.ui_px(26) // 2)
        scaled_r22 = max(10, typography.ui_px(22) // 2)
        dpr = round(float(self.devicePixelRatioF() or 1.0), 3)
        palette_key = (
            self.dark,
            self._overlay_revision,
            nav_px,
            scaled_r26,
            scaled_r22,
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
        qss, ink, muted, ui_sans_css, code_mono_css = build_workspace_stylesheet(
            dark=self.dark,
            animation_palette=self._animation_palette,
            nav_px=13,
            scaled_r26=scaled_r26,
            scaled_r22=scaled_r22,
        )
        theme.apply_stylesheet(self, qss)
        self._sync_palette_children(ink, muted, ui_sans_css, code_mono_css)

    def _sync_palette_children(self, ink: str, muted: str, ui_sans_css: str, code_mono_css: str) -> None:
        """同步子控件、高亮器、图标与嵌套标签页的主题状态。"""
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
            f"#workspaceChangeFileTitle {{ color:{ink}; font-family:{ui_sans_css}; font-size:13px; font-weight:500; }}"
            f"#workspaceChangeFileDir {{ color:{muted}; font-family:{ui_sans_css}; font-size:11.5px; font-weight:400; }}"
            f"#workspaceChangeFileStats {{ font-family:{code_mono_css}; font-size:12px; font-weight:500; }}"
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
            if isValid(browser):
                browser.sync_theme()
        if hasattr(self, "paginated_preview"):
            # 分页预览在延迟边界的子树里，样式模板得在这里补一次。
            self.paginated_preview.sync_theme()
        if hasattr(self, "video_preview"):
            # 播放器同理：卡片描边色是按主题现取的，延后边界里没人替它标脏。
            self.video_preview.apply_theme()
        self.workspace_page.tree.viewport().update()
        for terminal in self._terminal_pages:
            if isValid(terminal) and (terminal._rendered_lines or terminal.process is not None or terminal.isVisible()):
                terminal._render()
        for page in self._background_pages.values():
            if isValid(page):
                page.sync_theme()
        for page in self._subagent_pages.values():
            if isValid(page):
                page.sync_theme()

