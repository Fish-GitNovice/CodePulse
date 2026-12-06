"""Native Agent workbench with task, library and preference destinations."""
from __future__ import annotations

from codepulse.desktop import PROJECT_ROOT, desktop_events as events

import asyncio
import gc
import hashlib
import json
import logging
import os as _os
import queue
import re
import sys
import threading
import time
from collections import deque
from dataclasses import replace
from pathlib import Path

_DEFAULT_THREAD_CLASS = threading.Thread

from PySide6.QtCore import QEvent, QPoint, QRectF, QSettings, QSignalBlocker, QSize, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QImage, QImageReader, QKeySequence, QPainter, QPainterPath, QPalette, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QFrame,
    QHBoxLayout, QLabel, QListWidget, QPushButton, QScrollArea, QSizePolicy, QStackedWidget, QVBoxLayout, QWidget,
)

from codepulse.desktop.shell import desktop_panels
from codepulse import model_scope
from codepulse.runtime_policy import MAX_AGENT_ITERATIONS as MAX_ITERATIONS
from codepulse.desktop.chat.desktop_attachments import (
    IMAGE_SUFFIXES,
    MAX_IMAGES,
    DeferredImageBlock,
    FileAttachmentCard,
    ImageAttachmentThumb,
    ImageEncodeRelay,
    encode_image_async,
    extract_attached_file_paths,
    image_thumb_pixmap,
    prepare_clipboard_image,
    preview_image,
    read_image_async,
    resolve_image_block,
    transfer_thumb_cache,
)
from codepulse.documents.document_text import DOCUMENT_SUFFIXES
from codepulse import history as prompt_history
from codepulse.desktop.chat.desktop_chat import ChatLineEdit, ChatPlainTextEdit, ChatTextBrowser, ChatTranscript, MessageNavigator, NAV_RAIL_EDGE_GAP, TranscriptStage, editors_with_selection
from codepulse.desktop.chat.desktop_commands import (
    DesktopCommandUI,
    completion_candidates,
    configured_mcp_servers as configured_mcp_servers,
    new_desktop_registry,
    run_command,
)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.settings.desktop_appearance import AppearanceCoordinator, merge_appearance
from codepulse.desktop.theme import desktop_scaling
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme import desktop_ui as ui
from codepulse.desktop.theme.desktop_typography import FONT_FAMILY, load_user_fonts, set_ui_height, text_font, ui_px
from codepulse.desktop.theme import desktop_wallpaper_host as wallpaper_host
from codepulse.desktop.theme.desktop_wallpaper import compose_background
from codepulse.desktop.theme.desktop_wallpaper_host import BACKGROUND_FADE_MS as BACKGROUND_FADE_MS
from codepulse.desktop.shell.desktop_shell_frames import (
    MainPanelFrame,
    MainPanelShell,
    SessionTitle,
    _QueueWake,
)
from codepulse.desktop.shell.desktop_window_shape import (
    MAIN_PANEL_MARGIN,
    MAIN_PANEL_RADIUS,
    WINDOW_RADIUS,
    snap_frame,
)
from codepulse.desktop.theme.desktop_tooltip import configure_tooltips
from codepulse.desktop.theme.desktop_popup import PopupToggle, popup_open
from codepulse.desktop.chat.desktop_permissions import (PERMISSION_CHOICES, PERMISSION_SHORT_TITLES, PermissionSelector,
                                  desktop_permission_mode, legacy_permission_notice)
from codepulse.desktop.shell.desktop_navigation import SidebarNavigation
from codepulse.desktop.shell.desktop_reference import ReferenceChrome
from codepulse.desktop.workspace.desktop_workspace import FileWorkspace, WorkspaceSplitter
from codepulse.hook import DispatchResult, Event as HookEvent
from codepulse.memory.instructions import load_instructions
from codepulse.memory.manager import MemoryManager
from codepulse.config import ConfigError, load as load, save_providers as save_providers
from codepulse.conversation import Conversation
from codepulse.desktop.shell.desktop_loop import TurnRunner
from codepulse.desktop.chat.desktop_model_selection import model_index, model_key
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
    EditNoticeBar,
    GlassAddPopup as GlassAddPopup,
    GlassChoicePopup as GlassChoicePopup,
    GlassDialog,
    GlassSelector,
    GlassSessionPopup,
    LiquidButton,
    LiquidPanel,
    OutlineLabel,
    PromptEdit,
    SessionList,
    STYLE,
    TopBar,
    _diff_counts as _diff_counts,
    acrylic_tint as acrylic_tint,
    apply_acrylic,
    belongs_to,
    button,
    clip_native_glass,
    flat_button,
    label,
    permission_icon as permission_icon,
    visible_dialog_area as visible_dialog_area,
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
CHAT_FONT = FONT_FAMILY

# 能力模式三档：控制各类任务的处理深度与篇幅。
# data 值作为持久化键；description 是下拉展开时每档的说明；prompt 是注入系统提示词、
# 作用于问答、创作、研究、文件处理与开发任务的行为约束。
CAPABILITY_MODES = (
    ("快速", "fast", "简短直接", "力求精炼：直接交付任务所需的答案或成果，减少无关展开；保留必要的事实核验、权限检查与结果验证。"),
    ("均匀", "balanced", "默认档位", "默认档位：完成用户目标，给出必要依据、成果与验证说明，篇幅适中。"),
    ("极致", "thorough", "深入细致", "深入处理：充分检查材料、证据、替代方案和关键边界，完整交付并验证成果；根据任务选择解释深度，不添加无关内容。"),
)
# data → 提示词，供 TurnRunner 注入生成流程时快速查找。
CAPABILITY_PROMPTS = {mode: prompt for _title, mode, _desc, prompt in CAPABILITY_MODES}
CAPABILITY_TITLES = {mode: title for title, mode, _desc, _prompt in CAPABILITY_MODES}
CAPABILITY_DEFAULT = "balanced"

# 能力模式 → 顶栏状态线的脉动周期（毫秒）。一档一个节奏，让"快/均匀/极致"
# 在视觉上也能被感觉到：快速档心跳更急促（周期短），极致档更沉稳（周期长）。
# 键与 CAPABILITY_PROMPTS 一致；查不到时用 CAPABILITY_DEFAULT 的档位。
CAPABILITY_PULSE_MS = {
    "fast": 1500,
    "balanced": 2600,
    "thorough": 4000,
}
CAPABILITY_PULSE_FALLBACK = CAPABILITY_PULSE_MS[CAPABILITY_DEFAULT]

# 队员邮箱的轮询间隔，与终端版一致。
TEAM_POLL_SECONDS = 0.5
# 停止队员是一次取消操作，不该让界面等太久。
TEAM_STOP_TIMEOUT = 15.0
# Share a centered reading lane, with breathing room in windowed layouts.
# 普通对话在宽屏封顶 900；缩窗时按聊天区比例收窄，保持参考截图中的留白。
COMPOSER_WIDTH = 900
# 普通对话按参考截图占聊天区约 78%，缩窗时仍保留两侧留白。
COMPOSER_CHAT_WIDTH_RATIO = .78
# 空会话（欢迎页）的输入卡封顶保持旧观感：用户 2026-11-01 反馈 900 在没有
# 对话时"也很大"，要求空会话保持原来的样子。分状态封顶：对话中 900，
# 空会话 780（今天上午之前的长期值）。所有档位都**始终居中**。
COMPOSER_EMPTY_WIDTH = 780
# 右侧面板**展开**时的封顶。同一支参考录屏（2026-11-01，屏幕 DPR=1.5）里，
# 面板收起时聊天列 2198 物理、卡片 1356 物理（两侧留白 422/420）；面板展开后
# 同一条列收到 1662 / 1366 物理，卡片始终 1174 物理（≈783 逻辑），留白仍是
# 245/97 这种**左右相等**的形状。也就是"面板一开，卡片比正文窄一档、但依旧
# 在可见车道里居中"。只居中不降档的话，宽窗口下面板展开后卡片宽度纹丝不动，
# 与录屏里"看得见地收窄一截"不符。
COMPOSER_PANEL_WIDTH = 780
# 右侧工作区展开时，输入卡与车道边缘的固定间距。挤压时的行为是"先吃留白、后收宽度"：车道变窄
# 时卡片宽度不变，两侧留白同步收缩，收到这个值以后才开始收卡片宽度。
# 录屏里挤压到极限时左留白 38 物理像素（÷1.5 ≈ 25 逻辑像素），与左面板保持
# 的就是这段距离；卡片随后一直贴着这条线上继续变窄。
COMPOSER_COMPACT_SIDE_MARGIN = 25


def composer_gutter(scrollbar_width, *, scroll_gap=0):
    """输入卡与可见车道左右边缘的留白。

    欢迎页保留 25px 的紧凑留白。对话中输入卡与正文共用边界，因此还要为
    消息列与滚动条之间的净空让位；宽滚动条下也不能把正文挤进滚动槽。
    """
    return max(COMPOSER_COMPACT_SIDE_MARGIN, scrollbar_width + scroll_gap)
# 空会话的输入卡不再贴底：卡面中心放在舞台高度的这个比例处，
# 与参考界面里"问候语 + 输入框"位于窗口中部的构图一致。
EMPTY_COMPOSER_CENTER_RATIO = .55


# 「最近」列表是跨项目的：条目的 UserRole 仍放 session_id（老测试与别的消费方都
# 认它），项目路径放在这个扩展 role 上，点击/重命名/删除时才知道去哪个项目找文件。
# 独立壳层控件与会话标题（`MainPanelShell`、`MainPanelFrame`、`SessionTitle` 等）
# 已下沉至 `codepulse.desktop.shell.desktop_shell_frames` 并在本模块保持导入兼容。


class SilverDesktopApp(SessionHost, TurnRunner, QWidget):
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
    _automation_active = False
    _plugins_active = False
    _app_filter_holds = 0
    _app_filter_installed = False
    _shape_sync_pending = False
    _compose_commit_depth = 0
    _live_drag_compose_width = None
    _turn_attachment_context = ""
    _settings_dialog = None
    _settings_builder = None
    _automation_page = None
    _plugins_page = None
    _browser_login = None
    _login_switch_timer = None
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
    user_config_path = None
    config_trust_path = None
    mcp_trust_path = None
    context_ring = None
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
    register_extra_tools = None
    enabled_tools = None
    permission_mode = None
    plan_mode = False
    capability_mode = None
    active_cwd = ""
    team_tool_filter = None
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
        # 走 `userdirs` 而不是写死 `~/.codepulse/chats`：账号登录之后用户态全部
        # 搬到 `users/<id>/` 下，写死的路径会让所有账号共用同一个「通用对话」目录。
        from codepulse import userdirs
        return userdirs.path("chats")

    @property
    def selected_project(self):
        return None if self.project == self._general_project else self.project

    def turn_host_options(self):
        """Return typed host runtime options for a turn without getattr probing."""
        from codepulse.desktop.shell.desktop_loop import _TurnHostOptions

        backend = self.project_backend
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

    def __init__(self, project: Path, *, start_on_home: bool = True, account_store=None,
                 progress=None):
        super().__init__()
        # 启动画面要的是"真实进度"：构造期每过一个阶段就报一次（见 _startup_stage）。
        # 没有启动画面（测试、TUI 入口）时是空操作。
        self._startup_progress = progress
        self._startup_stage(0.31, "正在读取设置…")
        # 账号表由 `desktop_launch.main()` 注入；测试和旧入口不传时界面按「未登录」
        # 呈现，其余功能照旧（这一层不能成为构造窗口的硬依赖）。
        self._account_store = account_store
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
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.cache_read_tokens = 0
        self.cache_write_tokens = 0
        self.last_input_tokens: int | None = None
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
        self.permission_mode = "default"
        self.capability_mode = CAPABILITY_DEFAULT
        self.conversation = Conversation()
        self.session_id = None
        # 真实状态存在 _busy；对外仍是 self.busy（property 会在赋值时
        # 把状态同步到底部状态线）。
        self._busy = False
        self._cancel_requested = threading.Event()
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
        self.teams_dialog = None
        self._input_locked = False
        self._setup_skills()
        self._startup_stage(0.55, "正在加载技能…")
        # Worktree 必须在子 Agent 之前：AgentTool 要拿到 worktree 管理器才能支持
        # isolation=worktree 的队员；团队又要拿到 AgentTool 才能起队员。
        self._setup_worktree()
        self._startup_stage(0.62, "正在探测工作树…")
        self._setup_subagents()
        self._startup_stage(0.67, "正在装载子代理…")
        # 连续两条授权请求会有两个对话框同时挂着：用集合追踪，stop() 时全部拒绝，
        # 否则被覆盖引用的旧对话框不再受关闭/停止逻辑管辖。
        self._permission_dialogs: set = set()
        self.showing_chat = False
        self._viewers = []
        self._started = time.monotonic()
        self._turn_started = self._started
        self._turn_stage = ""
        # 本轮已经切过段的补充（steering_id）：事件重放时不再切第二次。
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
        self.status_toast = ui.StatusToast(self)
        # 启动即可输入：焦点落在输入框，而不是侧栏的「新任务」按钮。
        QTimer.singleShot(0, self.input, self.input.setFocus)
        self.reference_chrome = ReferenceChrome(self)
        self.sidebar_navigation = SidebarNavigation(self, refresh_entries=False)
        self._startup_stage(0.88, "正在整理侧栏…")
        if self._account_store is not None:
            from codepulse.desktop.settings.desktop_login import AccountSessionEvents
            self._account_session_events = AccountSessionEvents(self._account_store.auth, self)
            self._account_session_events.changed.connect(self._on_account_session_changed)
            self._account_session_events.expired.connect(self._on_account_session_expired)
            self._account_session_events.external_login.connect(self._finish_browser_login)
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
        # No ambient window repaint timer: task progress starts it when needed.
        self._light_timer = QTimer(self)
        self._light_timer.timeout.connect(self._refresh_light)
        QShortcut(QKeySequence("Ctrl+,"), self, activated=self.open_settings)
        self._app_filter_holds = 0
        self._app_filter_installed = True
        QApplication.instance().installEventFilter(self)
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

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        shell = QHBoxLayout()
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        outer.addLayout(shell, 1)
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
        self._apply_pulse_speed()
        top = QHBoxLayout(self.topbar)
        top.setContentsMargins(16, 0, 8, 0)
        top.setSpacing(10)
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
            item.setFixedSize(46, WINDOW_BAR_HEIGHT)
            item.setToolTip(description)
            item.setAccessibleName(description)
            controls.addWidget(item)
        top.addWidget(self.window_controls)
        # 侧栏空间树（`project_tree_scroll` / `project_tree_layout`）建在
        # desktop_aether.build_navigation 里；这里只留标签与数据容器。
        # 「空间 (N)」的计数直接写进这个标题（N 是空间数量），原来右侧那枚
        # 报会话数的 `sessions_heading` 胶囊已删除。
        # 「空间 (N)」标题是一枚可点按的折叠开关（箭头随状态旋转）：收起整棵
        # 空间树，状态记进设置。实际文本由 `SidebarNavigation._rebuild_projects` 写入。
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
        self.chat_title = SessionTitle("新会话")
        self.chat_title.setObjectName("crumbTitle")
        self.chat_title.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.chat_title.setMinimumWidth(0)
        self.chat_title.setMaximumWidth(380)
        self.chat_title.hide()
        heading.addWidget(self.chat_title)
        heading.addStretch(1)
        top.insertWidget(1, self.conversation_header, 1)
        self.destination_title = label("", "crumbTitle")
        self.destination_title.hide()
        # 拉伸给 1：定时任务/设置页藏掉会话头部后，由它把月亮和面板开关推到右侧。
        top.insertWidget(2, self.destination_title, 1)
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
        # 它刻意不放进 `compose_layout`：隐藏时输入卡不应上下跳，位置由
        # `_layout_stage` 贴着问候语上沿算。
        from codepulse.desktop.shell.desktop_aether import WorkspacePicker
        self.workspace_picker = WorkspacePicker(self.stage)
        self.workspace_picker.clicked.connect(self._choose_workspace)
        self.workspace_picker.cleared.connect(self._clear_workspace)
        self._sync_workspace_picker()
        self.attachment_strip = QWidget(self.compose_group)
        self.attachment_layout = QHBoxLayout(self.attachment_strip)
        self.attachment_layout.setContentsMargins(0, 0, 0, 0)
        self.attachment_layout.setSpacing(7)
        # 这里原来有个「当前工作文件夹」胶囊（`▱ 项目名 ×`），选中项目后出现在输入框里。
        # 输入框是"会被发给 agent 的内容"，而这个胶囊回显的是**系统已知**的信息，
        # 语义上像一份会被一起发出去的附件——用户报过这个问题。
        # 项目本来就已经显示在侧栏「项目」区和顶栏 crumb 上；换 / 取消项目在侧栏也有
        # 入口（「＋ 打开项目文件夹」、项目菜单里的「取消项目选择」）。**别再自动加回来。**
        self.file_chip_buttons = []
        self._popped_image_keys = set()   # 已播过生长动画的图片附件：重建芯片时不重播
        self.attachment_layout.addStretch()
        self.composer = LiquidPanel(radius=24, strength=.8)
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
        compose = QVBoxLayout(self.composer)
        compose.setContentsMargins(18, 14, 16, 11)
        compose.setSpacing(8)
        compose.addWidget(self.attachment_strip)
        self.attachment_strip.hide()
        self.input = PromptEdit()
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
        toolbar = QHBoxLayout()
        toolbar.setSpacing(5)
        self.toolbar = toolbar
        self.add_button = button("+", self._show_add_menu, "addAttachment", 34)
        from codepulse.desktop.chat.desktop_composer_menus import ComposerMenuController
        self.composer_menus = ComposerMenuController(self)
        self.add_button.popup_toggle = PopupToggle.attach(
            self.add_button, lambda: popup_open(self._add_menu), self._dismiss_add_menu)
        self.add_button.setFixedHeight(34)
        self.add_button.setToolTip("添加")
        self.add_button.setAccessibleName("添加")
        toolbar.addWidget(self.add_button)
        self.permission_menu = PermissionSelector()
        self.permission_menu.setProperty("composerFlat", True)
        self.permission_menu.setFont(typography.control_font(15))
        self.permission_menu.currentIndexChanged.connect(self._permission_changed)
        toolbar.addWidget(self.permission_menu)
        self.plan_badge = label("计划模式", "badge")
        toolbar.addWidget(self.plan_badge)
        self.plan_badge.hide()
        toolbar.addStretch()
        self.context_ring = desktop_panels.ContextRing(self)
        self.context_ring.setProperty("composerCompact", True)
        # 空会话（欢迎页）没有上下文可报，圆环整枚收起；第一句发出去后由
        # `_set_chat_mode` 重新挂回来（见 `_sync_context_ring`）。
        self.context_ring.hide()
        toolbar.addWidget(self.context_ring, alignment=Qt.AlignmentFlag.AlignVCenter)
        from codepulse.desktop.chat.desktop_model_picker import ModelReasoningSelector
        self.provider_menu = ModelReasoningSelector()
        self.provider_menu.setProperty("composerFlat", True)
        self.provider_menu.setFont(typography.control_font(15))
        for provider in self.providers:
            # 只显示模型名：provider 名（如 liwang）属于配置层标识，不该出现在选择模型里。
            self.provider_menu.add_provider(provider)
        self.provider_menu.currentIndexChanged.connect(self._provider_changed)
        self.provider_menu.activated.connect(self._provider_activated)
        toolbar.addWidget(self.provider_menu)
        # 圆心要跟模型名「中心对中心」，而不是跟行盒居中。
        self.context_ring.align_with(self.provider_menu)
        self.capability_menu = GlassSelector("能力模式")
        # Legacy verbosity commands/settings retain their data contract; only
        # model + real reasoning effort are exposed by the composer picker.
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
        self.provider_menu.bind_reasoning(self.reasoning_menu)
        self._sync_reasoning_picker()
        toolbar.addSpacing(6)
        self.stop_button = button("停止", self.stop, "stop", 34)
        self.stop_button.setFixedHeight(34)
        self.stop_button.setAccessibleName("停止回复")
        self.stop_button.setToolTip("停止回复")
        self.stop_button.hide()
        self.send_button = button("↑", self.send, "send", 34)
        self.send_button.setFixedHeight(34)
        self.send_button.setToolTip("发送 · Enter")
        self.send_button.setEnabled(False)
        self.send_controls = QStackedWidget()
        self.send_controls.setFrameShape(QFrame.Shape.NoFrame)
        self.send_controls.setFixedSize(34, 34)
        self.send_controls.addWidget(self.send_button)
        self.send_controls.addWidget(self.stop_button)
        toolbar.addWidget(self.send_controls)
        compose.addLayout(toolbar)
        self.status = label("", "muted")
        self.status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        theme.style_widget(self.status, "font-size:12px; color: @muted;")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        # A compact, stable notification lane leaves about half the previous
        # bottom gap (18px instead of 24px plus the outer 8px margin).
        # Notifications can change without shifting the composer or its controls.
        self.status.setParent(self.compose_group)
        self.status.hide()
        self._status_timer = QTimer(self)
        self._status_timer.setSingleShot(True)
        self._status_timer.timeout.connect(lambda: self._set_status(""))

        # Register theme-aware styles for the composer and its children.
        self._style_composer_surface()
        self._startup_stage(0.79, "正在搭建工作区…")
        self.file_workspace = FileWorkspace(self)
        self.workspace_splitter.addWidget(self.file_workspace)
        self.workspace_splitter.setStretchFactor(0, 1)
        self.workspace_splitter.setStretchFactor(1, 0)
        self.file_workspace.sync_visibility()
        self.rail_files = self.file_workspace.toggle_button
        self.rail_files.setChecked(self.file_workspace.toggle_button.isChecked())
        self.file_workspace.toggle_button.toggled.connect(self.rail_files.setChecked)

    def showEvent(self, event):
        super().showEvent(event)
        # 不申请亚克力模糊：它是整块矩形铺的，不认逐像素 alpha，会把圆角外侧
        # 那一小块透明区糊成桌面残影（四个角各脏一块）。纸面本来就不透明，
        # 模糊没有露头的地方，只剩副作用。
        self.acrylic_enabled = apply_acrylic(self, blur=False)
        from codepulse.desktop.shell.desktop_launch import apply_windows_window_icon
        apply_windows_window_icon(self)
        self._sync_window_shape()
        self._refresh_topbar_icons()
        self._layout_stage()
        # 从最小化/隐藏恢复：运行中的任务继续刷新用时与阶段。
        self._keep_animating()

    def event(self, event):
        kind = event.type()
        if kind == QEvent.Type.WindowActivate:
            self._sync_appearance()
        handled = super().event(event)
        if kind == QEvent.Type.WinIdChange:
            from codepulse.desktop.shell.desktop_launch import apply_windows_window_icon
            apply_windows_window_icon(self)
        elif kind == QEvent.Type.DevicePixelRatioChange:
            self._sync_window_shape()
            self.update()
        elif kind in {QEvent.Type.Move, QEvent.Type.Resize} \
                and (self._add_menu is not None or self._add_panel is not None):
            # 浮层是独立顶层窗口，不会跟着宿主走：挪窗口/拉大小之后要重挂。
            self._reposition_open_popups()
        return handled

    def suspend_app_filter(self) -> None:
        """同步批量构造历史行期间暂摘窗口的应用级事件过滤器，避免空转跨越。"""
        self._app_filter_holds += 1
        if self._app_filter_holds == 1 and self._app_filter_installed:
            app = QApplication.instance()
            if app is not None:
                app.removeEventFilter(self)
            self._app_filter_installed = False

    def resume_app_filter(self) -> None:
        """与 `suspend_app_filter` 配对：最外层恢复后重新挂回过滤器。"""
        self._app_filter_holds = max(0, self._app_filter_holds - 1)
        if self._app_filter_holds == 0 and not self._app_filter_installed:
            app = QApplication.instance()
            if app is not None:
                app.installEventFilter(self)
                self._app_filter_installed = True

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind not in _WINDOW_FILTER_EVENTS:
            return False
        if kind == QEvent.Type.Resize and watched is self.stage:
            relayout = self._compose_relayout
            if relayout is not None:
                relayout.start()
        elif kind == QEvent.Type.MouseButtonPress and belongs_to(self, watched):
            if event.button() == Qt.MouseButton.LeftButton:
                self._clear_editor_selection(watched)
            focused = QApplication.focusWidget()
            if (isinstance(focused, PromptEdit) and watched is not focused
                    and not focused.isAncestorOf(watched)):
                focused.clearFocus()
        motion = self._wallpaper_motion
        motion_active = bool(motion is not None and getattr(motion, "_active", True))
        needs_light = bool(self._busy and not self._light_timer.isActive())
        # 500Hz hover mouse moves over WebGL / child resize cascades only need activity
        # tracking when busy (with timer stopped) or when animated wallpaper is active.
        if (needs_light or motion_active) and kind in _ACTIVITY_EVENTS:
            active_input = (
                self._busy
                or (kind != QEvent.Type.Resize
                    and (kind != QEvent.Type.MouseMove
                         or event.buttons() != Qt.MouseButton.NoButton))
            )
            if active_input and belongs_to(self, watched):
                if needs_light:
                    self._keep_animating()
                if motion_active:
                    # Accepted wheel events stop at child viewports. The window's
                    # own event filter never sees them, so forward real activity
                    # here to keep video repaints out of the scrolling interval.
                    motion.note_input(kind, buttons=event.buttons() if kind == QEvent.Type.MouseMove
                                      else Qt.MouseButton.NoButton)
        return super().eventFilter(watched, event)

    def _clear_editor_selection(self, watched) -> None:
        """点击编辑器外面时清掉选区，并让编辑器交还焦点。

        候选集只取「当前有选区的编辑器」加上正在输入的那个。原实现对全窗口做三遍
        `findChildren`，长会话下每次左键都要遍历上万个控件（实测 ~10ms），而且是
        在 UI 线程上。有选区才有东西可清，没选区的控件根本不必进循环。
        """
        if isinstance(watched, QWidget) and watched.property('preserveEditorSelection'):
            return
        command_bar = self.window_bar
        if (command_bar is not None and isinstance(watched, QWidget)
                and (watched is command_bar or command_bar.isAncestorOf(watched))):
            # Native Edit menus must retain the editor's selection and undo target.
            return
        targets = set(editors_with_selection())
        focused = QApplication.focusWidget()
        if isinstance(focused, (ChatTextBrowser, ChatPlainTextEdit, ChatLineEdit)):
            targets.add(focused)
        for editor in targets:
            from shiboken6 import isValid
            if not isValid(editor):
                continue
            # 点在自己身上是要选文本，别把刚拖出来的选区清掉。
            if watched is editor or editor.isAncestorOf(watched):
                continue
            editor.clear_selection()
            if editor.hasFocus():
                editor.clearFocus()

    def resizeEvent(self, event):
        ring = self.context_ring
        if ring is not None:
            ring.hide_popup()
        super().resizeEvent(event)
        self._sync_window_shape()
        # 原生窗口的尺寸可能比 Qt 的 resize 事件晚一拍才生效，区域再贴一次兜底。
        if not (self.isMaximized() or self.isFullScreen()) and not self._shape_sync_pending:
            self._shape_sync_pending = True
            QTimer.singleShot(0, self, self._flush_sync_window_shape)
        if self.stage is not None and self._compose_relayout is not None:
            # Stage Resize also requests this layout. Share its single-shot
            # timer instead of queuing a second full reflow for each size.
            self._compose_relayout.start()

    def _flush_sync_window_shape(self):
        self._shape_sync_pending = False
        self._sync_window_shape()

    def changeEvent(self, event):
        super().changeEvent(event)
        kind = event.type()
        if kind == QEvent.Type.WindowStateChange:
            self._sync_window_shape()
            self.update()
        elif kind in (QEvent.Type.ScreenChangeInternal, QEvent.Type.DevicePixelRatioChange):
            # 拖到缩放比不同的屏幕上：圆角的物理像素直径变了，原生区域要重贴，
            # 否则新屏上四个角会比窗口自己画的曲线更尖或更方。
            self._sync_window_shape()
            self.update()
        elif kind == QEvent.Type.WindowActivate and hasattr(self, "greeting"):
            # 窗口在后台放了几小时再切回来时，问候语也要跟着当前时间走。
            self._sync_greeting()

    def _window_corner_radius(self):
        if self.isMaximized() or self.isFullScreen():
            return 0
        # 圆角不能超过短边的一半，否则窗口被压到极小时曲线会自我交叉。
        return min(WINDOW_RADIUS, self.width()//2, self.height()//2)

    def _window_path(self):
        radius = self._window_corner_radius()
        rect = self.rect()
        ratio = self.devicePixelRatioF() or 1.0
        key = (rect.width(), rect.height(), radius, ratio)
        cached = self._window_path_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        path = QPainterPath()
        # 与 `WindowBorder` / `paint_window_frame` 走同一条吸附到物理像素的轮廓：
        # 既覆盖奇数逻辑尺寸在小数 DPI 下的最后一格物理像素，又不会向外多扩半个
        # 逻辑像素，避免背板、模态压暗遮罩或圆角区域在四角多露出一圈。
        path.addRoundedRect(snap_frame(QRectF(rect), ratio), radius, radius)
        # 缓存整窗轮廓：视频壁纸模式下每帧有十几块面板各取一次这条路径，
        # 不缓存就是每秒近百次 QPainterPath 重建。返回值只被 translated/
        # intersected/subtracted（都产生新路径），从未被原地改写，可共享。
        self._window_path_cache = (key, path)
        return path

    def _sync_window_shape(self, radius=WINDOW_RADIUS):
        # 不设 GDI 区域：区域是 1 位掩码，会把窗口自己画的抗锯齿圆角整列切成
        # 阶梯（用户放大截图报的就是这个）。窗口有逐像素 alpha，外形交给
        # `_window_path()` 画，四个角才是真正光滑的圆弧。
        corner = radius if self._window_corner_radius() else 0
        clip_native_glass(self, corner, native_border=False, region=False)
        main_panel = getattr(self, "main_panel", None)
        if main_panel is not None:
            from codepulse.glass.surface import window_corner_radius
            opaque = window_corner_radius(main_panel) == 0
            if main_panel.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent) != opaque:
                main_panel.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, opaque)
        topbar = self.topbar
        if topbar is not None and hasattr(topbar, "_sync_opaque_attribute"):
            topbar._sync_opaque_attribute()

    def _invalidate_compose_chain(self):
        """把 composer 的三层 sizeHint 缓存全部作废。

        只 invalidate 外层 `compose_layout` 不够：它缓存的是 `composer.sizeHint()`，
        而 QWidget 的 sizeHint 又缓存自内层布局——附件条显隐、输入框增矮之后
        内层与控件两级缓存都不自动失效，同步读 `compose_layout.sizeHint()` 就会
        拿到旧高度，`_layout_stage` 把旧几何钉死、再也没人补排（实测移除附件后
        输入卡停在 142 不回 110）。三层一起失效后，同步读到的就是新值。
        """
        layout = self.composer.layout()
        if layout is not None:
            layout.invalidate()
        self.composer.updateGeometry()
        self.compose_layout.invalidate()

    def _commit_compose_height(self):
        """输入框高度变了：**同步**重排，别等下一拍。

        `heightChanged` 是在 `PromptEdit` 的高度定时器回调里发出的——那一刻
        输入框已经是新高度，但父布局还没排。照旧延后一拍的话，Qt 会先按
        "285px 的输入框塞在 110px 的卡片里"画一帧（文字溢出卡片、工具条被
        压掉），下一拍才跳到正确几何。粘一大段 prompt 时用户看到的就是
        "闪一下／卡一下"（实测两帧之间相隔 5ms，正好落在一帧里）。

        同步重排前先把三层 sizeHint 缓存作废并 `activate()`：`setFixedHeight`
        只把 LayoutRequest 投递给父布局，不作废就读到旧高度（见
        `_invalidate_compose_chain`）。这样第一帧画出来就是最终几何。
        """
        if self.stage is None:
            return
        if self._compose_commit_depth:
            # 重排里宽度变了会让输入框再报一次高度（折行数变）。交给外层那一趟
            # 收尾，别在这里递归重排——窗口缩小时会一层套一层。
            self._compose_relayout.start()
            return
        self._compose_commit_depth = 1
        try:
            self._compose_relayout.stop()
            self._invalidate_compose_chain()
            self.compose_layout.activate()
            self._layout_stage()
        finally:
            self._compose_commit_depth = 0

    def _schedule_compose_relayout(self):
        """输入框长高/缩矮后重排 composer，让 dialog 区跟着让位。

        不能同步直接排：`setFixedHeight()` 只是把 LayoutRequest **投递**给父布局，
        这一刻读 `compose_layout.sizeHint()` 拿到的还是旧值（实测仍是 139，
        真正的 244 要等事件派发之后）。所以延后一拍，与 `resizeEvent` 的做法一致；
        `start()` 会重启单次定时器，连续输入时自然合并成一次重排。
        """
        if self.stage is None:
            return
        if self.sidebar_navigation is not None:
            self._invalidate_compose_chain()
        self._compose_relayout.start()

    def _refresh_topbar_icons(self):
        """重贴顶栏图标：颜色随主题、清晰度随显示器 dpr。

        两件事都必须"重贴"而不是一次算好——``refresh_widgets()`` 只管样式表，
        管不到 QIcon；而构造期窗口还没拿到真实 ``devicePixelRatio``，
        那时渲染的位图在高 DPI 屏上会被放大插值、发糊。
        ``permission_icon`` 按 (图标, 颜色, 尺寸, dpr) 缓存，重贴不会重复渲染。
        """
        if self.topbar is None:
            return
        toggle = self.theme_toggle
        if toggle is not None:
            toggle.sync_theme()
        workspace = self.file_workspace
        if workspace is not None:
            workspace.sync_theme()
            workspace.refresh_toggle_icon()
        overview_ctrl = self.overview_controller
        if overview_ctrl is not None:
            overview_ctrl.topbar_button.sync_theme()
        command_bar = self.window_bar
        if command_bar is not None:
            command_bar.apply_palette()

    def _dismiss_topbar_menu(self):
        from codepulse.desktop.shell import desktop_session_actions

        desktop_session_actions.dismiss_topbar_menu(self)

    def _topbar_menu(self, anchor, actions):
        from codepulse.desktop.shell import desktop_session_actions

        desktop_session_actions.show_topbar_menu(self, anchor, actions)

    # ── 会话动作 ────────────────────────────────────────────────────

    def _current_session_title(self):
        from codepulse.desktop.shell import desktop_session_actions

        return desktop_session_actions.current_session_title(self)

    def _export_current_session(self, fmt):
        from codepulse.desktop.shell import desktop_session_actions

        desktop_session_actions.export_current_session(self, fmt)

    def _copy_conversation(self):
        from codepulse.desktop.shell import desktop_session_actions

        desktop_session_actions.copy_conversation(self)

    def _reveal_folder(self, path) -> None:
        from codepulse.desktop.shell import desktop_session_actions

        desktop_session_actions.reveal_folder(self, path)

    def _pick_capability(self, mode):
        if self.busy or mode not in CAPABILITY_PROMPTS:
            return
        for index in range(self.capability_menu.count()):
            if self.capability_menu.itemData(index) == mode:
                # setCurrentIndex 会发 currentIndexChanged → _capability_changed，
                # 由它统一写 capability_mode 并落盘；这里不重复做一遍。
                self.capability_menu.setCurrentIndex(index)
                self._set_status(f"能力模式：{CAPABILITY_TITLES.get(mode, mode)}", timeout_ms=2600)
                return

    def _delete_current_session(self):
        from codepulse.desktop.shell import desktop_session_actions

        desktop_session_actions.delete_current_session(self)

    def _sync_greeting(self):
        """同步空会话欢迎语；文本不变时不动 QLabel。"""
        text = "让我们向未知前行"
        if self.greeting.text() != text:
            self.greeting.setText(text)
            self.welcome.layout().invalidate()

    def _composer_cap(self):
        """输入卡的宽度封顶，按"右侧工作区/空会话"分三档。

        - 空会话（欢迎页）：`COMPOSER_EMPTY_WIDTH` 780——用户看到 900 后反馈
          "没有对话时输入框也很大"，欢迎页保持旧观感。
        - 对话中 + 右侧工作区展开：`COMPOSER_PANEL_WIDTH` 780——参考录屏里面板一开
          卡片就从 1356 物理收窄到 1174 物理。
        - 对话中 + 工作区收起（含仅钉住右侧概览卡）：`COMPOSER_WIDTH` 900——
          右侧只钉住紧凑概览卡且舞台仍宽松时，保持输入框原本宽度不降档。

        封顶**不随字号缩放**：阅读列宽度是字体无关的。
        """
        if not self.showing_chat:
            return COMPOSER_EMPTY_WIDTH
        if self.file_workspace.isVisible():
            return COMPOSER_PANEL_WIDTH
        return COMPOSER_WIDTH

    def _layout_stage(self):
        # Synchronous callers also consume any already scheduled relayout.
        self._compose_relayout.stop()
        overview_ctrl = self.overview_controller
        if overview_ctrl is not None:
            # 先按当前 chat_panel 宽度决定停靠概览是否让位/恢复，再读取 stage.width()，
            # 避免跨临界点时先按旧宽度排一遍、末尾 relayout 切换后再二次重排的抖动。
            overview_ctrl.sync_dock_visibility(reflow_stage=False)
        resize = self.navigation_resize
        # Navigation width and visibility belong to explicit user gestures and
        # the toolbar toggle. Responsive layout must never fold or resize it.
        # 拿导航对象供本方法末尾的 fit_projects() 使用。
        navigation = self.sidebar_navigation
        # 普通对话保留参考截图中的左右留白；右侧工作区展开时沿用
        # 面板拖动的紧凑布局，空会话沿用欢迎页宽度。
        lane = max(1, self.stage.width())
        self._sync_transcript_scrollbar_mount()
        vbar = self.transcript.verticalScrollBar()
        bar_extent = vbar.overlay_extent() if hasattr(vbar, "overlay_extent") else vbar.sizeHint().width()
        scrollbar_slot = 0 if getattr(vbar, "_overlay", False) else vbar.sizeHint().width()
        gutter = composer_gutter(bar_extent,
                                 scroll_gap=self.transcript.SCROLL_GAP if self.showing_chat else 0)
        # 封顶值**不随字号缩放**：阅读列宽度是字体无关的（代码卡宽度在字号切换
        # 期间必须保持不变，见 test_code_card_layout）。大字号下工具条展开标签
        # 放不下时由下面的 compact 判定退成图标，那是响应式该干的事。
        # 封顶值**分状态**：面板收起时 900、面板展开时 780（参考录屏实测），
        # 空会话保持旧值 780。三种状态都**居中**，见下面的 `x` 计算。
        cap = self._composer_cap()
        width = min(cap, max(1, lane-round(2*gutter)))
        overview_ctrl = self.overview_controller
        right_panel_open = self.file_workspace.isVisible() or (overview_ctrl is not None and overview_ctrl.is_docked_visible())
        if self.showing_chat and not right_panel_open:
            width = min(width, max(1, round(lane * COMPOSER_CHAT_WIDTH_RATIO)))
        # 「需要你的输入」不参与这一层的排版：它挂在 stage 上、和输入卡同宽，
        # 等下面 `compose_group` 定位好后由末尾的 `relayout()` 贴上去。
        if self.plan_badge.isHidden() == bool(self.plan_mode):
            self.plan_badge.setVisible(self.plan_mode)
        live_workspace_drag = bool(getattr(getattr(self, "workspace_splitter", None), "_live_drag", False))
        # 输入卡的高度只由这四项驱动：待发列表/附件条/编辑行的显隐 + 输入框高度。
        # 拖动分隔条跳过 compact 重测时，签名不变才允许沿用缓存高度——拖动中途
        # 打字、挂附件、进编辑模式都会改签名，于是自动退回完整测量，不会把
        # 拖拽开始时的旧高度一路钉到松手。
        input_box = getattr(self, "input", None)
        compose_shape = (self.pending_messages.isVisible(), self.attachment_strip.isVisible(),
                         self.edit_notice.isVisible(), input_box.height() if input_box is not None else 0)
        # 拖动分隔条且输入卡宽度未变时跳过工具栏 compact 重测与 sizeHint 链作废。
        if not (live_workspace_drag and width == getattr(self, "_live_drag_compose_width", None)
                and compose_shape == getattr(self, "_live_drag_compose_shape", None)
                and self.compose_group.height() > 0):
            visible_controls = [self.toolbar.itemAt(index).widget() for index in range(self.toolbar.count())]
            visible_controls = [widget for widget in visible_controls if widget is not None and not widget.isHidden()]
            # Keep one row. Switch both selectors to icons before their labels
            # become fragments; measure expanded hints so resizing cannot oscillate.
            margins = self.composer.layout().contentsMargins()
            reserved = margins.left() + margins.right() + 6 + (len(visible_controls)-1)*self.toolbar.spacing()
            reserved += sum(min(widget.maximumWidth(), max(widget.minimumWidth(), widget.sizeHint().width()))
                            for widget in visible_controls
                            if widget not in (self.provider_menu, self.permission_menu))
            available = max(0, width-reserved)
            permission_hint = self.permission_menu.expanded_size_hint().width()
            model_hint = self.provider_menu.expanded_size_hint().width()
            compact = available < permission_hint + min(typography.ui_px(160), model_hint)
            if compact != self.provider_menu.compact:
                self.context_ring.update()
            self.permission_menu.set_compact(compact)
            self.provider_menu.set_compact(compact)
            if compact:
                self.permission_menu.setMaximumWidth(self.permission_menu.sizeHint().width())
                self.provider_menu.setMaximumWidth(self.provider_menu.sizeHint().width())
            else:
                permission_width = min(permission_hint, available-85)
                self.permission_menu.setMaximumWidth(permission_width)
                self.provider_menu.setMaximumWidth(min(320, available-permission_width))
            # 读 sizeHint 前先作废三层缓存：附件条显隐/输入框增矮发生在任何路径上
            # （含定时器回调）都可能带着陈旧缓存进来，不失效就会把旧几何钉死。
            self._invalidate_compose_chain()
            height = self.compose_layout.sizeHint().height()
            self._live_drag_compose_width = width if live_workspace_drag else None
            self._live_drag_compose_shape = compose_shape
            self._live_drag_compose_height = height
        else:
            height = self._live_drag_compose_height
        # 横向落位：**恒居中**。见 _composer_cap 的说明——参考录屏里不论面板
        # 开还是关，卡片左右留白都相等（收起 422/420 物理，展开 95/97 物理）。
        # 曾经在面板开着时把左缘钉在 gutter（"再往左靠点"），但封顶后多出来的
        # 空间全留在面板一侧，宽窗口下就变成左 43 / 右 137 的明显偏心——用户
        # 拿新录屏否掉了。封顶值本身已经随面板状态降一档，卡片仍然居中。
        x = max(0, round((lane-width)/2))
        bottom_margin = 24
        empty = not self.showing_chat
        self.welcome.setVisible(empty)
        if empty:
            # 空会话时输入卡位于窗口中部的参考位置（卡面中心约 55%），
            # 而不是贴着窗口底部。新会话发出第一条消息后会切回底部停靠。
            desired_y = round(self.stage.height()*EMPTY_COMPOSER_CENTER_RATIO - height/2)
        else:
            desired_y = self.stage.height()-height-bottom_margin
        y = min(max(0, desired_y), max(0, self.stage.height()-height-bottom_margin))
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
                # 宽度就是 sizeHint：胶囊按内容收身，名称短时箭头紧跟文字。
                picker_width = min(picker.sizeHint().width(), max(1, width - 16))
                picker.setGeometry(x + 12,
                                   max(0, y - picker.height() - 4),
                                   picker_width, picker.height())
        # Use the final composer bounds for the reading column, including
        # when the workspace opens or its divider changes the stage width.
        # The scroll area reaches the stage's right edge so its scrollbar sits
        # against the window edge like the reference; viewport margins keep the
        # messages themselves inside the centered reading column.
        transcript_width = max(1, self.stage.width())
        previous = self.transcript.geometry()
        # Finish the fade at the input area's upper edge, without an empty gap.
        # Both calls synchronously resize the viewport. Publish their final
        # reading width together; reflowing at the intermediate width doubles
        # the main-thread work on every divider movement.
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
        reference = self.reference_chrome
        if reference:
            reference.sync()
        if navigation and not live_workspace_drag:
            navigation.fit_projects()
        if resize is not None:
            resize.sync_geometry()
        window_resize = getattr(self, 'window_resize', None)
        if window_resize is not None:
            window_resize.sync_geometry()
        overview_ctrl = self.overview_controller
        if overview_ctrl is not None:
            overview_ctrl.relayout()
        approvals = self._approvals
        if approvals is not None:
            approvals.relayout()
        # 提问卡浮在输入卡上方：等输入卡位置定下来再贴一次（同宽、同上沿间距），
        # 顺便把它抬回最上层——别被后来 raise 的导航条盖住。
        question = self._clarification_card
        if question is not None:
            question.relayout()

    def _restore_transcript_scrollbar(self, transcript=None) -> None:
        """将外浮在 chat_panel 右缘的滚动条还原回原 ChatTranscript 容器。"""
        target = self._floating_transcript_bar if transcript is None else transcript.verticalScrollBar()
        if target is None or target is not self._floating_transcript_bar:
            return
        target._overlay = False
        container = getattr(target, "_native_container", None)
        if container is not None:
            target.setParent(container)
            lay = container.layout()
            if lay is not None and lay.indexOf(target) == -1:
                lay.addWidget(target)
            target.updateGeometry()
            target.setVisible(container.isVisible())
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
                bar._overlay = True
                bar.setParent(self.chat_panel)
            self._floating_transcript_bar = bar

    def _sync_transcript_right_chrome(self) -> None:
        """对齐最右缘的滚动条与消息纲要条（概览停靠时在概览右侧，未停靠时贴舞台右缘）。"""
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
            navigator.bind(transcript)
            nav_parent = navigator.parentWidget() or self.chat_panel
            # The rail follows the visible scrollbar handle (5px wide with a
            # 2px right gap), not the full grab width: at large scrollbar
            # settings the slot is mostly transparent, and anchoring to it
            # left the rail floating far from the window edge.
            rail_right = (nav_parent.width() - ChatTranscript.HANDLE_RIGHT_GAP
                          - ChatTranscript.HANDLE_WIDTH - NAV_RAIL_EDGE_GAP)
            navigator.place(transcript.height(), rail_right)
            nav_visible = bool(self.showing_chat and transcript.isVisible() and navigator.has_entries)
            navigator.setVisible(nav_visible)
            if nav_visible:
                navigator.raise_()

    def _sync_context_ring(self) -> None:
        """上下文圆环只在真正有对话时出现。

        欢迎页没有任何上下文可报，留一枚空轨道圈在输入栏里只会像一枚没意义的
        控件（用户截图指出来的那一下）。第一句发出去、切进对话态之后再挂回来，
        并当场称一次用量，避免第一帧仍画成空环。
        """
        ring = getattr(self, "context_ring", None)
        if ring is None:
            return
        active = bool(self.showing_chat)
        if (not ring.isHidden()) == active:
            return
        ring.setVisible(active)
        if active:
            ring.refresh()

    def _set_chat_mode(self, active):
        # A prompt gate or background continuation can start while settings is
        # open. Update the chat underneath without taking over the visible page.
        if (self._settings_dialog is None and not self._automation_active and not self._plugins_active
                and self.main_stack.currentWidget() is not self.chat_panel):
            self.main_stack.setCurrentWidget(self.chat_panel)
        self.showing_chat = active
        self._sync_context_ring()
        workspace = self.file_workspace
        if workspace is not None:
            workspace.sync_context()
        self.welcome.setVisible(not active)
        self.transcript.setVisible(active)
        self.chat_title.setVisible(active)
        overview_ctrl = self.overview_controller
        if overview_ctrl is not None:
            overview_ctrl.sync_chat_mode(active)
        picker = self.workspace_picker
        if picker is not None:
            if not active:
                self._sync_workspace_picker()
            else:
                picker.close_popup()
            picker.setVisible(not active)
        self.compose_layout.invalidate()
        self._layout_stage()

    def _stage(self, text):
        """记下本轮阶段：**只**写缓存，不画。

        `_turn_stage` 只剩窗口状态快照一个用途；真正的呈现交给当前段
        `ActivityPanel` 自己的事件方法（`begin_waiting` / `response_started` /
        `tool_event` / `waiting`）——它们知道这句话该配省略号还是该配动画。
        以前这里另外有两条回写（160ms 的 `_refresh_light`、每批事件末尾），
        同一句话三个写者，切段之后旧段的文案还会被周期性地盖回来。
        """
        self._turn_stage = text
        overview = getattr(self, "overview_store", None)
        if overview is not None:
            overview.on_stage_changed()

    def _stage_status(self, text):
        """记下阶段并**当场**显示一句状态（压缩上下文、正在停止、协作整理…）。

        这些阶段没有专属的 `ActivityPanel` 方法，只有一句话，所以在这里落到
        phase 行上；其余阶段走 `_stage()`，由过程区自己按事件画。
        """
        self._turn_stage = text
        transcript = self.transcript
        activity = transcript.activity() if transcript is not None else None
        if activity is not None:
            activity.status(text)
        overview = getattr(self, "overview_store", None)
        if overview is not None:
            overview.on_stage_changed()

    def _refresh_light(self):
        if not self.busy:
            self._light_timer.stop()
            return
        if not self.isVisible() or self.isMinimized():
            return
        current = self.transcript.current
        if current is not None and current.turn_head is not None and current.turn_head.activity is not None:
            current.turn_head.activity.tick()
        activity = self.transcript.activity()
        if activity is not None:
            # 只推时钟。阶段文案由过程区按事件自己写（`_stage()` 只记缓存），
            # 定时回写会把已经收口的段落重新点亮（见 `ActivityPanel.seal`）。
            activity.tick()

    def _keep_animating(self):
        """Only task progress needs periodic refresh; navigation paints locally."""
        if not self.busy:
            self._light_timer.stop()
            return
        if not self._light_timer.isActive():
            self._light_timer.start(LIGHT_INTERVAL_MS)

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
        topbar = self.topbar
        if topbar is not None:
            topbar.set_busy(value)
        if hasattr(self, "send_controls"):
            # 忙起来/停下来都要重算：中途插入的那句话还留在输入框里时，
            # 结束一轮不能把按钮停成「停止」。
            self._sync_send_controls()
        if hasattr(self, '_light_timer'):
            self._keep_animating()
        if not value and self._deferred_message_action is not None:
            # 等 `Finished` 的收尾（重排页脚、同步按钮）都跑完，下一拍再执行
            # 运行中点下的撤回/编辑。
            QTimer.singleShot(0, self._run_deferred_message_action)

    def _defer_message_action(self, message, mode):
        """本轮还在跑时点了撤回/编辑：先停下，等运行态真正落账再执行。

        `stop()` 只是发出取消，`Finished` 还在队列里没到。此刻就截断历史或还原
        文件，会跟还在收尾的 worker 抢同一份会话：它随后落盘的那条回复会接在
        已经被截掉的轮次后面，还原过的文件也可能再被写一笔。所以这里只登记。
        """
        self._deferred_message_action = (message, mode)
        self.stop()
        self._set_status(f"正在停止，停止后继续{'撤回' if mode == 'recall' else '编辑'}…")

    def _run_deferred_message_action(self):
        pending, self._deferred_message_action = self._deferred_message_action, None
        if pending is None:
            return
        message, mode = pending[0], pending[1]
        # 停止期间页面可能已被换掉（切会话、另一次回滚）：行不在当前对话里
        # 就丢掉，绝不按旧下标去动历史。
        if message not in self.transcript.messages:
            return
        if mode == "recall_confirmed":
            _, _, index, target_content, snap_idx, restore = pending
            self._finish_confirmed_recall(index, target_content, snap_idx, restore)
        elif mode == "recall":
            self._recall_message(message)
        else:
            self._edit_message(message)

    def _set_status(self, text, *, timeout_ms=0):
        # A newer message replaces the previous notification and its timeout.
        self._status_timer.stop()
        if not text:
            text = self._usage_text()
        self.status.setText(text)
        self.status.setToolTip(text)
        # Keep the internal status for command routing, but don't show footer
        # notifications. The fixed slot preserves the requested bottom spacing.
        self.status.hide()
        # Visible feedback lives in a floating slip. Only real notices appear:
        # transient successes/errors and explicit timeouts — not ambient usage.
        toast = getattr(self, "status_toast", None)
        notable = timeout_ms > 0 or any(
            word in text for word in ("失败", "无法", "错误", "不存在", "不可用", "只读", "拒绝"))
        if toast is not None and text and notable:
            toast.show_message(text, timeout=timeout_ms or 5200)
        if text and timeout_ms > 0:
            self._status_timer.start(timeout_ms)

    def _set_chat_title(self, title):
        full = re.sub(r"^[•·]\s*", "", " ".join((title or "").split())).strip() or "新会话"
        shown = full if len(full) <= 20 else full[:20].rstrip("，,。.;； ")+"…"
        self.chat_title.setText(shown)
        self.chat_title.setToolTip(full if shown != full else "")

    def paintEvent(self, event):
        """Window ground: one sheet of paper (or the chosen photograph).

        旧的流光与星点不再绘制。它们不承载任何状态，却在空闲时以 ~6fps
        驱动整窗重绘；新语言用排版、留白和一条朱砂强调线建立气质，不靠背景
        装饰。进度计时只更新活动控件；顶栏状态线有自己的局部动效。
        """
        with QPainter(self) as painter:
            # Straight screen edges must cover the last physical pixel at
            # fractional display scales, without an antialiased translucent seam.
            radius = self._window_corner_radius()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, bool(radius))
            shape = self._window_path()
            if not self._background_pixmap.isNull():
                painter.setClipPath(shape)
                self._paint_background_image(painter)
                return
            painter.fillPath(shape, QColor(theme.token("page")))
            # 描边只由 `WindowBorder` 画一层。这里再画一次会和那层错半像素叠加：
            # 同一条 1px 线变成两格、圆角处出现第二条弧（2026-11-14 截图）。

    def _install_frame_probe(self) -> None:
        """诊断用：16ms 心跳，只记录主线程被堵住的帧。

        间隔 ≥40ms 才算卡（50fps 的门槛是 20ms，取 40 是为了滤掉偶发抖动）。
        日志里带 `scrolling` / `busy`，是为了把「滚动卡」和「跑任务卡」分开：
        两者手感相近，但一个在布局/绘制，一个在 worker 回收。
        """
        log = logging.getLogger(__name__)
        state = {"last": time.perf_counter()}

        def tick() -> None:
            now = time.perf_counter()
            gap = (now - state["last"]) * 1000.0
            state["last"] = now
            if gap < 40:
                return
            transcript = getattr(self, "transcript", None)
            scrolling = bool(transcript is not None and transcript.is_scrolling())
            log.warning(
                "frame stall %.0fms scrolling=%s busy=%s size=%sx%s",
                gap, scrolling, self.busy, self.width(), self.height(),
            )

        timer = QTimer(self)
        timer.setInterval(16)
        timer.timeout.connect(tick)
        timer.start()
        self._frame_probe_timer = timer

    @staticmethod
    def _make_settings() -> QSettings:
        """Use one explicit file across desktop and development launch contexts."""
        from codepulse.desktop.settings.desktop_settings import open_desktop_settings
        return open_desktop_settings(settings_factory=QSettings)

    def _profile_stale(self) -> bool:
        """别的进程在本次启动之后改过这份档案 —— 别再写回我的旧快照。"""
        from codepulse.desktop.settings.desktop_settings import overwritten_by_another_process
        return overwritten_by_another_process(self._settings, getattr(self, "_profile_stamp", None))

    @staticmethod
    def _read_background(path, *, quiet=False):
        if not path:
            return QPixmap()
        source = Path(path)
        try:
            if source.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".bmp"}:
                raise ValueError("请选择 PNG、JPEG、WebP 或 BMP 图片")
            if not source.is_file() or source.stat().st_size > 30*1024*1024:
                raise ValueError("图片不存在或超过 30 MB")
            reader = QImageReader(str(source))
            reader.setAutoTransform(True)
            size = reader.size()
            if size.isValid() and max(size.width(), size.height()) > 4096:
                scale = 4096/max(size.width(), size.height())
                reader.setScaledSize(QSize(max(1, round(size.width()*scale)),
                                           max(1, round(size.height()*scale))))
            image = reader.read()
            if image.isNull():
                raise ValueError("无法读取这张图片")
            return QPixmap.fromImage(image)
        except (OSError, ValueError):
            if quiet:
                return QPixmap()
            raise

    _compose_background = staticmethod(compose_background)

    # 自己画壁纸的子控件：窗口重绘不会顺带把它们重绘（`apply_saved_background`
    # 里那串显式 `panel.update()` 就是为此存在的），叠化的每一帧都要一起刷，
    # 否则侧栏/正文会停在"旧图"或"新图"，只有窗口本体在淡。
    BACKGROUND_SURFACES = wallpaper_host.BACKGROUND_SURFACES

    def _refresh_background_surfaces(self):
        wallpaper_host.refresh_background_surfaces(self)

    def set_lightweight_shell(self, enabled: bool, *, persist: bool = True) -> None:
        from codepulse.desktop.shell import desktop_visual_shell as visual_shell

        visual_shell.set_lightweight_shell(self, enabled, persist=persist)

    def _start_background_fade(self):
        wallpaper_host.start_background_fade(self)

    def _tick_background_fade(self):
        wallpaper_host.tick_background_fade(self)

    def _background_fade_elapsed(self) -> float:
        return wallpaper_host.background_fade_elapsed(self)

    def _draw_clipped_background(self, painter, pixmap):
        wallpaper_host.draw_clipped_background(self, painter, pixmap)

    def _paint_background_image(self, painter, *, soft=False):
        wallpaper_host.paint_background_image(self, painter, soft=soft)

    def _paint_background_fade(self, painter):
        wallpaper_host.paint_background_fade(self, painter)

    def _commit_background(self, values):
        return wallpaper_host.commit_background(self, values)

    def _apply_background_layout(self, mode, position, zoom=1., focus_x=.5, focus_y=.5):
        return wallpaper_host.apply_background_layout(self, mode, position, zoom, focus_x, focus_y)

    @staticmethod
    def _background_storage_dir():
        return wallpaper_host.background_storage_dir()

    def _apply_background_selection(self, selection):
        return wallpaper_host.apply_background_selection(self, selection)

    def toggle_maximized(self):
        self.showNormal() if self.isMaximized() or self.isFullScreen() else self.showMaximized()
        # 图标由 `CaptionButton` 按窗口真实状态自绘（还原态是标准的双框），
        # 这里只催一次重绘；别再 setText 换字符，那会和矢量图标叠在一起。
        self.max_button.update()

    def _input_changed(self):
        # 忙时也要点亮：内容非空就允许「引导当前任务 / 排进本轮之后」（send() 的
        # busy 分支）。原来这里带着 `not self.busy`，于是运行中点「编辑」把排队
        # 消息塞回输入框后，按钮既不亮也不会从「停止」换成「发送」，改完没地方提交。
        has_content = self._composer_has_content()
        self.send_button.setEnabled(
            has_content
            and not self._input_locked
            and not self._document_imports.pending_paths()
        )
        self._sync_send_controls(has_content=has_content)
        self._show_command_hint()

    def _composer_has_content(self) -> bool:
        if getattr(self, "_attached_files", None) or getattr(self, "_attached_images", None):
            return True
        editor = getattr(self, "input", None)
        if editor is None:
            return False
        doc = editor.document()
        if doc.isEmpty():
            return False
        block = doc.begin()
        while block.isValid():
            if block.text().strip():
                return True
            block = block.next()
        return False

    def _sync_send_controls(self, *, has_content: bool | None = None):
        """忙碌时按钮跟着输入框内容走；空闲时永远是发送（未就绪就置灰）。

        对齐 WorkBuddy：回答进行中、输入框空着显示「■ 停止」，一打字就换成
        「↑ 发送」。编辑排队消息会先把原文塞回输入框，按钮必须随之变过来，
        否则用户看到的是「停止」，以为改完没地方提交。
        """
        controls = getattr(self, "send_controls", None)
        send = getattr(self, "send_button", None)
        if controls is None or send is None:
            return
        # 忙且输入框空 = 停止；忙但有内容（含编辑排队消息塞回来的原文）= 发送。
        # 输入被锁（正在执行 Skill）时发送本来就按不动，别把停止钮挤掉。
        if has_content is None:
            has_content = self._composer_has_content()
        staged = has_content and not self._input_locked
        controls.setCurrentWidget(send if (not self.busy or staged) else self.stop_button)
        preparing = bool(self._document_imports.pending_paths())
        state = "preparing" if preparing else ("queue" if self.busy else "ready")
        if send.property("sendState") != state:
            send.setProperty("sendState", state)
            send.update()
        tip = "解析附件中" if preparing else ("补充发送 · Enter" if self.busy else "发送 · Enter")
        if send.toolTip() != tip:
            send.setToolTip(tip)

    def _show_command_hint(self):
        """Offer slash-command candidates above the composer, without a popup."""
        if self.busy:
            return
        doc = self.input.document()
        first_text = doc.firstBlock().text().lstrip() if not doc.isEmpty() else ""
        if not first_text.startswith("/"):
            if self.status.text().startswith("命令："):
                self._set_status("")
            return
        candidates = self._command_completions(self.input.toPlainText())
        if candidates:
            names = "  ".join(f"/{command.name}" for command in candidates[:6])
            suffix = "  …" if len(candidates) > 6 else "  ·  Tab 补全"
            self._set_status(f"命令：{names}{suffix}")
        elif self.status.text().startswith("命令："):
            self._set_status("")

    def _refresh_attachments(self):
        for chip in self.file_chip_buttons:
            self.attachment_layout.removeWidget(chip)
            chip.deleteLater()
        self.file_chip_buttons.clear()
        pending_documents = self._document_imports.pending_paths()
        for path in [*self._attached_files, *pending_documents]:
            file_path = Path(path)
            chip = FileAttachmentCard(file_path, pending=(path in pending_documents), parent=self.attachment_strip)
            chip.remove_requested.connect(lambda _=None, key=path: self._remove_file(key))
            self.attachment_layout.insertWidget(self.attachment_layout.count()-1, chip)
            self.file_chip_buttons.append(chip)
        for key, image in self._attached_images.items():
            # 参考样式：正方形缩略图 + 悬停时右上角浮出小叉号（见
            # ImageAttachmentThumb），点叉号移除、点图片预览；芯片只比图片
            # 大一圈，是个方圆角小方块，不再在图片旁边常驻「×」按钮。
            chip = LiquidPanel(radius=16, strength=.45)
            chip.setProperty("lightIsland", False)
            # 高度随缩略图生长（贴图动画期间从 0 长到 54），所以垂直 Fixed
            # 策略 + 上限，而不是一步 setFixedHeight 撑满。
            chip.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
            chip.setMaximumHeight(54)
            row = QHBoxLayout(chip)
            row.setContentsMargins(3, 3, 3, 3)
            row.setSpacing(0)
            thumbnail = ImageAttachmentThumb(image_thumb_pixmap(image, self.devicePixelRatioF()))
            if key not in self._popped_image_keys:
                # 新贴的图从 35% 平滑长到全尺寸；已在场的老图重建芯片时不重播。
                self._popped_image_keys.add(key)
                thumbnail.appear(on_frame=self._grow_layout_tick)
            thumbnail.clicked.connect(lambda _checked=False, image=image: preview_image(image, self))
            thumbnail.remove_requested.connect(lambda _=None, key=key: self._remove_file(key))
            theme.style_widget(thumbnail, "border:none; border-radius:9px; background:@field;")
            thumbnail.setToolTip(image.name)
            row.addWidget(thumbnail)
            self.attachment_layout.insertWidget(self.attachment_layout.count()-1, chip)
            self.file_chip_buttons.append(chip)
        self._popped_image_keys &= set(self._attached_images)   # 换草稿/编辑消息后清掉失效 key
        self.attachment_strip.setVisible(bool(self._attached_files or self._attached_images or pending_documents))
        self._style_attachment_surface()   # 芯片是重建的，浅色模板要重设
        self.compose_layout.invalidate()
        self._layout_stage()
        self._input_changed()

    def _remove_file(self, path):
        # 与 _add_files / _paste_image 同口径：运行中（busy）允许编辑草稿附件，
        # 仅在 _input_locked（如压缩/门控锁输入）时拦截。
        if not self._input_locked:
            was_pending = path in self._document_imports.pending_paths()
            self._document_imports.cancel(path)
            self._attached_files.pop(path, None)
            self._attached_images.pop(path, None)
            self._popped_image_keys.discard(path)   # 同一张图删了再贴回来：重新播生长动画
            self._refresh_attachments()
            if was_pending:
                pending = len(self._document_imports.pending_paths())
                self._set_status(f"正在读取 {pending} 个文档…" if pending else "")

    def _grow_layout_tick(self):
        """贴图生长动画的每帧回调：芯片长一截，输入卡跟着重排一截。

        不逐帧重排的话 attachment_strip 停在贴图瞬间的高度，长出来的部分
        会被父级裁掉（芯片永远停在半截高度）。已有图片在场时（第 2–4 张）
        附件条高度不变，跳过整舞台重排；仅输入卡增高时走轻量的高度更新路径，
        避免逐帧触发工具栏 compact 重测、侧栏 fit_projects 与对话区整树重绘。
        """
        self._invalidate_compose_chain()
        new_height = self.compose_layout.sizeHint().height()
        if new_height == self.compose_group.height():
            layout = self.composer.layout()
            if layout is not None:
                layout.activate()
            self.compose_layout.activate()
            return
        if self.showing_chat and self.compose_group.width() > 0:
            self._apply_compose_height_only(new_height)
            return
        self._layout_stage()

    def _apply_compose_height_only(self, height: int):
        """仅更新输入卡与对话区高度：宽度和侧栏不变时的轻量重排路径。"""
        self._compose_relayout.stop()
        rect = self.compose_group.geometry()
        x, width = rect.x(), rect.width()
        bottom_margin = 24
        y = max(0, self.stage.height() - height - bottom_margin)
        if rect.getRect() != (x, y, width, height):
            self.compose_group.setGeometry(x, y, width, height)
            self.compose_layout.activate()
        transcript_width = max(1, self.stage.width())
        geometry = (0, 0, transcript_width, max(1, y))
        if self.transcript.geometry().getRect() != geometry:
            self.transcript.setGeometry(*geometry)
            self.stage.update()
        self._sync_transcript_right_chrome()
        overview_ctrl = self.overview_controller
        if overview_ctrl is not None:
            overview_ctrl.relayout()
        approvals = self._approvals
        if approvals is not None:
            approvals.relayout()
        question = self._clarification_card
        if question is not None:
            question.relayout()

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

    def _open_plugins(self):
        from codepulse.desktop.settings.desktop_plugins import open_plugins
        open_plugins(self)

    def _open_automation(self):
        if self._automation_active:
            self._show_chat()
            return
        from codepulse.desktop.automation.desktop_automation import open_automation
        open_automation(self)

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
        self._set_status("目标已保存，将用于后续对话" if goal else "目标已清除")

    def _toggle_plan_mode(self):
        if self.busy:
            return
        self.plan_mode = not self.plan_mode
        if self.plan_badge.isHidden() == bool(self.plan_mode):
            self.plan_badge.setVisible(self.plan_mode)
        self.permission_menu.setEnabled(not self.plan_mode)
        self._set_status("计划模式：只读调查并制定方案，再次点击“计划”可退出" if self.plan_mode else "已退出计划模式")
        self._layout_stage()

    def _send_feedback(self):
        if self.busy:
            return
        if not self.conversation.history:
            self._set_status("请先开始一个会话，再发送反馈")
            return
        feedback = self._ask_text("反馈当前会话", "", "输入反馈内容", "发送",
                                  multiline=True)
        if not feedback:
            return
        draft = self.input.toPlainText()
        self.input.setPlainText("关于当前会话的反馈：\n" + feedback)
        self.send()
        self.input.setPlainText(draft)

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
        if error is not None:
            if self._attached_images.get(key) is pending:
                self._attached_images.pop(key, None)
                self._popped_image_keys.discard(key)
                self._refresh_attachments()
                self._set_status(str(error), timeout_ms=3200)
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
                name = f"截图-{len(self._attached_images)+1}.png"
                self._attached_images[key] = encode_image_async(
                    snapshot,
                    name,
                    dpr=self.devicePixelRatioF(),
                    on_done=self._make_image_done_callback(key),
                )
            self._refresh_attachments()
            self._set_status("截图已添加，点击缩略图可预览")
        except (ValueError, TypeError) as exc:
            self._set_status(str(exc))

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
        writer = getattr(getattr(self, "session_controller", None), "writer", None)
        if writer is not None:
            # 正在进行的会话已有 writer：直接改内存里的字段，只追加一条 metadata。
            if writer.model == provider.model and writer.provider == provider.name:
                return
            try:
                writer.model, writer.provider = provider.model, provider.name
                writer.save_metadata()
            except (OSError, ValueError):
                pass
            return
        record_session_model(self.project, self.session_id,
                             model=provider.model, provider=provider.name)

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
                self._apply_pulse_speed(mode)

    def _apply_pulse_speed(self, mode=None):
        topbar = self.topbar
        if topbar is None:
            return
        mode = self.capability_mode if mode is None else mode
        topbar.set_pulse_speed(CAPABILITY_PULSE_MS.get(mode, CAPABILITY_PULSE_FALLBACK))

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

    def _restore_preferences(self, changed_fields=None, *, refresh_appearance=True, refresh_ring: bool = True):
        """Apply runtime choices and the latest shared appearance to this window.

        `changed_fields` 是本次真正改动的字段：设置页改成"即改即存"之后，
        每动一下控件都会走到这里；不把字段透传给 `_apply_appearance`，调一次
        玻璃层不透明度也会把每条消息的富文本重排一遍（O(消息数 × 文档长度)）。
        """
        controller = self._appearance_controller
        if controller is not None:
            if refresh_appearance:
                controller.refresh()
            self.preferences = merge_appearance(self.preferences, controller.committed)
        preferences = self.preferences
        # 旧档位（acceptEdits）安全降级到「默认」，但只说一次实话——每次设置
        # 落账都重复一遍就成了噪音。
        stored_mode = preferences.permission_mode
        preferences.permission_mode = desktop_permission_mode(stored_mode)
        notice = legacy_permission_notice(stored_mode)
        if notice and not getattr(self, '_legacy_permission_notice_shown', False):
            self._legacy_permission_notice_shown = True
            # 启动期不往会话里塞消息（会把首页变成"已经开过一段对话"），
            # 走浮动提示 + 状态文本；文案里的「不可用」让它算一条真通知。
            self._set_status(notice, timeout_ms=8000)
        preferences.provider_index = model_index(self.providers, preferences)
        # Restoring selectors must not trigger autosave with a partly restored
        # snapshot, especially while a theme is being previewed.
        with QSignalBlocker(self.provider_menu), QSignalBlocker(self.permission_menu), QSignalBlocker(self.capability_menu):
            if 0 <= preferences.provider_index < self.provider_menu.count():
                self.provider_menu.setCurrentIndex(preferences.provider_index)
            for row in range(self.permission_menu.count()):
                if self.permission_menu.itemData(row) == preferences.permission_mode:
                    self.permission_menu.setCurrentIndex(row)
                    break
            for row in range(self.capability_menu.count()):
                if self.capability_menu.itemData(row) == preferences.capability_mode:
                    self.capability_menu.setCurrentIndex(row)
                    break
        self.provider_index = min(max(preferences.provider_index, 0), max(0, len(self.providers) - 1))
        if self.providers and not preferences.provider_key:
            # Upgrade old index-only profiles once, after controls exist so a
            # write failure can be reported without breaking window startup.
            self._persist_preferences(provider_index=self.provider_index)
        self.permission_mode = preferences.permission_mode
        self.capability_mode = preferences.capability_mode
        self._sync_provider_runtime(refresh_ring=refresh_ring)
        self._apply_pulse_speed()
        self.enabled_tools = set(preferences.enabled_tools)
        self.max_iterations = MAX_ITERATIONS
        self.show_usage = preferences.show_usage
        self.show_elapsed = preferences.show_elapsed
        self.show_thinking = preferences.show_thinking
        self.stream_animation = preferences.stream_animation
        appearance = controller.effective if controller is not None else preferences
        from codepulse.desktop.shell import desktop_visual_shell as visual_shell
        theme.set_animation_theme(
            False if visual_shell.is_lightweight_shell(host=self)
            else appearance.wallpaper_effects_enabled
        )
        if refresh_appearance or changed_fields is None or not set(changed_fields).issubset({'theme'}):
            self.apply_theme(appearance.theme)
            self._apply_appearance(appearance, fields=changed_fields)
        else:
            if self._rendered_theme is None:
                self._rendered_theme = theme.current()
                self._rendered_animation_theme = theme.animation_enabled()
            transcript = self.transcript
            if (self._appearance_preferences is None
                    or (transcript is not None and getattr(transcript, "appearance", None) is None)):
                self._apply_appearance(appearance, fields=None)
        visual_shell.sync_visual_effects(self)

    def _apply_input_palette(self):
        """Keep the placeholder readable in the current theme."""
        input_box = getattr(self, "input", None)
        if input_box is None:
            return
        palette = input_box.palette()
        palette.setColor(QPalette.ColorRole.PlaceholderText, theme.token_color("faint"))
        input_box.setPalette(palette)

    def _apply_input_surface_style(self, font_size=None):
        """Apply the user font and semantic colors together so theme refreshes preserve both."""
        input_box = getattr(self, "input", None)
        if input_box is None:
            return
        if font_size is None:
            prefs = self._appearance_preferences
            # 输入框跟随正文字号：主题刷新等无参调用必须回到用户设置的字号，
            # 不能回落固定 BODY_SIZE，否则调过字号后一刷主题就被打回默认。
            font_size = prefs.chat_font_size if prefs is not None else typography.BODY_SIZE
        prefs = self._appearance_preferences
        family = prefs.chat_font_family if prefs is not None else FONT_FAMILY
        theme.style_widget(
            input_box,
            "QPlainTextEdit { background: transparent; border: none; color: @ink;"
            " selection-background-color: @text_selection; selection-color: @text_selection_ink;"
            f" font-family: {typography.font_css(family)};"
            f" font-weight: {typography.font_weight(family)}; font-size: {font_size}px; }}")

    def _style_composer_surface(self):
        """Refresh composer controls and attachments in the current theme."""
        if getattr(self, "composer", None) is None:
            return
        def style(widget, sheet):
            if widget is not None:
                theme.style_widget(widget, sheet)

        if getattr(self, "edit_notice", None) is not None and hasattr(self.edit_notice, "sync_theme"):
            self.edit_notice.sync_theme()
        self._apply_input_surface_style()
        style(self.plan_badge,
              "QLabel { color: @warning; background: @warning_soft;"
              " border: none; border-radius: 12px;"
              " padding: 2px 8px 5px 8px; font-size: 12px; }")
        for item in (self.add_button, self.send_button, self.stop_button,
                     self.cancel_edit_button):
            item.setProperty("lightIsland", False)
        self._style_attachment_surface()
        # 上面的 setStyleSheet 会让 Qt 把 QSS 的 color 顺带写进 PlaceholderText，
        # 所以占位符要在所有样式表落定之后重写一遍。
        self._apply_input_palette()

    def _style_attachment_surface(self):
        """Keep file and image attachment labels readable across theme changes."""
        if not hasattr(self, "file_chip_buttons"):
            return
        widgets = []
        for chip in self.file_chip_buttons:
            widgets.append(chip)
            widgets.extend(chip.findChildren(QWidget))
        for item in widgets:
            if isinstance(item, (LiquidButton, LiquidPanel)):
                item.setProperty("lightIsland", False)
            elif isinstance(item, QLabel):
                if item.objectName() == "fileAttachmentName":
                    theme.style_widget(
                        item,
                        'QLabel { color: @ink; background: transparent; border: none; padding: 0; margin: 0;'
                        ' font-family: "Google Sans", "Segoe UI", "Microsoft YaHei UI"; font-size: 12px; font-weight: 500; }',
                    )
                else:
                    theme.style_widget(item, "QLabel { color: @ink; border: none; }")
            elif isinstance(item, FileAttachmentCard):
                item.update()
            elif isinstance(item, QPushButton):
                # 图片芯片的缩略图按钮（自绘图片 + 悬停叉号，底色只当透明图片的衬底）。
                theme.style_widget(item, "border:none; border-radius:9px; background:@field;")

    def _theme_smooth_requested(self):
        """整树重贴是否应切片：切换期标记，或本轮还有自己会动的画面。

        `toggle_theme` 在重贴期间置起 `_theme_smooth_restyle`；系统配色、设置页
        落账这些不经过按钮的路径没有标记，靠 `turn_animating` 兜底——对话进行中
        的流光圆环、顶部忙线同样不能被一次同步重贴堵住。
        """
        from codepulse.desktop.theme.desktop_theme_transition import turn_animating

        return bool(getattr(self, '_theme_smooth_restyle', False)) or turn_animating(self)

    def apply_theme(self, name, *, smooth=None):
        """切换浅色 / 深色：改调色板 → 重算样式表 → 重塞亚克力着色 → 整窗重绘。

        取色不是全局状态就万事大吉：绘制代码每次 paint 都会重新问
        ``theme.color()``，但样式表字符串是"一次性算好塞给 Qt"的，所以必须
        靠 ``style_widget()`` 存下的模板重算一遍，否则滚动条、列表、按钮
        会留在旧档位。返回真正生效的档位（"跟随系统"会被解析成 light / dark）。

        **本窗口档位没变就整体跳过**：主题改变时需要重设本窗口控件树的样式表。
        长会话下实测 **120 条消息 / 1701 个控件 ≈ 280ms**。而设置窗
        每次「保存」都会经 `_restore_preferences` 走到这里——白跑一趟就是一次明显卡顿。
        新控件在构造时就已经按当前档位取过色，跳过不会留下没上色的控件。

        `smooth` 只在屏幕上有东西自己动的时候为真（视频播放 / 网页预览由
        `_theme_smooth_restyle` 标记，见 `toggle_theme`；对话进行中的流光圆环、
        顶部忙线由 `turn_animating` 兜底，见 `turn_animating`）：整树重贴被切成
        ~8ms 的小片并还给事件循环，视频帧和动画定时器因此不会被整队堵在事件
        队列里。后者不依赖标记，是为了让系统配色变化、设置页落账这些不经过
        `toggle_theme` 的路径在同一轮进行中也拿到同样的待遇。
        """
        application = QApplication.instance()
        chosen = theme.resolve(name, app=application)
        if smooth is None:
            smooth = self._theme_smooth_requested()
        if (chosen == theme.current() and self._rendered_theme == chosen
                and getattr(self, '_rendered_animation_theme', None) == theme.animation_enabled()):
            reference = self.reference_chrome
            if reference and reference.active != theme.is_dark():
                reference.apply()
            return chosen
        if getattr(self, '_applying_theme', False):
            return chosen
        self._applying_theme = True
        theme.set_theme(chosen, app=application)
        # 主题只换颜色、不换字号档：挂起逐控件的字号重算，把一次切换里上万条
        # Polish/StyleChange 的级联收成一次收尾扫描（见 `desktop_scaling.render_for`）。
        # 面板打开时实测 1947ms → 852ms，这是"切主题明显卡一下"的主因。
        scaling = desktop_scaling.controller(application)
        if scaling is not None:
            scaling.hold()
        # 切片阀贯穿整条重贴链：refresh_widgets、composer/图标/transcript 落账/
        # automation/亚克力/scaling 收尾之间的接缝也不许把事件循环堵死。
        slicer = theme.ThemeSlicer(4 if smooth else None)
        try:
            # 揭示圆从右上角（正是右侧面板那一角）张开，所以面板必须**第一个**
            # 换好：反过来时圆已经扫过面板，面板却还是旧色/旧白底，
            # 用户看到的就是"主题还没生效，右侧面板周边先变色了"。
            workspace = self.file_workspace
            if workspace is not None:
                workspace.sync_theme(
                    yield_ms=4 if smooth else None,
                    update_widgets=self._theme_reveal is None,
                )
            slicer.tick()
            theme.refresh_widgets(
                self,
                yield_ms=4 if smooth else None,
                update_widgets=self._theme_reveal is None,
            )
            slicer.tick()
            self._style_composer_surface()
            self._refresh_topbar_icons()
            slicer.tick()
            overview_ctrl = self.overview_controller
            if overview_ctrl is not None:
                # 图标与自绘组件按当前主题色渲染，换主题时整批重绘。
                overview_ctrl.refresh_theme()
            reference = self.reference_chrome
            if reference:
                reference.apply()
            slicer.tick()
            from codepulse.desktop.shell import desktop_visual_shell as visual_shell
            if visual_shell.should_apply_acrylic(self):
                # 亚克力 tint 是塞给 DWM 的一次性值，重绘不会重设它；档位换了要重新塞。
                # 只看"上次申请成功过"这个标志，免得对着本来就没开的窗口白调一次 DWM。
                apply_acrylic(self)
            # 揭示遮罩在场时整窗 update 是白跑：遮罩下的重绘被过滤器吃掉，窗口级
            # 的补画由揭示环逐帧驱动（`ThemeReveal._expose_delta`）。留着这条
            # 整窗 update，每次切片 yield 都会攒出一次全窗壁纸重刷。
            if self._theme_reveal is None:
                self.update()
            # 已渲染的富文本片段带着显式前景色，主题切换必须逐段重上色。
            # `apply_theme` 可能被独立调用（系统配色、外部窗口同步、测试），不能
            # 只依赖 `_on_appearance_changed` 之后那一次 `_apply_appearance`。
            preferences = self._appearance_preferences or self.preferences
            transcript = self.transcript
            if transcript is not None and getattr(transcript, "messages", None):
                transcript.apply_appearance(preferences, {"theme"}, smooth=smooth, slicer=slicer)
            slicer.tick()
            automation = self._automation_page
            if automation is not None:
                automation.detail.apply_appearance(preferences, {'theme'}, smooth=smooth)
            # 占位符必须**最后**写：上面任何 setStyleSheet（refresh_widgets、reference
            # 的重磨）都会让 Qt 把 QSS 的 color 顺带写进 PlaceholderText，先写会被冲掉。
            self._apply_input_palette()
        finally:
            self._applying_theme = False
            if scaling is not None:
                # 只补样式表：字号档没变，`_font()` 那 2000+ 次 QFont 复制是白跑。
                scaling.release(self, fonts=False, slicer=slicer)
            slicer.tick()
        self._rendered_theme = chosen
        self._rendered_animation_theme = theme.animation_enabled()
        return chosen

    def _on_system_scheme_changed(self, *_):
        """系统配色变了：只有「跟随系统」档位才跟着动。

        显式选了浅色 / 深色的用户，意图优先于系统——这正是两个档位存在的意义，
        不能因为系统换了深色就把人硬拽过去。档位没变时 `apply_theme` 自己会短路，
        所以这里不必再比一次解析结果。
        """
        self._appearance_controller.system_changed()

    def _sync_appearance(self, *, force=False):
        controller = getattr(self, "_appearance_controller", None)
        if controller is not None:
            controller.refresh(force=force)

    def _on_appearance_changed(self, appearance):
        controller = self._appearance_controller
        self.preferences = merge_appearance(self.preferences, controller.committed)
        self._appearance_preview = controller.preview_preferences
        self._appearance_preferences = replace(
            appearance,
            show_elapsed=self.show_elapsed,
            show_usage=self.show_usage,
            show_thinking=self.show_thinking,
            stream_animation=getattr(self, 'stream_animation', True),
        )
        if getattr(controller, "_forcing", False):
            self._rendered_theme = None
        self.apply_theme(appearance.theme)
        self._apply_appearance(appearance, fields=controller.preview_fields,
                               live=controller.live_preview)
        builder = self._settings_builder
        sync = getattr(builder, "sync_saved_appearance", None)
        if callable(sync):
            sync(controller.committed)
        # 拖动中的中间态不必再核一遍壁纸：它读 QSettings，还会对壁纸文件做一次
        # stat——外观调节期间壁纸不可能被别的窗口换掉，逐帧核纯属白读。
        if not controller.live_preview:
            from codepulse.desktop.theme.desktop_background_state import apply_saved_background
            apply_saved_background(self)

    def _preview_appearance(self, preferences, changed_fields=None, *, live=False):
        """Keep the settings draft separate from committed preferences.

        `live=True` 是"用户正按着滑动条 / 步进按钮"的中间态。窗口据此走轻量档：
        只做看得见的那部分（面板重绘、气泡、滚动条），把对话区那棵长文本树留到
        松手后的一次完整落账——拖动时设置页正盖在它上面，重排它纯属白烧帧。
        """
        self._appearance_controller.preview(self, preferences, changed_fields, live=live)

    def _apply_appearance(self, preferences, fields=None, *, live=False):
        """把一份外观落到窗口上。

        `fields` 是"本次真正改动的字段"（`None` = 整份重来，空集 = 这次没变）。以前不管
        改哪一项都走完整路径，于是**拖玻璃不透明度**也会把每条消息的富文本重排一遍
        ——这才是滑动卡顿的根。现在只有字体类改动才碰文本，其余各走各的便宜分支。
        """
        # 传进来的多半是 `controller.effective`——一份只由 `APPEARANCE_FIELDS` 拼出来
        # 的"外观快照"。`show_elapsed` / `show_usage` / `show_thinking` 属于"怎么显示"
        # 而非"长什么样"，不在 `APPEARANCE_FIELDS` 里，快照里带的是控制器**构造时**的
        # 旧值（`refresh()` 也从不刷新它们）。消息只在 `ChatMessage.apply_appearance`
        # 里读 `show_elapsed`，不把窗口自己的真实值盖回去，"关掉显示耗时"就永远落不到
        # 任何一条消息上——这正是 `test_ui_audit_fixes` 里那条用例在断的东西。
        preferences = replace(preferences, show_elapsed=self.show_elapsed,
                              show_usage=self.show_usage,
                              show_thinking=self.show_thinking,
                              # `stream_animation` 同样不在 APPEARANCE_FIELDS 里：
                              # 外观快照带的是控制器构造时的旧值，不盖回去的话
                              # "关掉流式动效"永远落不到流式渲染上。
                              stream_animation=getattr(self, 'stream_animation', True))
        self._appearance_preferences = replace(preferences)
        # 只有 `None` 才等于"整份外观重来"。空集是明确的"这次一个外观字段都没变"
        # ——`controller.preview_fields` 现在按上一次通知求差，落盘和关页都会走到
        # 这里；把空集当完整路径，等于每次关设置页都把所有消息重排一遍。
        if fields is not None and not fields:
            return
        full = fields is None or "theme" in fields
        fonts_changed = fields is None or bool(fields & {"chat_font_size", "chat_font_family"})
        if fonts_changed:
            from codepulse.desktop.theme.desktop_scaling import apply_font_size
            apply_font_size(self, preferences.chat_font_size)
        # 容器部分（滚动条、边距）永远当场生效；逐条重排消息由 `live` 决定。
        # smooth 与 apply_theme 同一份判断：对话进行中时逐条重贴也切片，别把
        # 圆环/忙线堵在事件队列里。
        self.transcript.apply_appearance(
            self._appearance_preferences, None if full else fields,
            live=live, smooth=self._theme_smooth_requested())
        if full or 'scrollbar_width' in fields:
            self.file_workspace.sync_scrollbars(preferences.scrollbar_width)
            self._sync_transcript_right_chrome()
        automation = self._automation_page
        if automation is not None:
            automation.detail.apply_appearance(
                self._appearance_preferences, None if full else fields, live=live)
        # 拖动中的中间态若输入框不可见（设置页嵌在 main_stack 里就是这种情况），
        # 就不必为它重贴一次样式表——setStyleSheet 会触发整棵子树的样式重抛光。
        if (fonts_changed or full) and not (live and not self.input.isVisible()):
            if fonts_changed:
                self.input.setProperty("codepulseAbsoluteTypography", True)
                font = text_font(preferences.chat_font_size, family=preferences.chat_font_family, scaled=False)
                self.input.setFont(font)
            # 字号和白卡墨色必须同一条 setStyleSheet 路径（见 _apply_input_surface_style）。
            self._apply_input_surface_style(preferences.chat_font_size)
            if fonts_changed:
                # 字号变了行高就变了，单行基准高度和最大行数都要重新折算。
                self.input.sync_height()
        if self._theme_reveal is None:
            self.main_panel.update()
            self.stage.update()
            self.file_workspace.update()

    # ── 账号 ────────────────────────────────────────────────────────────
    def account_store(self):
        return self._account_store

    def current_account(self):
        if getattr(self, "_account_reauth_required", False):
            return None
        store = self._account_store
        return store.current() if store is not None else None

    def sign_in(self):
        """点「登录」直接打开浏览器，后台接收授权后切目录并重建窗口。

        登录前后是**两套用户态目录**（游客留在根目录，身份有自己的 `users/<id>/`），
        而窗口里几乎所有状态都是构造时按目录读出来的（设置、会话列表、信任库、
        项目注册表……）。就地改这些对象比重建窗口更容易漏，所以走重建。
        """
        store = self._account_store
        if store is None:
            self._set_status("当前没有账号层，无法登录", timeout_ms=2600)
            return
        from codepulse.desktop.settings.desktop_login import BrowserLogin

        login = self._browser_login
        if login is None:
            login = BrowserLogin(store, self)
            login.status.connect(lambda text: self._set_status(text, timeout_ms=5200))
            login.failed.connect(lambda text: self._set_status(text, timeout_ms=8000))
            login.changed.connect(self._sync_browser_login)
            login.succeeded.connect(self._finish_browser_login)
            self._browser_login = login
        login.start()

    def _sync_browser_login(self):
        login = self._browser_login
        self.sidebar_navigation.account_chip.set_login_pending(login is not None and login.running)

    def _on_account_session_changed(self, session):
        self._account_reauth_required = False
        self.sidebar_navigation.account_chip.set_state(session.account if session is not None else None)

    def _on_account_session_expired(self):
        self._account_reauth_required = True
        self._pending_login_account = None
        timer = self._login_switch_timer
        if timer is not None:
            timer.stop()
        popup = self.sidebar_navigation.account_chip.popup
        if popup is not None:
            popup.close()
        self.sidebar_navigation.account_chip.set_state(None)
        self._set_status("登录状态已过期，请从账号菜单重新登录。", timeout_ms=8000)

    def _finish_browser_login(self, account):
        self._account_reauth_required = False
        self._pending_login_account = account
        if self._login_switch_is_safe():
            self._apply_pending_login()
            return
        self.sidebar_navigation.account_chip.set_state(account)
        self._set_status("登录成功，当前任务结束后会自动切换账号。", timeout_ms=8000)
        timer = self._login_switch_timer
        if timer is None:
            timer = QTimer(self)
            timer.setInterval(750)
            timer.timeout.connect(self._apply_pending_login)
            self._login_switch_timer = timer
        timer.start()

    def _login_switch_is_safe(self):
        from codepulse.background import background_hub
        return (not self.busy and not any(run.running for run in self.session_runs.runs.values())
                and not background_hub().has_active_tasks()
                and not any(backend.background_active() for backend in self._project_backends.values()))

    def _apply_pending_login(self):
        account = getattr(self, "_pending_login_account", None)
        if account is None or not self._login_switch_is_safe():
            return
        timer = self._login_switch_timer
        if timer is not None:
            timer.stop()
        self._pending_login_account = None
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self._relaunch(account)

    def switch_account(self, target):
        """切到另一个身份（同一个人在不同企业下）：换令牌 → 换目录 → 重建窗口。"""
        store = self._account_store
        if store is None or target is None:
            self._set_status("当前没有账号层，无法切换账号", timeout_ms=2600)
            return
        from codepulse.account import AuthError, describe_error

        try:
            session = store.auth.switch_account(target)
        except AuthError as exc:
            self._set_status(describe_error(exc), timeout_ms=3600)
            return
        self._relaunch(session.account)

    def sign_out(self):
        """退出登录：清会话 → 关窗 → 回根目录 → 以游客身份重建窗口。

        不再顺手弹登录窗：没登录也能用，退出登录不该把人关在门外。
        """
        from codepulse.account import deactivate
        store = self._account_store
        if store is None:
            self._set_status("当前没有账号层，无法退出登录", timeout_ms=2600)
            return
        self._pending_login_account = None
        timer = self._login_switch_timer
        if timer is not None:
            timer.stop()
        store.sign_out()
        deactivate(store.root)
        self._relaunch(None)

    def _relaunch(self, account):
        """账号层变了：关窗 → 切目录 → 按新身份重建一扇窗口。

        在进程内重建而不是重启进程：重启会撞上单实例守卫——新进程启动时旧进程
        还持有互斥体，新进程会去激活旧窗口然后自己退出，用户看到的是"点了登录，
        应用直接没了"。关窗前先把 `quitOnLastWindowClosed` 关掉，否则关掉最后
        一扇窗的那一瞬间 Qt 就已经排好了退出事件。
        """
        from codepulse.account import activate, deactivate, seed_guest_config
        store = self._account_store
        if store is None:
            self._set_status("当前没有账号层，无法切换账号", timeout_ms=2600)
            return
        app = QApplication.instance()
        previous = app.quitOnLastWindowClosed()
        app.setQuitOnLastWindowClosed(False)
        try:
            self.close()
            if account is None:
                deactivate(store.root)
                seed_guest_config(store.root)
            else:
                activate(account, root=store.root)   # 首次登录会顺手搬走游客数据
            window = SilverDesktopApp(PROJECT_ROOT, start_on_home=True,
                                      account_store=store)
            window.show()
            persistence_error = store.auth.persistence_error
            if persistence_error:
                window._set_status(persistence_error, timeout_ms=10000)
        finally:
            app.setQuitOnLastWindowClosed(previous)
        self.deleteLater()

    def open_settings(self, category=None):
        """打开/收起设置页；给了分类就**直接落到那一页**。

        `category` 可以是分类名（``"profile"``）或下标。两处细节：

        * 已经开着设置页时不再"先关再开"——关掉会丢掉正在编辑的草稿，而用户
          的意图是"跳到个人资料"，不是"重新进设置"；
        * 首次打开走 ``QTimer.singleShot(0, ...)``，分类名先记在
          ``_pending_settings_category``，等页面建好再切过去。
        """
        if category is not None:
            if getattr(self._settings_dialog, '_plugin_id', None):
                self._plugin_return = False
                self._close_settings_page()
            if self._settings_dialog is not None:
                self._show_settings_category(category)
                self._settings_dialog.showNormal()
                self._settings_dialog.raise_()
                self._settings_dialog.activateWindow()
                return
            self._pending_settings_category = category
            QTimer.singleShot(0, self, self._open_settings_now)
            return
        if self._settings_dialog is not None:
            self._settings_dialog.close()
            return
        # Opening from a fresh event-loop turn avoids a nested loop on the stack.
        QTimer.singleShot(0, self, self._open_settings_now)

    def _show_settings_category(self, category):
        """把已开的设置页切到某个分类；页面还没建好就是一次空操作。"""
        builder = self._settings_builder
        if builder is None:
            return False
        show = (getattr(builder, "show_named_category", None) if isinstance(category, str)
                else getattr(builder, "show_category", None))
        return bool(show(category)) if callable(show) else False

    def _resume_automation_if_configured(self) -> None:
        if self._closing:
            return
        from codepulse.desktop.automation.desktop_automation import resume_service_if_configured
        resume_service_if_configured(self)

    def _close_auxiliary_pages(self) -> None:
        if self._plugins_active or self._plugins_page is not None:
            from codepulse.desktop.settings.desktop_plugins import close_plugins
            close_plugins(self)
        else:
            self._plugins_active = False
        if self._automation_active:
            from codepulse.desktop.automation.desktop_automation import close_automation
            close_automation(self)

    def _open_settings_now(self):
        if self._closing or self._settings_dialog is not None:
            return
        plugin_id = getattr(self, "_pending_plugin_config", None)
        self._pending_plugin_config = None
        if plugin_id:
            self._close_auxiliary_pages()
        self._sync_appearance()
        settings_project = self.project
        try:
            builder = desktop_panels.SettingsDialog(self)
            if plugin_id == "transparent-theme":
                from codepulse.desktop.settings.desktop_transparent_plugin import build_transparent_page
                dialog = build_transparent_page(builder)
            else:
                dialog = builder.build()
        except Exception as exc:
            self._appearance_controller.finish(self)
            # 建页失败就别把「下次打开要跳到个人资料」挂在那里：下次用户按 Ctrl+,
            # 会因为这条残留的待跳转而莫名其妙地落在另一页。
            self._pending_settings_category = None
            self._set_status(f"打开设置失败：{type(exc).__name__}: {exc}")
            return
        self._settings_dialog = dialog
        self._settings_builder = builder
        pending = getattr(self, "_pending_settings_category", None)
        self._pending_settings_category = None
        if pending is not None:
            self._show_settings_category(pending)
        self.sidebar_navigation.settings_destination.setChecked(not bool(plugin_id))
        embedded = not dialog.isWindow()
        if embedded:
            # 设置页嵌进右侧内容区（main_stack），左侧导航栏**保持可见**：改设置时
            # 仍要看得到会话 / 空间树，而不是让设置页撑满整个窗口。原先这里会隐藏
            # 侧边栏，窗口越宽设置页越像一张独立全屏页。
            # 右侧区域变窄后由 `SettingsPage.resizeEvent` 自动进入紧凑档（收窄导航、
            # 隐去预览栏），窄窗口下也不会挤成一团。
            self.main_stack.addWidget(dialog)
            self.main_stack.setCurrentWidget(dialog)

        def commit_preferences():
            if self.project != settings_project:
                dialog.show_save_error("当前项目已改变，请重新打开设置。")
                return False
            preferences = builder.result()
            fields = builder.result_changed_fields()
            models_changed = builder.providers_changed()
            if models_changed and self._persist_provider_changes(builder) is None:
                dialog.show_save_error(self.status.text())
                return False
            if models_changed:
                # Editing/removing a model can change its identity while its
                # numeric position stays the same.
                fields = set(fields) | {"provider_index"}
            if not self._apply_settings(preferences, changed_fields=fields, announce=False):
                dialog.show_save_error(self.status.text())
                return False
            if builder.background_changed():
                if not self._apply_background_selection(builder.result_background()):
                    dialog.show_save_error(self.status.text())
                    return False
                self._apply_background_layout(*builder.result_background_layout())
            elif builder.background_layout_changed():
                self._apply_background_layout(*builder.result_background_layout())
            # 设置项即改即存：每次成功落盘后把基线推进到新值，下一次比较
            # 只看这一改动的字段（见 docs/theme-settings.md）。
            builder.mark_committed(self.preferences)
            return True
        dialog.commit_preferences = commit_preferences

        def finished(result):
            # Ignore late signals from a settings page that has been replaced.
            if self._settings_dialog is not dialog:
                return
            # 合流的预览定时器可能还挂着一次未落的草稿；先摘掉，免得它在本页
            # 已经关闭之后又把旧草稿推给窗口。
            stop_preview = getattr(builder, "_stop_preview", None)
            if callable(stop_preview):
                stop_preview()
            self._settings_dialog = None
            self._settings_builder = None
            self.sidebar_navigation.settings_destination.setChecked(False)
            if embedded:
                self.main_stack.setCurrentWidget(self.chat_panel)
                self.main_stack.removeWidget(dialog)
                QTimer.singleShot(0, self, self._layout_stage)
            dialog.deleteLater()
            self._appearance_controller.finish(self)
            self.reference_chrome.sync()
            if plugin_id and getattr(self, "_plugin_return", True):
                QTimer.singleShot(0, self, lambda: self._open_plugins()
                                 if self._settings_dialog is None and self._plugin_return else None)

        self._plugin_return = bool(plugin_id)
        dialog.finished.connect(finished)
        self.reference_chrome.sync()
        dialog.show()
        dialog.raise_()
        if dialog.isWindow():
            dialog.activateWindow()

    def _apply_settings(self, preferences, *, changed_fields=None, announce=True):
        if self.providers and (changed_fields is None or "provider_index" in changed_fields):
            index = min(max(preferences.provider_index, 0), len(self.providers)-1)
            preferences = replace(preferences, provider_index=index,
                                  provider_key=model_key(self.providers[index]),
                                  provider_source=str(self._model_config_path()))
            if changed_fields is not None:
                changed_fields = set(changed_fields) | {"provider_key", "provider_source"}
        try:
            desktop_panels.save_window_preferences(
                self.project, preferences, settings=self._settings, changed_fields=changed_fields)
        except OSError as exc:
            self._set_status(f"保存设置失败：{exc}")
            return False
        self.preferences = desktop_panels.load_window_preferences(
            self.project, len(self.providers), settings=self._settings, persist=False)
        self._appearance_controller.refresh()
        self._restore_preferences(changed_fields=changed_fields, refresh_appearance=False)
        # 即改即存时不再逐次弹"设置已保存"：改动本身就看得出来，刷状态栏反而是噪音。
        # 这里回落到常规内容（用量文本 / 空），顺手把上一条通知和它的定时器清掉。
        self._set_status("设置已保存" if announce else "", timeout_ms=3000 if announce else 0)
        return True

    def _permission_changed(self, index):
        mode = self.permission_menu.itemData(index)
        if not mode:
            return
        self.permission_mode = mode
        self._persist_preferences(permission_mode=self.permission_mode)
        if self.busy:
            self._sync_running_permission_mode(mode)
            title = PERMISSION_SHORT_TITLES.get(mode, mode)
            self._set_status(f"已切换到{title}，后续工具调用立即生效", timeout_ms=3200)

    def _sync_running_permission_mode(self, mode):
        if self.plan_mode:
            return
        run = self.session_runs.current()
        if run is not None and run.running:
            runner = run.runner
            if getattr(runner, "plan_mode", False):
                return
            runner.permission_mode = mode
            live = getattr(runner, "live_permission", None)
            if live is not None:
                loop = getattr(runner, "loop", None)
                if loop is not None and loop.is_running() and not loop.is_closed():
                    loop.call_soon_threadsafe(live.set_mode, mode)
                else:
                    live.set_mode(mode)
            return
        live = self.live_permission
        if live is not None and getattr(live, "mode", None) != "plan":
            live.set_mode(mode)

    # ── 斜杠命令 ──────────────────────────────────────────────
    def _dispatch_command(self, text: str):
        """Handlers run in a worker thread and answer through the drain queue."""
        self.prompt_history, changed = prompt_history.append_memory(self.prompt_history, text)
        self.input.history = self.prompt_history
        if changed:
            self._enqueue_persist(prompt_history.save, self.project / ".codepulse", list(self.prompt_history))
        threading.Thread(
            target=run_command,
            args=(text, self.command_registry, self.command_ui),
            daemon=True,
        ).start()

    def _command_output(self, text, is_error=False):
        if not text:
            return
        active = self.transcript.current if self.busy else None
        self.transcript.start_message("assistant", literal=True)
        self.transcript.current.append(text.rstrip() + "\n", "error" if is_error else "command")
        if active is not None and not active.literal:
            self.transcript.current = active
        self.transcript.set_busy(self.busy)
        self._schedule_status_reset()

    def _notice(self, text, error=False):
        if not text:
            return
        if error:
            self._command_output(text, is_error=True)
            return
        reply = self.transcript.current
        if reply is not None and reply.role == 'assistant' and not reply.literal:
            reply.add_activity().add_notice(text)
        else:
            self._set_status(text, timeout_ms=6000)

    def _schedule_status_reset(self):
        if not self.busy:
            self._refresh_usage()

    def _command_completions(self, text):
        if self.busy:
            return []
        return completion_candidates(self.command_registry, text)

    def _apply_permission_mode(self, mode):
        notice = legacy_permission_notice(mode)
        if notice:
            # 用户明确点名过这一档：不能静默换成默认还回一句"已切换"。
            self._notice(notice, error=True)
            return False
        mode = desktop_permission_mode(mode)
        if mode == "plan":
            if not self.plan_mode:
                self._toggle_plan_mode()
            return True
        titles = {value: title for title, value, _description, _icon in PERMISSION_CHOICES}
        if mode not in titles:
            return False
        if self.plan_mode:
            self._toggle_plan_mode()
        for index in range(self.permission_menu.count()):
            if self.permission_menu.itemData(index) == mode:
                self.permission_menu.setCurrentIndex(index)
                break
        self.permission_mode = mode
        self._set_status(f"权限模式：{titles[mode]}")
        return True

    def _resume_from_command(self, arguments):
        return self.conversation_view._resume_from_command(arguments)

    # ── 会话资源：运行时 / 记忆 / Hook / 检查点 ────────────────
    def _reset_session_resources(self):
        """Bind project resources and a fresh runtime to the current session."""
        self._flush_persistence()
        self.memory_manager = MemoryManager(self.project)
        self.instruction_text = load_instructions(self.project)
        self.hook_engine, self.pending_hook_rules = self._load_session_hooks()
        if self.pending_hook_rules and hasattr(self, "_status_timer"):
            names = "、".join(f"{rule.name}({rule.action.type})" for rule in self.pending_hook_rules)
            self._set_status(
                f"项目带 {len(self.pending_hook_rules)} 条未确认的 hooks，已停用：{names}；"
                "输入 /hooks 查看详情，/hooks allow <名称> 确认", timeout_ms=10000)
        menu = getattr(self, "permission_menu", None)
        if menu is not None:
            # 换项目后重新检查，但不打断用户；每个项目只自动弹一次。
            QTimer.singleShot(0, menu, lambda: menu.review_pending(automatic=True))
        self.session_controller.bind(self.project, self.conversation, hook_engine=self.hook_engine)
        # 新会话重新武装 SessionEnd：关闭窗口时它最多派发一次。
        self._session_ended = False
        # SessionStart 还没派发过——它在"本会话第一次提交"时随拦截判定一起跑，
        # 这样注入的 prompt 一定落在第一个请求里，也不给构造窗口就起 worker 线程。
        self._session_hooks_started = False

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
        return self._command_handlers.confirm(title, detail, accept_text)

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

    def _refresh_usage(self):
        ring = self.context_ring
        if ring is not None:
            ring.refresh()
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
        if phase == "before":
            self._stage_status("正在压缩上下文")
            self._set_status("正在压缩上下文，可随时停止…")
            self._notice(f"{trigger}压缩上下文：当前约 {compact.before:,} tokens，正在生成摘要…")
        elif phase == "after":
            self._stage_status("等待模型响应")
            self._refresh_usage()
            # 卡片正开着就当场重画：压缩刚发生，标题右侧的次数和上面的用量都变了，
            # 等用户重新悬停才更新会让人以为没压成功。
            ring = self.context_ring
            if ring is not None and ring.popup.isVisible():
                ring.show_popup()
            self._notice(f"{trigger}压缩完成：{compact.before:,} → {compact.after:,} tokens")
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
    def _rewind_to_checkpoint(self, snap_idx, target_content, target_images): return self._edit_rewind._rewind_to_checkpoint(snap_idx, target_content, target_images)
    def _recall_rewind(self, snap_idx, restore_files): return self._edit_rewind._recall_rewind(snap_idx, restore_files)
    def _recall_truncate(self, index): return self._edit_rewind._recall_truncate(index)
    def _finish_rewind(self, messages, changes): return self._edit_rewind._finish_rewind(messages, changes)
    def _enter_message_edit(self, message, target_content, target_images): return self._edit_rewind._enter_message_edit(message, target_content, target_images)
    def _cancel_message_edit(self, restore=True): return self._edit_rewind._cancel_message_edit(restore)
    def send(self):
        prompt = self.input.toPlainText().strip()
        if self._document_imports.pending_paths():
            self._set_status("正在读取附件，请等待文档读取完成后发送…")
            return
        if self._input_locked:
            self._set_status("正在执行 Skill，请稍候…")
            return
        if prompt.startswith("/"):
            self.input.clear()
            self._input_changed()
            self._dispatch_command(prompt)
            return
        if self.busy:
            if prompt or self._attached_files or self._attached_images:
                self._dispatch_busy_prompt(prompt)
            return
        if not prompt and not self._attached_files and not self._attached_images:
            return
        draft = self.input.toPlainText()
        if not prompt:
            prompt = "请查看我添加的图片或文件。"
        self.input.clear()
        self._input_changed()
        self._submit(prompt, draft=draft)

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

    def _retry_failed_reply(self, message):
        if (self.busy or self._input_locked or self._editing_message is not None
                or not self.transcript.messages or self.transcript.messages[-1] is not message
                or not hasattr(message, 'failure_card')
                or message.failure_card.retry_button.isHidden()):
            return
        self._resume_failed_turn()

    def _resume_failed_turn(self):
        """只补发最后一个请求：不新增用户消息，也不重跑已完成的工具。

        以前这里是 `_submit('继续上次未完成的任务。')`——等于把「继续」当成一句
        新的用户输入，模型看到的历史里凭空多出一条指令，工具轮次、首字延迟、
        提示词 Hook 全部重来一遍。成熟的客户端只做一件事：把刚才那个请求再发一次。

        失败那一轮会在历史末尾留下一条 assistant 占位（可能空、可能带半截正文
        或工具调用）。它必须摘掉，否则模型会以为自己已经答过，接着往下编。工具
        结果保留——断在工具之后时，重发的请求正好从工具结果接着走。
        """
        history = self.conversation.history
        last = history[-1] if history else None
        if last is not None and last.role == 'assistant' and (last.turn_status == 'failed' or last.turn_error):
            self.conversation.replace_messages(history[:-1])
        # 输入框草稿、未发送的附件都不碰：它们属于用户，不属于这次重发。
        self._set_chat_mode(True)
        self._start_message('assistant')
        self._launch_turn()

    def _submit(self, prompt: str, draft: str = "", *, include_attachments=True, extra_context: str = ""):
        """Run one user turn; the caller has already decided the text.

        有会话级 Hook 时先走一段 worker 上的判定（SessionStart + 拦截类
        UserPromptSubmit），判定通过才真正开轮；判定期间 `busy` 为真，界面不会
        被卡住，也不会被重复提交。`draft` 只在被拦下时用来把输入框恢复原样。
        """
        if self.busy or not prompt:
            return
        monitor = self._model_config_watch
        if monitor is not None:
            monitor.check_now()
        from codepulse.desktop.chat.desktop_clarification import close_question
        close_question(self)
        events = self._prompt_gate_events()
        if events:
            self._hold_prompt_for_gate(
                prompt, events, draft, include_attachments=include_attachments, extra_context=extra_context,
            )
            return
        self._begin_turn(prompt, include_attachments=include_attachments, extra_context=extra_context)

    def _prompt_gate_events(self) -> tuple[HookEvent, ...]:
        """开轮之前必须同步拿到判定的事件；没有规则时返回空（完全跳过）。

        `UserPromptSubmit` 是拦截类事件（`hook/event.py` 的 BLOCKING_EVENTS）：
        它的语义就是"在这条输入进入对话之前说不"，所以必须在 add_user 之前跑完，
        而且**每次提交都要跑**。`SessionStart` 同一个会话只补一次——桌面端一个
        进程里可以反复切会话，把"会话开始"锚在**本会话的第一轮提交**上，注入的
        prompt 才能落进第一个请求，也不必因为构造了个窗口就起 worker 线程。
        """
        events: list[HookEvent] = []
        if not self._session_hooks_started and self._has_hook_rules(HookEvent.SESSION_START):
            events.append(HookEvent.SESSION_START)
        if self._has_hook_rules(HookEvent.USER_PROMPT_SUBMIT):
            events.append(HookEvent.USER_PROMPT_SUBMIT)
        return tuple(events)

    def _hold_prompt_for_gate(self, prompt: str, events: tuple[HookEvent, ...], draft: str, *,
                              include_attachments=True, extra_context: str = "") -> None:
        """把提交挂起，交 worker 循环判定；结果由 _drain 收回继续。

        判定要跑用户脚本，不能在 GUI 线程上等。这里用 run_coroutine_threadsafe
        把判定排到共享 worker 循环上，回调在线程里把结果放进 messages 队列——
        与整轮请求走的是同一条通道，不需要额外线程。
        """
        self._pending_prompt = (prompt, draft, include_attachments, extra_context)
        self.busy = True
        self._turn_started = time.monotonic()
        self.send_button.setEnabled(False)
        overview = getattr(self, "overview_store", None)
        if overview is not None:
            overview.on_turn_state_sync()
        if HookEvent.USER_PROMPT_SUBMIT in events:
            self._set_status("正在检查提示词策略…")
        if HookEvent.SESSION_START in events:
            # 同步置位：判定在跑的时候用户可能再次提交，不能让 SessionStart 发两遍。
            self._session_hooks_started = True
        self.session_runs.start_gate(prompt, events, draft)

    async def _run_prompt_gate(self, prompt: str, events: tuple[HookEvent, ...]):
        """按顺序派发判定事件；被拦下就返回那个 DispatchResult，否则返回 None。"""
        for event in events:
            extra = {"prompt": prompt} if event is HookEvent.USER_PROMPT_SUBMIT else {}
            result = await self._dispatch_hook(event, **extra)
            if event is HookEvent.USER_PROMPT_SUBMIT and result.blocked:
                return result
        return None

    def _finish_prompt_gate(self, blocked) -> None:
        """判定回收：放行则开轮，被拦则退回输入框并如实说明。"""
        pending = self._pending_prompt
        run = self.session_runs.current()
        staged = run.gate.get('staged_message') if run is not None and run.gate else None
        self.session_runs.finished()
        self._pending_prompt = None
        self.busy = False
        # 输入框此刻是空的（提交时已清），别再硬启用一枚点不动的发送钮。
        self._input_changed()
        if pending is None or blocked is not None:
            overview = getattr(self, "overview_store", None)
            if overview is not None:
                overview.on_turn_state_sync()
        if pending is None:
            return
        prompt, draft, include_attachments, *rest = pending
        extra_context = rest[0] if rest else ""
        if staged is not None:
            if blocked is not None:
                staged.kind = 'held'
                self._pending_prompt_queue.appendleft(staged)
                self._sync_pending_messages()
                self._notice(blocked.blocked_result(), error=True)
                return
            files, images = self._attached_files, self._attached_images
            self._attached_files, self._attached_images = dict(staged.files), dict(staged.images)
            try:
                self._begin_turn(prompt)
            finally:
                self._attached_files, self._attached_images = files, images
                self._refresh_attachments()
            return
        if blocked is not None:
            self._set_status("")
            if draft:
                # 与 TUI 一致：拦下时不消费输入框内容，用户改完可以直接重发。
                self.input.setPlainText(draft)
                self._input_changed()
            self._notice(blocked.blocked_result(), error=True)
            return
        self._begin_turn(prompt, include_attachments=include_attachments, extra_context=extra_context)

    def _begin_turn(self, prompt: str, *, include_attachments=True, extra_context: str = ""):
        """实际开一轮：写历史、起后台任务。调用方已决定文本。"""
        self.prompt_history, changed = prompt_history.append_memory(self.prompt_history, prompt)
        self.input.history = self.prompt_history
        if changed:
            self._enqueue_persist(prompt_history.save, self.project / ".codepulse", list(self.prompt_history))
        file_context = json.dumps(
            [{"path": path, "content": content} for path, content in self._attached_files.items()],
            ensure_ascii=False,
        ) if include_attachments and self._attached_files else ""
        context_parts = []
        if self.goal_text:
            context_parts.append("用户设定的长期任务目标：\n" + self.goal_text)
        if file_context:
            context_parts.append("用户添加的文件：\n" + file_context)
        if extra_context:
            context_parts.append(extra_context)
        self._turn_attachment_context = "\n\n".join(context_parts)
        editing_fork = self._editing_message is not None
        if editing_fork:
            index = self._editing_message.history_index
            original_context = self.conversation.history[index].attachment_context
            if original_context:
                extra = self._turn_attachment_context
                self._turn_attachment_context = original_context + ("\n\n" + extra if extra and extra not in original_context else "")
            self.conversation = Conversation.from_messages(self.conversation.history[:index])
            # Editing forks the conversation into a brand new session.
            self._reset_session_resources()
            self.session_id = None
            self._cancel_message_edit(restore=False)
            self._render_conversation()
        if self.session_id is None:
            # The runtime owns the id so compaction archives and spooled tool
            # results land in the same session directory we save to.
            self.session_id = self.context_runtime.session_id
        if not any(message.role == "user" for message in self.conversation.history):
            self._set_chat_title(prompt)
        answering_input = (
            not editing_fork
            and (
                self._turn_outcome == 'needs_input'
                or (bool(self.conversation.history)
                    and self.conversation.history[-1].role == 'assistant'
                    and self.conversation.history[-1].turn_status == 'needs_input')
            )
        )
        previous_assistant = (
            next((m for m in reversed(self.transcript.messages) if m.role == 'assistant'), None)
            if answering_input else None
        )
        resuming_head = ((previous_assistant.turn_head or previous_assistant)
                         if previous_assistant is not None else None)
        if include_attachments and self._attached_images:
            resolved_images = self._resolve_images_dict(self._attached_images)
            if resolved_images is None:
                return
            submitted_images = list(resolved_images.values())
        else:
            submitted_images = []
        self.session_controller.submit_user(prompt, images=submitted_images,
                                            attachment_context=self._turn_attachment_context, defer_checkpoint=True)
        # Only an accepted user message starts the conversation. Draft edits
        # and a prompt still waiting at a hook gate keep the project row.
        self._set_chat_mode(True)
        sent = self.conversation.history[-1]
        row = self._start_message("user", prompt, created_at=sent.created_at,
                                  history_index=len(self.conversation.history)-1,
                                  suppress_footer=answering_input,
                                  clarification_reply=answering_input)
        row.set_images(sent.images)
        row.set_files(extract_attached_file_paths(sent.attachment_context))
        if include_attachments:
            self._attached_files.clear()
            self._attached_images.clear()
            self._refresh_attachments()
        if resuming_head is not None:
            self._start_message("assistant", supersede=False, continuation=True, turn_head=resuming_head)
            self._launch_turn(resuming_head=resuming_head)
        else:
            self._start_message("assistant")
            self._launch_turn()

    def _launch_turn(self, *, resuming_head=None):
        """Start a worker without re-appending an already submitted user message."""
        self.session_controller.prepare_turn()
        # 本轮用哪份模型配置在这里冻结：运行中允许换模型，但那只对下一轮生效。
        self._turn_provider_config = self._effective_provider_config(self.providers[self.provider_index])
        self.busy = True
        self._keep_animating()
        self.transcript.set_busy(True)
        self._cancel_requested.clear()
        prior_elapsed = (resuming_head.activity.elapsed
                         if resuming_head is not None and resuming_head.activity is not None else 0)
        self._turn_started = time.monotonic() - prior_elapsed
        self._steering_segments.clear()
        self._steering_rows.clear()
        self._steering_cut.clear()
        self._stage("正在连接模型")
        self._turn_outcome = ''
        self._last_error = ""
        self._stopped = False
        if resuming_head is not None and resuming_head.activity is not None:
            resuming_head.activity.resume_from_input(self._turn_started)
        self.transcript.start_activity(self._turn_started, continuation=resuming_head is not None)
        # 开轮时输入框已清空 → 停止钮；若还有草稿（队列续发留下的），留给下一句。
        self._input_changed()
        self._set_status("")
        overview = getattr(self, "overview_store", None)
        if overview is not None:
            overview.on_turn_started()
        self.session_runs.start()

    # ── 团队窗口与队员消息（ch15）──────────────────────────────
    def _queue_team_message(self, text):
        """队员消息先攒着，等本轮结束再唤醒 Lead。"""
        if not text:
            return
        self._pending_team_messages.append(text)
        self._flush_team_messages()

    def _flush_team_messages(self):
        if self.busy or self._turn_outcome == 'needs_input' or not self._pending_team_messages:
            return
        text = "\n".join(self._pending_team_messages)
        self._pending_team_messages.clear()
        self._resume_turn_for_team(text)

    def _resume_turn_for_team(self, text):
        """队员的报告直接唤醒 Lead，不用用户再打一行字。

        刻意不走 `_submit`：队员消息不是用户输入，不该进提示词历史、也不该画成
        用户气泡。它作为一条 user 消息进对话（模型必须能看到），界面上只留一行
        提示说明这轮是谁触发的。
        """
        self.session_id = self.session_id or self.context_runtime.session_id
        self._set_chat_mode(True)
        self.conversation.add_user(text)
        self._start_message("assistant")
        self._launch_turn()
        self._stage_status("正在整理协作结果")
        activity = self.transcript.activity()
        activity.add_notice("已收到协作成员的结果，正在整理回复。")

    def _show_teams(self):
        """团队列表、成员进度与停止操作；对应终端版的 Ctrl+T。

        刻意用非模态 `show()` 而不是 `exec()`：队员是后台跑着的，团队窗口开着时
        对话还要能继续；`exec()` 会嵌一层事件循环，既挡住后续命令，也让测试没法
        在没有人工关窗的情况下走完。
        """
        existing = getattr(self, "teams_dialog", None)
        if existing is not None:
            existing.raise_()
            existing.activateWindow()
            return
        manager = getattr(self, "team_manager", None)
        if manager is None:
            self._command_output("当前没有团队运行时。", True)
            return
        try:
            dialog = GlassDialog(self)
        except RuntimeError:
            # 延后一拍开窗时窗口本体可能已被销毁（测试收尾常见）：安静放弃。
            return
        self.teams_dialog = dialog
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        dialog.finished.connect(lambda _code=0: setattr(self, "teams_dialog", None))
        dialog.setWindowTitle("CodePulse · 团队")
        dialog.set_responsive_size(680, 470, scale_ui_px=False, min_floor_w=340, min_floor_h=280)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(12)
        layout.addWidget(label("Agent Teams", font_size=20))
        layout.addWidget(label("队员由模型通过 TeamCreate / SpawnTeammate 建立；这里只做查看与停止。", "muted"))
        listing = QListWidget(dialog)
        detail = ChatPlainTextEdit(dialog)
        detail.setReadOnly(True)
        detail.setFont(text_font(14, mono=True))
        detail.setStyleSheet(
            f"font-family:{typography.font_css(mono=True)};"
            f" font-weight:{typography.font_weight(mono=True)}; font-size:14px;")
        detail.setFixedHeight(170)
        layout.addWidget(listing, 1)
        layout.addWidget(detail)
        actions = QHBoxLayout()
        actions.addStretch()
        actions.addWidget(button("优雅退出", lambda: self._stop_team_member(listing, pairs, False)))
        actions.addWidget(button("终止", lambda: self._stop_team_member(listing, pairs, True)))
        actions.addWidget(button("关闭", dialog.accept, "newChat"))
        layout.addLayout(actions)

        pairs: list = []

        def show_detail():
            index = listing.currentRow()
            if not pairs or index < 0 or index >= len(pairs):
                detail.setPlainText("")
                return
            _team, member = pairs[index]
            detail.setPlainText(
                f"角色：{member.agent_type or 'general-purpose'}\n"
                f"状态：{member.status}（{'运行中' if member.active else '空闲'}）\n"
                f"后端：{member.backend_type}\n"
                f"工作目录：{member.worktree_path or '共享项目目录'}\n"
                f"分支：{member.branch or '-'}\n"
                f"会话：{member.session_id or '-'}\n"
                f"任务：{member.task_id or '-'}\n\n"
                f"{(member.last_message or '（暂无消息）')[:1000]}"
            )

        def refresh():
            current = listing.currentRow()
            pairs.clear()
            for team in manager.list():
                for member in team.members.values():
                    if member.name != "lead":
                        pairs.append((team, member))
            listing.blockSignals(True)
            listing.clear()
            for team, member in pairs:
                activity = f" · {member.last_activity}" if member.last_activity else ""
                listing.addItem(
                    f"{team.name} / {member.name} · {member.status} · {member.tool_count} 次工具 · {member.tokens} tokens{activity}"
                )
            listing.blockSignals(False)
            if pairs:
                listing.setCurrentRow(min(max(current, 0), len(pairs) - 1))
            else:
                listing.addItem("当前没有队员；让 Agent 创建团队并派发任务。")
                listing.setCurrentRow(0)
            show_detail()

        listing.currentRowChanged.connect(lambda _row: show_detail())
        timer = QTimer(dialog)
        timer.timeout.connect(refresh)
        dialog.finished.connect(timer.stop)
        dialog.destroyed.connect(timer.stop)
        timer.start(int(TEAM_POLL_SECONDS * 1000))
        refresh()
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _stop_team_member(self, listing, pairs, force):
        index = listing.currentRow()
        if not pairs or index < 0 or index >= len(pairs):
            return
        team, member = pairs[index]
        manager = self.team_manager
        runtime = getattr(self, "team_runtime", None)

        async def stop():
            if force and runtime is not None:
                await runtime.stop_member(team, member)
            else:
                # 优雅退出走邮箱：让队员自己把当前工作收尾再停。
                await manager.send(team.name, "lead", member.name, "请结束当前工作并退出", type="shutdown_request")

        sink = self.messages.bind()

        def worker():
            try:
                future = asyncio.run_coroutine_threadsafe(stop(), self.worker_loop())
                future.result(timeout=TEAM_STOP_TIMEOUT)
            except Exception as exc:
                sink.put(events.CommandOutput(f"停止队员失败：{type(exc).__name__}: {exc}", True))

        threading.Thread(target=worker, name="team-stop", daemon=True).start()

    def _signal_drain_wake(self):
        with self._drain_wake_lock:
            if self._drain_wake_pending:
                return
            self._drain_wake_pending = True
        wake = getattr(self, "_queue_wake", None)
        if wake is not None:
            wake.wake.emit()

    def _schedule_drain(self):
        with self._drain_wake_lock:
            self._drain_wake_pending = False
        if self._closing:
            return
        timer = getattr(self, "_drain_timer", None)
        if timer is not None and not timer.isActive():
            timer.start(0)

    def _drain(self):
        return self.conversation_view._drain()

    def _show_permission(self, request, future, loop):
        from codepulse.desktop.chat.desktop_approval import ApprovalQueue
        if self._approvals is None:
            self._approvals = ApprovalQueue(self)
        self._approvals.add(request, future, loop)

    def stop(self):
        self._cancel_requested.set()
        self._stopped = True
        self._stage_status("正在停止")
        run = self.session_runs.current()
        if run is not None:
            run.runner.cancel()
        elif self.loop and self.task and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self.task.cancel)
        approvals = self._approvals
        if approvals is not None:
            approvals.cancel_all()

    def _end_session_hooks_for_switch(self) -> None:
        """切换 / 清空会话前把 SessionEnd 抓好再异步派发。

        payload 必须在换掉 session_id 之前抓——否则后台任务晚一步跑，看到的已经
        是新会话的标识。真没开始过的会话不派发，免得凭空造一个 SessionEnd。
        """
        if self.session_runs.current() is not None or not self._session_hooks_started:
            return
        self._spawn_hook_chain((HookEvent.SESSION_END, self._hook_payload(HookEvent.SESSION_END)))

    def new_chat(self, *, silent=False):
        if not self.busy:
            self._show_chat()
        return self.conversation_view.new_chat(silent=silent)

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
    def _set_project(self, project: Path, *, opened: bool, silent: bool = False, reveal_in_sidebar: bool = False, for_session: bool = False): return self._project_switch._set_project(project, opened=opened, silent=silent, reveal_in_sidebar=reveal_in_sidebar, for_session=for_session)
    def clear_project_selection(self, *, silent=False, reveal_in_sidebar=False): return self._project_switch.clear_project_selection(silent=silent, reveal_in_sidebar=reveal_in_sidebar)
    def closeEvent(self, event):
        session_events = getattr(self, "_account_session_events", None)
        if session_events is not None:
            session_events.close()
        timer = self._login_switch_timer
        if timer is not None:
            timer.stop()
        login = self._browser_login
        if login is not None:
            login.cancel()
        overview_ctrl = self.overview_controller
        if overview_ctrl is not None:
            overview_ctrl.shutdown()
        overview_store = getattr(self, "overview_store", None)
        if overview_store is not None:
            overview_store.shutdown()
        board = getattr(self, "background_board", None)
        if board is not None:
            # 后台任务属于这个会话，窗口关了就不该留孤儿进程。
            board.shutdown()
        # 面板只按**当前**会话清理；切换过项目/会话之后，别的会话的后台进程仍
        # 登记在同一个 hub 里。窗口关了它们同样不该活下来——按注册表全量收一次。
        from codepulse.background import background_hub

        background_hub().kill_all()
        self.session_runs.cancel_all()
        approvals = self._approvals
        if approvals is not None:
            approvals.cancel_all()
        monitor = self._model_config_watch
        if monitor is not None:
            monitor.close()
        from codepulse.desktop.chat.desktop_clarification import close_question
        close_question(self)
        self._document_imports.cancel_all()
        if self.busy:
            self.stop()
        thread = getattr(self, "_turn_thread", None)
        is_alive = getattr(thread, "is_alive", None)
        join = getattr(thread, "join", None)
        if callable(is_alive) and is_alive() and callable(join):
            # The worker saves the session in its finally block; wait briefly so
            # closing the window cannot drop the turn that is still running.
            join(timeout=3.0)
        for run in self.session_runs.runs.values():
            if run.thread is not None and run.thread is not thread and run.thread.is_alive():
                run.thread.join(timeout=3.0)
        # 退出前把没开始对话的「新任务」清掉——下次启动不该恢复出一条空会话。
        self._discard_blank_session()
        # 关窗前再记一次累计用量：本轮可能是被直接关掉的（没走到 Finished），
        # 而缓存区读数是重开会话时唯一无法本地重算的东西。
        self._persist_usage()
        self._flush_persistence(shutdown=True)
        self.session_controller.close(close_journals=True)
        self._remember_project_view()
        navigation = self.sidebar_navigation
        if navigation is not None:
            # 空间树展开态落盘（用户手势处已即时保存，这里兜住程序性展开）。
            navigation.save_expanded()
        if self._remember_geometry and not self._profile_stale():
            self._settings.setValue("geometry", self.saveGeometry())
            self._settings.sync()
        for selector in (self.provider_menu, self.permission_menu):
            if selector.popup is not None:
                selector.popup.close()
        self._closing = True
        app = QApplication.instance()
        if app is not None and getattr(self, "_app_filter_installed", False):
            app.removeEventFilter(self)
            self._app_filter_installed = False
        nav_resize = self.navigation_resize
        if nav_resize is not None:
            nav_resize.detach()
        relayout = self._compose_relayout
        if relayout is not None:
            relayout.stop()
        self.messages.on_put = None
        self._drain_timer.stop()
        self._light_timer.stop()
        self._status_timer.stop()
        self.file_workspace.shutdown()
        ring = self.context_ring
        if ring is not None:
            ring.hide_popup()
        self._plugin_return = False
        plugins = self._plugins_page
        if plugins is not None:
            plugins.timer.stop()
        settings = self._settings_dialog
        if settings is not None:
            settings.close()
        automation = self._automation_page
        if automation is not None:
            automation.close()
        loop = getattr(self, "_worker_loop", None)
        if loop is not None and not loop.is_closed():
            # Stop the shared worker loop so the process can exit cleanly;
            # background tasks only live in memory, like the terminal client.
            # SessionEnd + 异步 Hook 收尾跑在这个协程里，所以等待时间要盖住
            # _end_session_hooks 的收尾窗口（会话事件链 1.0s + wait_for_pending
            # 1.5s），否则脚本会被提前掐断。
            asyncio.run_coroutine_threadsafe(self._shutdown_worker_loop(), loop)
            thread = getattr(self, "_worker_thread", None)
            if thread is not None and thread.is_alive():
                thread.join(timeout=3.5)
        for viewer in list(self._viewers):
            viewer.close()
        self.session_controller.close()
        self.session_runs.close()
        controller = getattr(self, "_appearance_controller", None)
        if controller is not None:
            controller.detach(self)
            self._appearance_controller = None
        if self._system_scheme_signal is not None:
            try:
                self._system_scheme_signal.disconnect(self._on_system_scheme_changed)
            except (RuntimeError, TypeError):
                pass
        super().closeEvent(event)


def configure_desktop_gc(min_thresholds=(2000, 15, 30)):
    """Raise generational GC thresholds to prevent 100ms+ gen2 pauses in long sessions."""
    cur = gc.get_threshold()
    target = tuple(max(a, b) for a, b in zip(cur, min_thresholds))
    if target != cur:
        gc.set_threshold(*target)
    return gc.get_threshold()


def freeze_startup_gc():
    """Collect startup temporaries once and freeze long-lived startup objects out of Gen2 scans."""
    gc.collect()
    gc.freeze()


def main(*, account_store=None, startup_splash=None):
    """跑起桌面窗口。账号门禁与单实例守卫在 ``desktop_launch.main()`` 里。"""
    from codepulse.desktop.shell.desktop_launch import apply_app_icon, configure_windows_app_id

    configure_windows_app_id()
    configure_desktop_gc()
    typography.configure_high_dpi()
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("CodePulse")
    app.setStyle("Fusion")
    apply_app_icon(app)
    # 会话作用域要在启动画面之前定下来：splash 之后的窗口构造会立刻建会话控制器。
    from codepulse import sessions as session_store
    session_store.set_client(session_store.CLIENT_DESKTOP)
    # 用户字体目录（~/.codepulse/fonts/）里的字要先注册再设 app 字体，
    # 否则 FONT_STACK 里的主字体还不存在、这一轮会回退到雅黑。
    load_user_fonts()
    app.setFont(typography.control_font(15))

    # 单实例守卫与账号目录选择都在 `desktop_launch.main()`：守卫先于窗口，
    # 目录选择先于 `desktop_glass` 的导入（信任库路径是导入期算出来的）。
    #
    # 主窗口构造与 WebEngine 预热合计 2~3 s，这段时间先前是"点了没反应"。
    # 启动画面的交棒顺序不同（详见 desktop_boot_animation 的模块 docstring）：
    #   · 极简启动卡：先构造，构造完淡出切窗口；
    #   · 直接揭幕：独立渲染进程播放线稿、扫描和上色，主进程同时加载界面；
    #     主窗口完成绘制并对齐视频时钟后，原生启动窗口渐隐露出界面；
    #   · 影片模式：**先播满影片，片尾才构造**——两者同步阻塞同一个 GUI 线程，
    #     同时干只会互相拖累（早先版本因此黑屏 3 s、影片开头整段没画出来）。
    #
    # 主题也要在 splash 之前定下来：splash 的 paintEvent 按 typography 的当前
    # 档位取色，而全局默认是浅色。若等 SilverDesktopApp 构造到中途才设置，
    # splash 会先画成白卡、主题切到深色后再重绘一次，用户看到"白 → 深蓝"的
    # 突跳。这里先把已提交的主题读出来应用，第一帧就是正确档位。
    from codepulse.desktop.shell.desktop_panels import committed_theme
    from codepulse.desktop.settings.desktop_settings import open_desktop_settings

    # settings 实例留给启动画面工厂复用：视频动画的开关也存在同一份 INI 里。
    app_settings = None
    try:
        app_settings = open_desktop_settings()
        startup_theme = committed_theme(app_settings)
    except (OSError, RuntimeError):
        startup_theme = None
    if isinstance(startup_theme, str):
        theme.set_theme(startup_theme, app=app)

    from codepulse.desktop.shell import desktop_visual_shell as visual_shell
    from codepulse.desktop.shell.desktop_splash import SplashScreen

    create_boot_splash = visual_shell.create_startup_shell
    splash = startup_splash if startup_splash is not None else create_boot_splash(app_settings)
    if startup_splash is None and type(splash) is SplashScreen:
        splash.enable_isolated_renderer()
    splash.show()
    splash.bump(0.15)
    app.processEvents()
    def build_window(*, inside_loop: bool = False):
        """加载界面；独立揭幕进程在此期间继续播放。"""
        # Leave Chromium work until after the animated handoff. The minimal
        # splash retains prewarming before the translucent window shows.
        animated_startup = hasattr(splash, "when_ready")
        if not animated_startup and visual_shell.should_prewarm_webengine(app_settings):
            splash.bump(0.20, "正在预热渲染引擎…")
            from codepulse.desktop.workspace.desktop_workspace_browser import prewarm_web_engine
            prewarm_web_engine()

        try:
            splash.bump(0.30, "正在读取设置…")
            app.processEvents()
            # 进度条要跟着真实阶段走：构造期每过一个阶段就 bump 一次（见
            # SilverDesktopApp._startup_stage）。没有这一层，主窗口构造的十几秒
            # 里进度条就是一条死线。
            window = SilverDesktopApp(PROJECT_ROOT, start_on_home=True,
                                      account_store=account_store,
                                      progress=splash.bump)
        except (ConfigError, OSError) as exc:
            splash.close()
            dialog = GlassDialog()
            dialog.setWindowTitle("CodePulse 配置错误")
            dialog.set_responsive_width(480, scale_ui_px=False, min_floor=280)
            layout = QVBoxLayout(dialog)
            layout.setContentsMargins(24, 22, 24, 22)
            layout.setSpacing(16)
            layout.addWidget(label("CodePulse 配置错误", font_size=20))
            detail = label(str(exc), "muted")
            detail.setWordWrap(True)
            layout.addWidget(detail)
            row = QHBoxLayout()
            row.addStretch()
            row.addWidget(button("关闭", dialog.accept))
            layout.addLayout(row)
            dialog.exec()
            if inside_loop:
                app.quit()
            return None
        app.processEvents()
        # With animated startup the terminal renders on its first actual use.
        workspace_panel = getattr(window, "file_workspace", None)
        if not animated_startup:
            splash.bump(0.97, "正在预热终端…")
            if workspace_panel is not None:
                workspace_panel.warm_terminal()
                if visual_shell.should_prewarm_webengine(app_settings):
                    warm_html = getattr(workspace_panel, "warm_html_preview", None)
                    if callable(warm_html):
                        warm_html()
            warm_chat = getattr(window, "warm_chat_surface", None)
            if callable(warm_chat):
                warm_chat()

        from codepulse.desktop.workspace.desktop_workspace_terminal import ensure_hidden_console
        ensure_hidden_console()

        from codepulse.desktop.shell.desktop_startup_geometry import prepare_startup_geometry
        prepare_startup_geometry(window, window._settings, screen=splash.screen())
        window._remember_geometry = True
        # 先不 show：交给 splash 把窗口垫在启动层下面再淡出。
        splash.finish(window)
        def _prewarm_llm_async():
            providers = getattr(window, "providers", None) or []
            index = int(getattr(window, "provider_index", 0) or 0)
            protocol = (
                str(getattr(providers[index], "protocol", "") or "")
                if 0 <= index < len(providers) else ""
            )

            def _warm():
                if protocol:
                    from codepulse.llm import prewarm_protocol
                    prewarm_protocol(protocol)
                from codepulse.desktop.shell.desktop_loop import prewarm_desktop_runtime
                prewarm_desktop_runtime()

            threading.Thread(
                target=_warm,
                name="codepulse-llm-prewarm", daemon=True,
            ).start()

        if animated_startup:
            def deferred_prewarm():
                # finish() starts an asynchronous handoff; wait for it to end.
                if splash.isVisible():
                    QTimer.singleShot(100, window, deferred_prewarm)
                    return
                if visual_shell.should_prewarm_webengine(app_settings):
                    from codepulse.desktop.workspace.desktop_workspace_browser import prewarm_web_engine
                    prewarm_web_engine()
                if workspace_panel is not None:
                    workspace_panel.warm_terminal()
                warm_chat = getattr(window, "warm_chat_surface", None)
                if callable(warm_chat):
                    warm_chat()
                _prewarm_llm_async()
                freeze_startup_gc()
            QTimer.singleShot(250, window, deferred_prewarm)
        else:
            def _post_startup_warm():
                _prewarm_llm_async()
                freeze_startup_gc()
            QTimer.singleShot(250, window, _post_startup_warm)
        from codepulse.desktop.settings.desktop_appearance_audit import record_appearance_event

        def record_startup():
            if getattr(window, "_closing", False) or window._appearance_controller is None:
                return
            appearance = window._appearance_controller.effective
            record_appearance_event(
                window._settings, "desktop-started", source=str(Path(__file__).resolve()),
                entrypoint=sys.argv[0],
                project=str(window.project), saved_theme=appearance.theme,
                rendered_theme=window._rendered_theme, runtime_theme=theme.current(),
                reference_components=window.reference_chrome.active,
                font_size=appearance.chat_font_size, background=window.background_image_path,
                composer_width=window.composer.width(),
                composer_x=window.composer.mapTo(window.stage, QPoint()).x(),
                window_size=[window.width(), window.height()],
            )
        QTimer.singleShot(1200, window, record_startup)
        return window

    if hasattr(splash, "when_ready"):
        # 独立揭幕首帧出现就开始加载；旧影片仍在片尾通知。finish() 负责交棒。
        splash.when_ready(lambda: build_window(inside_loop=True))
    elif build_window() is None:
        return
    app.exec()
