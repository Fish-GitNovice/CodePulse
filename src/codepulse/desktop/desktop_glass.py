"""Native Agent workbench with task, library and preference destinations."""
from __future__ import annotations

from codepulse.desktop import PROJECT_ROOT as PROJECT_ROOT, desktop_events as events

import gc
import hashlib
import json
import logging
import os as _os
import queue
import threading as threading
import time
from collections import deque
from pathlib import Path
import weakref

_DEFAULT_THREAD_CLASS = threading.Thread

from PySide6.QtCore import QEvent, Qt, QTimer as QTimer, Signal, Slot
from PySide6.QtGui import QImage, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication as QApplication, QDialog, QFileDialog as QFileDialog, QPushButton as QPushButton, QWidget,
)

from codepulse.desktop.shell import desktop_panels
from codepulse import model_scope
from codepulse.runtime_policy import MAX_AGENT_ITERATIONS as MAX_ITERATIONS
from codepulse.desktop.chat.desktop_attachments import (
    IMAGE_SUFFIXES,
    MAX_IMAGES,
    DeferredImageBlock,
    ImageEncodeRelay,
    encode_image_async,
    prepare_clipboard_image,
    read_image_async,
    resolve_image_block,
    transfer_thumb_cache,
)
from codepulse.documents.document_text import DOCUMENT_SUFFIXES
from codepulse.desktop.chat.desktop_chat import ChatPlainTextEdit
from codepulse.desktop.chat.desktop_commands import (
    DesktopCommandUI,
    configured_mcp_servers as configured_mcp_servers,
    new_desktop_registry,
)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.settings.desktop_appearance import AppearanceCoordinator, merge_appearance
from codepulse.desktop.theme import desktop_scaling
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme import desktop_ui as ui
from codepulse.desktop.theme.desktop_typography import load_user_fonts as load_user_fonts, text_font, ui_px
from codepulse.desktop.theme.desktop_wallpaper import compose_background as compose_background
from codepulse.desktop.theme.desktop_wallpaper_host import BACKGROUND_FADE_MS as BACKGROUND_FADE_MS
from codepulse.desktop.shell.desktop_shell_frames import (
    _QueueWake,
)
from codepulse.desktop.theme.desktop_tooltip import configure_tooltips
from codepulse.desktop.shell.desktop_navigation import SidebarNavigation
from codepulse.desktop.shell.desktop_reference import ReferenceChrome
from codepulse.hook import DispatchResult, Event as HookEvent
from codepulse.config import load as load, save_providers as save_providers
from codepulse.conversation import Conversation
from codepulse.desktop.shell.desktop_loop import TurnRunner
from codepulse.provider_catalog import model_display_name
from codepulse.sessions import list_sessions as list_sessions, record_session_model
from codepulse.session.controller import SessionController, SessionHost
from codepulse.session.projects import ProjectRegistry
from codepulse.desktop.chat.desktop_command_handlers import (
    DesktopCommandHandlers,
    split_mcp_definition,
)
from codepulse.desktop.chat.desktop_pending_queue import DesktopPendingQueue
from codepulse.desktop.chat.desktop_edit_rewind import EditRewindController
from codepulse.desktop.shell.desktop_project_switch import ProjectSwitchController
from codepulse.desktop.shell.desktop_runtime_setup import RuntimeSetupController
from codepulse.desktop.chat.desktop_conversations import DesktopConversationView, SESSION_PROJECT_ROLE as SESSION_PROJECT_ROLE


# ── 玻璃控件层（已拆到 glass 子包，这里 re-export 保持旧 import 路径与
# 测试补丁语义不变）。SilverDesktopApp 仍留在本模块：tests/conftest.py 对
# desktop_glass.load / SilverDesktopApp 类属性 / load_user_fonts 的 monkeypatch
# 依赖这里的模块全局名；控件层只按类名使用，可以安全下沉。
from codepulse.glass import (
    GlassAddPopup as GlassAddPopup,
    GlassChoicePopup as GlassChoicePopup,
    GlassDialog,
    GlassSelector as GlassSelector,
    GlassSessionPopup,
    LiquidButton as LiquidButton,
    OutlineLabel as OutlineLabel,
    STYLE,
    TopBar as TopBar,
    _diff_counts as _diff_counts,
    acrylic_tint as acrylic_tint,
    apply_acrylic as apply_acrylic,
    button,
    clip_native_glass as clip_native_glass,
    label,
    permission_icon as permission_icon,
    visible_dialog_area as visible_dialog_area,
)
from codepulse.desktop.shell.desktop_window_shape import (
    MAIN_PANEL_MARGIN as MAIN_PANEL_MARGIN,
    WINDOW_RADIUS as WINDOW_RADIUS,
    snap_frame as snap_frame,
)

# 任务执行期间刷新用时与阶段；空间开合使用自己的动画时钟。
LIGHT_INTERVAL_MS = 160
# 用户输入和尺寸变化可以唤醒运行中任务的用时刷新；绘制和定时器事件不能续期。
_ACTIVITY_EVENTS = frozenset({
    QEvent.Type.MouseMove,
    QEvent.Type.MouseButtonPress,
    QEvent.Type.MouseButtonRelease,
    QEvent.Type.MouseButtonDblClick,
    QEvent.Type.Wheel,
    QEvent.Type.KeyPress,
    QEvent.Type.Resize,
})
_WINDOW_FILTER_EVENTS = _ACTIVITY_EVENTS | frozenset({QEvent.Type.WindowActivate})

# 队员邮箱的轮询间隔，与终端版一致。
TEAM_POLL_SECONDS = 0.5
# 停止队员是一次取消操作，不该让界面等太久。
TEAM_STOP_TIMEOUT = 15.0

from codepulse.desktop.desktop_glass_build import (
    CAPABILITY_DEFAULT as CAPABILITY_DEFAULT,
    CAPABILITY_MODES as CAPABILITY_MODES,
    CAPABILITY_PROMPTS as CAPABILITY_PROMPTS,
    CAPABILITY_TITLES as CAPABILITY_TITLES,
    CHAT_FONT as CHAT_FONT,
    COMPOSER_BOTTOM_MARGIN as COMPOSER_BOTTOM_MARGIN,
    COMPOSER_COMPACT_SIDE_MARGIN as COMPOSER_COMPACT_SIDE_MARGIN,
    COMPOSER_EMPTY_WIDTH as COMPOSER_EMPTY_WIDTH,
    COMPOSER_PANEL_WIDTH as COMPOSER_PANEL_WIDTH,
    COMPOSER_SIDE_MARGIN as COMPOSER_SIDE_MARGIN,
    COMPOSER_WIDTH as COMPOSER_WIDTH,
    EMPTY_COMPOSER_CENTER_RATIO as EMPTY_COMPOSER_CENTER_RATIO,
    _GlassBuildMixin,
    composer_gutter as composer_gutter,
)
from codepulse.desktop.desktop_glass_account import _GlassAccountMixin
from codepulse.desktop.desktop_glass_appearance import _GlassAppearanceMixin
from codepulse.desktop.desktop_glass_turns import _GlassTurnsMixin
from codepulse.desktop.desktop_glass_window import _GlassWindowMixin



# 「最近」列表是跨项目的：条目的 UserRole 仍放 session_id（老测试与别的消费方都
# 认它），项目路径放在这个扩展 role 上，点击/重命名/删除时才知道去哪个项目找文件。
# 独立壳层控件与会话标题（`MainPanelShell`、`MainPanelFrame`、`SessionTitle` 等）
# 已下沉至 `codepulse.desktop.shell.desktop_shell_frames` 并在本模块保持导入兼容。


class SilverDesktopApp(
    _GlassBuildMixin,
    _GlassAppearanceMixin,
    _GlassWindowMixin,
    _GlassAccountMixin,
    _GlassTurnsMixin,
    SessionHost,
    TurnRunner,
    QWidget,
):
    """玻璃桌面客户端。

    请求生命周期（worker 线程 / 共享事件循环 / 落盘）来自 `TurnRunner` —— 它是
    与 GUI 无关的 mixin，属性契约写在 `desktop_loop` 的模块 docstring 里。以前
    这些方法是靠类属性别名从 tkinter 版 `DesktopApp` 借来的，等于把 QWidget 当
    tk 宿主用；现在 tkinter 层已经删掉，界面只依赖这一个显式基类。
    """

    _handles_prompt_focus_dismiss = True
    _worktree_ready = Signal(int, object, object)

    # 显式声明由 `_build` / 弹窗 / 延时初始化填充的实例属性默认值，避免运行期
    # 依赖 `getattr(self, ...)` 隐式兜底，并兼容测试用 `__new__` 跳过 `__init__`。
    # 注：`input` 与 `overview_store` 仍保留在构造期赋值，以兼容外部 `hasattr` 探测。
    _closing = False
    _active_work_stopped = False
    _runtime_shut_down = False
    _shutdown_event = None
    _automation_active = False
    _plugins_active = False
    _usage_active = False
    _inbox_active = False
    _runtime_active = False
    _app_filter_holds = 0
    _app_filter_installed = False
    _shape_sync_pending = False
    _compose_commit_depth = 0
    _live_drag_compose_width = None
    _turn_attachment_context = ""
    _settings_dialog = None
    _settings_builder = None
    _settings_cache = None
    _settings_finished_handler = None
    _automation_page = None
    _plugins_page = None
    _usage_page = None
    _theme_reveal = None
    _wallpaper_motion = None
    _compose_relayout = None
    _approvals = None
    _clarification_card = None
    _model_config_watch = None
    _appearance_preferences = None
    stage = None
    main_panel = None
    theme_toggle = None
    workspace_splitter = None
    overview_controller = None
    sidebar_navigation = None
    left_rail = None
    user_config_path = None
    config_trust_path = None
    mcp_trust_path = None
    context_ring = None
    speed_meter = None
    _session_telemetry = None
    file_workspace = None
    transcript = None
    topbar = None
    navigation_resize = None
    skills_registry = None
    active_skills = None
    skills_catalog = None
    skill_tools = None
    workspace_picker = None
    reference_chrome = None
    live_permission = None
    worktree_manager = None
    hook_engine = None
    window_bar = None
    session_runs = None
    project_backend = None
    memory_manager = None
    enabled_tools = None
    permission_mode = None
    plan_mode = False
    capability_mode = None
    active_cwd = ""
    _consumer_task = None
    _team_consumer_task = None
    _automatic_memory_services = ()
    _session_ended = False
    _create_project_dialog = None
    max_iterations = MAX_ITERATIONS
    # 启动阶段上报回调；__init__ 里赋值，测试用 __new__ 跳过构造时保持 None。
    _startup_progress = None

    @staticmethod
    def _general_chat_project():
        # 走 `userdirs` 而不是写死 `~/.codepulse/chats`，保证 `CODEPULSE_HOME` 重定向生效。
        from codepulse import userdirs
        return userdirs.path("chats")

    @property
    def selected_project(self):
        return None if self.project == self._general_project else self.project

    def turn_host_options(self):
        """Return typed host runtime options for a turn without getattr probing."""
        from codepulse.desktop.shell.desktop_loop import _TurnHostOptions

        backend = self.project_backend
        # 测试用 __new__ 跳构造时可能还没有 preferences，读不到就落默认值。
        preferences = getattr(self, "preferences", None)
        return _TurnHostOptions(
            controller=self.session_controller,
            backend=backend,
            pool=backend.connections if backend is not None else None,
            memory_manager=self.memory_manager,
            user_config_path=self.user_config_path,
            config_trust_path=self.config_trust_path,
            mcp_trust_path=self.mcp_trust_path,
            model_config_path=self._model_config_path(),
            register_extra_tools=self.register_extra_tools,
            enabled_tools=self.enabled_tools,
            permission_mode=self.permission_mode,
            plan_mode=bool(self.plan_mode),
            capability_mode=self.capability_mode,
            attachment_context=str(self._turn_attachment_context or ""),
            active_cwd=str(self.active_cwd or ""),
            context_runtime=self.context_runtime,
            file_history=self.file_history,
            max_iterations=self.max_iterations,
            active_skills=self.active_skills,
            hook_engine=self.hook_engine,
            team_tool_filter=self.team_tool_filter,
            reply_review_enabled=bool(getattr(preferences, "reply_review_enabled", True)),
            custom_instructions=str(getattr(preferences, "custom_instructions", "") or ""),
            auto_checkpoints_enabled=bool(getattr(preferences, "auto_checkpoints_enabled", True)),
            auto_memory_enabled=bool(getattr(preferences, "auto_memory_enabled", True)),
        )

    def _startup_stage(self, fraction: float, message: str = "") -> None:
        """把一个真实启动阶段报给启动画面（没有启动画面时是空操作）。

        启动卡的进度条只按这里上报的值前进；构造期十几秒里若不上报，用户看到
        的就是一条停在半路的死线。进度回调绝不能反过来让启动失败。
        """
        report = self._startup_progress
        if report is None:
            return
        try:
            report(fraction, message)
        except Exception:  # noqa: BLE001 - 进度上报不许拖垮启动
            pass

    def __init__(self, project: Path, *, start_on_home: bool = True, progress=None):
        super().__init__()
        # 启动画面要的是"真实进度"：构造期每过一个阶段就报一次（见 _startup_stage）。
        # 没有启动画面（测试、TUI 入口）时是空操作。
        self._startup_progress = progress
        self._startup_stage(0.31, "正在读取设置…")
        self._init_controllers_and_settings(project)
        self._init_runtime_paths_and_theme()
        self._init_conversation_and_queues()
        self._setup_skills()
        self._startup_stage(0.55, "正在加载技能…")
        # Worktree 必须在子 Agent 之前：AgentTool 要拿到 worktree 管理器才能支持
        # isolation=worktree 的队员；团队又要拿到 AgentTool 才能起队员。
        self._setup_worktree()
        self._startup_stage(0.62, "正在探测工作树…")
        self._setup_subagents()
        self._startup_stage(0.67, "正在装载子代理…")
        self._init_turn_and_edit_state()
        self._init_window_chrome()
        self._init_post_build_services()
        self._init_launch_view(start_on_home=start_on_home)

    def _init_controllers_and_settings(self, project: Path) -> None:
        """初始化核心控制器、项目配置、背景壁纸与命令框架。"""
        self._edit_rewind = EditRewindController(self)
        self._project_switch = ProjectSwitchController(self)
        self._runtime_setup = RuntimeSetupController(self)
        self._closing = False
        self._worktree_generation = 0
        self._worktree_probe_inflight = False
        self._worktree_ready.connect(self._on_worktree_ready, Qt.ConnectionType.QueuedConnection)
        load_user_fonts()
        configure_tooltips()
        self.setFont(typography.control_font(typography.UI_SIZE))
        self.project = project.resolve()
        # 桌面端是本进程的客户端作用域：会话写进 `sessions/desktop/`，终端在同一个
        # 项目里的记录不会出现在侧栏「最近」里（反之亦然）。必须早于
        # `SessionController`——它构造 `SessionRuntime` 时就会用到会话目录。
        from codepulse import sessions as session_store
        session_store.set_client(session_store.CLIENT_DESKTOP)
        # 减少长会话数万个 Qt 对象在滚动/动画途中频繁触发整代 Gen2 GC 停顿。
        if gc.get_threshold() == (700, 10, 10):
            gc.set_threshold(4000, 25, 50)
        self.session_controller = SessionController(self.project)
        self._settings = self._make_settings()
        self._startup_stage(0.35, "正在读取设置…")
        self._appearance_preview = None
        self._appearance_controller = None
        self._rendered_theme = None
        self._general_project = self._general_chat_project().resolve()
        self.project_registry = ProjectRegistry(self._settings, self.project, general_project=self._general_project)
        self.project_paths = self.project_registry.paths
        self._project_backends = {}
        # 记住"我读到的是哪一版档案"。关闭时只写回几何/上次项目这类
        # 便利状态；若期间别的进程写过同一份档案，就跳过写回，别用旧快照
        # 覆盖新值（多窗口场景下界面"被回退到旧版本"的根因）。
        from codepulse.desktop.settings.desktop_settings import profile_stamp
        self._profile_stamp = profile_stamp(self._settings)
        from codepulse.desktop.shell import desktop_visual_shell as visual_shell
        from codepulse.desktop.theme.desktop_background_state import read_background_state
        for name, value in read_background_state(self._settings).items():
            setattr(self, name, value)
        self._background_pixmap = (
            self._read_background(self.background_image_path, quiet=True)
            if visual_shell.should_load_background(self) else QPixmap()
        )
        self._background_scaled = QPixmap()
        self._background_cache_key = None
        self._background_tint_sample = None
        self._window_path_cache = None
        # 换壁纸的交叉叠化：上一张垫在下面淡出，避免硬切闪一下。
        self._background_prev = QPixmap()
        self._background_fade_start = 0.0
        self._background_fade_size = (0, 0)
        self._remember_geometry = False
        self.goal_text = str(self._settings.value(self._goal_key(self.project), ""))
        # Command framework: handlers run off the Qt thread and answer through
        # the same queue the model worker uses.
        self.command_registry = new_desktop_registry()
        self.command_ui = DesktopCommandUI(self)
        self._command_handlers = DesktopCommandHandlers(self)
        self._pending_queue = DesktopPendingQueue(self)
        self._startup_stage(0.41, "正在装配命令框架…")

    def _init_runtime_paths_and_theme(self) -> None:
        """初始化用量统计、信任路径、附件管线与主题/动效协调器。"""
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.cache_read_tokens = 0
        self.cache_write_tokens = 0
        self.last_input_tokens: int | None = None
        from codepulse.session_telemetry import SessionTelemetry
        self._session_telemetry = SessionTelemetry()
        self.tool_count = 7
        self.mcp_summary = []
        # MCP 信任库的位置：None 表示用默认的 ~/.codepulse/mcp_trust.yaml。
        # 可覆盖是为了测试不去污染用户真实的信任库。
        self.mcp_trust_path = None
        # 项目 hooks 的信任库：同上，None 表示默认的 ~/.codepulse/hook_trust.yaml。
        self.hook_trust_path = None
        # 项目 Skill 的信任库：None 表示默认的 ~/.codepulse/skill_trust.yaml。
        self.skill_trust_path = None
        # 项目模型配置的路由信任库：None 表示默认的 ~/.codepulse/config_trust.yaml。
        # 项目里的 base_url / headers 只有在用户显式保存过模型后才生效。
        self.config_trust_path = None
        # 被信任门挡下的项目级规则（见 hook/trust.py）；绑定项目时重算。
        self.pending_hook_rules: list = []
        # 被信任门挡下的项目级 Skill（见 skills/trust.py）；_setup_skills 重算。
        self.pending_skills: list = []
        # 用户级（全局）模型配置的位置：None 表示用默认的 ~/.codepulse/config.yaml。
        # 项目没有自己的 .codepulse/config.yaml 时就继承它。可覆盖，同样是为了测试
        # 不去读用户真实的全局配置。
        self.user_config_path = None
        # 模型清单范围：跟随工作区（默认）还是所有工作区统一读全局配置。
        # 存应用级设置而不是 per-project 偏好——它描述的正是"跨工作区怎么取配置"。
        self.model_scope = model_scope.normalize(
            self._settings.value("preferences/model_scope", model_scope.DEFAULT))
        self._persist_queue: queue.SimpleQueue | None = None
        self._persist_thread: threading.Thread | None = None
        self._reset_session_resources()
        self.plan_mode = False
        self._initial_project = self.project
        self._attached_files = {}
        self._attached_images = {}
        self._image_encode_relay = ImageEncodeRelay(self)
        self._image_encode_relay.completed.connect(self._on_image_encoded, Qt.ConnectionType.QueuedConnection)
        from codepulse.desktop.chat.desktop_document_attachments import DocumentAttachments

        self._document_imports = DocumentAttachments(self)
        self._turn_attachment_context = ""
        self._appearance_controller = AppearanceCoordinator.existing(self._settings)
        from codepulse.desktop.shell.desktop_model_runtime import ModelRuntimeController
        self.model_runtime = ModelRuntimeController(self)
        self._load_project_context()
        # 尽早定下主题：后面所有控件都是在构造时取色 / 套样式表的，
        # 放在这里它们才能一出生就是正确的档位（浅色档行为与改造前完全一致）。
        self._appearance_controller = AppearanceCoordinator.for_window(self._settings, self.preferences)
        self._startup_stage(0.45, "正在定档主题…")
        self.preferences = merge_appearance(self.preferences, self._appearance_controller.committed)
        theme.set_theme(self._appearance_controller.effective.theme)
        from codepulse.desktop.shell import desktop_visual_shell as visual_shell
        theme.set_animation_theme(
            False if visual_shell.is_lightweight_shell(host=self)
            else self._appearance_controller.effective.wallpaper_effects_enabled
        )
        # 「跟随系统」得真跟着系统动：`resolve()` 只在被问的时候读一次系统配色，
        # 系统在应用运行期间切深浅色它是不知道的。这里挂一次监听补上——
        # `_on_system_scheme_changed` 里会先看档位，显式选了浅/深的用户意图优先。
        # 老版本 Qt 拿不到这个信号时返回 None，静默退化回"启动时读一次"。
        self._system_scheme_signal = theme.system_scheme_changed()
        if self._system_scheme_signal is not None:
            self._system_scheme_signal.connect(self._on_system_scheme_changed)

    def _init_conversation_and_queues(self) -> None:
        """初始化会话对象、事件队列、待发队列与弹层句柄。"""
        self.permission_mode = "default"
        self.capability_mode = CAPABILITY_DEFAULT
        self.conversation = Conversation()
        self.session_id = None
        # 真实状态存在 _busy；对外仍是 self.busy（property 会在赋值时
        # 把状态同步到底部状态线）。
        self._busy = False
        self._cancel_requested = threading.Event()
        self._shutdown_event = threading.Event()
        self.loop = self.task = self.agent = None
        from codepulse.desktop.chat.desktop_runs import DesktopRuns
        self.session_runs = DesktopRuns(self)
        self._drain_wake_lock = threading.Lock()
        self._drain_wake_pending = False
        self._queue_wake = _QueueWake(self)
        self._queue_wake.wake.connect(self._schedule_drain, Qt.ConnectionType.QueuedConnection)
        self.messages = events.EventQueue(lambda: self.session_controller.identity, on_put=self._signal_drain_wake)
        self.conversation_view = DesktopConversationView(self, dialog_factory=GlassDialog,
            session_popup_factory=GlassSessionPopup, button_factory=button, label_factory=label)
        self._startup_stage(0.49, "正在准备会话视图…")
        # 会话级 Hook：被挂起等待判定的提交，以及正在飞的会话事件链任务。
        # 后者只在 worker 循环线程上读写（_schedule_hook_chain / _drain_hook_chains）。
        self._pending_prompt = None
        self._hook_chain_tasks = set()
        # 队员消息在 worker 线程上收，但"要不要开一轮"只有 GUI 线程说了算：
        # 忙的时候先攒在这里，等 finished 再一次性唤醒 Lead。
        self._pending_team_messages: list[str] = []
        # 完整的待处理消息（文本、文件和图片），上限 19 条。
        # 本轮 Finished 后由 _flush_queued_prompts 逐条派发为新一轮，走完整
        # 提交链（Hook 门、prompt 历史、乐观用户行），与手输等价。
        self._pending_prompt_queue: deque = deque()

        # 输入框上方的可见条目；这些控件不属于聊天记录。
        self._pending_guidance_rows: list = []
        self._settings_dialog = None
        self._settings_builder = None
        self._settings_cache = None
        self._settings_finished_handler = None
        self.teams_dialog = None
        self._input_locked = False

    def _init_turn_and_edit_state(self) -> None:
        """初始化回合运行态、插话分段映射与消息编辑/撤回状态。"""
        # 连续两条授权请求会有两个对话框同时挂着：用集合追踪，stop() 时全部拒绝，
        # 否则被覆盖引用的旧对话框不再受关闭/停止逻辑管辖。
        self._permission_dialogs: set = set()
        self.showing_chat = False
        self._viewers = []
        self._started = time.monotonic()
        self._turn_started = self._started
        self._turn_stage = ""
        # 本轮已经切过段的补充（steering_id）：事件重放时不再切第二次。
        self._compacting = False
        self._steering_segments: set[str] = set()
        # 提交那一刻就切好的那一段（steering_id → 消息行）：事件到达时直接认领，
        # 不再另起一行——插话当下还在跑的工具行就挂在这一条上。
        self._steering_rows: dict = {}
        # 已经在提交那一刻切过段的补充：它的段可能后来又被下一句接走甚至收掉，
        # 事件到达时不能凭 `_steering_rows` 里有没有来判断要不要再切一刀。
        self._steering_cut: set[str] = set()
        self._turn_outcome = ''
        self._last_error = ""
        self._stopped = False
        # 运行中允许换模型，但只对下一轮生效：这里记下"运行时对象还没对齐"。
        self._provider_sync_pending = False
        self._turn_provider_config = None
        self._editing_message = None
        self._edit_draft = ""
        self._edit_attachments = None
        # “编辑消息 → 弹文件改动确认框”的后台比对：一次只跑一个，
        # (message, index, content, images) 记住比对目标，回来后校验仍是它。
        self._edit_probe = None
        self._edit_probe_job = None
        # 本轮还在跑时点了撤回/编辑：先停下，等 `Finished` 落账再执行。
        # (message, 'recall' | 'edit')，同一次只挂一个，后点的顶掉先点的。
        self._deferred_message_action = None

    def _init_window_chrome(self) -> None:
        """配置无边框窗口属性、合成诊断开关并执行主体控件装配。"""
        self.acrylic_enabled = False
        self.setWindowTitle("CodePulse")
        from codepulse.desktop.shell.desktop_launch import apply_app_icon
        apply_app_icon(QApplication.instance(), self)
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowMinMaxButtonsHint)
        # 诊断开关：`CODEPULSE_OPAQUE_WINDOW=1` 时不要逐像素透明窗口。
        # 透明窗口的每一次小更新都要由 DWM 重合成整窗（1920×1230），系统一忙就
        # 最先掉帧；不透明档用来把「渲染慢」和「合成慢」分开。默认行为不变。
        probe_on = _os.environ.get("CODEPULSE_FRAME_PROBE", "").strip().lower() in {"1", "true", "yes", "on"}
        opaque_on = _os.environ.get("CODEPULSE_OPAQUE_WINDOW", "").strip().lower() in {"1", "true", "yes", "on"}
        if not opaque_on:
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        # 诊断开关：`CODEPULSE_FRAME_PROBE=1` 时挂一个 16ms 心跳，只记录主线程
        # 被堵住的帧。离屏环境测不到 DWM 合成，真机卡顿到底在代码里还是在合成层，
        # 只能靠这一行日志区分。默认不开。
        if probe_on:
            self._install_frame_probe()
            # 「没有 frame stall」必须能和「探针没开」区分开，否则日志会骗人。
            logging.getLogger(__name__).info(
                "frame probe on: tick=16ms, log_threshold=40ms, window_mode=%s",
                "opaque" if opaque_on else "translucent",
            )
        self.setMinimumSize(940, 640)
        self.resize(1280, 820)
        theme.style_window(self, STYLE)
        scaling = desktop_scaling.controller(QApplication.instance())
        if scaling is not None:
            scaling.hold()
        self._startup_stage(0.70, "正在搭建界面…")
        try:
            self._build()
        finally:
            if scaling is not None:
                scaling.release(self, fonts=True)
        self._startup_stage(0.84, "正在搭建界面…")

    def _init_post_build_services(self) -> None:
        """装配侧栏导航、窗口调节句柄与全局快捷键/定时器。"""
        self.status_toast = ui.StatusToast(self)
        # 启动即可输入：焦点落在输入框，而不是侧栏的「新任务」按钮。
        QTimer.singleShot(0, self.input, self.input.setFocus)
        self.reference_chrome = ReferenceChrome(self)
        self.sidebar_navigation = SidebarNavigation(self, refresh_entries=False)
        self._startup_stage(0.88, "正在整理侧栏…")
        from codepulse.desktop.shell.desktop_shell import install_window_commands
        install_window_commands(self)
        from codepulse.desktop.shell.desktop_navigation_resize import NavigationResizeHandle
        self.navigation_resize = NavigationResizeHandle(self)
        from codepulse.desktop.shell.desktop_window_resize import WindowResizeFrame
        self.window_resize = WindowResizeFrame(self)
        self._refresh_sessions()
        self._startup_stage(0.93, "正在读取会话…")
        self._appearance_controller.attach(self)
        self._restore_preferences(changed_fields=set(), refresh_appearance=False)
        self._startup_stage(0.96, "正在恢复偏好…")
        # 项目自带的权限配置若含放行规则/额外目录，必须让用户看到确认入口；
        # 引擎本身已经默认停用这些规则（只保留 deny）。
        QTimer.singleShot(0, self, lambda: self.permission_menu.review_pending(automatic=True))
        self._drain_timer = QTimer(self)
        self._drain_timer.timeout.connect(self._drain)
        if not self.messages.empty():
            self._drain_timer.start(0)
        QTimer.singleShot(0, self, self._resume_automation_if_configured)
        if getattr(self.preferences, "provider_quota_enabled", False):
            from codepulse.desktop.plugins.builtin_quota import resume_scnet_sync
            QTimer.singleShot(1500, self, lambda: resume_scnet_sync(self))
        # No ambient window repaint timer: task progress starts it when needed.
        self._light_timer = QTimer(self)
        self._light_timer.timeout.connect(self._refresh_light)
        self.shortcut_open_settings = QShortcut(QKeySequence("Ctrl+,"), self, activated=self.open_settings)
        self.shortcut_new_chat = QShortcut(QKeySequence("Ctrl+N"), self, activated=self.sidebar_navigation.new_chat)
        self.shortcut_command_palette = QShortcut(QKeySequence("Ctrl+K"), self, activated=self._open_command_palette)
        self.shortcut_stop_gen = QShortcut(QKeySequence("Esc"), self, activated=self._handle_stop_shortcut)
        self.shortcut_stop_gen.setContext(Qt.ShortcutContext.WindowShortcut)
        self._sync_stop_shortcut_enabled()
        from codepulse.desktop.shell.desktop_shortcuts import apply_window_shortcuts
        apply_window_shortcuts(self)
        self._app_filter_holds = 0
        self._app_filter_installed = True
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
            self_ref = weakref.ref(self)

            def _on_app_quit() -> None:
                live = self_ref()
                if live is not None:
                    live._shutdown_runtime_resources()

            def _disconnect_app_quit() -> None:
                try:
                    app.aboutToQuit.disconnect(_on_app_quit)
                except (RuntimeError, TypeError):
                    pass

            app.aboutToQuit.connect(_on_app_quit)
            self.destroyed.connect(_disconnect_app_quit)

    def _init_launch_view(self, *, start_on_home: bool) -> None:
        """决定启动首屏（首页或恢复上次项目视图）并挂接配置监听与边框。"""
        if start_on_home:
            # A launch is not a request to resume a saved conversation. Keep its
            # pointer intact until the user explicitly opens or creates a chat.
            self._startup_home_conversation = self.conversation
            switched_to_general = False
            if (self._settings.value("chat/project_unselected", False, type=bool)
                    or self.project_registry.is_removed(self.project)):
                # 启动回位不是用户手势：回默认工作区不得撑开空间树（见
                # clear_project_selection 的 docstring）。
                switched_to_general = self.selected_project is not None
                self.clear_project_selection(silent=True, reveal_in_sidebar=False)
            self._startup_home_conversation = self.conversation
            self._set_chat_mode(False)
            self._project_restore_done = False
            # Startup already scanned sessions at line 474; avoid a second full disk scan unless switched.
            self._skip_restore_refresh = not switched_to_general
            self._defer_restore_refresh = switched_to_general
            self._finish_project_restore()
        else:
            self._restore_project_view()
            if (self._settings.value("chat/project_unselected", False, type=bool)
                    or self.project_registry.is_removed(self.project)):
                self.clear_project_selection(reveal_in_sidebar=False)

        from codepulse.desktop.shell.desktop_config_watch import ModelConfigWatch
        self._model_config_watch = ModelConfigWatch(self)
        from codepulse.desktop.shell.desktop_window_border import WindowBorder
        self._window_border = WindowBorder(self)

    # ── 会话动作 ────────────────────────────────────────────────────

    # ---- 工作状态（驱动顶栏底部状态线的橙黄脉动）----------------------

    @property
    def busy(self) -> bool:
        """模型是否正在工作。"""
        return self._busy

    def _execution_value(self, name):
        runs = self.session_runs
        run = runs.current() if runs is not None else None
        return getattr(run.runner, name) if run is not None else getattr(self, "_idle_" + name, None)

    def _set_execution_value(self, name, value):
        runs = self.session_runs
        run = runs.current() if runs is not None else None
        setattr(run.runner, name, value) if run is not None else setattr(self, "_idle_" + name, value)

    agent = property(lambda self: self._execution_value("agent"),
                     lambda self, value: self._set_execution_value("agent", value))
    task = property(lambda self: self._execution_value("task"),
                    lambda self, value: self._set_execution_value("task", value))
    loop = property(lambda self: self._execution_value("loop"),
                    lambda self, value: self._set_execution_value("loop", value))

    @busy.setter
    def busy(self, value: bool) -> None:
        """用 property 而不是逐个改赋值点。

        ``self.busy`` 在发送/压缩/工具执行等多条流程里被赋值，散落在各处；
        集中在这里同步状态线，将来新增赋值点也不会漏掉动效。
        """
        value = bool(value)
        self._busy = value
        if value:
            reveal = self._theme_reveal
            if reveal is not None:
                reveal.use_live_target()
        if hasattr(self, "send_controls"):
            # 忙起来/停下来都要重算：中途插入的那句话还留在输入框里时，
            # 结束一轮不能把按钮停成「停止」。
            self._sync_send_controls()
        self._sync_stop_shortcut_enabled()
        if hasattr(self, '_light_timer'):
            self._keep_animating()
        if not value and self._deferred_message_action is not None:
            # 等 `Finished` 的收尾（重排页脚、同步按钮）都跑完，下一拍再执行
            # 运行中点下的撤回/编辑。
            QTimer.singleShot(0, self, self._run_deferred_message_action)

            # 描边只由 `WindowBorder` 画一层。这里再画一次会和那层错半像素叠加：
            # 同一条 1px 线变成两格、圆角处出现第二条弧（2026-11-14 截图）。

    # 自己画壁纸的子控件：窗口重绘不会顺带把它们重绘（`apply_saved_background`
    # 里那串显式 `panel.update()` 就是为此存在的），叠化的每一帧都要一起刷，
    # 否则侧栏/正文会停在"旧图"或"新图"，只有窗口本体在淡。
    @property
    def _composer_menus(self):
        ctrl = getattr(self, "composer_menus", None)
        if ctrl is None:
            from codepulse.desktop.chat.desktop_composer_menus import ComposerMenuController
            ctrl = ComposerMenuController(self)
            self.composer_menus = ctrl
        return ctrl

    @property
    def _add_menu(self):
        return self._composer_menus.add_menu

    @_add_menu.setter
    def _add_menu(self, value):
        self._composer_menus.add_menu = value

    @property
    def _add_panel(self):
        return self._composer_menus.add_panel

    @_add_panel.setter
    def _add_panel(self, value):
        self._composer_menus.add_panel = value

    @property
    def _add_panel_anchor(self):
        return self._composer_menus.add_panel_anchor

    @_add_panel_anchor.setter
    def _add_panel_anchor(self, value):
        self._composer_menus.add_panel_anchor = value

    @property
    def _placing_panel(self):
        return self._composer_menus.placing_panel

    @_placing_panel.setter
    def _placing_panel(self, value):
        self._composer_menus.placing_panel = value

    def _dismiss_add_menu(self):
        self._composer_menus.dismiss_add_menu()

    def _add_menu_closed(self):
        self._composer_menus.add_menu_closed()

    def _show_add_menu(self):
        self._composer_menus.show_add_menu()

    def _open_add_popup(self, actions, heading="添加"):
        self._composer_menus.open_add_popup(actions, heading=heading)

    def _sync_add_button_open(self, open_):
        self._composer_menus.sync_add_button_open(open_)

    def _close_add_panel(self):
        self._composer_menus.close_add_panel()

    def _fit_add_panel(self, panel):
        self._composer_menus.fit_add_panel(panel)

    def _reposition_open_popups(self):
        self._composer_menus.reposition_open_popups()

    def _submenu_origin(self, panel, anchor):
        return self._composer_menus.submenu_origin(panel, anchor)

    def _add_menu_origin(self, menu):
        controller = getattr(self, "_composer_menus", None)
        if controller is not None:
            return controller.add_menu_origin(menu)
        from codepulse.desktop.chat.desktop_composer_menus import ComposerMenuController
        return ComposerMenuController.compute_add_menu_origin(self, menu)

    def _add_menu_actions(self):
        return self._composer_menus.add_menu_actions()

    def _open_connector_settings(self, anchor=None):
        self._composer_menus.open_connector_settings(anchor)

    def _toggle_connector(self, row):
        self._composer_menus.toggle_connector(row)

    def _add_connector(self):
        self._composer_menus.add_connector()

    def _remember_connector_trust(self, name, *, layer="project"):
        self._composer_menus.remember_connector_trust(name, layer=layer)

    def _connector_count(self):
        return self._composer_menus.connector_count()

    def _skill_catalog(self):
        return self._composer_menus.skill_catalog()

    def _show_skill_menu(self, anchor=None):
        self._composer_menus.show_skill_menu(anchor)

    def _open_skill_panel(self, entries, heading, anchor=None):
        self._composer_menus.open_skill_panel(entries, heading, anchor)

    def active_destination(self) -> str:
        """Single source of truth for which top-level stage destination is active."""
        settings = getattr(self, "_settings_dialog", None)
        if settings is not None:
            if getattr(settings, "_plugin_id", None):
                return "plugins"
            return "settings"
        if getattr(self, "_inbox_active", False):
            return "inbox"
        if getattr(self, "_runtime_active", False):
            return "runtime"
        if getattr(self, "_automation_active", False):
            return "schedules"
        if getattr(self, "_plugins_active", False):
            return "plugins"
        if getattr(self, "_usage_active", False):
            return "usage"
        return "chat"

    def _has_auxiliary_page(self) -> bool:
        return bool(
            getattr(self, "_automation_active", False)
            or getattr(self, "_plugins_active", False)
            or getattr(self, "_usage_active", False)
            or getattr(self, "_inbox_active", False)
            or getattr(self, "_runtime_active", False)
        )

    def _open_home(self):
        self._show_chat()

    def is_command_palette_open(self) -> bool:
        from shiboken6 import isValid

        dlg = getattr(self, "_command_palette", None)
        return bool(dlg is not None and isValid(dlg) and dlg.isVisible())

    def _open_command_palette(self, *, initial_query: str = ""):
        from codepulse.desktop.shell.desktop_command_palette import open_command_palette

        open_command_palette(self, initial_query=initial_query)

    def _open_inbox(self):
        if self._inbox_active and self.main_stack.currentWidget() is getattr(self, "_inbox_page", None):
            self._show_chat()
            return
        from codepulse.desktop.shell.desktop_inbox import open_inbox
        open_inbox(self)

    def _open_runtime(self):
        if self._runtime_active and self.main_stack.currentWidget() is getattr(self, "_runtime_page", None):
            self._show_chat()
            return
        from codepulse.desktop.shell.desktop_runtime_panel import open_runtime
        open_runtime(self)

    def _open_plugins(self):
        if self._plugins_active and self.main_stack.currentWidget() is self._plugins_page:
            self._show_chat()
            return
        from codepulse.desktop.settings.desktop_plugins import open_plugins
        open_plugins(self)

    def _open_automation(self):
        if self._automation_active and self.main_stack.currentWidget() is getattr(self, "_automation_page", None):
            self._show_chat()
            return
        from codepulse.desktop.automation.desktop_automation import open_automation
        open_automation(self)

    def _open_usage(self):
        if self._usage_active and self.main_stack.currentWidget() is self._usage_page:
            self._show_chat()
            return
        from codepulse.desktop.shell.desktop_usage import open_usage
        open_usage(self)

    @staticmethod
    def _goal_key(project):
        identity = hashlib.sha256(str(project).casefold().encode("utf-8")).hexdigest()
        return f"goals/{identity}"

    def _ask_text(self, title, initial, placeholder, accept_text, *, multiline=False, hint=""):
        """一句话输入的紧凑弹窗（参考稿 2026-11-02）。

        旧版不分场景，一律铺一块 560×145 的多行文本框：问"新建分区叫什么"时，
        弹窗下半截全是空白，比内容高一倍。现在默认是**一行**输入（带描边、焦点环
        和回车提交），只有目标/反馈这类真的要多行的场景才传 `multiline=True`，
        文本域也收到 104px。
        """
        from codepulse.glass.form import FormDialog, FormField
        dialog = FormDialog(self, title, hint=hint, width=420)
        if multiline:
            editor = ChatPlainTextEdit(initial, dialog)
            editor.setFont(text_font(15))
            editor.setPlaceholderText(placeholder)
            editor.setFixedHeight(ui_px(104))
            theme.style_widget(editor,
                "QPlainTextEdit { background:@sheet; border:1px solid @border_strong; border-radius:10px;"
                " padding:8px 10px; color:@ink; font-size:15px; }")
            dialog.add_body(editor)
            focus = editor.setFocus
            def value():
                return editor.toPlainText()
        else:
            field = FormField(placeholder=placeholder, initial=initial,
                              dpr=self.devicePixelRatioF(), parent=dialog)
            field.editor.returnPressed.connect(dialog.accept)
            dialog.add_body(field)
            focus = field.set_focus
            def value():
                return field.text()
        dialog.footer.addStretch(1)
        dialog.add_footer("取消", dialog.reject, "ghost")
        dialog.add_footer(accept_text, dialog.accept, "primary")
        QTimer.singleShot(0, focus)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        return value().strip()

    def _edit_goal(self):
        if self.busy:
            return
        goal = self._ask_text("长期任务目标", self.goal_text, "输入持续关注的目标", "保存",
                              multiline=True, hint="留空可清除")
        if goal is None:
            return
        self.goal_text = goal
        key = self._goal_key(self.project)
        if goal:
            self._settings.setValue(key, goal)
        else:
            self._settings.remove(key)
        self._settings.sync()
        self._set_status("目标已保存，将用于后续对话" if goal else "目标已清除", timeout_ms=3200)

    def _toggle_plan_mode(self):
        if self.busy:
            return
        self.plan_mode = not self.plan_mode
        if self.plan_badge.isHidden() == bool(self.plan_mode):
            self.plan_badge.setVisible(self.plan_mode)
        self.permission_menu.setEnabled(not self.plan_mode)
        self._set_status("计划模式：只读调查并制定方案，再次点击“计划”可退出" if self.plan_mode else "已退出计划模式", timeout_ms=3600)
        self._layout_stage()

    def _send_feedback(self):
        if self.busy:
            return
        if not self.conversation.history:
            self._set_status("请先开始一个会话，再发送反馈", timeout_ms=3200)
            return
        feedback = self._ask_text("反馈当前会话", "", "输入反馈内容", "发送",
                                  multiline=True)
        if not feedback:
            return
        if self._editing_message is not None:
            self._cancel_message_edit()
        self._submit("关于当前会话的反馈：\n" + feedback, include_attachments=False)

    def _choose_files(self):
        if self._input_locked:
            return
        paths, _filter = QFileDialog.getOpenFileNames(self, "添加文件", str(self.project))
        self._add_files(paths)

    def _add_files(self, paths):
        """Attach files and report what actually happened.

        Callers cannot infer the outcome from `_attached_files`: duplicates are
        skipped and failures only reach the hidden status label. Returning the
        buckets lets the workspace's + button answer "已加入 / 已在对话中 /
        为什么失败" instead of silently doing nothing.
        """
        outcome = {"added": [], "duplicates": [], "errors": [], "pending": 0, "locked": False}
        if self._input_locked:
            outcome["locked"] = True
            return outcome
        errors = outcome["errors"]
        for selected in paths:
            path = Path(selected).resolve()
            key = str(path)
            if key in self._attached_files or key in self._attached_images:
                outcome["duplicates"].append(key)
                continue
            try:
                if path.is_dir():
                    raise ValueError("暂不支持文件夹，请选择文件")
                from codepulse.desktop.chat.desktop_session_cache import check_draft_budget
                check_draft_budget(self, image=path.suffix.lower() in IMAGE_SUFFIXES)
                if path.suffix.lower() in IMAGE_SUFFIXES:
                    if len(self._attached_images) >= MAX_IMAGES:
                        raise ValueError("最多添加 4 张图片")
                    self._attached_images[key] = read_image_async(
                        path,
                        dpr=self.devicePixelRatioF(),
                        on_done=self._make_image_done_callback(key),
                    )
                    outcome["added"].append(key)
                    continue
                if path.suffix.lower() in DOCUMENT_SUFFIXES:
                    self._document_imports.add(path)
                    outcome["added"].append(key)
                    continue
                if len(self._attached_files) + len(self._document_imports.pending_paths()) >= 4:
                    errors.append("最多添加 4 个文件")
                    continue
                if path.suffix.lower() in {'.mp4', '.webm', '.mov', '.mkv', '.avi', '.m4v'}:
                    self._attached_files[key] = json.dumps(
                        {'type': 'video', 'path': key, 'size_bytes': path.stat().st_size}, ensure_ascii=False)
                    outcome["added"].append(key)
                    continue
                if path.stat().st_size > 96_000:
                    raise ValueError("文件超过 96 KB")
                content = path.read_text(encoding="utf-8-sig")
                if "\x00" in content:
                    raise ValueError("暂不支持二进制文件")
                if sum(len(text.encode("utf-8")) for text in self._attached_files.values()) + len(content.encode("utf-8")) > 192_000:
                    raise ValueError("附件总量超过 192 KB")
                self._attached_files[key] = content
                outcome["added"].append(key)
            except UnicodeError:
                errors.append(f"{path.name}：暂不支持非 UTF-8 文本或二进制文件")
            except (OSError, ValueError) as exc:
                errors.append(f"{path.name}：{exc}")
        self._refresh_attachments()
        pending = len(self._document_imports.pending_paths())
        outcome["pending"] = pending
        progress = f"正在读取 {pending} 个文档…" if pending else ""
        if pending:
            self._document_imports.messages.extend(errors)
        # Failures used to be invisible: "文件超过 96 KB" has none of the
        # danger words, so the summary was written to a hidden label with no
        # toast. Give real errors a deadline; progress stays ambient.
        self._set_status("；".join([*errors, *([progress] if progress else [])]),
                         timeout_ms=3200 if errors else 0)
        return outcome

    def _make_image_done_callback(self, key: str):
        relay = self._image_encode_relay

        def _done(pending, resolved, error):
            try:
                relay.completed.emit(key, pending, resolved, error)
            except RuntimeError:
                pass

        return _done

    def _on_image_encoded(self, key: str, pending, resolved, error):
        if self._closing:
            return
        # An encoding can finish after switching away. Update only copies
        # of that exact pending image, even if a later draft reuses its path.
        view = getattr(self, "conversation_view", None)
        cached_failure = False
        if view is not None:
            for states in (view.session_states, view._evicted_drafts):
                for state in states.values():
                    if state.images.get(key) is pending:
                        if error is not None:
                            state.images.pop(key)
                            cached_failure = True
                        elif resolved is not None:
                            state.images[key] = resolved
        if error is not None:
            if self._attached_images.get(key) is pending:
                self._attached_images.pop(key, None)
                self._popped_image_keys.discard(key)
                self._refresh_attachments()
                self._set_status(str(error), timeout_ms=3200)
            elif cached_failure:
                self._set_status(f"其他会话的草稿图片未能添加：{error}", timeout_ms=4200)
            return
        if resolved is not None:
            transfer_thumb_cache(pending, resolved)
            if self._attached_images.get(key) is pending:
                self._attached_images[key] = resolved

    def _resolve_images_dict(self, images_dict: dict) -> dict | None:
        """Resolve any background-encoded images into plain ImageBlocks before sending."""
        resolved = {}
        failed_keys = []
        last_error = None
        for key, image in list(images_dict.items()):
            if isinstance(image, DeferredImageBlock):
                try:
                    plain = resolve_image_block(image)
                    transfer_thumb_cache(image, plain)
                    resolved[key] = plain
                    if images_dict.get(key) is image:
                        images_dict[key] = plain
                except (ValueError, TypeError, OSError) as exc:
                    failed_keys.append(key)
                    last_error = exc
            else:
                resolved[key] = image
        if failed_keys:
            for key in failed_keys:
                images_dict.pop(key, None)
                self._popped_image_keys.discard(key)
            if images_dict is self._attached_images:
                self._refresh_attachments()
            self._set_status(str(last_error), timeout_ms=3200)
            return None
        return resolved

    def _paste_image(self, image):
        if self._input_locked:
            return
        try:
            if len(self._attached_images) >= MAX_IMAGES:
                raise ValueError("最多添加 4 张图片")
            if isinstance(image, QPixmap):
                image = image.toImage()
            if not isinstance(image, QImage):
                raise ValueError("暂不支持损坏或无法识别的图片")
            snapshot, key = prepare_clipboard_image(image)
            if key not in self._attached_images:
                from codepulse.desktop.chat.desktop_session_cache import check_draft_budget
                check_draft_budget(self, image=True)
                name = f"截图-{len(self._attached_images)+1}.png"
                self._attached_images[key] = encode_image_async(
                    snapshot,
                    name,
                    dpr=self.devicePixelRatioF(),
                    on_done=self._make_image_done_callback(key),
                )
            self._refresh_attachments()
            self._set_status("截图已添加，点击缩略图可预览", timeout_ms=2800)
        except (ValueError, TypeError) as exc:
            self._set_status(str(exc), timeout_ms=3600)

    def _provider_window(self, index=None) -> int:
        providers = getattr(self, "providers", [])
        if not providers:
            from codepulse.llm.validator import DEFAULT_CONTEXT_WINDOW
            return DEFAULT_CONTEXT_WINDOW
        position = self.provider_index if index is None else index
        return desktop_panels.resolve_window_tokens(providers[min(max(position, 0), len(providers) - 1)])

    def _provider_changed(self, index):
        if not 0 <= index < len(self.providers):
            return
        if index != self.provider_index and not self.retry_notice.isHidden():
            row = self._last_actionable_failure_row()
            if row is not None and row.failure_card.provider_action:
                self._dismiss_retry_notice()
        self.provider_index = index
        self._persist_preferences(provider_index=index)
        self._remember_session_model()
        if self.busy:
            # 本轮已经取走自己的模型配置快照（见 `_launch_turn`），所以运行中换
            # 模型只对下一轮生效。弹层里的「推理等级」跟着新模型走是纯界面行为；
            # skill 执行器和上下文窗口这些运行时对象留到本轮结束再对齐。
            self._sync_reasoning_picker()
            self._provider_sync_pending = True
            self._set_status(f"已切换到 {model_display_name(self.providers[index])}，下一轮对话生效",
                             timeout_ms=3200)
            return
        self._sync_provider_runtime()

    def _remember_session_model(self):
        """把当前模型记到当前会话上：下次打开这个会话还用它。

        模型选择是**会话级**的（见 `_select_session_model`）；应用级偏好只负责
        "新会话默认用哪个"。这里只补写已经存在的档案，不新建会话、不触发快照，
        所以随便点两下模型不会在磁盘上留下空会话。
        """
        if not self.providers or not self.session_id:
            return
        provider = self.providers[min(max(self.provider_index, 0), len(self.providers) - 1)]
        view = getattr(self, "conversation_view", None)
        def _sync_view_metadata() -> None:
            if view is not None and view._view_conversation is self.conversation and view._view_metadata is not None:
                if view._view_metadata.model != provider.model or view._view_metadata.provider != provider.name:
                    from dataclasses import replace as _replace
                    view._view_metadata = _replace(
                        view._view_metadata, model=provider.model, provider=provider.name
                    )

        writer = getattr(getattr(self, "session_controller", None), "writer", None)
        if writer is not None:
            # 正在进行的会话已有 writer：直接改内存里的字段，只追加一条 metadata。
            if writer.model == provider.model and writer.provider == provider.name:
                _sync_view_metadata()
                return
            try:
                writer.model, writer.provider = provider.model, provider.name
                writer.save_metadata()
                _sync_view_metadata()
            except (OSError, ValueError):
                pass
            return
        record_session_model(self.project, self.session_id,
                             model=provider.model, provider=provider.name)
        _sync_view_metadata()
        if view is not None and view._view_conversation is self.conversation:
            from codepulse.desktop.chat.desktop_session_cache import archive_version
            try:
                view._view_archive_version = archive_version(self.project, self.session_id)
            except (OSError, ValueError):
                pass

    @property
    def _model_runtime(self):
        ctrl = getattr(self, "model_runtime", None)
        if ctrl is None:
            from codepulse.desktop.shell.desktop_model_runtime import ModelRuntimeController
            ctrl = ModelRuntimeController(self)
            self.model_runtime = ctrl
        return ctrl

    @property
    def _model_source_override(self):
        return self._model_runtime.source_override

    @_model_source_override.setter
    def _model_source_override(self, value):
        self._model_runtime.source_override = value

    @property
    def _model_config_cache(self):
        return self._model_runtime.config_cache

    @_model_config_cache.setter
    def _model_config_cache(self, value):
        self._model_runtime.config_cache = value

    def _select_session_model(self, metadata, *, refresh_ring: bool = True):
        return self._model_runtime.select_session_model(metadata, refresh_ring=refresh_ring)

    def _provider_activated(self, index):
        self._model_runtime.provider_activated(index)

    def _effective_provider_config(self, config):
        return self._model_runtime.effective_provider_config(config)

    def _sync_reasoning_picker(self, close_popup=True):
        self._model_runtime.sync_reasoning_picker(close_popup=close_popup)

    def _reasoning_changed(self, index):
        self._model_runtime.reasoning_changed(index)

    def _sync_provider_runtime(self, close_popup=True, *, refresh_ring: bool = True) -> None:
        self._model_runtime.sync_provider_runtime(close_popup=close_popup, refresh_ring=refresh_ring)

    def _persist_provider_changes(self, builder) -> Path | None:
        return self._model_runtime.persist_provider_changes(builder)

    def _capability_changed(self, index):
        if not self.busy:
            mode = self.capability_menu.itemData(index)
            if mode in CAPABILITY_PROMPTS:
                self.capability_mode = mode
                self._persist_preferences(capability_mode=mode)

    def _persist_preferences(self, **changes):
        self._model_runtime.persist_preferences(**changes)

    def _load_model_config_file(self, path):
        return self._model_runtime.load_model_config_file(path)

    def _model_config_path(self):
        return self._model_runtime.model_config_path()

    def _reload_model_config(self):
        self._model_runtime.reload_model_config()

    def _adopt_remembered_catalogue(self) -> bool:
        return self._model_runtime.adopt_remembered_catalogue()

    def _load_project_context(self, config=None):
        self._model_runtime.load_project_context(config=config)

    def _rebuild_provider_menu(self):
        self._model_runtime.rebuild_provider_menu()

    # ── 斜杠命令 ──────────────────────────────────────────────
    # ── 会话资源：运行时 / 记忆 / Hook / 检查点 ────────────────
    def _load_session_hooks(self): return self._runtime_setup._load_session_hooks()
    def _hooks_allow_command(self, name): return self._runtime_setup._hooks_allow_command(name)
    def _skills_allow_command(self, name): return self._runtime_setup._skills_allow_command(name)
    def _adopt_session(self, session_id, *, synced: bool = False): return self._runtime_setup._adopt_session(session_id, synced=synced)
    def _setup_skills(self): return self._runtime_setup._setup_skills()
    def _skill_fork_permission_engine(self): return self._runtime_setup._skill_fork_permission_engine()
    def _skill_system_prompt(self): return self._runtime_setup._skill_system_prompt()
    def register_extra_tools(self, registry): return self._runtime_setup.register_extra_tools(registry)
    def _setup_worktree(self): return self._runtime_setup._setup_worktree()
    @Slot(int, object, object)
    def _on_worktree_ready(self, generation, project, manager): return self._runtime_setup._on_worktree_ready(generation, project, manager)
    def effective_cwd(self) -> str: return self._runtime_setup.effective_cwd()
    def worktree_accessor(self): return self._runtime_setup.worktree_accessor()
    def _set_active_cwd(self, path): return self._runtime_setup._set_active_cwd(path)
    def _setup_subagents(self): return self._runtime_setup._setup_subagents()
    def team_tool_filter(self, name: str) -> bool: return self._runtime_setup.team_tool_filter(name)
    def _subagent_host(self): return self._runtime_setup._subagent_host()
    def _provider_for_model(self, model): return self._runtime_setup._provider_for_model(model)
    def _start_task_notifications(self): return self._runtime_setup._start_task_notifications()
    def _start_team_consumer(self): return self._runtime_setup._start_team_consumer()
    async def _consume_team_messages(self, manager, sink): return await self._runtime_setup._consume_team_messages(manager, sink)
    async def _shutdown_worker_loop(self): return await self._runtime_setup._shutdown_worker_loop()
    def _hook_payload(self, event: HookEvent, **extra) -> dict: return self._runtime_setup._hook_payload(event, **extra)
    def _has_hook_rules(self, event: HookEvent) -> bool: return self._runtime_setup._has_hook_rules(event)
    def _spawn_hook_chain(self, *steps: tuple[HookEvent, dict]) -> None: return self._runtime_setup._spawn_hook_chain(*steps)
    def _schedule_hook_chain(self, steps: tuple[tuple[HookEvent, dict], ...], binding) -> None: return self._runtime_setup._schedule_hook_chain(steps, binding)
    async def _drain_hook_chains(self, timeout: float = 1.5) -> None: return await self._runtime_setup._drain_hook_chains(timeout)
    async def _dispatch_hook(self, event: HookEvent, **extra) -> DispatchResult: return await self._runtime_setup._dispatch_hook(event, **extra)
    async def _dispatch_payload(self, event: HookEvent, payload: dict) -> DispatchResult: return await self._runtime_setup._dispatch_payload(event, payload)
    async def _end_session_hooks(self, timeout: float = 1.5) -> None: return await self._runtime_setup._end_session_hooks(timeout)
    async def _consume_task_done(self, manager, project, sink): return await self._runtime_setup._consume_task_done(manager, project, sink)
    @staticmethod
    def _task_notification(task): return RuntimeSetupController._task_notification(task)
    def _skill_summaries(self): return self._runtime_setup._skill_summaries()
    def _reload_skill_commands(self): return self._runtime_setup._reload_skill_commands()
    def _open_session_by_id(self, session_id):
        return self.conversation_view._open_session_by_id(session_id)

    def _command_extension(self, name, arguments):
        return self._command_handlers.handle_extension(name, arguments)

    def _memory_command(self, arguments):
        return self._command_handlers.memory_command(arguments)

    @staticmethod
    def _backup_text(history, backup_name) -> str:
        return DesktopCommandHandlers.backup_text(history, backup_name)

    def _undo_turn_changes(self):
        return self._command_handlers.undo_turn_changes()

    def _show_turn_diff(self, files, *, backups=None, title="本轮代码变更"):
        return self._command_handlers.show_turn_diff(files, backups=backups, title=title)

    def _rewind_command(self, arguments):
        return self._command_handlers.rewind_command(arguments)

    def _start_compact(self):
        return self._command_handlers.start_compact()

    def _mcp_command(self, arguments=""):
        return self._command_handlers.mcp_command(arguments)

    def _mcp_list_command(self):
        return self._command_handlers.mcp_list_command()

    @staticmethod
    def _split_mcp_definition(tokens):
        return split_mcp_definition(tokens)

    def _mcp_add_command(self, rest):
        return self._command_handlers.mcp_add_command(rest)

    def _verify_mcp_connection(self, config):
        return self._command_handlers.verify_mcp_connection(config)

    def _doctor_command(self, arguments=""):
        return self._command_handlers.doctor_command(arguments)

    def _mcp_remove_command(self, rest):
        return self._command_handlers.mcp_remove_command(rest)

    def _confirm(self, title, detail, accept_text="确认"):
        handlers = getattr(self, "_command_handlers", None)
        if handlers is None:
            from codepulse.desktop.chat.desktop_command_handlers import DesktopCommandHandlers

            handlers = DesktopCommandHandlers(self)
        return handlers.confirm(title, detail, accept_text)

    # ── 用量与压缩 ────────────────────────────────────────────
    def _usage_text(self):
        if not (self.total_input_tokens or self.total_output_tokens):
            return ""
        text = f"本次会话用量：输入 {self.total_input_tokens:,} · 输出 {self.total_output_tokens:,}"
        if self.cache_read_tokens or self.cache_write_tokens:
            text += f" · 缓存读 {self.cache_read_tokens:,} / 写 {self.cache_write_tokens:,}"
        return text

    def _enqueue_persist(self, fn, *args, **kwargs):
        if self._closing:
            return None
        # Tests stub `desktop_glass.threading.Thread` to suppress worker spawns;
        # run synchronously there while using a persistent FIFO worker in prod.
        if threading.Thread is not _DEFAULT_THREAD_CLASS:
            try:
                fn(*args, **kwargs)
            except Exception:
                logging.getLogger(__name__).debug("后台落盘失败", exc_info=True)
            return None
        persist_queue = getattr(self, "_persist_queue", None)
        if persist_queue is None:
            persist_queue = queue.SimpleQueue()
            self._persist_queue = persist_queue
        thread = getattr(self, "_persist_thread", None)
        if thread is None or not thread.is_alive():
            def _worker():
                while True:
                    item = persist_queue.get()
                    if item is None:
                        break
                    work_fn, work_args, work_kwargs, done_event = item
                    try:
                        work_fn(*work_args, **work_kwargs)
                    except Exception:
                        logging.getLogger(__name__).debug("后台落盘失败", exc_info=True)
                    finally:
                        if done_event is not None:
                            done_event.set()

            thread = _DEFAULT_THREAD_CLASS(target=_worker, name="codepulse-persist", daemon=True)
            self._persist_thread = thread
            thread.start()
        persist_queue.put((fn, args, kwargs, None))
        return None

    def _flush_persistence(self, *, timeout: float = 3.0, shutdown: bool = False):
        persist_queue = getattr(self, "_persist_queue", None)
        thread = getattr(self, "_persist_thread", None)
        if persist_queue is not None and thread is not None and thread.is_alive():
            if shutdown:
                persist_queue.put(None)
                thread.join(timeout=max(0.0, timeout))
                self._persist_thread = None
                self._persist_queue = None
            else:
                barrier = threading.Event()
                persist_queue.put((lambda: None, (), {}, barrier))
                barrier.wait(timeout=max(0.0, timeout))
        elif shutdown:
            self._persist_thread = None
            self._persist_queue = None

    def _refresh_speed_meter(self):
        meter = getattr(self, "speed_meter", None)
        if meter is not None:
            meter.refresh()

    def _refresh_usage(self):
        ring = self.context_ring
        if ring is not None:
            ring.refresh()
        self._refresh_speed_meter()
        # 回合进行中（busy=True）只先推迟用量落盘，避免每次流式 Usage 事件都在
        # GUI 线程做 `atomic_write` + `os.fsync`；回合结束、切会话与关窗前仍立即落盘。
        if not self.busy:
            self._persist_usage(async_write=True)
            self._set_status("")

    def _persist_usage(self, *, async_write: bool = False):
        """把服务端上报的累计用量与压缩次数记进会话，重开时卡片还是完整的。

        以前用量只活在窗口内存里：关掉再打开旧会话，卡片底部「缓存复用 / 非缓存
        输入」整块消失（上面的百分比是本地估算，照样显示），看起来像缺了一截。
        压缩次数的道理一样——「已压缩 N 次」得跟着会话走，否则重开就变回 0。

        调用点有三处：用量事件到达、一轮结束、窗口关闭前。只挂在事件上的话，
        第一轮的用量会永久丢掉——那一刻档案还没建，`save_usage` 手里没有
        writer，只能静默跳过；而后面未必再来一条事件。所以这里在缺 writer 时
        先把会话存一次（只有「本轮是第一次落盘」时才会真的去建，之后都是
        现成的 writer，不产生额外 IO）。
        """
        controller = getattr(self, "session_controller", None)
        if controller is None or controller.conversation is not self.conversation:
            return
        general = getattr(self, "_general_project", None)
        if (general is None or controller.project != general) and not controller.project.is_dir():
            return
        usage = (self.total_input_tokens, self.total_output_tokens,
                 self.cache_read_tokens, self.cache_write_tokens)
        compactions = max(0, int(getattr(self.conversation, "compactions", 0) or 0))
        last_input = getattr(self, "last_input_tokens", None)
        if not any(usage) and not compactions and last_input is None:
            return
        expected_conv = self.conversation

        def _write():
            if controller.conversation is not expected_conv:
                return
            if controller.writer is None and controller.session_id is not None:
                try:
                    controller.save()
                except Exception:
                    logging.getLogger(__name__).debug("会话落盘失败，累计用量随之跳过", exc_info=True)
                    return
            controller.save_stats(
                usage=usage if any(usage) else None,
                compactions=compactions if compactions else None,
                last_input=last_input,
            )

        if async_write:
            self._enqueue_persist(_write)
            return
        self._flush_persistence()
        _write()

    def _show_compact(self, compact):
        phase = getattr(compact, "phase", "")
        trigger = "手动" if getattr(compact, "reason", "") == "manual" else "自动"
        panel = self.transcript.activity() if self.transcript is not None else None
        timeline = panel.timeline if panel is not None and panel.running else None
        if phase == "before":
            self._stage_status("正在压缩上下文")
            self._set_status("正在压缩上下文，可随时停止…", timeout_ms=3600)
            if timeline is None:
                self._notice(f"{trigger}压缩上下文：当前约 {compact.before:,} tokens，正在生成摘要…")
        elif phase == "after":
            self._stage_status("等待模型响应")
            self._refresh_usage()
            history = getattr(self, "file_history", None)
            if history is not None and hasattr(history, "mark_compacted"):
                history.mark_compacted()
            # 卡片正开着就当场重画：压缩刚发生，标题右侧的次数和上面的用量都变了，
            # 等用户重新悬停才更新会让人以为没压成功。
            ring = self.context_ring
            if getattr(ring, "popup", None) is not None and ring.popup.isVisible():
                ring.show_popup()
            summary = f"{trigger}压缩完成：{compact.before:,} → {compact.after:,} tokens"
            if timeline is not None:
                timeline.add_compaction(trigger, summary)
                panel.set_phase("等待模型响应")
            else:
                self._notice(summary)
            self._set_status(summary, timeout_ms=4200)
        elif phase == "failed":
            self._stage_status("正在检查上下文预算")
            self._notice(f"{trigger}压缩失败：{getattr(compact, 'error', '')}", True)

    @staticmethod
    def _text_font(size=16):
        return text_font(size)

    def _start_message(self, role, text="", heading=None, **metadata):
        return self.transcript.start_message(role, text, heading, **metadata)

    def _append(self, text, tag="assistant"):
        self.transcript.append_text(text, tag)

    def _edit_view_from_top(self): return self._edit_rewind._edit_view_from_top()
    def _edit_message(self, message): return self._edit_rewind._edit_message(message)
    def _probe_checkpoint(self, history, index): return self._edit_rewind._probe_checkpoint(history, index)
    def _recall_message(self, message): return self._edit_rewind._recall_message(message)
    def _execute_confirmed_recall(self, message, index, target_content, snap_idx, restore): return self._edit_rewind._execute_confirmed_recall(message, index, target_content, snap_idx, restore)
    def _finish_confirmed_recall(self, index, target_content, snap_idx, restore): return self._edit_rewind._finish_confirmed_recall(index, target_content, snap_idx, restore)
    @Slot(object)
    def _edit_probe_finished(self, payload): return self._edit_rewind._edit_probe_finished(payload)
    def _rewind_to_checkpoint(self, snap_idx, target_content, target_images, target_files=None):
        return self._edit_rewind._rewind_to_checkpoint(snap_idx, target_content, target_images, target_files)
    def _recall_rewind(self, snap_idx, restore_files): return self._edit_rewind._recall_rewind(snap_idx, restore_files)
    def _recall_truncate(self, index): return self._edit_rewind._recall_truncate(index)
    def _finish_rewind(self, messages, changes): return self._edit_rewind._finish_rewind(messages, changes)
    def _enter_message_edit(self, message, target_content, target_images, target_files=None):
        return self._edit_rewind._enter_message_edit(message, target_content, target_images, target_files)
    def _cancel_message_edit(self, restore=True): return self._edit_rewind._cancel_message_edit(restore)
    # ── 忙时引导与排队（委托 DesktopPendingQueue）────────────

    def _dispatch_busy_prompt(self, prompt):
        return self._pending_queue.dispatch_busy_prompt(prompt)

    def _sync_pending_messages(self):
        return self._pending_queue.sync_pending_messages()

    def _sync_pending_transcript_rows(self):
        return self._pending_queue.sync_pending_transcript_rows()

    def _remove_pending_row(self, message):
        return self._pending_queue.remove_pending_row(message)

    def _guide_pending_message(self, message):
        return self._pending_queue.guide_pending_message(message)

    def _cut_for_steering(self, message):
        return self._pending_queue.cut_for_steering(message)

    def _withdraw_pending_message(self, message):
        return self._pending_queue.withdraw_pending_message(message)

    def _remove_pending_message(self, message):
        return self._pending_queue.withdraw_pending_message(message)

    def _edit_pending_message(self, message):
        return self._pending_queue.edit_pending_message(message)

    def _drop_pending_guidance(self, kind=None):
        return self._pending_queue.drop_pending_guidance(kind)

    def _pop_pending_guidance(self, kind, steering_id=""):
        return self._pending_queue.pop_pending_guidance(kind, steering_id)

    def _take_pending_steering(self, steering_id=""):
        return self._pending_queue.take_pending_steering(steering_id)

    def _send_pending_message(self, message):
        return self._pending_queue.send_pending_message(message)

    def _flush_queued_prompts(self):
        return self._pending_queue.flush_queued_prompts()

    def _continue_pending_guidance(self):
        return self._pending_queue.continue_pending_guidance()

    # ── 团队窗口与队员消息（ch15）──────────────────────────────
    def _drain(self):
        return self.conversation_view._drain()

    def _iter_recent_sessions(self):
        return self.conversation_view._iter_recent_sessions()

    def _refresh_sessions(self):
        return self.conversation_view._refresh_sessions()

    def _session_project(self, item) -> Path:
        return self.conversation_view._session_project(item)

    def _show_session_menu(self, position):
        return self.conversation_view._show_session_menu(position)

    def _ask_session_title(self, current):
        return self.conversation_view._ask_session_title(current)

    def _rename_session(self, item):
        return self.conversation_view._rename_session(item)

    def _export_session(self, item):
        return self.conversation_view._export_session(item)

    def _delete_session(self, item):
        return self.conversation_view._delete_session(item)

    def _open_selected_session(self, item):
        return self.conversation_view._open_selected_session(item)

    def _queue_selected_session(self, item):
        return self.conversation_view.queue_selected_session(item)

    def _render_conversation(self):
        return self.conversation_view._render_conversation()

    def _restore_sidebar_state(self): return self._project_switch._restore_sidebar_state()
    def _sync_sidebar_toggle(self): return self._project_switch._sync_sidebar_toggle()
    def _toggle_sidebar(self): return self._project_switch._toggle_sidebar()
    def _set_sidebar_visible(self, opening): return self._project_switch._set_sidebar_visible(opening)
    def _toggle_recent_section(self, expanded): return self._project_switch._toggle_recent_section(expanded)
    def _toggle_spaces_section(self, expanded): return self._project_switch._toggle_spaces_section(expanded)
    def _show_chat(self): return self._project_switch._show_chat()
    def _toggle_file_workspace(self): return self._project_switch._toggle_file_workspace()

    def _sync_stop_shortcut_enabled(self):
        from shiboken6 import isValid
        shortcut = getattr(self, "shortcut_stop_gen", None)
        if shortcut is None or not isValid(shortcut):
            return
        seq_text = shortcut.key().toString().strip().casefold()
        if seq_text in {"esc", "escape"}:
            # 裸 Esc 仅在生成进行中生效，避免空闲时拦截浮层卡片、补全菜单与终端的 Esc。
            shortcut.setEnabled(bool(self._busy))
        else:
            shortcut.setEnabled(bool(seq_text))

    def _handle_stop_shortcut(self):
        if getattr(self, "busy", False):
            self.stop()
            return
        ws = getattr(self, "file_workspace", None)
        if ws is not None and ws.isVisible() and hasattr(ws, "_escape"):
            ws._escape()
    def _close_settings_page(self): return self._project_switch._close_settings_page()
    def change_project(self): return self._project_switch.change_project()
    def open_create_project_dialog(self, *, prepare_new_session: bool = False): return self._project_switch.open_create_project_dialog(prepare_new_session=prepare_new_session)
    def _sync_workspace_picker(self): return self._project_switch._sync_workspace_picker()
    def _workspace_entries(self): return self._project_switch._workspace_entries()
    def _choose_workspace(self): return self._project_switch._choose_workspace()
    def _clear_workspace(self): return self._project_switch._clear_workspace()
    def _prepare_new_workspace_session(self): return self._project_switch._prepare_new_workspace_session()
    def _select_workspace(self, project): return self._project_switch._select_workspace(project)
    def _add_workspace(self): return self._project_switch._add_workspace()
    def _reconcile_projects(self, *, refresh_ui: bool = False): return self._project_switch.reconcile_projects(refresh_ui=refresh_ui)
    def _reconcile_projects_on_activate(self): return self._project_switch.reconcile_projects_on_activate()
    def _refresh_projects(self): return self._project_switch._refresh_projects()
    @staticmethod
    def _project_session_key(project): return ProjectSwitchController._project_session_key(project)
    BLANK_SESSION_TITLES = frozenset({"新任务", "新会话", "未命名会话"})
    def _discard_blank_session(self): return self._project_switch._discard_blank_session()
    def _remember_project_view(self, *, save=False, sync: bool = True): return self._project_switch._remember_project_view(save=save, sync=sync)
    def _restore_project_view(self): return self._project_switch._restore_project_view()
    def _finish_project_restore(self): return self._project_switch._finish_project_restore()
    def _forget_restored_session(self, _error=None): return self._project_switch._forget_restored_session(_error)
    def warm_chat_surface(self): return self._project_switch.warm_chat_surface()
    def _prepare_for_session_switch(self): return self._project_switch._prepare_for_session_switch()
    def _set_project(self, project: Path, *, opened: bool, silent: bool = False, reveal_in_sidebar: bool = False, for_session: bool = False, restore_view: bool = True): return self._project_switch._set_project(project, opened=opened, silent=silent, reveal_in_sidebar=reveal_in_sidebar, for_session=for_session, restore_view=restore_view)
    def clear_project_selection(self, *, silent=False, reveal_in_sidebar=False, restore_view=True): return self._project_switch.clear_project_selection(silent=silent, reveal_in_sidebar=reveal_in_sidebar, restore_view=restore_view)

def configure_desktop_gc(min_thresholds=(2000, 15, 30)):
    """Raise generational GC thresholds to prevent 100ms+ gen2 pauses in long sessions."""
    from codepulse.desktop.desktop_glass_startup import configure_desktop_gc as _configure_gc

    return _configure_gc(min_thresholds)


def freeze_startup_gc():
    """Collect startup temporaries once and freeze long-lived startup objects out of Gen2 scans."""
    from codepulse.desktop.desktop_glass_startup import freeze_startup_gc as _freeze_gc

    _freeze_gc()


def _show_startup_config_error(exc: Exception) -> None:
    """在配置损坏或不可读时展示阻塞式错误说明对话框。"""
    from codepulse.desktop.desktop_glass_startup import show_startup_config_error

    show_startup_config_error(exc)


def _schedule_post_startup_warmup(window: SilverDesktopApp, splash, app_settings, *, animated_startup: bool) -> None:
    """安排启动完成后的后台模型预热、按需终端/WebEngine 预热与外观遥测记录。"""
    from codepulse.desktop.desktop_glass_startup import schedule_post_startup_warmup

    schedule_post_startup_warmup(
        window,
        splash,
        app_settings,
        animated_startup=animated_startup,
        source_file=str(Path(__file__).resolve()),
    )


def main(*, startup_splash=None):
    """跑起桌面窗口。单实例守卫在 ``desktop_launch.main()`` 里。"""
    from codepulse.desktop.desktop_glass_startup import launch_desktop_app

    launch_desktop_app(
        SilverDesktopApp,
        startup_splash=startup_splash,
        source_file=str(Path(__file__).resolve()),
    )
