"""SilverDesktopApp 界面装配、输入舞台排版与滚动条停靠 Mixin。"""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from codepulse import history as prompt_history
from codepulse.desktop.chat.desktop_chat import ChatTranscript, MessageNavigator, NAV_RAIL_EDGE_GAP, TranscriptStage
from codepulse.desktop.chat.desktop_permissions import PermissionSelector
from codepulse.desktop.chat.desktop_stream_widgets import RetryNoticeBar
from codepulse.desktop.shell import desktop_panels
from codepulse.desktop.shell.desktop_shell_frames import MainPanelFrame, MainPanelShell, SessionTitle
from codepulse.desktop.shell.desktop_window_shape import MAIN_PANEL_MARGIN, MAIN_PANEL_RADIUS
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_popup import PopupToggle, popup_open
from codepulse.desktop.theme.desktop_typography import FONT_FAMILY, set_ui_height, set_ui_size, ui_px
from codepulse.desktop.theme.desktop_ui import navigation_font
from codepulse.desktop.workspace.desktop_workspace import FileWorkspace, WorkspaceSplitter
from codepulse.glass import (
    EditNoticeBar,
    GlassSelector,
    LiquidPanel,
    OutlineLabel,
    PromptEdit,
    SEND_ROUND_BUTTON,
    SessionList,
    TopBar,
    button,
    flat_button,
    label,
)

CHAT_FONT = FONT_FAMILY

# 能力模式三档：控制各类任务的处理深度与篇幅。
# data 值作为持久化键；description 是下拉展开时每档的说明；prompt 是注入系统提示词、
# 作用于问答、创作、研究、文件处理与开发任务的行为约束。
from codepulse.capability import (
    CAPABILITY_DEFAULT as CAPABILITY_DEFAULT,
    CAPABILITY_DIRECTIVES as CAPABILITY_PROMPTS,
    CAPABILITY_MODES as _CORE_CAPABILITY_MODES,
    CAPABILITY_TITLES as CAPABILITY_TITLES,
)

# data → 提示词，统一从 core capability.py 派生；保留 4 元组结构供界面菜单构建兼容消费。
CAPABILITY_MODES = tuple(
    (title, mode, desc, CAPABILITY_PROMPTS[mode]) for title, mode, desc in _CORE_CAPABILITY_MODES
)

# Share a centered reading lane, with breathing room in windowed layouts.
# 宽屏下 14px 正文每行约 52 个汉字（738 逻辑像素）；缩窗时先收侧边留白，再收正文。
COMPOSER_WIDTH = 738
# 未展开右侧面板时，输入卡与聊天车道左右边缘的最小留白（32px 同时覆盖左侧 25px 纲要条
# 及右侧最大 16px 滚动条 + 16px 净空，确保空会话切入对话态不发生宽度跳变）。
COMPOSER_SIDE_MARGIN = 32
# 空会话（欢迎页）的输入卡封顶与对话态保持一致，保持居中。
COMPOSER_EMPTY_WIDTH = COMPOSER_WIDTH
# 右侧面板展开时的封顶同步缩小 10%（780 -> 702），并在可见车道里居中。
COMPOSER_PANEL_WIDTH = 702
# 右侧工作区展开时，输入卡与车道边缘的固定间距。挤压时的行为是"先吃留白、后收宽度"：车道变窄
# 时卡片宽度不变，两侧留白同步收缩，收到这个值以后才开始收卡片宽度。
# 录屏里挤压到极限时左留白 38 物理像素（÷1.5 ≈ 25 逻辑像素），与左面板保持
# 的就是这段距离；卡片随后一直贴着这条线上继续变窄。
COMPOSER_COMPACT_SIDE_MARGIN = 25
COMPOSER_BOTTOM_MARGIN = 14
COMPOSER_TOOLBAR_SEND_GAP = 5


def composer_gutter(scrollbar_width, *, scroll_gap=0, min_margin=COMPOSER_COMPACT_SIDE_MARGIN):
    """输入卡与可见车道左右边缘的留白。

    右侧面板展开时保留 25px 的紧凑留白；单栏对话/欢迎页保留 32px 的舒适留白。
    对话中输入卡与正文共用边界，因此还要为消息列与滚动条之间的净空让位；
    宽滚动条下也不能把正文挤进滚动槽。
    """
    return max(min_margin, scrollbar_width + scroll_gap)
# 空会话的输入卡不再贴底：卡面中心放在舞台高度的这个比例处，
# 与参考界面里"问候语 + 输入框"位于窗口中部的构图一致。
EMPTY_COMPOSER_CENTER_RATIO = .55


class _GlassBuildMixin:
    """封装 SilverDesktopApp 控件树装配与动态舞台排版。"""

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        shell = QHBoxLayout()
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        outer.addLayout(shell, 1)

        right, top = self._build_sidebar_and_topbar(shell)
        main = self._build_main_panel_shell(right, top)
        self._build_stage_and_transcript(main)
        self._build_composer_card()
        self._build_workspace_pane()

    def _build_sidebar_and_topbar(self, shell: QHBoxLayout) -> tuple[QVBoxLayout, QHBoxLayout]:
        """构建左侧导航栏、顶部窗口控制栏以及会话/空间列表基础控件。"""
        from codepulse.desktop.shell.desktop_shell import WINDOW_BAR_HEIGHT, WORKSPACE_HEADER_HEIGHT
        from codepulse.desktop.shell.desktop_aether import NavigationSidebar
        from codepulse.desktop.shell.desktop_navigation_resize import NavigationResizeHandle

        self.navigation_sidebar = NavigationSidebar()
        self.navigation_sidebar.setObjectName("aetherSidebar")
        self.navigation_sidebar.setFixedWidth(NavigationResizeHandle.DEFAULT_WIDTH)
        shell.addWidget(self.navigation_sidebar)
        self.right_column = QWidget()
        right = QVBoxLayout(self.right_column)
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(0)
        shell.addWidget(self.right_column, 1)
        self.topbar = TopBar(self)
        set_ui_height(self.topbar, WORKSPACE_HEADER_HEIGHT)
        right.addWidget(self.topbar)
        top = QHBoxLayout(self.topbar)
        # 左边距取 13px，让顶栏标题的左留白与垂直居中后的上留白相等；
        # 右边距 3px + 主面板外边距 8px + 按钮半宽 14px = 25px，与窗口控制按钮（8px 右留白 + 34px/2）对齐；
        # 按钮间距 6px + 按钮宽 28px = 34px，使三枚顶栏图标与 − / □ / × 紧凑逐列对齐。
        top.setContentsMargins(13, 0, 3, 0)
        top.setSpacing(6)
        self.side_toggle = QPushButton()
        self.side_toggle.setObjectName('shellDestination')
        self.side_toggle.setCheckable(True)
        self.side_toggle.setFixedSize(28, 28)
        self.side_toggle.clicked.connect(self._toggle_sidebar)
        self.side_toggle.setToolTip("导航栏 · Ctrl+\\")
        self.side_toggle.setAccessibleName('展开 / 收起项目与会话栏')
        top.addWidget(self.side_toggle)
        top.addStretch()
        self.window_controls = QWidget()
        controls = QHBoxLayout(self.window_controls)
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(0)
        self.min_button = flat_button("−", self.showMinimized, "windowButton")
        self.max_button = flat_button("□", self.toggle_maximized, "windowButton")
        self.close_button = flat_button("×", self.close, "closeButton")
        for item, description in ((self.min_button, "最小化"), (self.max_button, "最大化 / 还原"), (self.close_button, "关闭")):
            item.setFixedSize(34, ui_px(WINDOW_BAR_HEIGHT))
            item.setToolTip(description)
            item.setAccessibleName(description)
            controls.addWidget(item)
        top.addWidget(self.window_controls)
        # 侧栏空间树（`project_tree_scroll` / `project_tree_layout`）建在
        # desktop_aether.build_navigation 里；这里只留标签与数据容器。
        from codepulse.desktop.theme.desktop_ui import SectionHeading
        self.projects_heading = SectionHeading()
        self.projects_heading.setObjectName("sideSectionHeading")
        self.projects_heading.setChecked(self._settings.value("navigation/spacesExpanded", True, type=bool))
        self.projects_heading.setAccessibleName("空间列表")
        self.project_buttons = {}
        self.new_button = button("新会话", self.new_chat, "sidebarNewChat")
        self.new_button.setFixedHeight(36)
        self.new_button.setMinimumWidth(112)
        self.sessions_box = SessionList()
        self.sessions_box.setObjectName("sessionList")
        self.sessions_box.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.sessions_box.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.sessions_box.itemClicked.connect(self._queue_selected_session)
        self.sessions_box.itemActivated.connect(self._queue_selected_session)
        self.sessions_box.menuRequested.connect(self._show_session_menu)
        return right, top

    def _build_main_panel_shell(self, right: QVBoxLayout, top: QHBoxLayout) -> QHBoxLayout:
        """构建主玻璃面板容器、左右分栏器与主堆栈页，返回 chat_panel 布局。"""
        self.main_panel = LiquidPanel(radius=MAIN_PANEL_RADIUS)
        self.main_panel.setObjectName("mainGlass")
        self.main_panel_shell = MainPanelShell(self)
        self.main_panel_shell.setObjectName("mainPanelShell")
        right.addWidget(self.main_panel_shell, 1)
        shell_layout = QVBoxLayout(self.main_panel_shell)
        shell_layout.setContentsMargins(0, 0, MAIN_PANEL_MARGIN, MAIN_PANEL_MARGIN)
        shell_layout.setSpacing(0)
        self.main_card = QWidget(self.main_panel_shell)
        self.main_card.setObjectName("mainCard")
        shell_layout.addWidget(self.main_card, 1)
        content_columns = QHBoxLayout(self.main_card)
        content_columns.setContentsMargins(0, 0, 0, 0)
        content_columns.setSpacing(0)
        self.workspace_column = QWidget()
        self.workspace_column.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        workspace_layout = QVBoxLayout(self.workspace_column)
        workspace_layout.setContentsMargins(0, 0, 0, 0)
        workspace_layout.setSpacing(0)
        self.workspace_splitter = WorkspaceSplitter(self)
        content_columns.addWidget(self.workspace_splitter, 1)
        self.workspace_splitter.addWidget(self.workspace_column)
        # Each pane owns its header: conversation and file tabs share one row.
        right.removeWidget(self.topbar)
        workspace_layout.addWidget(self.topbar)
        workspace_layout.addWidget(self.main_panel, 1)
        panel_layout = QHBoxLayout(self.main_panel)
        panel_layout.setContentsMargins(0, 0, 0, 0)
        panel_layout.setSpacing(0)
        self.main_stack = QStackedWidget()

        def _on_main_stack_changed(_index):
            self.topbar.update()
            ctrl = self.overview_controller
            if ctrl is not None and self.main_stack.currentWidget() is not self.chat_panel:
                ctrl.hide_floating()

        self.main_stack.currentChanged.connect(_on_main_stack_changed)
        panel_layout.addWidget(self.main_stack, 1)
        self.main_panel_frame = MainPanelFrame(self.main_card)
        self.main_panel_shell.bind_sidebar(self.navigation_sidebar)
        self.chat_panel = QWidget()
        self.main_stack.addWidget(self.chat_panel)
        main = QHBoxLayout(self.chat_panel)
        # 对话舞台铺到主面板右缘，右侧留出可钉住停靠的概览槽位（未钉住时隐藏零占位），
        # 不修改 WorkspaceSplitter 的双栏假设。
        main.setContentsMargins(0, 0, 0, 0)
        main.setSpacing(0)
        self._chat_panel_layout = main
        self.conversation_header = QWidget()
        self.conversation_header.setObjectName("conversationHeader")
        heading = QHBoxLayout(self.conversation_header)
        heading.setContentsMargins(0, 0, 0, 0)
        heading.setSpacing(10)
        # Match sidebar NavigationButton ("新建任务") compact font metrics.
        title_font = navigation_font(13, 500)
        crumb_css = (
            "QLabel#crumbTitle { color:@ink;"
            f" font-family:{typography.font_css(title_font.families())};"
            " font-size:13px; font-weight:500; }"
        )
        self.chat_title = SessionTitle("新会话")
        self.chat_title.setObjectName("crumbTitle")
        self.chat_title.setFont(title_font)
        theme.style_widget(self.chat_title, crumb_css)
        self.chat_title.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.chat_title.setMinimumWidth(0)
        self.chat_title.hide()
        heading.addWidget(self.chat_title)
        heading.addStretch(1)
        top.insertWidget(1, self.conversation_header, 1)
        self.destination_title = label("", "crumbTitle")
        self.destination_title.setFont(title_font)
        theme.style_widget(self.destination_title, crumb_css)
        self.destination_title.hide()
        # 拉伸给 1：定时任务/设置页藏掉会话头部后，由它把月亮和面板开关推到右侧。
        top.insertWidget(2, self.destination_title, 1)
        return main

    def _build_stage_and_transcript(self, main: QHBoxLayout) -> None:
        """构建对话舞台、消息记录视图、导航条与欢迎页空间选择胶囊。"""
        self.stage = TranscriptStage()
        main.addWidget(self.stage, 1)
        self._startup_stage(0.74, "正在搭建界面…")
        self.transcript = ChatTranscript(self.stage)
        self.stage.transcript = self.transcript
        self.message_navigator = MessageNavigator(self.chat_panel, self.transcript)
        self._floating_transcript_bar = None
        self.transcript.editRequested.connect(self._edit_message)
        self.transcript.recallRequested.connect(self._recall_message)
        self.transcript.undoRequested.connect(self._undo_turn_changes)
        self.transcript.diffRequested.connect(self._show_turn_diff)
        self.transcript.retryRequested.connect(self._retry_failed_reply)
        self.transcript.failureStateChanged.connect(self._sync_retry_notice)
        # 会话页按这个标记去重：`_activate_page` 会给每张新建/复用的页接线。
        self.transcript.setProperty("sessionActionsConnected", True)
        self.transcript.hide()
        self.compose_group = QWidget(self.stage)
        self.compose_layout = QVBoxLayout(self.compose_group)
        self.compose_layout.setContentsMargins(0, 0, 0, 0)
        self.compose_layout.setSpacing(6)
        self.welcome = QWidget(self.stage)
        self.welcome.setObjectName("welcomeSheet")
        hero = QVBoxLayout(self.welcome)
        # 空会话使用固定欢迎语，由 `_layout_stage` 绝对定位在输入卡正上方，
        # 与 `welcome` 一起只在还没开始对话时显示。
        hero.setContentsMargins(0, 0, 0, 0)
        hero.setSpacing(0)
        self.greeting = OutlineLabel("")
        self.greeting.setObjectName("hero")
        self.greeting.setTextFormat(Qt.TextFormat.PlainText)
        self.greeting.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hero.addWidget(self.greeting)
        # 新会话开始前，输入卡上方显示一枚空间选择胶囊；发出第一条消息后隐藏。
        from codepulse.desktop.shell.desktop_aether import WorkspacePicker
        self.workspace_picker = WorkspacePicker(self.stage)
        self.workspace_picker.clicked.connect(self._choose_workspace)
        self.workspace_picker.cleared.connect(self._clear_workspace)
        self._sync_workspace_picker()

    def _build_composer_card(self) -> None:
        """构建输入卡、待发列表、概览面板控制器、编辑器与底部工具栏。"""
        self.attachment_strip = QWidget(self.compose_group)
        self.attachment_layout = QHBoxLayout(self.attachment_strip)
        self.attachment_layout.setContentsMargins(0, 0, 0, 0)
        self.attachment_layout.setSpacing(7)
        self.file_chip_buttons = []
        self._popped_image_keys = set()   # 已播过生长动画的图片附件：重建芯片时不重播
        self.attachment_layout.addStretch()
        self.composer = LiquidPanel(radius=22, strength=.8)
        self.composer.setObjectName("composer")
        self.stage.composer = self.composer
        self.compose_layout.addWidget(self.composer)
        self.pending_messages = QScrollArea(self.compose_group)
        self.pending_messages.setObjectName('pendingMessages')
        self.pending_messages.setWidgetResizable(True)
        self.pending_messages.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.pending_messages.setFrameShape(QFrame.Shape.NoFrame)
        self.pending_messages_content = QWidget()
        self.pending_messages.setWidget(self.pending_messages_content)
        theme.style_widget(self.pending_messages, 'QScrollArea, QScrollArea > QWidget > QWidget {background:transparent; border:none;}')
        self.pending_messages_layout = QVBoxLayout(self.pending_messages_content)
        self.pending_messages_layout.setContentsMargins(0, 0, 0, 0)
        self.pending_messages_layout.setSpacing(ui_px(6))
        self.compose_layout.insertWidget(0, self.pending_messages)
        self.pending_messages.hide()
        # 统一任务概览面板（取代原单一后台任务浮层，底层 100% 复用 BackgroundTaskBoard）。
        from codepulse.desktop.shell.desktop_background_tasks import BackgroundTaskBoard
        from codepulse.desktop.shell.desktop_overview_state import OverviewStore
        from codepulse.desktop.shell.desktop_overview_panel import OverviewController
        self.background_board = BackgroundTaskBoard(self)
        self.overview_store = OverviewStore(self)
        self.overview_controller = OverviewController(self, self.overview_store, self.chat_panel, self.stage)
        self._chat_panel_layout.addWidget(self.overview_controller.dock_frame, 0)
        self.overview_capsule = self.overview_controller.capsule
        self.edit_notice = EditNoticeBar(on_cancel=lambda: self._cancel_message_edit(), parent=self.compose_group)
        self.cancel_edit_button = self.edit_notice.cancel_button
        self.compose_layout.insertWidget(self.compose_layout.indexOf(self.composer), self.edit_notice)
        self.edit_notice.hide()
        self.retry_notice = RetryNoticeBar(parent=self.compose_group)
        self.retry_notice.retryRequested.connect(self._activate_failure_notice)
        self.retry_notice.dismissed.connect(self._dismiss_retry_notice)
        self.compose_layout.insertWidget(self.compose_layout.indexOf(self.composer), self.retry_notice)
        self.retry_notice.hide()
        self._dismissed_retry_message = None
        compose = QVBoxLayout(self.composer)
        compose.setContentsMargins(16, 11, 14, 9)
        compose.setSpacing(7)
        compose.addWidget(self.attachment_strip)
        self.attachment_strip.hide()
        # 主输入卡采用顶部对齐（关闭单行垂直居中留白），让占位文字/首行距卡片
        # 上边线的距离与底部工具栏距下边线的留白保持一致。
        self.input = PromptEdit(center_content=False)
        self.input.setObjectName("promptInput")
        self.input.setFont(self._text_font())
        self._apply_input_palette()
        self.input.setPlaceholderText("有什么我可以帮你的吗？")
        # 高度由 PromptEdit 按内容自己算（单行 43，最多 8 行后转滚动条），
        # 长高时通过 heightChanged 触发重排，把 composer 顶上去、对话区让位。
        self._compose_relayout = QTimer(self)
        self._compose_relayout.setSingleShot(True)
        self._compose_relayout.setInterval(0)
        self._compose_relayout.timeout.connect(self._layout_stage)
        self.input.heightChanged.connect(self._commit_compose_height)
        self.input.setTabChangesFocus(True)
        self.input.submitted.connect(self.send)
        self.input.filesAttached.connect(self._add_files)
        self.input.imageAttached.connect(self._paste_image)
        self.input.attachments_enabled = lambda: not self._input_locked
        self.input.set_attachment_drop_surface(self.composer)
        self.input.textChanged.connect(self._input_changed)
        self.input.completion_provider = self._command_completions
        self.prompt_history = prompt_history.load(self.project / ".codepulse")
        compose.addWidget(self.input)
        self.composer_rule = QFrame()
        self.composer_rule.setObjectName("composerRule")
        self.composer_rule.setFixedHeight(1)
        theme.style_widget(self.composer_rule, "background:@hairline; border:none;")
        compose.addWidget(self.composer_rule)
        self.composer_rule.hide()
        self._build_composer_toolbar(compose)
        self.status = label("", "muted")
        self.status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        theme.style_widget(self.status, "font-size:12px; color: @muted;")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.status.setParent(self.compose_group)
        self.status.hide()
        self._status_timer = QTimer(self)
        self._status_timer.setSingleShot(True)
        self._status_timer.timeout.connect(lambda: self._set_status(""))
        # Register theme-aware styles for the composer and its children.
        self._style_composer_surface()

    def _build_composer_toolbar(self, compose: QVBoxLayout) -> None:
        """构建输入卡底部操作行：附件按钮、权限/模型/推理选择器与发送/停止按钮。"""
        toolbar = QHBoxLayout()
        toolbar.setSpacing(4)
        self.toolbar = toolbar
        self.add_button = button("+", self._show_add_menu, "addAttachment", 28)
        from codepulse.desktop.chat.desktop_composer_menus import ComposerMenuController
        self.composer_menus = ComposerMenuController(self)
        self.add_button.popup_toggle = PopupToggle.attach(
            self.add_button, lambda: popup_open(self._add_menu), self._dismiss_add_menu)
        set_ui_size(self.add_button, 28)
        self.add_button.setToolTip("添加")
        self.add_button.setAccessibleName("添加")
        toolbar.addWidget(self.add_button)
        self.permission_menu = PermissionSelector()
        self.permission_menu.setProperty("composerFlat", True)
        self.permission_menu.setFont(typography.control_font(12.5))
        self.permission_menu.currentIndexChanged.connect(self._permission_changed)
        toolbar.addWidget(self.permission_menu, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.plan_badge = label("计划模式", "badge")
        toolbar.addWidget(self.plan_badge)
        self.plan_badge.hide()
        toolbar.addStretch()
        from codepulse.desktop.shell import desktop_speed
        self.speed_meter = desktop_speed.SpeedMeter(self)
        self.speed_meter.hide()
        toolbar.addWidget(self.speed_meter, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.context_ring = desktop_panels.ContextRing(self)
        self.context_ring.setProperty("composerCompact", True)
        # 空会话（欢迎页）没有上下文可报，圆环整枚收起；第一句发出去后由
        # `_set_chat_mode` 重新挂回来（见 `_sync_context_ring`）。
        self.context_ring.hide()
        toolbar.addWidget(self.context_ring, alignment=Qt.AlignmentFlag.AlignVCenter)
        from codepulse.desktop.chat.desktop_model_picker import ModelReasoningSelector
        self.provider_menu = ModelReasoningSelector()
        self.provider_menu.setProperty("composerFlat", True)
        self.provider_menu.setFont(typography.control_font(12.5))
        for provider in self.providers:
            # 只显示模型名：provider 名（如 liwang）属于配置层标识，不该出现在选择模型里。
            self.provider_menu.add_provider(provider)
        self.provider_menu.currentIndexChanged.connect(self._provider_changed)
        self.provider_menu.activated.connect(self._provider_activated)
        toolbar.addWidget(self.provider_menu, alignment=Qt.AlignmentFlag.AlignVCenter)
        # 圆心要跟模型名「中心对中心」，而不是跟行盒居中。
        self.context_ring.align_with(self.provider_menu)
        self.capability_menu = GlassSelector("能力模式")
        self.capability_menu.setParent(self.composer)
        self.capability_menu.hide()
        self.capability_menu.setFont(typography.control_font(15))
        for title, mode, description, _prompt in CAPABILITY_MODES:
            self.capability_menu.addItem(title, mode, description)
        self.capability_menu.currentIndexChanged.connect(self._capability_changed)
        self.reasoning_menu = GlassSelector("推理等级")
        self.reasoning_menu.setParent(self.composer)
        self.reasoning_menu.hide()
        self.reasoning_menu.currentIndexChanged.connect(self._reasoning_changed)
        self.provider_menu.bind_reasoning(
            self.reasoning_menu,
            provider_lookup=lambda index: self.providers[index] if 0 <= index < len(self.providers) else None,
            level_getter=self._model_runtime.requested_level_for,
        )
        self._sync_reasoning_picker()
        toolbar.addSpacing(COMPOSER_TOOLBAR_SEND_GAP)
        # 发送/停止圆钮与模型胶囊同高：盒子按「胶囊设计高 + 3」登记进排版缩放，
        # 圆面（绘制时四周内缩 1.5×档位）直径才正好等于胶囊高度；set_ui_size 让
        # 字号换档时两者同步重算，不会再出现胶囊越长越大、圆钮原地不动。
        self.stop_button = button("停止", self.stop, "stop", SEND_ROUND_BUTTON)
        set_ui_size(self.stop_button, SEND_ROUND_BUTTON)
        self.stop_button.setAccessibleName("停止回复")
        self.stop_button.setToolTip("停止回复")
        self.stop_button.hide()
        self.send_button = button("↑", self.send, "send", SEND_ROUND_BUTTON)
        set_ui_size(self.send_button, SEND_ROUND_BUTTON)
        self.send_button.setToolTip("发送 · Enter")
        self.send_button.setEnabled(False)
        self.send_controls = QStackedWidget()
        self.send_controls.setFrameShape(QFrame.Shape.NoFrame)
        set_ui_size(self.send_controls, SEND_ROUND_BUTTON)
        self.send_controls.addWidget(self.send_button)
        self.send_controls.addWidget(self.stop_button)
        toolbar.addWidget(self.send_controls)
        compose.addLayout(toolbar)

    def _build_workspace_pane(self) -> None:
        """装配右侧项目工作区面板并接入分栏拉伸策略。"""
        self._startup_stage(0.79, "正在搭建工作区…")
        self.file_workspace = FileWorkspace(self)
        self.workspace_splitter.addWidget(self.file_workspace)
        self.workspace_splitter.setStretchFactor(0, 1)
        self.workspace_splitter.setStretchFactor(1, 0)
        self.file_workspace.sync_visibility()
        self.rail_files = self.file_workspace.toggle_button
        self.rail_files.setChecked(self.file_workspace.toggle_button.isChecked())
        self.file_workspace.toggle_button.toggled.connect(self.rail_files.setChecked)


    def _layout_stage(self):
        # Synchronous callers also consume any already scheduled relayout.
        self._compose_relayout.stop()
        overview_ctrl = self.overview_controller
        if overview_ctrl is not None:
            # 先按当前 chat_panel 宽度决定停靠概览是否让位/恢复，再读取 stage.width()，
            # 避免跨临界点时先按旧宽度排一遍、末尾 relayout 切换后再二次重排的抖动。
            overview_ctrl.sync_dock_visibility(reflow_stage=False)
        lane = max(1, self.stage.width())
        self._sync_transcript_scrollbar_mount()
        vbar = self.transcript.verticalScrollBar()
        bar_extent = vbar.overlay_extent() if hasattr(vbar, "overlay_extent") else vbar.sizeHint().width()
        scrollbar_slot = 0 if getattr(vbar, "_overlay", False) else vbar.sizeHint().width()
        right_panel_open = self.file_workspace.isVisible() or (overview_ctrl is not None and overview_ctrl.is_docked_visible())
        gutter = composer_gutter(
            bar_extent,
            scroll_gap=self.transcript.SCROLL_GAP if self.showing_chat else 0,
            min_margin=COMPOSER_COMPACT_SIDE_MARGIN if right_panel_open else COMPOSER_SIDE_MARGIN,
        )
        cap = self._composer_cap()
        width = min(cap, max(1, lane - round(2 * gutter)))
        if self.plan_badge.isHidden() == bool(self.plan_mode):
            self.plan_badge.setVisible(self.plan_mode)
        live_workspace_drag = bool(getattr(getattr(self, "workspace_splitter", None), "_live_drag", False))
        height = self._measure_compose_height(width, live_workspace_drag=live_workspace_drag)
        self._position_stage_widgets(
            lane=lane,
            width=width,
            height=height,
            scrollbar_slot=scrollbar_slot,
            live_workspace_drag=live_workspace_drag,
        )

    def _measure_compose_height(self, width: int, *, live_workspace_drag: bool) -> int:
        """按当前输入卡宽度调整工具栏紧凑模式并计算输入卡目标高度。"""
        input_box = getattr(self, "input", None)
        compose_shape = (
            self.pending_messages.isVisible(),
            self.attachment_strip.isVisible(),
            self.edit_notice.isVisible(),
            self.retry_notice.isVisible(),
            input_box.height() if input_box is not None else 0,
        )
        # 拖动分隔条且输入卡宽度未变时跳过工具栏 compact 重测与 sizeHint 链作废。
        if (
            live_workspace_drag
            and width == getattr(self, "_live_drag_compose_width", None)
            and compose_shape == getattr(self, "_live_drag_compose_shape", None)
            and self.compose_group.height() > 0
        ):
            return self._live_drag_compose_height
        visible_controls = [self.toolbar.itemAt(index).widget() for index in range(self.toolbar.count())]
        visible_controls = [widget for widget in visible_controls if widget is not None and not widget.isHidden()]
        # Keep one row. Switch both selectors to icons before their labels
        # become fragments; measure expanded hints so resizing cannot oscillate.
        margins = self.composer.layout().contentsMargins()
        reserved = margins.left() + margins.right() + COMPOSER_TOOLBAR_SEND_GAP + (len(visible_controls) - 1) * self.toolbar.spacing()
        speed_meter = getattr(self, "speed_meter", None)
        excluded = (self.provider_menu, self.permission_menu, speed_meter)
        reserved += sum(
            min(widget.maximumWidth(), max(widget.minimumWidth(), widget.sizeHint().width()))
            for widget in visible_controls
            if widget not in excluded
        )
        available = max(0, width - reserved)
        permission_hint = self.permission_menu.expanded_size_hint().width()
        speed_hint = (
            speed_meter.expanded_size_hint().width()
            if speed_meter is not None and not speed_meter.isHidden()
            else 0
        )
        # 最小模型位预算固定为 ui_px(160)，不随所选模型名称变短而下调：否则在
        # 最窄聊天列切到短名字模型（如 GPT-5.1）时，工具栏会意外跳出紧凑图标态。
        compact = available < permission_hint + speed_hint + typography.ui_px(160) + typography.ui_px(16)
        if compact != self.provider_menu.compact:
            self.context_ring.update()
        self.permission_menu.set_compact(compact)
        self.provider_menu.set_compact(compact)
        if speed_meter is not None:
            speed_meter.set_compact(compact)
        if compact:
            self.permission_menu.setMaximumWidth(self.permission_menu.sizeHint().width())
            self.provider_menu.setMaximumWidth(self.provider_menu.sizeHint().width())
        else:
            available_after_speed = max(0, available - speed_hint)
            permission_width = min(permission_hint, available_after_speed - 85)
            self.permission_menu.setMaximumWidth(permission_width)
            self.provider_menu.setMaximumWidth(min(ui_px(320), available_after_speed - permission_width))
        # 读 sizeHint 前先作废三层缓存：附件条显隐/输入框增矮发生在任何路径上
        # （含定时器回调）都可能带着陈旧缓存进来，不失效就会把旧几何钉死。
        self._invalidate_compose_chain()
        height = self.compose_layout.sizeHint().height()
        self._live_drag_compose_width = width if live_workspace_drag else None
        self._live_drag_compose_shape = compose_shape
        self._live_drag_compose_height = height
        return height

    def _position_stage_widgets(
        self,
        *,
        lane: int,
        width: int,
        height: int,
        scrollbar_slot: int,
        live_workspace_drag: bool,
    ) -> None:
        """同步定位输入卡、欢迎页、对话转录区及所有浮层附件组件。"""
        # 横向落位恒居中，见 _composer_cap 说明。
        x = max(0, round((lane - width) / 2))
        bottom_margin = COMPOSER_BOTTOM_MARGIN
        empty = not self.showing_chat
        self.welcome.setVisible(empty)
        if empty:
            desired_y = round(self.stage.height() * EMPTY_COMPOSER_CENTER_RATIO - height / 2)
        else:
            desired_y = self.stage.height() - height - bottom_margin
        y = min(max(0, desired_y), max(0, self.stage.height() - height - bottom_margin))
        if self.compose_group.geometry().getRect() != (x, y, width, height):
            self.compose_group.setGeometry(x, y, width, height)
            self.compose_layout.activate()
        picker = self.workspace_picker
        if empty:
            self._sync_greeting()
            greeting_height = max(1, self.greeting.sizeHint().height())
            picker_height = picker.height() + 12 if picker is not None and not picker.isHidden() else 0
            welcome_y = max(0, y - greeting_height - picker_height - 18)
            self.welcome.setGeometry(x, welcome_y, width, greeting_height)
            self.welcome.layout().activate()
            if picker is not None and not picker.isHidden():
                picker_width = min(picker.sizeHint().width(), max(1, width - 16))
                picker.setGeometry(
                    x + 12,
                    max(0, y - picker.height() - 4),
                    picker_width,
                    picker.height(),
                )
        transcript_width = max(1, self.stage.width())
        previous = self.transcript.geometry()
        geometry = (0, 0, transcript_width, max(1, y))
        inset = (max(0, x), max(0, transcript_width - x - width - scrollbar_slot))
        if previous.getRect() != geometry or self.transcript._reading_inset != inset:
            with self.transcript.relayout_batch(changed=(), defer_offscreen=True):
                self.transcript.setGeometry(*geometry)
                self.transcript.set_reading_inset(*inset)
        if self.transcript.geometry() != previous:
            # 阅读栏薄纱由舞台画，尺寸一变就得跟着重画一次。
            self.stage.update()
        self._sync_transcript_right_chrome()
        if self.reference_chrome:
            self.reference_chrome.sync()
        if self.sidebar_navigation and not live_workspace_drag:
            self.sidebar_navigation.fit_projects()
        if self.navigation_resize is not None:
            self.navigation_resize.sync_geometry()
        window_resize = getattr(self, 'window_resize', None)
        if window_resize is not None:
            window_resize.sync_geometry()
        overview_ctrl = self.overview_controller
        if overview_ctrl is not None:
            overview_ctrl.relayout()
        if self._approvals is not None:
            self._approvals.relayout()
        # 提问卡浮在输入卡上方：等输入卡位置定下来再贴一次（同宽、同上沿间距），
        # 顺便把它抬回最上层——别被后来 raise 的导航条盖住。
        if self._clarification_card is not None:
            self._clarification_card.relayout()
        # 窗口缩窄、侧栏开合或拖拽工作区分栏时，已打开的上下文卡与模型卡需同步收敛在对话列内。
        ring = getattr(self, "context_ring", None)
        if ring is not None and ring.popup.isVisible():
            ring.reposition_popup()
        picker_menu = getattr(self, "provider_menu", None)
        if picker_menu is not None and picker_menu.popup is not None and picker_menu.popup.isVisible():
            picker_menu.position_popup()

    def refresh_typography(self) -> None:
        from codepulse.desktop.shell.desktop_shell import WINDOW_BAR_HEIGHT
        bar_h = ui_px(WINDOW_BAR_HEIGHT)
        for item in (getattr(self, "min_button", None), getattr(self, "max_button", None), getattr(self, "close_button", None)):
            if item is not None:
                item.setFixedSize(34, bar_h)
        pending = getattr(self, "pending_messages_layout", None)
        if pending is not None and pending.spacing() != ui_px(6):
            pending.setSpacing(ui_px(6))

    def _restore_transcript_scrollbar(self, transcript=None) -> None:
        """将外浮在 chat_panel 右缘的滚动条还原回原 ChatTranscript 容器。"""
        target = self._floating_transcript_bar if transcript is None else transcript.verticalScrollBar()
        if target is None or target is not self._floating_transcript_bar:
            return
        target._overlay = False
        container = getattr(target, "_native_container", None)
        was_visible = getattr(target, "_native_visible", None)
        if hasattr(target, "_native_visible"):
            delattr(target, "_native_visible")
        if container is not None:
            target.setParent(container)
            lay = container.layout()
            if lay is not None and lay.indexOf(target) == -1:
                lay.addWidget(target)
            target.updateGeometry()
            target.setVisible(container.isVisible() if was_visible is None else bool(was_visible and container.isVisible()))
        self._floating_transcript_bar = None

    def _sync_transcript_scrollbar_mount(self) -> None:
        """概览面板停靠右侧时，把聊天滚动条挪到 chat_panel 最右缘（概览右侧），否则留在舞台内。"""
        overview_ctrl = self.overview_controller
        docked = bool(overview_ctrl is not None and overview_ctrl.is_docked_visible())
        transcript = self.transcript
        if transcript is None:
            return
        bar = transcript.verticalScrollBar()
        if self._floating_transcript_bar is not None and (
                self._floating_transcript_bar is not bar or not docked or not self.showing_chat or not transcript.isVisible()):
            self._restore_transcript_scrollbar()
        if docked and self.showing_chat and transcript.isVisible():
            if not hasattr(bar, "_native_container"):
                bar._native_container = bar.parentWidget()
            if bar.parentWidget() is not self.chat_panel or not getattr(bar, "_overlay", False):
                bar._native_visible = not bar.isHidden()
                bar._overlay = True
                bar.setParent(self.chat_panel)
            self._floating_transcript_bar = bar

    def _sync_transcript_right_chrome(self) -> None:
        """对齐最右缘的滚动条（概览停靠时在概览右侧，未停靠时贴舞台右缘）与左侧消息纲要条。"""
        self._sync_transcript_scrollbar_mount()
        transcript = self.transcript
        if transcript is None:
            return
        bar = self._floating_transcript_bar
        if bar is not None and bar is transcript.verticalScrollBar():
            bar_w = max(1, bar.overlay_extent() if hasattr(bar, "overlay_extent") else bar.sizeHint().width())
            bar.setGeometry(max(0, self.chat_panel.width() - bar_w), 0, bar_w, max(1, transcript.height()))
            bar.setVisible(True)
            bar.raise_()
        navigator = getattr(self, "message_navigator", None)
        if navigator is not None:
            if navigator._transcript is not transcript:
                navigator.bind(transcript)
            elif not navigator._entries and (transcript.messages or getattr(transcript, "_earlier_count", 0)):
                navigator.refresh()
            # 纲要条锚定在舞台左缘，避开左侧栏拖拽热区（NavigationResizeHandle），
            # 不再与右侧滚动条、停靠概览或工作区竞争右缘空间。
            navigator.place(transcript.height(), NAV_RAIL_EDGE_GAP)
            nav_visible = bool(self.showing_chat and transcript.isVisible() and navigator.has_entries)
            navigator.setVisible(nav_visible)
            if nav_visible:
                navigator.raise_()

