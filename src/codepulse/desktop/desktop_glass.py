"""Native Agent workbench with task, library and preference destinations."""
from __future__ import annotations

from codepulse.desktop import PROJECT_ROOT, desktop_events as events

import asyncio
import gc
import hashlib
import json
import logging
import math
import os
import re
import shlex
import shutil
import sys
import threading
import time
from collections import deque
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSettings, QSignalBlocker, QSize, Qt, QTimer, QUrl, QThreadPool, Slot
from PySide6.QtGui import QColor, QDesktopServices, QImage, QImageReader, QKeySequence, QPainter, QPainterPath, QPalette, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QFrame,
    QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QPushButton, QScrollArea, QSizePolicy, QStackedWidget, QVBoxLayout, QWidget,
)

from codepulse import __version__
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
    encode_image,
    encode_image_async,
    extract_attached_file_paths,
    image_pixmap,
    image_thumb_pixmap,
    prepare_clipboard_image,
    preview_image,
    read_image,
    read_image_async,
    resolve_image_block,
    transfer_thumb_cache,
)
from codepulse.desktop.chat.desktop_document_attachments import DocumentAttachments
from codepulse.desktop.workspace.desktop_workspace_data import WorkspaceJob
from codepulse.document_text import DOCUMENT_SUFFIXES
from codepulse import history as prompt_history
from codepulse.desktop.chat.desktop_chat import ChatLineEdit, ChatPlainTextEdit, ChatTextBrowser, ChatTranscript, MessageNavigator, NAV_RAIL_EDGE_GAP, TranscriptStage, editors_with_selection
from codepulse.desktop.chat.desktop_commands import (
    DesktopCommandUI,
    completion_candidates,
    configured_mcp_servers,
    new_desktop_registry,
    run_command,
)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.settings.desktop_appearance import AppearanceCoordinator, merge_appearance
from codepulse.desktop.theme import desktop_scaling
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme import desktop_ui as ui
from codepulse.desktop.theme.desktop_typography import FONT_FAMILY, FONT_STACK, load_user_fonts, set_ui_height, text_font, ui_px
from codepulse.desktop.theme import desktop_wallpaper_host as wallpaper_host
from codepulse.desktop.theme.desktop_wallpaper import bounded_number, compose_background
from codepulse.desktop.theme.desktop_wallpaper_host import BACKGROUND_FADE_MS, BACKGROUND_FADE_TICK_MS
from codepulse.desktop.shell.desktop_shell_frames import (
    MainPanelFrame,
    MainPanelShell,
    SessionTitle,
    _AddCascadeClickGuard,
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
from codepulse.hook.loader import load_with_pending as load_hooks_with_pending
from codepulse.hook.trust import remember_trust as remember_hook_trust, rule_fingerprint
from codepulse.memory.instructions import load_instructions
from codepulse.memory.manager import MemoryManager
from codepulse.permission import PermissionEngine
from codepulse.skills.active import ActiveSkills
from codepulse.skills.catalog import load_catalog_with_pending
from codepulse.skills.executor import Executor
from codepulse.skills.trust import remember_trust as remember_skill_trust, skill_fingerprint
from codepulse.tool import LoadSkillTool, SkillTool, new_default_registry
from codepulse.config import ConfigChangedError, ConfigError, load, load_mcp_servers, project_config_path, remove_mcp_server, save_providers, set_mcp_server_enabled, upsert_mcp_server, user_config_path
from codepulse.conversation import Conversation
from codepulse.mcp import MCPManager
from codepulse.mcp.trust import remember_trust as remember_mcp_trust, server_fingerprint
from codepulse.worktree_adapter import WorktreeAdapter, open_manager
from codepulse.desktop.shell.desktop_loop import TurnRunner
from codepulse.desktop.chat.desktop_model_selection import model_index, model_key
from codepulse.provider_catalog import model_display_name
from codepulse.sessions import delete_session, export_session, list_sessions, record_session_model, rename_session
from codepulse.session.controller import SessionController, SessionHost
from codepulse.session.projects import ProjectRegistry, ProjectView
from codepulse.session.hooks import HookBinding
from codepulse.session.backends import ProjectBackend
from codepulse.desktop.chat.desktop_conversations import DesktopConversationView, SESSION_PROJECT_ROLE


# ── 玻璃控件层（已拆到 glass 子包，这里 re-export 保持旧 import 路径与
# 测试补丁语义不变）。SilverDesktopApp 仍留在本模块：tests/conftest.py 对
# desktop_glass.load / SilverDesktopApp 类属性 / load_user_fonts 的 monkeypatch
# 依赖这里的模块全局名；控件层只按类名使用，可以安全下沉。
from codepulse.glass import (
    GlassAddPopup,
    GlassChoicePopup,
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
    _diff_counts,
    acrylic_tint,
    apply_acrylic,
    belongs_to,
    button,
    centered_label,
    clip_native_glass,
    flat_button,
    label,
    paint_lens,
    paint_panel_surface,
    permission_icon,
    visible_dialog_area,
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

# 忙时排队上限（对齐 WorkBuddy 引导队列的 19 条）：满了直接拒绝并提示，
# 不做静默丢弃——排队的每一条都是用户明确的发送意图。
PROMPT_QUEUE_LIMIT = 19

# /mcp 的用法文本。桌面端与终端版共用同一套子命令语义；写清楚"Server 会以你的身份
# 在本机运行"，因为 /mcp add 会把命令原样落进 .codepulse.yaml 并在下一轮执行。
MCP_COMMAND_USAGE = (
    "用法：\n"
    "  /mcp                                                          查看已配置的服务与连接状态\n"
    "  /mcp add <名称> <命令> [参数...] [-e KEY=VALUE ...]           添加本地 stdio 服务并验证连接\n"
    "  /mcp add <名称> <http(s)://地址> [-H KEY=VALUE ...]           添加远程 HTTP 服务并验证连接\n"
    "  /mcp remove <名称>                                            断开并从项目配置移除\n"
    "示例：/mcp add github npx -y @modelcontextprotocol/server-github -e GITHUB_TOKEN=xxx\n"
    "注意：Server 会以你的身份在本机运行，只添加可信来源。"
)
# 验证连接的超时：MCP 单个 Server 的连接超时是 30 秒，留一点余量。
MCP_PROBE_TIMEOUT = 45.0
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

    @staticmethod
    def _general_chat_project():
        # 走 `userdirs` 而不是写死 `~/.codepulse/chats`：账号登录之后用户态全部
        # 搬到 `users/<id>/` 下，写死的路径会让所有账号共用同一个「通用对话」目录。
        from codepulse import userdirs
        return userdirs.path("chats")

    @property
    def selected_project(self):
        return None if self.project == self._general_project else self.project

    def __init__(self, project: Path, *, start_on_home: bool = True, account_store=None):
        super().__init__()
        # 账号表由 `desktop_launch.main()` 注入；测试和旧入口不传时界面按「未登录」
        # 呈现，其余功能照旧（这一层不能成为构造窗口的硬依赖）。
        self._account_store = account_store
        load_user_fonts()
        configure_tooltips()
        self.setFont(typography.control_font(typography.UI_SIZE))
        self.project = project.resolve()
        # 桌面端是本进程的客户端作用域：会话写进 `sessions/desktop/`，终端在同一个
        # 项目里的记录不会出现在侧栏「最近」里（反之亦然）。必须早于
        # `SessionController`——它构造 `SessionRuntime` 时就会用到会话目录。
        from codepulse import sessions as session_store
        session_store.set_client(session_store.CLIENT_DESKTOP)
        self.session_controller = SessionController(self.project)
        self._settings = self._make_settings()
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
        from codepulse.desktop.theme.desktop_background_state import read_background_state
        for name, value in read_background_state(self._settings).items():
            setattr(self, name, value)
        self._background_pixmap = self._read_background(self.background_image_path, quiet=True)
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
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.cache_read_tokens = 0
        self.cache_write_tokens = 0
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
        self._reset_session_resources()
        self.plan_mode = False
        self._initial_project = self.project
        self._attached_files = {}
        self._attached_images = {}
        self._image_encode_relay = ImageEncodeRelay(self)
        self._image_encode_relay.completed.connect(self._on_image_encoded, Qt.ConnectionType.QueuedConnection)
        self._document_imports = DocumentAttachments(self)
        self._turn_attachment_context = ""
        self._appearance_controller = AppearanceCoordinator.existing(self._settings)
        self._load_project_context()
        # 尽早定下主题：后面所有控件都是在构造时取色 / 套样式表的，
        # 放在这里它们才能一出生就是正确的档位（浅色档行为与改造前完全一致）。
        self._appearance_controller = AppearanceCoordinator.for_window(self._settings, self.preferences)
        self.preferences = merge_appearance(self.preferences, self._appearance_controller.committed)
        theme.set_theme(self._appearance_controller.effective.theme)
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
        # Worktree 必须在子 Agent 之前：AgentTool 要拿到 worktree 管理器才能支持
        # isolation=worktree 的队员；团队又要拿到 AgentTool 才能起队员。
        self._setup_worktree()
        self._setup_subagents()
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
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMinimumSize(940, 640)
        self.resize(1280, 820)
        theme.style_window(self, STYLE)
        self._build()
        self.status_toast = ui.StatusToast(self)
        # 启动即可输入：焦点落在输入框，而不是侧栏的「新任务」按钮。
        QTimer.singleShot(0, self.input, self.input.setFocus)
        self.reference_chrome = ReferenceChrome(self)
        self.sidebar_navigation = SidebarNavigation(self)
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
        self._appearance_controller.attach(self)
        self._restore_preferences()
        # 项目自带的权限配置若含放行规则/额外目录，必须让用户看到确认入口；
        # 引擎本身已经默认停用这些规则（只保留 deny）。
        QTimer.singleShot(0, self, lambda: self.permission_menu.review_pending(automatic=True))
        self._drain_timer = QTimer(self)
        self._drain_timer.timeout.connect(self._drain)
        if not self.messages.empty():
            self._drain_timer.start(0)
        from codepulse.desktop.automation.desktop_automation import resume_service_if_configured
        resume_service_if_configured(self)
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
            if (self._settings.value("chat/project_unselected", False, type=bool)
                    or self.project_registry.is_removed(self.project)):
                # 启动回位不是用户手势：回默认工作区不得撑开空间树（见
                # clear_project_selection 的 docstring）。
                self.clear_project_selection(silent=True, reveal_in_sidebar=False)
            self._startup_home_conversation = self.conversation
            self._set_chat_mode(False)
            self._project_restore_done = False
            # A second disk scan must not hold up startup's reveal handoff.
            self._defer_restore_refresh = True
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
            ctrl = getattr(self, "overview_controller", None)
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
        compose = QVBoxLayout(self.composer)
        compose.setContentsMargins(18, 14, 16, 11)
        compose.setSpacing(8)
        self.edit_notice = QFrame()
        self.edit_notice.setObjectName("editNotice")
        edit_row = QHBoxLayout(self.edit_notice)
        edit_row.setContentsMargins(2, 0, 0, 6)
        edit_row.setSpacing(6)
        self._edit_dot = QFrame(self.edit_notice)
        self._edit_dot.setObjectName("editNoticeDot")
        self._edit_dot.setFixedSize(6, 6)
        edit_row.addWidget(self._edit_dot, 0, Qt.AlignmentFlag.AlignVCenter)
        edit_row.addWidget(centered_label("编辑消息", "muted"), 0)
        edit_row.addStretch()
        self.cancel_edit_button = QPushButton("取消", self.edit_notice)
        self.cancel_edit_button.setObjectName("cancelEdit")
        self.cancel_edit_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_edit_button.setFixedHeight(18)
        self.cancel_edit_button.setToolTip("取消编辑 · Esc")
        self.cancel_edit_button.clicked.connect(lambda: self._cancel_message_edit())
        edit_row.addWidget(self.cancel_edit_button, 0, Qt.AlignmentFlag.AlignVCenter)
        compose.addWidget(self.edit_notice)
        self.edit_notice.hide()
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
        # 「添加」菜单与它右侧那张子卡（技能 / 连接器）是两张浮层：父菜单留在
        # 原地，子卡贴着父卡右缘展开（参考稿 2026-11-20）。两者一起收、一起换。
        self._add_menu = None
        self._add_panel = None
        self._add_panel_anchor = None
        # 防递归：`_place_add_panel` 里先 fit（会改列表高度），fit 触发
        # `on_resize` 又回到 `_place_add_panel`。
        self._placing_panel = False
        # 再点一次「＋」收起菜单，而不是"关掉又立刻打开"。
        self.add_button.popup_toggle = PopupToggle.attach(
            self.add_button, lambda: popup_open(self._add_menu), self._dismiss_add_menu)
        # 子卡 grab 期间点父卡不能整条收掉（2026-11-20 录屏复现）：仅在子卡展开期间挂应用级闸。
        self._cascade_guard = _AddCascadeClickGuard(self)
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
        if kind == QEvent.Type.DevicePixelRatioChange:
            self._sync_window_shape()
            self.update()
        elif kind in {QEvent.Type.Move, QEvent.Type.Resize} \
                and (self._add_menu is not None or self._add_panel is not None):
            # 浮层是独立顶层窗口，不会跟着宿主走：挪窗口/拉大小之后要重挂。
            self._reposition_open_popups()
        return handled

    def suspend_app_filter(self) -> None:
        """同步批量构造历史行期间暂摘窗口的应用级事件过滤器，避免空转跨越。"""
        self._app_filter_holds = getattr(self, "_app_filter_holds", 0) + 1
        if self._app_filter_holds == 1 and getattr(self, "_app_filter_installed", False):
            app = QApplication.instance()
            if app is not None:
                app.removeEventFilter(self)
            self._app_filter_installed = False

    def resume_app_filter(self) -> None:
        """与 `suspend_app_filter` 配对：最外层恢复后重新挂回过滤器。"""
        self._app_filter_holds = max(0, getattr(self, "_app_filter_holds", 0) - 1)
        if self._app_filter_holds == 0 and not getattr(self, "_app_filter_installed", False):
            app = QApplication.instance()
            if app is not None:
                app.installEventFilter(self)
                self._app_filter_installed = True

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind not in _WINDOW_FILTER_EVENTS:
            return False
        if kind == QEvent.Type.Resize and watched is getattr(self, "stage", None):
            relayout = getattr(self, "_compose_relayout", None)
            if relayout is not None:
                relayout.start()
        elif kind == QEvent.Type.MouseButtonPress and belongs_to(self, watched):
            if event.button() == Qt.MouseButton.LeftButton:
                self._clear_editor_selection(watched)
            focused = QApplication.focusWidget()
            if (isinstance(focused, PromptEdit) and watched is not focused
                    and not focused.isAncestorOf(watched)):
                focused.clearFocus()
        motion = getattr(self, '_wallpaper_motion', None)
        motion_active = bool(motion is not None and getattr(motion, '_active', False))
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
        command_bar = getattr(self, 'window_bar', None)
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
        ring = getattr(self, "context_ring", None)
        if ring is not None:
            ring.hide_popup()
        super().resizeEvent(event)
        self._sync_window_shape()
        # 原生窗口的尺寸可能比 Qt 的 resize 事件晚一拍才生效，区域再贴一次兜底。
        if not (self.isMaximized() or self.isFullScreen()) and not getattr(self, "_shape_sync_pending", False):
            self._shape_sync_pending = True
            QTimer.singleShot(0, self, self._flush_sync_window_shape)
        if hasattr(self, "stage"):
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
        topbar = getattr(self, "topbar", None)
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
        if not hasattr(self, "stage"):
            return
        if getattr(self, "_compose_commit_depth", 0):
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
        if not hasattr(self, "stage"):
            return
        navigation = getattr(self, "sidebar_navigation", None)
        if navigation is not None:
            self._invalidate_compose_chain()
        self._compose_relayout.start()

    def _refresh_topbar_icons(self):
        """重贴顶栏图标：颜色随主题、清晰度随显示器 dpr。

        两件事都必须"重贴"而不是一次算好——``refresh_widgets()`` 只管样式表，
        管不到 QIcon；而构造期窗口还没拿到真实 ``devicePixelRatio``，
        那时渲染的位图在高 DPI 屏上会被放大插值、发糊。
        ``permission_icon`` 按 (图标, 颜色, 尺寸, dpr) 缓存，重贴不会重复渲染。
        """
        if getattr(self, "topbar", None) is None:
            return
        toggle = getattr(self, 'theme_toggle', None)
        if toggle is not None:
            toggle.sync_theme()
        workspace = getattr(self, "file_workspace", None)
        if workspace is not None:
            workspace.sync_theme()
            workspace.refresh_toggle_icon()
        command_bar = getattr(self, 'window_bar', None)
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

    def _rename_current_session(self):
        from codepulse.desktop.shell import desktop_session_actions

        desktop_session_actions.rename_current_session(self)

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
        """输入卡的宽度封顶，按"面板/空会话"分三档。

        - 空会话（欢迎页）：`COMPOSER_EMPTY_WIDTH` 780——用户看到 900 后反馈
          "没有对话时输入框也很大"，欢迎页保持旧观感。
        - 对话中 + 面板展开：`COMPOSER_PANEL_WIDTH` 780——参考录屏里面板一开
          卡片就从 1356 物理收窄到 1174 物理。
        - 对话中 + 面板收起：`COMPOSER_WIDTH` 900——参考录屏静息态实测。

        封顶**不随字号缩放**：阅读列宽度是字体无关的。
        """
        if not self.showing_chat:
            return COMPOSER_EMPTY_WIDTH
        overview_ctrl = getattr(self, "overview_controller", None)
        if self.file_workspace.isVisible() or (overview_ctrl is not None and overview_ctrl.is_docked_visible()):
            return COMPOSER_PANEL_WIDTH
        return COMPOSER_WIDTH

    def _layout_stage(self):
        # Synchronous callers also consume any already scheduled relayout.
        self._compose_relayout.stop()
        resize = getattr(self, 'navigation_resize', None)
        # Navigation width and visibility belong to explicit user gestures and
        # the toolbar toggle. Responsive layout must never fold or resize it.
        # 拿导航对象供本方法末尾的 fit_projects() 使用。
        navigation = getattr(self, "sidebar_navigation", None)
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
        overview_ctrl = getattr(self, "overview_controller", None)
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
        picker = getattr(self, "workspace_picker", None)
        if empty:
            self._sync_greeting()
            greeting_height = max(1, self.greeting.sizeHint().height())
            picker_height = picker.height() + 12 if picker is not None and not picker.isHidden() else 0
            welcome_y = max(0, y - greeting_height - picker_height - 18)
            self.welcome.setGeometry(x, welcome_y, width, greeting_height)
            self.welcome.layout().activate()
            if picker is not None and not picker.isHidden():
                picker_width = min(max(96, picker.sizeHint().width()), max(1, width - 16))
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
            with self.transcript.relayout_batch(changed=()):
                self.transcript.setGeometry(*geometry)
                self.transcript.set_reading_inset(*inset)
        if self.transcript.geometry() != previous:
            # 阅读栏薄纱由舞台画，尺寸一变就得跟着重画一次。
            self.stage.update()
        self._sync_transcript_right_chrome()
        reference = getattr(self, "reference_chrome", None)
        if reference:
            reference.sync()
        if navigation and not live_workspace_drag:
            navigation.fit_projects()
        if resize is not None:
            resize.sync_geometry()
        window_resize = getattr(self, 'window_resize', None)
        if window_resize is not None:
            window_resize.sync_geometry()
        overview_ctrl = getattr(self, 'overview_controller', None)
        if overview_ctrl is not None:
            overview_ctrl.relayout()
        approvals = getattr(self, '_approvals', None)
        if approvals is not None:
            approvals.relayout()
        # 提问卡浮在输入卡上方：等输入卡位置定下来再贴一次（同宽、同上沿间距），
        # 顺便把它抬回最上层——别被后来 raise 的导航条盖住。
        question = getattr(self, '_clarification_card', None)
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
        overview_ctrl = getattr(self, "overview_controller", None)
        docked = bool(overview_ctrl is not None and overview_ctrl.is_docked_visible())
        transcript = getattr(self, "transcript", None)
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
        overview_ctrl = getattr(self, "overview_controller", None)
        docked = bool(overview_ctrl is not None and overview_ctrl.is_docked_visible())
        transcript = getattr(self, "transcript", None)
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

    def _set_chat_mode(self, active):
        # A prompt gate or background continuation can start while settings is
        # open. Update the chat underneath without taking over the visible page.
        if (self._settings_dialog is None and not getattr(self, '_automation_active', False) and not getattr(self, '_plugins_active', False)
                and self.main_stack.currentWidget() is not self.chat_panel):
            self.main_stack.setCurrentWidget(self.chat_panel)
        self.showing_chat = active
        workspace = getattr(self, "file_workspace", None)
        if workspace is not None:
            workspace.sync_context()
        self.welcome.setVisible(not active)
        self.transcript.setVisible(active)
        self.chat_title.setVisible(active)
        overview_ctrl = getattr(self, "overview_controller", None)
        if overview_ctrl is not None:
            overview_ctrl.sync_chat_mode(active)
        picker = getattr(self, "workspace_picker", None)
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
        transcript = getattr(self, "transcript", None)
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
        runs = getattr(self, "session_runs", None)
        run = runs.current() if runs is not None else None
        return getattr(run.runner, name) if run is not None else getattr(self, "_idle_" + name, None)

    def _set_execution_value(self, name, value):
        runs = getattr(self, "session_runs", None)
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
            reveal = getattr(self, '_theme_reveal', None)
            if reveal is not None:
                reveal.use_live_target()
        topbar = getattr(self, "topbar", None)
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
        tip = "正在解析附件…" if preparing else ("补充发送 · Enter" if self.busy else "发送 · Enter")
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
        overview_ctrl = getattr(self, 'overview_controller', None)
        if overview_ctrl is not None:
            overview_ctrl.relayout()
        approvals = getattr(self, '_approvals', None)
        if approvals is not None:
            approvals.relayout()
        question = getattr(self, '_clarification_card', None)
        if question is not None:
            question.relayout()

    def _dismiss_add_menu(self):
        if self._add_menu is not None:
            self._add_menu.close()

    def _add_menu_closed(self):
        # 父菜单收起 = 整张级联收起：子卡是它的下一层，不能留在屏幕上孤零零一张。
        self._add_menu = None
        self._close_add_panel()
        self._sync_add_button_open(False)

    def _show_add_menu(self):
        if self._add_menu is not None:
            self._add_menu.close()
            return
        self._open_add_popup(self._add_menu_actions())

    def _open_add_popup(self, actions, heading="添加"):
        """把一张「添加」卡贴着输入卡左缘弹出来。"""
        menu = GlassAddPopup(self.add_button, actions, self.composer.width(),
                             heading, on_close=self._add_menu_closed,
                             on_submenu_close=self._close_add_panel)
        self._add_menu = menu
        menu.move(self._add_menu_origin(menu))
        menu.show()
        self._sync_add_button_open(True)

    def _sync_add_button_open(self, open_):
        """「＋」触发器的打开态（2026-11-20 对齐原型）。

        菜单开着时按钮常亮一层底色、加号转「×」——这一下它是"收起"的入口，
        得和静止态区分开。收起只从 `_add_menu_closed` 这一个出口走：点动作、
        Esc、点外部、再点一次「＋」（`PopupToggle`）最后都汇到这里，四种收起
        路径按钮都会还原，不需要各自补一份还原逻辑。
        """
        state = bool(open_)
        if self.add_button.property("menuOpen") == state:
            return
        self.add_button.setProperty("menuOpen", state)
        self.add_button.update()

    # ── 右侧子面板（技能 / 连接器）────────────────────────────────
    #
    # 参考稿（2026-11-20）是一套两级菜单：父卡列出入口、行尾一个「›」，子卡贴在
    # 父卡右侧、顶端对齐**它所属的那一行**。以前子卡是按"输入框上方往上长"摆的
    # （`_add_menu_origin`），一屏放不下就被夹到屏幕最顶上，跟它从哪一行点出来
    # 毫无关系——用户看到一张悬在窗口外的卡，不知道自己在哪一层。

    def _close_add_panel(self):
        """收起右侧子卡（不牵连父菜单）。"""
        panel = self._add_panel
        self._add_panel = None
        self._add_panel_anchor = None
        if hasattr(self, "_cascade_guard"):
            self._cascade_guard.detach()
        if panel is not None:
            try:
                panel.close()
            except RuntimeError:
                pass          # 已随 WA_DeleteOnClose 销毁
        menu = self._add_menu
        if menu is not None:
            sync = getattr(menu, "sync_hover", None)
            if callable(sync):
                sync()

    def _add_panel_closed(self):
        """子卡自己收起了（Esc / 点空白 / 点了卡里的动作）：菜单一起收。"""
        panel = self._add_panel
        if panel is None:
            return        # 已经在 `_close_add_panel` 里摘掉了：这是程序内换卡/父菜单收起
        self._add_panel = None
        self._add_panel_anchor = None
        if hasattr(self, "_cascade_guard"):
            self._cascade_guard.detach()
        menu = self._add_menu
        if menu is not None:
            clear = getattr(menu, "clear_open_row", None)
            if callable(clear):
                clear()
            self._dismiss_add_menu()

    def _open_add_panel(self, build, anchor):
        """在父菜单右侧挂一张子卡：先按「行下方剩多少」定尺寸，再摆到那一行旁边。"""
        self._close_add_panel()
        panel = build()
        self._add_panel = panel
        self._add_panel_anchor = anchor
        if hasattr(self, "_cascade_guard"):
            self._cascade_guard.attach()
        self._fit_add_panel(panel)
        panel.move(self._submenu_origin(panel, anchor))
        panel.show()
        menu = self._add_menu
        if menu is not None:
            sync = getattr(menu, "sync_hover", None)
            if callable(sync):
                sync()
                QTimer.singleShot(0, menu, sync)
        # `show()` 里还会跑一次 polish（字号/主题重贴、滚动区第一次算 viewport、
        # 行按真实宽度重量），卡片有可能比 show 之前高一截。那时的位置就是照旧
        # 高度算的：底边冲出屏幕，最后一行（「管理技能」）落到看不见的地方
        # ——2026-11-20 用户截图。所以显示之后再按**最终**高度收一次尾。正常
        # 字号档下这一步算出来和 show 前一致（18pt 实测 821,425 578 不变），
        # 是保险不是主路径。
        QTimer.singleShot(0, self, lambda: self._settle_add_panel(panel))

    def _panel_bounds(self) -> QRect:
        """子卡可用的矩形：**主窗口客户区 ∩ 屏幕可用区**。

        以前只用 `screen().availableGeometry()`：窗口一非最大化，子卡就能长到
        窗口外、漂在桌面上——看起来像另一个应用的窗口，而且和它所属的那一行
        失去了视觉联系。窗口本身就是"这块界面的边界"，浮层越出去用户就找不到
        归属。窗口被拖到屏幕外或极小（窗口内根本放不下一张卡）时退回屏幕：
        宁可越窗，也不要压成一条。
        """
        screen = self.screen()
        area = screen.availableGeometry() if screen is not None else QRect()
        frame = self.geometry()
        if area.isNull() or not frame.isValid():
            return area if not area.isNull() else frame
        overlap = area.intersected(frame)
        if overlap.width() < 320 or overlap.height() < 260:
            return area
        return overlap

    def _fit_add_panel(self, panel):
        """按「以父卡中心为轴、上下各还剩多少」给子卡定尺寸。

        子卡与父卡垂直居中（参考图 2026-11-20），比父卡高时向**上下两侧**同时
        延伸，所以拿掉的不是"父卡顶到窗口底"，而是"中心到最近那条边界"的两倍。
        列表放不下就自己滚，卡片不会为了塞内容而漂出边界，也不会把两张卡挤散。

        边界太矮（连一张"最小可用卡"都放不下）时退到下界 `min_card_height()`
        （固定开销 + 两行），由 `_submenu_origin` 的纵向夹边抬进去——这时宁可
        压短，也不要长到屏幕外。
        """
        bounds = self._panel_bounds()
        if bounds.isNull():
            return

        floor = getattr(panel, "min_card_height", None)
        floor = floor() if callable(floor) else ui_px(240)
        budget = bounds.height() - 8
        centre = self._submenu_centre()
        if centre is not None:
            span = 2 * min(centre - bounds.top() - 4, bounds.bottom() - 4 - centre)
            budget = min(budget, max(span, floor))
        panel.fit_to_height(budget)

    def _submenu_centre(self):
        """子卡纵向的中心（屏幕坐标）：父卡**卡面**中心；没有父卡时用那一行。

        `_fit_add_panel` 与 `_submenu_origin` 必须用同一个中心，否则"按剩下的
        空间压高度"和"往哪儿放"会各算各的，卡片不是被裁一截就是贴不满意。
        """
        from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN

        menu = self._add_menu
        try:
            if menu is not None:
                origin = menu.mapToGlobal(QPoint(0, 0))
                return origin.y() + POPUP_MARGIN + (menu.height() - 2 * POPUP_MARGIN) / 2
        except RuntimeError:      # 菜单刚被销毁
            pass
        anchor = self._add_panel_anchor
        try:
            row_top = self._anchor_origin(anchor)
        except (RuntimeError, AttributeError):
            return None
        if row_top is None:
            return None
        try:
            height = anchor.height() if anchor is not None else 0
        except RuntimeError:
            height = 0
        return row_top.y() + height / 2

    def _settle_add_panel(self, panel):
        """显示后的那一拍：按最终高度重定尺寸并重摆位置。"""
        if panel is not self._add_panel:
            return                       # 已经换了卡 / 收起了
        try:
            self._fit_add_panel(panel)
            self._place_add_panel(panel)
        except RuntimeError:             # 卡已随 WA_DeleteOnClose 销毁
            pass

    def _place_add_panel(self, panel=None):
        """子卡尺寸变了（搜索筛掉一批 / 换字号档 / 主窗挪动缩放）后重定尺寸并落位。

        必须**先 fit 再 move**：清空搜索时列表会变长，只 move 不 fit，底边就冲
        出边界，接着 `_submenu_origin` 只能把整张卡往上抬——卡顶飘到那一行上面
        去。fit 之后卡高已经在边界内，落位才是纯粹的"贴着那一行"。
        """
        panel = panel if panel is not None else self._add_panel
        anchor = self._add_panel_anchor
        if panel is None or anchor is None or self._placing_panel:
            return
        self._placing_panel = True
        try:
            self._fit_add_panel(panel)
            panel.move(self._submenu_origin(panel, anchor))
        finally:
            self._placing_panel = False

    def _reposition_open_popups(self):
        """主窗移动/缩放后把两张浮层重新挂回去。

        浮层是独立顶层窗口，Qt 不会让它们跟着宿主走：把窗口拖到另一块屏幕、或
        拉窗口大小时，菜单与子卡会留在原地——视觉上像两张被别人丢下的窗口。
        这里按当前几何重摆；子卡还会顺带按新边界重新压高度。
        """
        menu = self._add_menu
        if menu is not None:
            try:
                menu.move(self._add_menu_origin(menu))
            except RuntimeError:
                self._add_menu = None
        if self._add_panel is not None:
            try:
                self._place_add_panel(self._add_panel)
            except RuntimeError:
                self._add_panel = None

    def _anchor_origin(self, anchor):
        """`anchor`（父卡里的那一行）在屏幕上的左上角；拿不到就退回「＋」按钮。

        父卡随 `WA_DeleteOnClose` 销毁后 `mapToGlobal` 会抛 `RuntimeError`，
        子卡这时还没收完，仍需要有个位置可算。
        """
        try:
            if anchor is not None:
                return anchor.mapToGlobal(QPoint(0, 0))
        except RuntimeError:
            pass
        return self.add_button.mapToGlobal(QPoint(0, 0))

    def _submenu_origin(self, panel, anchor):
        """子卡贴父卡右缘展开，**与父卡垂直居中**；右侧放不下就翻到左边。

        形态照参考图（WorkBuddy「添加 › 技能」，2026-11-20 用户第三次比对后定稿）：
        两张卡并排，子卡比父卡高时向**上下两侧**同时延伸——顶端高于父卡、底端低于
        父卡，纵向中心对齐。早先那版跟"那一行"齐平，卡片只能从父卡下半截开始往下
        长，看着像挂在菜单下面的一张独立的卡，而不是同一层的展开。

        横向：两张**卡面**之间留 `ADD_SUBMENU_GAP`（两边各减一个 `POPUP_MARGIN`
        的透明阴影边，屏幕上那道缝才是这个数）。
        纵向：中心对齐；`_fit_add_panel` 已按"父卡顶端到边界底边"压过高度，所以
        只有窗口太矮时才需要夹边。
        """
        from codepulse.glass.controls import ADD_SUBMENU_GAP
        from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN

        gap = ui_px(ADD_SUBMENU_GAP)
        menu = self._add_menu
        try:
            origin = menu.mapToGlobal(QPoint(0, 0)) if menu is not None else None
        except RuntimeError:      # 菜单刚被销毁
            origin = None
        if origin is None:
            # 没有父卡（测试直接调用 / 菜单已销毁）：退回「那一行」甚至「＋」按钮。
            row_top = self._anchor_origin(anchor)
            left = row_top.x()
            try:
                right = anchor.mapToGlobal(QPoint(anchor.width(), 0)).x()
            except (RuntimeError, AttributeError):
                right = self.add_button.mapToGlobal(
                    QPoint(self.add_button.width(), 0)).x()
        else:
            left = origin.x() + POPUP_MARGIN
            right = origin.x() + menu.width() - POPUP_MARGIN

        centre = self._submenu_centre()
        if centre is None:
            centre = self._anchor_origin(anchor).y() + panel.height() / 2

        x = right + gap - POPUP_MARGIN
        # 卡面对卡面居中：面板控件顶含 POPUP_MARGIN 阴影边，y + h/2 恰是卡面中心，
        # 不需要再补一次边距（多减一次整体上浮 8px，两张卡的视觉中心错开）。
        y = round(centre - panel.height() / 2)
        bounds = self._panel_bounds()
        if not bounds.isNull():
            if x + panel.width() > bounds.right() + 1 - 4:
                # 右边放不下（窗口贴边 / 窗口太窄）：翻到父卡左侧，而不是把它
                # 推出窗口。
                x = max(bounds.left() + 4, left - gap - panel.width() + POPUP_MARGIN)
            y = max(bounds.top() + 4, min(y, bounds.bottom() + 1 - panel.height() - 4))
        return QPoint(x, y)

    def _add_menu_origin(self, menu):
        """贴输入卡左缘向上展开；窗口贴边或分屏时夹回可用区域。

        旧版直接 `move(mapToGlobal(...))`：窗口贴屏幕右缘时整张卡会落到屏幕外，
        用户点「＋」看不到任何东西。

        纵向锚的是**卡面**，不是窗口：卡面下沿钉在 composer.top-8——仍在
        「默认工作区」芯片行内（`_layout_stage` 把芯片钉在 `y - picker.height() - 4`，
        高 30，文字居中在 -26..-10），芯片整行被盖住，只有胶囊那 4px 圆弧底边
        露在影子底下——静止态它本来就没有底色。

        历史三版：更早的版本窗口底边还在卡片外一圈，暗卡下沿只到 composer.top-16，
        芯片下半截连字一起露出来；随后一版把窗口压到 composer.top+POPUP_MARGIN，
        暗卡贴住输入卡顶边——代价是那圈**投影**（当年贴卡处累计约 37/255 黑）
        整段落进输入卡顶部，读起来就是"弹窗挡住了输入框"；于是窗口底边改停在
        composer.top。2026-11-21 投影按参考稿重标定（环 12px、坠 3px、峰 26）后，
        "窗口贴 composer.top"会把卡面抬到 composer.top-12，芯片文字下沿整段露在
        弹层外面——回到"卡面钉 composer.top-8"：窗口底边压进输入卡顶边
        POPUP_MARGIN-8 = 4px，但压进来的只有环里**最外那段影子尖**（离卡 4px 处
        累计 26×(8/12)²≈12/255，向下 4px 渐隐到 0），是分层投影落在下层内容上的
        正常形态，不再有当年那道 37/255 的灰带。

        横向：卡面左缘对齐输入卡左缘，窗口坐标先减掉自带的 POPUP_MARGIN 透明环。
        """
        from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN

        anchor = self.composer.mapToGlobal(QPoint(0, 0))
        x, y = anchor.x() - POPUP_MARGIN, anchor.y() - menu.height() + POPUP_MARGIN - 8
        screen = self.screen()
        if screen is not None:
            bounds = screen.availableGeometry()
            x = max(bounds.left() + 4, min(x, bounds.right() + 1 - menu.width() - 4))
            y = max(bounds.top() + 4, min(y, bounds.bottom() + 1 - menu.height() - 4))
        return QPoint(x, y)

    def _add_menu_actions(self):
        """「添加」菜单的实时内容。

        每次打开都按当前状态重建：计划模式开着时行尾点状态点，连接器/技能条数
        与目标摘要跟着变。这些文字**不画在行里**（2026-11-16 用户砍掉了右侧说明
        列），只作 tooltip / 无障碍描述——悬停能读到"为什么这行是灰的"，屏幕上
        保持一行一个动作。

        「引用对话中的文件」这一行同日被砍掉：本会话用过的文件本来就挂在输入框
        上方，多一个入口只会多一次点击。
        """
        busy = bool(self.busy)
        goal = " ".join((self.goal_text or "").split())
        goal_detail = (goal if len(goal) <= 11 else goal[:11] + "…") if goal else ""
        skills = self._skill_count()
        connectors = self._connector_count()
        return [
            {"icon": "file", "title": "文件", "detail": "",
             "callback": self._choose_files, "enabled": not self._input_locked},
            None,
            {"icon": "goal", "title": "目标", "detail": goal_detail,
             "callback": self._edit_goal, "enabled": not busy},
            {"icon": "plan", "title": "计划",
             "detail": "点击退出" if self.plan_mode else "",
             "callback": self._toggle_plan_mode, "enabled": not busy,
             "state": "on" if self.plan_mode else None},
            {"icon": "feedback", "title": "反馈", "detail": "",
             "callback": self._send_feedback, "enabled": not busy},
            None,
            {"icon": "skill", "title": "技能",
             "detail": f"{skills} 个可用" if skills else "暂无技能",
             "submenu": self._show_skill_menu, "enabled": bool(skills) and not busy},
            {"icon": "connector", "title": "连接器",
             "detail": f"{connectors} 个工具服务" if connectors else "点击添加",
             "submenu": self._open_connector_settings},
        ]

    def _open_connector_settings(self, anchor=None):
        """连接器：就地打开管理卡，不再跳「设置 · 工具」。

        以前这里 `open_settings("tools")`：用户点的是一个开关，被打断到另一页
        去填表单，回来还得自己找回对话。现在与技能同形态——「添加」菜单右侧一张
        浮层，搜索、启用/停用、改配置、删除都在卡里完成。写盘仍走同一套 config
        接口（`desktop_connectors` 只做视图折算与表单，不发明存储）。
        """
        self._show_connector_panel(anchor)

    def _connector_rows(self):
        """当前项目的连接器视图模型（含停用项）。

        配置写坏时 `mcp_server_rows` 可能抛异常——面板本身是唯一的修复入口，
        打不开就等于把用户锁在门外，所以这里退化成空列表。
        """
        from codepulse.desktop.settings.desktop_mcp import mcp_server_rows
        try:
            return mcp_server_rows(self.project,
                                   user_config=getattr(self, "user_config_path", None),
                                   trust_path=getattr(self, "mcp_trust_path", None),
                                   live=dict(getattr(self, "mcp_summary", []) or []))
        except Exception:
            logging.getLogger(__name__).warning("无法读取 MCP 连接器配置", exc_info=True)
            return []

    def _show_connector_panel(self, anchor=None):
        from codepulse.glass.controls import ConnectorPanel
        from codepulse.desktop.chat.desktop_connectors import connector_entries

        entries = connector_entries(self._connector_rows(),
                                    on_toggle=self._toggle_connector,
                                    on_edit=self._edit_connector)

        def build():
            return ConnectorPanel(
                self, entries, None, heading="连接器",
                add=self._add_connector, on_close=self._add_panel_closed,
                on_resize=self._place_add_panel)

        self._open_add_panel(build, anchor or self.add_button)

    def _toggle_connector(self, row):
        """行尾开关：写盘成功才翻转，失败留原状并说明原因。"""
        from codepulse.desktop.settings.desktop_mcp import clear_mcp_summary, mcp_config_layer

        wanted = not row.enabled
        layer = mcp_config_layer(row.entry.get("origin", "project"))
        changed = set_mcp_server_enabled(
            self.project, row.name, wanted,
            user_config=getattr(self, "user_config_path", None), layer=layer)
        if not changed:
            self._set_status(f"{'启用' if wanted else '停用'} {row.name} 失败："
                             "配置文件可能已被外部改动", timeout_ms=8000)
            return
        clear_mcp_summary(self, row.name)
        panel = self._add_panel
        if panel is not None and hasattr(panel, "set_enabled"):
            panel.set_enabled(row.name, wanted,
                              status="已启用 · 下一条消息生效" if wanted else "已停用 · 不参与连接")
        self._set_status(f"已{'启用' if wanted else '停用'} {row.name}，下一条消息生效",
                         timeout_ms=6000)

    def _add_connector(self):
        from codepulse.desktop.chat.desktop_connectors import ConnectorEditorDialog
        from codepulse.desktop.settings.desktop_mcp import clear_mcp_summary
        from codepulse.config import mcp_server_names

        user_cfg = getattr(self, "user_config_path", None)
        storage = user_config_path(user_cfg)

        def submit(name, definition):
            if name in mcp_server_names(self.project, user_config=user_cfg):
                return f"{name} 已在配置中；请先在面板里编辑它，或先移除再添加。"
            try:
                upsert_mcp_server(self.project, name, definition,
                                  user_config=user_cfg, layer="user")
            except (ValueError, OSError) as exc:
                return f"保存失败：{exc}"
            self._remember_connector_trust(name, layer="user")
            clear_mcp_summary(self, name)
            self._set_status(f"已添加全局连接器 {name}，所有项目空间下一条消息生效", timeout_ms=6000)
            return None

        self._dismiss_connector_panel()
        ConnectorEditorDialog.open(self, name="", config=None, origin="user",
                                   storage=storage, on_submit=submit)

    def _edit_connector(self, row):
        from codepulse.desktop.chat.desktop_connectors import ConnectorEditorDialog
        from codepulse.desktop.settings.desktop_mcp import clear_mcp_summary, mcp_config_layer

        entry = row.entry
        layer = mcp_config_layer(entry.get("origin", "project"))

        def submit(name, definition):
            try:
                upsert_mcp_server(self.project, name, definition,
                                  user_config=getattr(self, "user_config_path", None),
                                  layer=layer)
            except (ValueError, OSError) as exc:
                return f"保存失败：{exc}"
            self._remember_connector_trust(name, layer=layer)
            clear_mcp_summary(self, name)
            self._set_status(f"已保存连接器 {name}，下一条消息生效", timeout_ms=6000)
            return None

        def remove(name):
            if not remove_mcp_server(self.project, name,
                                     user_config=getattr(self, "user_config_path", None),
                                     layer=layer):
                return "移除失败：配置文件可能已被外部改动"
            clear_mcp_summary(self, name)
            self._set_status(f"已移除连接器 {name}，下一条消息生效", timeout_ms=6000)
            return None

        self._dismiss_connector_panel()
        ConnectorEditorDialog.open(self, name=entry["name"], config=entry["config"],
                                   origin=entry.get("origin", "project"),
                                   storage=entry.get("storage"),
                                   on_submit=submit, on_remove=remove)

    def _remember_connector_trust(self, name, *, layer="project"):
        """用户亲手填的连接命令等于确认过来源，直接记住信任。

        与 `/mcp add` 同一口径：不记的话，下一条消息会为刚保存的服务再弹一次
        确认框，用户会以为自己刚才的保存没生效。用户级定义本来就不需要确认。
        """
        if layer != "project":
            return
        config = next((item for item in load_mcp_servers(
            self.project, user_config=getattr(self, "user_config_path", None),
            include_disabled=True) if item.name == name), None)
        if config is None:
            return
        remember_mcp_trust(self.mcp_trust_path, str(Path(self.project).resolve()),
                           name, server_fingerprint(config))

    def _dismiss_connector_panel(self):
        """打开配置窗前先把整张级联收起：Qt 弹层抢不到焦点会自己 hide，留着会双通知。"""
        self._dismiss_add_menu()

    def _connector_count(self):
        """本项目 MCP 服务的数量（用户级 + 项目级合并，项目级覆盖同名）。

        `mcp_server_names` 只读两份 YAML 的键名，不展开每条配置，够菜单这一行
        用；读不出来（配置写坏了）就按 0 处理，不能因为一个坏 YAML 让「添加」
        菜单打不开。
        """
        try:
            from codepulse.config import mcp_server_names
            return len(mcp_server_names(self.project,
                                        user_config=getattr(self, "user_config_path", None)))
        except Exception:
            return 0

    # ── 技能：弹层里直接激活，走与 `load_skill` 工具同一条链路 ──────────
    def _skill_catalog(self):
        catalog = getattr(self, "skills_catalog", None)
        return list(catalog.list()) if catalog is not None else []

    def _skill_count(self):
        try:
            return len(self._skill_catalog())
        except Exception:
            return 0

    def _show_skill_menu(self, anchor=None):
        """技能列表全部展开，描述不截断；多了就滚动，不在中途减掉一批。

        `anchor` 是「技能」那一行：子卡贴着它右侧展开、顶端与它齐平（参考稿
        2026-11-20）。没有锚点（直接调用，例如测试或快捷键）就退回「＋」按钮。
        """
        skills = self._skill_catalog()
        if not skills:
            return
        active = set(self.active_skills.names()) if getattr(self, "active_skills", None) else set()
        entries = [{"name": skill.meta.name,
                    "detail": skill.meta.description or "已安装技能",
                    "active": skill.meta.name in active,
                    "callback": lambda on, target=skill: self._set_skill_state(target, on)}
                   for skill in skills]
        self._open_skill_panel(entries, f"技能 · {len(entries)} 个", anchor)

    def _open_skill_panel(self, entries, heading, anchor=None):
        from codepulse.glass.controls import SkillPanel

        def build():
            return SkillPanel(self, entries, None, heading=heading,
                              install=self._install_skill_from_folder,
                              manage=self._open_skills_dir,
                              on_close=self._add_panel_closed,
                              on_resize=self._place_add_panel)

        self._open_add_panel(build, anchor or self.add_button)

    def _install_skill_from_folder(self):
        """从本地目录安装技能：选一个含 SKILL.md 的目录，复制进项目技能目录。

        与 `install_skill` 工具（URL zip → 用户级目录）互补：这条是"我本机
        已经有一份"，落在项目级 `.codepulse/skills/`，跟着项目走；同名不覆盖，
        免得把用户正在用的版本悄悄换掉。
        """
        source = QFileDialog.getExistingDirectory(self, "选择技能目录（含 SKILL.md）")
        if not source:
            return
        origin = Path(source)
        if not (origin / "SKILL.md").is_file():
            self._set_status("所选目录里没有 SKILL.md，不是技能目录", timeout_ms=8000)
            return
        target = Path(self.project) / ".codepulse" / "skills" / origin.name
        if target.exists():
            self._set_status(f"技能目录 {origin.name} 已存在，未覆盖", timeout_ms=8000)
            return
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(origin, target)
            self.skills_catalog.reload(self.project)
            # reload 会重走信任拆分：未确认的项目级 Skill 停在 pending，
            # 同步宿主侧清单（/skill allow 与提示语都从这里读）。
            self.pending_skills = list(getattr(self.skills_catalog, "pending", []) or [])
        except (OSError, ValueError) as exc:
            self._set_status(f"安装技能失败：{exc}", timeout_ms=8000)
            return
        # 清单与斜杠命令是两份注册：只 reload catalog 的话新技能不出现在 `/` 里。
        self._reload_skill_commands()
        self._set_status(f"已安装技能 {origin.name}", timeout_ms=6000)

    def _open_skills_dir(self):
        """管理技能：打开项目级技能目录，用户自己整理文件夹。"""
        directory = Path(self.project) / ".codepulse" / "skills"
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._set_status(f"打不开技能目录：{exc}", timeout_ms=8000)
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))

    def _activate_skill(self, skill, *, quiet=False):
        """热读正文 → 校验预算 → 注册专属工具 → 激活。

        与 `tool/load_skill.py` 的 `execute` 是同一套顺序：跳过任何一步，Skill
        要么进不了提示词，要么声明的工具在工具表里不存在。
        `quiet` 供技能面板使用：勾选态已经是回执，再浮一条提示条就把下面的
        行挡住了；失败仍然要说，那是用户必须知道的事。
        """
        from codepulse.skills.parser import fresh_body
        from codepulse.skills import trust as skill_trust
        from codepulse.tool.skill_tool import SkillTool

        registry = getattr(self, "skills_registry", None)
        active = getattr(self, "active_skills", None)
        if registry is None or active is None:
            self._set_status("技能系统尚未就绪", timeout_ms=8000)
            return False
        try:
            body = fresh_body(skill)
            catalog = getattr(self, "skills_catalog", None)
            skill_trust.verify_project_body(
                skill,
                body,
                trust_path=getattr(catalog, "trust_path", self.skill_trust_path),
                work_dir=getattr(catalog, "work_dir", self.project),
            )
            provenance = {"source": str(skill.source),
                          "path": str(Path(skill.source_dir) / "SKILL.md")}
            active.validate(skill.meta.name, body, **provenance)
            for spec in skill.tool_specs:
                registry.register_skill_tool(SkillTool(spec))
            active.activate(skill.meta.name, body, **provenance)
        except (ValueError, OSError) as exc:
            self._set_status(f"技能 {skill.meta.name} 未能加载：{exc}", timeout_ms=8000)
            return False
        self._track_skill_tools([spec.name for spec in skill.tool_specs])
        if not quiet:
            self._set_status(f"已加载技能 {skill.meta.name}", timeout_ms=6000)
        return True

    def _track_skill_tools(self, names):
        """把刚注册的 Skill 工具挂进 `skill_tools`，否则下一轮拿不到它。

        `register_extra_tools` 是逐轮从 `self.skill_tools` 抄进"本轮注册表"的，
        启动期快照之后再激活的技能若只进 `skills_registry`，工具表里就没有它。
        """
        registry = getattr(self, "skills_registry", None)
        tracked = getattr(self, "skill_tools", None)
        if registry is None or tracked is None:
            return
        for name in names:
            tool = registry.get(name)
            if tool is not None and all(existing.name != name for existing in tracked):
                tracked.append(tool)

    def _set_skill_state(self, skill, on):
        """按目标状态激活/停用，返回真实状态。

        面板只认这个返回值：`validate` 因预算不足拒绝时，勾不能停在已激活上。
        停用要连它声明的工具一起撤——正文已经不在提示词里，工具还挂在工具表
        上，模型照着一份消失的说明去调它。
        """
        active = getattr(self, "active_skills", None)
        if active is None:
            return False
        names = [spec.name for spec in skill.tool_specs]
        if not on:
            active.deactivate(skill.meta.name)
            registry = getattr(self, "skills_registry", None)
            if registry is not None:
                for name in names:
                    registry.unregister_skill_tool(name)
            tracked = getattr(self, "skill_tools", None)
            if tracked is not None:
                tracked[:] = [tool for tool in tracked if tool.name not in set(names)]
            return skill.meta.name in active.names()
        self._activate_skill(skill, quiet=True)
        return skill.meta.name in active.names()



    def _open_plugins(self):
        from codepulse.desktop.settings.desktop_plugins import open_plugins
        open_plugins(self)

    def _open_automation(self):
        if getattr(self, '_automation_active', False):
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
        if getattr(self, "_closing", False):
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
            return 200_000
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

    def _select_session_model(self, metadata):
        """打开会话时恢复它自己的模型。

        会话档案里记着这一轮用的模型（`SessionMeta.model/provider`）。清单里
        找不到那条（换过清单、删了连接）就保持当前选择——历史记录不该把下拉
        弄空，也不该强行降级成第一个模型还告诉用户"已恢复"。
        """
        model = str(getattr(metadata, "model", "") or "")
        provider = str(getattr(metadata, "provider", "") or "")
        if not model or not self.providers:
            return False
        index = None
        if provider:
            index = next((i for i, item in enumerate(self.providers)
                          if item.model == model and item.name == provider), None)
        if index is None:
            index = next((i for i, item in enumerate(self.providers) if item.model == model), None)
        if index is None or index == self.provider_index:
            return False
        self.provider_index = index
        with QSignalBlocker(self.provider_menu):
            self.provider_menu.setCurrentIndex(index)
        if self.busy:
            # 正在跑的那一轮早就取走了自己的配置快照；运行时对象等收尾再对齐，
            # 和用户手动换模型时是同一条规矩。
            self._provider_sync_pending = True
            self._sync_reasoning_picker()
            return True
        self._provider_sync_pending = False
        self._sync_provider_runtime(close_popup=False)
        return True

    def _provider_activated(self, index):
        self._settings.sync()
        if (0 <= index < len(self.providers)
                and self._settings.value("preferences/provider_key", "") != model_key(self.providers[index])):
            self._provider_changed(index)

    def _effective_provider_config(self, config):
        from codepulse.reasoning import with_reasoning_level
        return with_reasoning_level(config, getattr(self.preferences, "reasoning_level", ""))

    def _sync_reasoning_picker(self, close_popup=True):
        from codepulse.reasoning import REASONING_TITLES, effective_reasoning_level, reasoning_options, reasoning_title
        selector = getattr(self, "reasoning_menu", None)
        if selector is None or not self.providers:
            return
        if close_popup and self.provider_menu.popup is not None:
            self.provider_menu.popup.close()
        config = self.providers[min(max(self.provider_index, 0), len(self.providers)-1)]
        options = reasoning_options(config)
        requested = getattr(self.preferences, "reasoning_level", "")
        level = effective_reasoning_level(config, requested)
        disabled = getattr(config, 'thinking', None) is False
        # 偏好里记的档位在当前模型上不存在（比如换到只支持 low/high 的 gpt-5.1
        # 而偏好还是 max）：实际发送的会被静默降一档，必须在提示里讲清楚。
        downgraded = bool(requested) and bool(options) and requested not in dict(options)
        with QSignalBlocker(selector):
            selector.clear()
            for key, _api_value in options:
                selector.addItem(reasoning_title(config, key), key)
            if level:
                selector.setCurrentIndex(next(i for i, item in enumerate(options) if item[0] == level))
            else:
                selector._current = -1
                selector.setText("Off" if disabled else "Default" if options else "Not supported")
            selector.setEnabled(bool(options) and not disabled)
            if disabled:
                tooltip = '思考已关闭'
            elif downgraded:
                tooltip = f"不支持「{REASONING_TITLES[requested]}」，按「{reasoning_title(config, level) or 'Default'}」发送"
            elif not options:
                tooltip = '不支持推理调节'
            else:
                tooltip = '推理等级'
            selector.setToolTip(tooltip)
        self.provider_menu.refresh_summary()

    def _reasoning_changed(self, index):
        if index < 0:
            return
        if getattr(self.providers[self.provider_index], 'thinking', None) is False:
            self._sync_reasoning_picker()
            return
        from codepulse.reasoning import reasoning_title
        level = self.reasoning_menu.itemData(index)
        # 偏好先落盘：本轮已经冻住自己的模型配置（见 `_launch_turn`），所以新档位
        # 对正在跑的这轮无影响，但下一轮必须用上。之前 busy 时直接 return，
        # 界面显示新档位、实际发送旧档位，用户以为改了其实没改。
        self._persist_preferences(reasoning_level=level)
        if self.busy:
            self._provider_sync_pending = True
            title = reasoning_title(self.providers[self.provider_index], level)
            self._set_status(f"推理等级已切换为「{title}」，下一轮对话生效",
                             timeout_ms=3200)
            return
        self._sync_provider_runtime()

    def _sync_provider_runtime(self, close_popup=True) -> None:
        """把依赖"当前 provider"的运行时对象重新对齐。

        模型配置变了（换模型、或在设置里改了接入列表）之后，skill 执行器、
        上下文窗口和圆环都还指着旧的那一份，必须整体刷新一次。
        """
        if not self.providers:
            return
        index = min(max(self.provider_index, 0), len(self.providers) - 1)
        executor = getattr(self, "skill_executor", None)
        if executor is not None:
            executor.config = self._effective_provider_config(self.providers[index])
        self._sync_reasoning_picker(close_popup=close_popup)
        self.context_window = self._provider_window(index)
        ring = getattr(self, "context_ring", None)
        if ring is not None:
            ring.refresh()
            if ring.popup.isVisible():
                ring.show_popup()

    def _persist_provider_changes(self, builder) -> Path | None:
        """把设置窗「模型」页的草稿写回 config.yaml，并把新配置装回运行时。

        写盘失败**不中断**偏好保存：权限 / 外观该存还是要存，模型这次没存上
        只报一行状态，用户下次再点保存即可。
        """
        changed = getattr(builder, "providers_changed", None)
        if not callable(changed) or not changed():
            return None
        providers = builder.result_providers()
        if not providers:
            return None
        page = builder._models_page
        try:
            path = self._model_config_path()
            if path != page.config_path():
                raise ConfigChangedError("模型配置来源已改变，请重新打开设置后再保存。")
            path = save_providers(self.project, providers, user_config=self.user_config_path,
                                  expected_version=page.source_version(), config_path=path,
                                  image_provider=page.image_provider(), image_defaults=page.image_defaults,
                                  trust_path=self.config_trust_path, trusted_sections=page.trusted_sections())
            loaded = self._load_model_config_file(path)
            self.config = (replace(self.config, providers=loaded.providers, image_providers=loaded.image_providers)
                           if getattr(self, "_model_source_override", None) else loaded)
        except ConfigChangedError as exc:
            latest = self._model_config_path()
            try:
                selected_cfg = self.providers[min(max(self.provider_index, 0), len(self.providers) - 1)]
                loaded = self._load_model_config_file(latest)
                self.config = (replace(self.config, providers=loaded.providers, image_providers=loaded.image_providers)
                               if getattr(self, "_model_source_override", None) else loaded)
                self.providers = self.config.providers
                self.provider_index = next(
                    (i for i, cfg in enumerate(self.providers)
                     if cfg.name == selected_cfg.name and cfg.model == selected_cfg.model),
                    next((i for i, cfg in enumerate(self.providers) if cfg.name == selected_cfg.name), 0),
                )
                self._rebuild_provider_menu()
                with QSignalBlocker(self.provider_menu):
                    self.provider_menu.setCurrentIndex(self.provider_index)
                self._sync_provider_runtime()
                page.replace_from_disk(self.providers, self.provider_index, latest)
                self._persist_preferences(provider_index=self.provider_index)
            except (OSError, ConfigError):
                pass
            self._set_status(f"保存模型配置失败：{exc}")
            return None
        except (OSError, ConfigError) as exc:
            self._set_status(f"保存模型配置失败：{exc}")
            return None
        self.providers = self.config.providers
        self.provider_index = min(max(self.provider_index, 0), max(0, len(self.providers) - 1))
        self._rebuild_provider_menu()
        self._sync_provider_runtime()
        page.mark_saved()
        monitor = getattr(self, '_model_config_watch', None)
        if monitor is not None:
            monitor.reset()
        return path

    def _capability_changed(self, index):
        if not self.busy:
            mode = self.capability_menu.itemData(index)
            if mode in CAPABILITY_PROMPTS:
                self.capability_mode = mode
                self._persist_preferences(capability_mode=mode)
                self._apply_pulse_speed(mode)

    def _apply_pulse_speed(self, mode=None):
        """把能力模式对应的脉动周期推给顶栏状态线。

        单一落点：能力模式在若干处被设置（下拉、顶栏 Spark、恢复偏好），
        全部收敛到这里，避免有哪条路径忘了同步动效。
        """
        topbar = getattr(self, "topbar", None)
        if topbar is None:
            return
        mode = self.capability_mode if mode is None else mode
        topbar.set_pulse_speed(CAPABILITY_PULSE_MS.get(mode, CAPABILITY_PULSE_FALLBACK))

    def _persist_preferences(self, **changes):
        """Write the changed fields back to the app-level store (+ the project file).

        ``appearance=False``: 改模型 / 权限 / 能力这些快捷操作只动运行时字段，
        不能把手里那份可能过期的外观快照提成应用级主题（见 docs/theme-settings.md）。
        """
        preferences = getattr(self, "preferences", None)
        if preferences is None:
            return
        if "provider_index" in changes and 0 <= changes["provider_index"] < len(self.providers):
            changes["provider_key"] = model_key(self.providers[changes["provider_index"]])
            changes["provider_source"] = str(self._model_config_path())
        for key, value in changes.items():
            setattr(preferences, key, value)
        try:
            desktop_panels.save_window_preferences(
                self.project, preferences, settings=self._settings, appearance=False,
                changed_fields=changes.keys())
        except OSError as exc:
            self._set_status(f"保存设置失败：{exc}")

    def _load_model_config_file(self, path):
        """Load a model config, gating project-controlled routing fields.

        ``~/.codepulse/config.yaml`` is maintained by the user, so it stays
        trusted.  A ``<project>/.codepulse/config.yaml`` travels with the
        repository: its ``base_url`` / ``headers`` may only route requests
        after the user explicitly saved the model configuration once.
        """
        target = Path(path)
        global_config = user_config_path(self.user_config_path)
        try:
            if os.path.normcase(str(target.resolve(strict=False))) == os.path.normcase(
                    str(global_config.resolve(strict=False))):
                return load(target)
        except (OSError, ValueError, RuntimeError):
            pass
        project = (target.parent.parent
                   if target.parent.name == ".codepulse" and target.name == "config.yaml"
                   else None)
        # A missing file has no routing fields to gate; keep the historical
        # single-argument call so callers still get the "配置文件不存在" error.
        if project is None or not target.is_file():
            return load(target)
        return load(target, project_root=project, trust_path=self.config_trust_path)

    def _model_config_path(self):
        return (getattr(self, "_model_source_override", None)
                or model_scope.save_path(self.project, self.model_scope,
                                         user_config=self.user_config_path))

    def _reload_model_config(self):
        """Publish a valid external edit without replacing the conversation or drafts."""
        from codepulse.config import config_version
        path = self._model_config_path()
        try:
            loaded = self._load_model_config_file(path)
        except (OSError, ConfigError, UnicodeError):
            # YAML parser errors can contain source lines (including API keys).
            self._set_status("模型配置更新失败，继续使用上次有效配置。请检查配置文件格式与字段。")
            return
        previous = self.providers[self.provider_index] if self.providers else None
        preferred = self.preferences.provider_key
        self.config = (replace(self.config, providers=loaded.providers, image_providers=loaded.image_providers)
                       if getattr(self, "_model_source_override", None) else loaded)
        self.providers = self.config.providers
        self.provider_index = model_index(self.providers, self.preferences)
        same_connection = False
        if previous is not None and not any(model_key(item) == preferred for item in self.providers):
            for index, item in enumerate(self.providers):
                if item.name == previous.name:
                    self.provider_index = index
                    same_connection = preferred == model_key(previous)
                    break
        self.preferences.provider_index = self.provider_index
        self._rebuild_provider_menu()
        with QSignalBlocker(self.provider_menu):
            self.provider_menu.setCurrentIndex(self.provider_index)
        self._sync_provider_runtime()
        if same_connection:
            self._persist_preferences(provider_index=self.provider_index)
        builder = getattr(self, '_settings_builder', None)
        page = getattr(builder, '_models_page', None)
        if page is not None and page._editor is None and not page.providers_changed():
            # A save-conflict recovery may already have installed this exact
            # revision. Avoid rebuilding its forms and clearing their feedback.
            if page.config_path() != path or page.source_version() != config_version(path):
                page.replace_from_disk(self.providers, self.provider_index, path)

    def _adopt_remembered_catalogue(self) -> bool:
        """把"上次选中的模型所在的那份清单"整体接过来。

        只给**自己没有 ``config.yaml``** 的工作区用（安装目录、空文件夹、通用
        会话）：它们没有自己的清单可展示，沿用上次那份比让下拉变空好。工作区
        自己有清单时绝不调用——否则换个空间就看到别处的模型，保存还会把改动
        写进别人的文件（用户报过"模型老是换套"）。

        ``preferences/provider_source`` 记着上次选中模型来自哪份文件；它和刚
        离开的那个工作区常常不是同一份，所以这里读设置而不是用上一个路径。
        """
        if self.model_scope != model_scope.WORKSPACE:
            return False
        self._settings.sync()
        key = self._settings.value("preferences/provider_key", "")
        source = self._settings.value("preferences/provider_source", "")
        if not (key and isinstance(source, str) and source):
            return False
        # 全局文件不是"借来的清单"：跟随工作区时，工作区自己的配置必须赢过它。
        if model_scope.is_user_level(source, self.user_config_path):
            return False
        if any(model_key(item) == key for item in self.config.providers):
            return False
        try:
            remembered = self._load_model_config_file(Path(source))
        except (OSError, ConfigError):
            return False  # Keep the current list if the remembered source is unavailable.
        if not any(model_key(item) == key for item in remembered.providers):
            return False
        self.config = replace(self.config, providers=remembered.providers)
        self.providers = self.config.providers
        self._model_source_override = Path(source)
        return True

    def _load_project_context(self, config=None):
        """（重新）加载与当前工作区绑定的配置与偏好。

        provider 列表、上下文窗口、偏好文件路径与启用工具都随工作区变化，
        因此切换工作区时必须整体重跑一遍；否则界面仍会沿用上一个工作区的
        模型与设置。初始化与 ``_set_project`` 共用这一处逻辑。

        模型配置按「项目级 → 用户级全局默认」解析：项目没有自己的
        ``.codepulse/config.yaml`` 时继承 ``~/.codepulse/config.yaml``。两者都没有时
        仍按老路径报错（提示语与改造前一致）；``_set_project`` 不会走到这个分支——
        它会把内存里的当前配置直接传进来沿用，空项目也能进去。

        ``model_scope == 'global'`` 时不看项目配置，所有工作区都读用户级那一份；
        文件缺失的报错也指向全局路径，用户一眼能看出该修哪份。

        工作区**自己有** ``.codepulse/config.yaml`` 时，清单就是它自己那份：
        即便上一轮在别的工作区选过别的模型，也不会把这份顶掉（见
        :meth:`_adopt_remembered_catalogue`）。
        """
        if config is not None:
            self.config = config
        else:
            path = model_scope.catalogue_path(self.project, self.model_scope,
                                              user_config=self.user_config_path)
            if path is None and self.model_scope == model_scope.GLOBAL:
                # 统一档下别回落到项目配置：那会让"统一"变成"看运气"。
                path = model_scope.user_path(self.user_config_path)
            self.config = self._load_model_config_file(
                path if path is not None else self.project / ".codepulse" / "config.yaml")
            # 这个工作区有没有自己的清单：有就必须用它，没有才轮到"沿用上次那份"。
            own_catalogue = path is not None and not model_scope.is_user_level(
                path, self.user_config_path)
            self._model_source_override = None
            if not own_catalogue:
                self._adopt_remembered_catalogue()
        self.providers = self.config.providers
        self.provider_index = 0
        self.context_window = (
            desktop_panels.resolve_window_tokens(self.providers[0]) if self.providers else 200_000
        )
        self.preferences_path = desktop_panels.preferences_path(self.project)
        self.preferences = desktop_panels.load_window_preferences(
            self.project, len(self.providers), settings=self._settings,
            persist=self._appearance_controller is None)
        self.preferences.provider_index = model_index(self.providers, self.preferences)
        self.provider_index = self.preferences.provider_index
        self.context_window = self._provider_window()
        self.enabled_tools = set(self.preferences.enabled_tools)
        self.max_iterations = MAX_ITERATIONS
        self.show_usage = self.preferences.show_usage
        self.show_elapsed = self.preferences.show_elapsed
        self.show_thinking = self.preferences.show_thinking
        self.capability_mode = self.preferences.capability_mode
        self._apply_pulse_speed()
        monitor = getattr(self, '_model_config_watch', None)
        if monitor is not None:
            monitor.reset()

    def _rebuild_provider_menu(self):
        """按新的 provider 列表重建模型下拉框（切换工作区时调用）。"""
        menu = getattr(self, "provider_menu", None)
        if menu is None:
            return
        menu.blockSignals(True)
        try:
            menu.clear()
            for provider in self.providers:
                menu.add_provider(provider)
        finally:
            menu.blockSignals(False)

    def _merge_workspace_catalogues(self):
        """当前工作区 + 所有已登记工作区的模型，按「模型 + 入口」去重。

        「所有工作区统一」不是把手上这一份复制过去，而是把各处用过的模型并成
        一份：用户说"模型是对整体来说的"，切过去只看到当前工作区那一两个，
        别处的模型就等于被藏了。去重口径见 :func:`model_scope.merge_catalogues`。
        """
        candidates = [list(self.providers)]
        for project in getattr(self.project_registry, "paths", []):
            path = project_config_path(project)
            if not path.is_file():
                continue
            try:
                candidates.append(self._load_model_config_file(path).providers)
            except (OSError, ConfigError):
                continue  # 一份坏配置不该挡住统一；它自己的工作区仍会报错。
        return model_scope.merge_catalogues(candidates)

    def set_model_scope(self, scope, *, silent=False):
        """切换模型清单范围：跟随工作区 ↔ 所有工作区统一。

        切到「统一」而全局配置文件还不存在时，先把当前工作区的清单写进去——
        否则用户会看到列表凭空变空，还会以为模型丢了。写失败就整体回退，
        不留下"设置改了但界面没变"的半截状态。
        """
        target_scope = model_scope.normalize(scope)
        if target_scope == self.model_scope:
            return True
        previous = self.model_scope
        if target_scope == model_scope.GLOBAL:
            target = model_scope.user_path(self.user_config_path)
            if not target.is_file():
                providers = self._merge_workspace_catalogues()
                if not providers:
                    self._set_status("当前没有可复制的模型配置，请先在设置里添加模型。")
                    return False
                try:
                    # 先把当前清单整份复制过去：图片/视频生成这些段落不在
                    # `save_providers` 的写入范围内，只写 providers 会把它们丢掉。
                    source = self._model_config_path()
                    if Path(source).is_file():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(source, target)
                    save_providers(self.project, providers,
                                   user_config=self.user_config_path, config_path=target,
                                   trust_path=self.config_trust_path)
                except (OSError, ConfigError) as exc:
                    self._set_status(f"无法创建全局模型配置：{exc}")
                    return False
        self.model_scope = target_scope
        self._settings.setValue("preferences/model_scope", target_scope)
        self._settings.sync()
        self._model_source_override = None
        try:
            self._load_project_context()
        except (OSError, ConfigError) as exc:
            self.model_scope = previous
            self._settings.setValue("preferences/model_scope", previous)
            self._settings.sync()
            self._set_status(f"切换模型清单失败：{exc}")
            return False
        self._rebuild_provider_menu()
        self._restore_preferences()
        if not any(model_key(item) == self.preferences.provider_key for item in self.providers):
            # 记着的那条模型不在新清单里：把解析结果写回，别让偏好一直指向
            # 一份已经不参与解析的文件。
            self._persist_preferences(provider_index=self.provider_index)
        self._refresh_models_page()
        if not silent:
            title, detail = model_scope.describe(self._model_config_path(), self.project,
                                                 user_config=self.user_config_path)
            self._set_status(f"模型清单：{title} · {detail}（{len(self.providers)} 个模型）")
        return True

    def _refresh_models_page(self):
        """设置页开着时，让它跟着换到新清单（配置路径和模型卡片一起换）。"""
        builder = getattr(self, "_settings_builder", None)
        page = getattr(builder, "_models_page", None) if builder is not None else None
        if page is None:
            return
        try:
            if page._editor is not None:
                return
            page.replace_from_disk(self.providers, self.provider_index, self._model_config_path())
        except (OSError, ConfigError):
            pass

    def _restore_preferences(self, changed_fields=None, *, refresh_appearance=True):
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
        self._sync_provider_runtime()
        self._apply_pulse_speed()
        self.enabled_tools = set(preferences.enabled_tools)
        self.max_iterations = MAX_ITERATIONS
        self.show_usage = preferences.show_usage
        self.show_elapsed = preferences.show_elapsed
        self.show_thinking = preferences.show_thinking
        self.stream_animation = preferences.stream_animation
        appearance = controller.effective if controller is not None else preferences
        theme.set_animation_theme(preferences.wallpaper_effects_enabled)
        if refresh_appearance or changed_fields is None or not set(changed_fields).issubset({'theme'}):
            self.apply_theme(appearance.theme)
            self._apply_appearance(appearance, fields=changed_fields)
        from codepulse.desktop.theme.desktop_wallpaper_effects import sync_wallpaper_effects
        sync_wallpaper_effects(self)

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
            prefs = getattr(self, "_appearance_preferences", None)
            # 输入框跟随正文字号：主题刷新等无参调用必须回到用户设置的字号，
            # 不能回落固定 BODY_SIZE，否则调过字号后一刷主题就被打回默认。
            font_size = prefs.chat_font_size if prefs is not None else typography.BODY_SIZE
        prefs = getattr(self, "_appearance_preferences", None)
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

        style(getattr(self, "edit_notice", None),
              "QFrame#editNotice { background: transparent; border: none;"
              " border-bottom: 1px solid @border; }")
        style(getattr(self, "_edit_dot", None),
              "QFrame#editNoticeDot { background: @warning; border: none; border-radius: 3px; }")
        edit_muted = self.edit_notice.findChild(QLabel) if getattr(self, "edit_notice", None) else None
        style(edit_muted, "QLabel { color: @muted; font-size: 12px; font-weight: 500; border: none; }")
        style(getattr(self, "cancel_edit_button", None),
              "QPushButton#cancelEdit { background: transparent; border: none;"
              " border-radius: 6px; color: @muted; font-size: 12px; padding: 0 8px 3px 8px; }"
              " QPushButton#cancelEdit:hover { background: @hover; color: @ink; }")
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
            reference = getattr(self, "reference_chrome", None)
            if reference and reference.active != theme.is_dark():
                reference.apply()
            return chosen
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
            workspace = getattr(self, 'file_workspace', None)
            if workspace is not None:
                workspace.sync_theme(
                    yield_ms=4 if smooth else None,
                    update_widgets=getattr(self, '_theme_reveal', None) is None,
                )
            slicer.tick()
            theme.refresh_widgets(
                self,
                yield_ms=4 if smooth else None,
                update_widgets=getattr(self, '_theme_reveal', None) is None,
            )
            slicer.tick()
            self._style_composer_surface()
            self._refresh_topbar_icons()
            slicer.tick()
            overview_ctrl = getattr(self, "overview_controller", None)
            if overview_ctrl is not None:
                # 图标与自绘组件按当前主题色渲染，换主题时整批重绘。
                overview_ctrl.refresh_theme()
            reference = getattr(self, "reference_chrome", None)
            if reference:
                reference.apply()
            slicer.tick()
            if getattr(self, "acrylic_enabled", False):
                # 亚克力 tint 是塞给 DWM 的一次性值，重绘不会重设它；档位换了要重新塞。
                # 只看"上次申请成功过"这个标志，免得对着本来就没开的窗口白调一次 DWM。
                apply_acrylic(self)
            # 揭示遮罩在场时整窗 update 是白跑：遮罩下的重绘被过滤器吃掉，窗口级
            # 的补画由揭示环逐帧驱动（`ThemeReveal._expose_delta`）。留着这条
            # 整窗 update，每次切片 yield 都会攒出一次全窗壁纸重刷。
            if getattr(self, '_theme_reveal', None) is None:
                self.update()
            # 已渲染的富文本片段带着显式前景色，主题切换必须逐段重上色。
            # `apply_theme` 可能被独立调用（系统配色、外部窗口同步、测试），不能
            # 只依赖 `_on_appearance_changed` 之后那一次 `_apply_appearance`。
            preferences = getattr(self, "_appearance_preferences", None) or self.preferences
            transcript = getattr(self, "transcript", None)
            if transcript is not None and getattr(transcript, "messages", None):
                transcript.apply_appearance(preferences, {"theme"}, smooth=smooth, slicer=slicer)
            slicer.tick()
            automation = getattr(self, '_automation_page', None)
            if automation is not None:
                automation.detail.apply_appearance(preferences, {'theme'}, smooth=smooth)
            # 占位符必须**最后**写：上面任何 setStyleSheet（refresh_widgets、reference
            # 的重磨）都会让 Qt 把 QSS 的 color 顺带写进 PlaceholderText，先写会被冲掉。
            self._apply_input_palette()
        finally:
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
        builder = getattr(self, "_settings_builder", None)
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
        automation = getattr(self, '_automation_page', None)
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
        if getattr(self, '_theme_reveal', None) is None:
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

        login = getattr(self, "_browser_login", None)
        if login is None:
            login = BrowserLogin(store, self)
            login.status.connect(lambda text: self._set_status(text, timeout_ms=5200))
            login.failed.connect(lambda text: self._set_status(text, timeout_ms=8000))
            login.changed.connect(self._sync_browser_login)
            login.succeeded.connect(self._finish_browser_login)
            self._browser_login = login
        login.start()

    def _sync_browser_login(self):
        login = getattr(self, "_browser_login", None)
        self.sidebar_navigation.account_chip.set_login_pending(login is not None and login.running)

    def _on_account_session_changed(self, session):
        self._account_reauth_required = False
        self.sidebar_navigation.account_chip.set_state(session.account if session is not None else None)

    def _on_account_session_expired(self):
        self._account_reauth_required = True
        self._pending_login_account = None
        timer = getattr(self, "_login_switch_timer", None)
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
        timer = getattr(self, "_login_switch_timer", None)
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
        timer = getattr(self, "_login_switch_timer", None)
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
        timer = getattr(self, "_login_switch_timer", None)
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
            if getattr(getattr(self, '_settings_dialog', None), '_plugin_id', None):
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
        if getattr(self, "_settings_dialog", None) is not None:
            self._settings_dialog.close()
            return
        # Opening from a fresh event-loop turn avoids a nested loop on the stack.
        QTimer.singleShot(0, self, self._open_settings_now)

    def _show_settings_category(self, category):
        """把已开的设置页切到某个分类；页面还没建好就是一次空操作。"""
        builder = getattr(self, "_settings_builder", None)
        if builder is None:
            return False
        show = (getattr(builder, "show_named_category", None) if isinstance(category, str)
                else getattr(builder, "show_category", None))
        return bool(show(category)) if callable(show) else False

    def _open_settings_now(self):
        if getattr(self, "_closing", False) or getattr(self, "_settings_dialog", None) is not None:
            return
        plugin_id = getattr(self, "_pending_plugin_config", None)
        self._pending_plugin_config = None
        if plugin_id:
            from codepulse.desktop.settings.desktop_plugins import close_plugins
            from codepulse.desktop.automation.desktop_automation import close_automation
            close_plugins(self)
            close_automation(self)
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
        live = getattr(self, "live_permission", None)
        if live is not None and getattr(live, "mode", None) != "plan":
            live.set_mode(mode)

    # ── 斜杠命令 ──────────────────────────────────────────────
    def _dispatch_command(self, text: str):
        """Handlers run in a worker thread and answer through the drain queue."""
        prompt_history.append(self.project / ".codepulse", text)
        self.prompt_history = prompt_history.load(self.project / ".codepulse")
        self.input.history = self.prompt_history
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

    def _load_session_hooks(self):
        """加载当前项目的 hooks；返回 (引擎, 被信任门挡下的项目级规则)。"""
        return load_hooks_with_pending(self.project, trust_path=self.hook_trust_path)

    def _hooks_allow_command(self, name):
        """`/hooks allow <名称>` 的 GUI 线程落地：写信任库并重载 hooks 引擎。

        `/hooks` 命令本体在 worker 线程跑（Kind.LOCAL），它经
        `DesktopCommandUI.allow_hook` 投递意图到这里；列表与「已确认」回显都由
        命令层负责，这里只做真正的状态变更。确认入口刻意做成显式命令而不是
        弹窗：用户看过 allow 回显的完整命令后亲手敲下规则名，等同 /mcp add 的
        "亲手写下启动命令"语义。
        """
        rule = next((item for item in getattr(self, "pending_hook_rules", [])
                     if item.name == name), None)
        if rule is None:
            # 意图排队期间规则可能已随项目切换消失：静默作废，只提示不落地。
            self._command_output(f"没有待确认的 hook「{name}」。", True)
            return
        remember_hook_trust(self.hook_trust_path, str(Path(self.project).resolve()),
                            rule.name, rule_fingerprint(rule))
        # 重载引擎：被挡下的规则此刻转正，其余状态不变。只把新引擎挂到当前
        # runtime 上——bind() 会重置会话身份（新 session_id、丢 writer），
        # 确认一条 hook 不该让用户丢掉正在进行的会话。
        self.hook_engine, self.pending_hook_rules = self._load_session_hooks()
        self.context_runtime.hook_engine = self.hook_engine

    def _skills_allow_command(self, name):
        """`/skill allow <名称>` 的 GUI 线程落地：写信任库并重扫 Skill 目录。

        `/skill` 命令本体在 worker 线程跑（Kind.LOCAL），它经
        `DesktopCommandUI.allow_skill` 投递意图到这里；这里只做状态变更，
        回显文案由命令层负责。重扫走 `_setup_skills`：目录、专属工具、
        fail-fast 校验与斜杠命令整套重建，与其余安装路径同一条管线。
        """
        skill = next((item for item in getattr(self, "pending_skills", [])
                      if item.meta.name == name), None)
        if skill is None:
            # 意图排队期间清单可能已随项目切换消失：只提示不落地。
            self._command_output(f"没有待确认的 Skill「{name}」。", True)
            return
        remember_skill_trust(self.skill_trust_path, str(Path(self.project).resolve()),
                             skill.meta.name, skill_fingerprint(skill))
        self._setup_skills()
        remaining = getattr(self, "pending_skills", [])
        if remaining:
            names = "、".join(item.meta.name for item in remaining)
            self._command_output(f"仍有 {len(remaining)} 个待确认的 Skill：{names}")

    def _adopt_session(self, session_id, *, synced: bool = False):
        """Point the runtime at an existing session so archives stay together."""
        self.session_controller.bind(self.project, self.conversation, session_id,
                                     active_skills=getattr(self, "active_skills", None),
                                     hook_engine=self.hook_engine, synced=synced)
        # 会话指针换了，侧栏高亮要跟着走：`/resume`、启动恢复、切空间这些路径
        # 不经过点击，也不会每次都刷新列表。
        navigation = getattr(self, "sidebar_navigation", None)
        if navigation is not None:
            navigation.mark_active_session()

    # ── Skill：扫描 / 工具 / 斜杠命令 ─────────────────────────
    def _setup_skills(self):
        """Same three-layer scan and tool wiring the terminal client uses."""
        self.active_skills = ActiveSkills()
        # 信任门与 hooks 同构：项目级 Skill 在 /skill allow 确认前不进目录。
        self.skills_catalog, self.pending_skills = load_catalog_with_pending(
            self.project, trust_path=self.skill_trust_path)
        if self.pending_skills and hasattr(self, "_status_timer"):
            names = "、".join(skill.meta.name for skill in self.pending_skills)
            self._set_status(
                f"项目带 {len(self.pending_skills)} 个未确认的 Skills，已停用：{names}；"
                "输入 /skill 查看详情，/skill allow <名称> 确认", timeout_ms=10000)
        # 安装技能要走网络栈（httpx）：启动界面时不该为它付导入成本，
        # 用到的那一刻再取。
        from codepulse.tool import InstallSkillTool

        registry = new_default_registry(self.project)
        registry.register_skill_tool(LoadSkillTool(self.skills_catalog, self.active_skills, registry))
        registry.register_skill_tool(
            InstallSkillTool(self.skills_catalog, self.project, self._reload_skill_commands)
        )
        for skill in self.skills_catalog.list():
            for spec in skill.tool_specs:
                try:
                    registry.register_skill_tool(SkillTool(spec))
                except ValueError:
                    continue
        for issue in self.skills_catalog.validate_tools(registry):
            self.skills_catalog.remove(issue.skill_name)
        self.skills_registry = registry
        self.skill_tools = [
            registry.get(name) for name in ("load_skill", "install_skill") if registry.get(name) is not None
        ]
        for skill in self.skills_catalog.list():
            self.skill_tools.extend(
                registry.get(spec.name) for spec in skill.tool_specs if registry.get(spec.name) is not None
            )
        self.skill_executor = Executor(
            self.skills_catalog,
            self.active_skills,
            registry,
            self._effective_provider_config(self.providers[self.provider_index]),
            self._skill_system_prompt,
            permission_engine=self._skill_fork_permission_engine,
            permission_prompt=self._ask_permission,
            # 与 Agent 工具子代理同构：fork 也走当前项目的 Hook 引擎，
            # PreToolUse 拦截对 Skill 子代理同样生效。用 lambda 取最新引擎，
            # /hooks allow 之类的运行期重载不被启动期快照锁死。
            hook_engine=lambda: self.hook_engine,
            version=__version__,
            # fork 出去的 Skill 也吃用户设的轮次上限：写项目时它同样会跑很久。
            max_iterations=getattr(self, "max_iterations", MAX_ITERATIONS),
            file_history=lambda: self.file_history,
            make_checkpoint=lambda label: self.session_controller.checkpoint(label),
        )
        self._reload_skill_commands()

    def _skill_fork_permission_engine(self):
        """Skill fork 子代理的权限引擎。

        优先复用当前回合的 live 引擎——它带 UI 档位、会话授权和最新规则；
        回合还没跑过时按当前 UI 档位现建。绝不能像旧实现那样裸建引擎：
        mode=None 会回落到用户层 defaultMode，用户层写 bypassPermissions 而
        会话选「默认」时，子代理就绕过了会话档位。
        """
        live = getattr(self, "live_permission", None)
        if live is not None:
            return live
        return PermissionEngine(
            self.project,
            mode="plan" if getattr(self, "plan_mode", False) else getattr(self, "permission_mode", None),
            sandbox=getattr(getattr(self, "skills_registry", None), "sandbox", None),
        )

    def _skill_system_prompt(self):
        return self._agent_system_prompt(self.providers[self.provider_index])

    def register_extra_tools(self, registry):
        """Give the turn registry the Skill tools plus the sub-Agent / team tools."""
        for tool in getattr(self, "skill_tools", []):
            try:
                registry.register_skill_tool(tool)
            except ValueError:
                continue
        for tool in (*getattr(self, "agent_tools", []), *getattr(self, "team_tools", [])):
            try:
                registry.register(tool)
            except ValueError:
                continue

    # ── Worktree 隔离（ch14）──────────────────────────────────
    def _setup_worktree(self):
        """目录不是 git 仓库根时保持 None：/worktree 会明确说明原因。"""
        self.active_cwd = ""
        if self.selected_project is None:
            self.worktree_manager = None
            return
        self.worktree_manager = open_manager(self.project)
        if self.worktree_manager is None:
            return
        session = self.worktree_manager.current_session()
        # 上次没退出 Worktree 就关了客户端：恢复成「还在副本里」，否则用户以为
        # 自己的改动落在主仓库上，而实际上它们一直写在副本目录。
        if session is not None and session.worktree_path:
            self.active_cwd = session.worktree_path

    def effective_cwd(self) -> str:
        """本轮的工作目录：进入 Worktree 后是副本路径，否则是项目根。"""
        return self.active_cwd or str(self.project)

    def worktree_accessor(self):
        manager = getattr(self, "worktree_manager", None)
        if manager is None:
            return None
        return WorktreeAdapter(manager, self._set_active_cwd)

    def _set_active_cwd(self, path):
        # 命令分派在线程里跑，这里只改属性；界面上由 /worktree 自己的输出交代
        # 去向，不在这里碰 widget。
        self.active_cwd = str(path or "")

    # ── 子 Agent 与后台任务 ───────────────────────────────────
    def _setup_subagents(self):
        backend = self._project_backends.get(self.project)
        if backend is None:
            backend = ProjectBackend(self.project, getattr(self, "worktree_manager", None))
            self._project_backends[self.project] = backend
        self.project_backend = backend
        self.subagent_catalog = backend.catalog
        # 项目级角色定义同样有信任门（subagent/trust.py）：未确认的不进目录，
        # 否则克隆一个仓库就等于让对方替换子 Agent 的系统提示词。
        pending = list(getattr(backend.catalog, "pending", []) or [])
        if pending and hasattr(self, "_status_timer"):
            names = "、".join(item.name for item in pending)
            self._set_status(
                f"项目带 {len(pending)} 个未确认的 Agent 定义，已停用：{names}；"
                "输入 /agents 查看详情，/agents allow <名称> 确认", timeout_ms=10000)
        self.task_manager = backend.tasks
        self.team_manager = backend.teams
        self.agent_tool = backend.agent_tool
        self.agent_tool.worktree_mgr = getattr(self, "worktree_manager", None)
        self.team_runtime = backend.runtime
        self.agent_tools = backend.agent_tools
        self.team_tools = backend.team_tools
        self._start_task_notifications()
        self._start_team_consumer()
        overview = getattr(self, "overview_store", None)
        if overview is not None:
            overview.on_session_changed()

    def team_tool_filter(self, name: str) -> bool:
        """没建团队时把建队/派活类工具藏起来，免得模型对着空气调它们。"""
        from codepulse.team import tools as team_tools

        manager = getattr(self, "team_manager", None)
        if manager is None:
            return True
        if name in team_tools.TEAM_ONLY_TOOLS and not manager.list():
            return False
        return True

    def _subagent_host(self):
        """Infrastructure a child Agent shares with the running main Agent."""
        provider = getattr(self, "live_provider", None)
        registry = getattr(self, "live_registry", None)
        if provider is None or registry is None:
            return None
        from codepulse.agent.agent_tool import SubAgentHost
        from codepulse.llm import new_provider
        cfg = self.providers[min(max(self.provider_index, 0), len(self.providers) - 1)]

        def _subagent_provider(model):
            switched = cfg.for_subagent_model(model) if model else None
            return new_provider(self._effective_provider_config(switched)) if switched is not None else None

        return SubAgentHost(
            provider=provider,
            registry=registry,
            permission_engine=getattr(self, "live_permission", None),
            permission_prompt=self._ask_permission,
            hook_engine=getattr(self, "hook_engine", None),
            version=__version__,
            cwd=self.effective_cwd(),
            file_history=self.file_history,
            max_iterations=self.max_iterations,
            system_prompt=self._skill_system_prompt(),
            provider_factory=_subagent_provider,
            summary_provider=getattr(self, "live_summary_provider", None),
        )

    def _provider_for_model(self, model):
        """Role definitions may pin a model; other roles inherit the current one."""
        if not model or not self.providers:
            return None
        from codepulse.llm import new_provider

        index = min(max(self.provider_index, 0), len(self.providers) - 1)
        switched = self.providers[index].for_subagent_model(model)
        return new_provider(self._effective_provider_config(switched)) if switched is not None else None

    def _start_task_notifications(self):
        loop = self.worker_loop()
        manager = self.task_manager
        project = self.project
        sink = self.messages.bind(events.EventScope(project))

        def start():
            previous = getattr(self, "_consumer_task", None)
            if previous is not None and not previous.done():
                previous.cancel()
            self._consumer_task = loop.create_task(self._consume_task_done(manager, project, sink))

        loop.call_soon_threadsafe(start)

    def _start_team_consumer(self):
        """常驻消费队员消息：空闲时唤醒 Lead，与终端版的 drain_leads 同一套语义。"""
        loop = self.worker_loop()
        manager = self.team_manager
        sink = self.messages.bind(events.EventScope(self.project))

        def start():
            previous = getattr(self, "_team_consumer_task", None)
            if previous is not None and not previous.done():
                previous.cancel()
            self._team_consumer_task = loop.create_task(self._consume_team_messages(manager, sink))

        loop.call_soon_threadsafe(start)

    async def _consume_team_messages(self, manager, sink):
        """在 worker 循环线程上收队员消息，只把文本投进队列。

        "要不要开一轮、怎么渲染"全在 GUI 线程的 `_drain` 里决定——这里碰 widget
        就是跨线程操作界面。
        """
        while True:
            await asyncio.sleep(TEAM_POLL_SECONDS)
            try:
                messages = manager.drain_leads()
            except Exception:
                logging.getLogger(__name__).warning("team mailbox drain failed", exc_info=True)
                continue
            if messages:
                sink.put(events.TeamReport("\n".join(messages)))

    async def _shutdown_worker_loop(self):
        """Cancel the notification consumers, then stop the loop itself."""
        for attribute in ("_consumer_task", "_team_consumer_task"):
            task = getattr(self, attribute, None)
            if task is None:
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            setattr(self, attribute, None)
        await self._end_session_hooks()
        await asyncio.gather(*(service.close() for service in getattr(self, '_automatic_memory_services', [])),
                             return_exceptions=True)
        await asyncio.gather(*(backend.close() for backend in self._project_backends.values()), return_exceptions=True)
        asyncio.get_running_loop().stop()

    # ── Hook 收口 ─────────────────────────────────────────────
    def _hook_payload(self, event: HookEvent, **extra) -> dict:
        runtime = getattr(self, "context_runtime", None)
        payload = {
            "event": event.value,
            "session_id": getattr(self, "session_id", None) or getattr(runtime, "session_id", ""),
            "cwd": str(self.project),
            "mode": getattr(self, "permission_mode", None) or "default",
        }
        payload.update(extra)
        return payload

    def _has_hook_rules(self, event: HookEvent) -> bool:
        """这条事件上有没有规则要跑。

        没有规则就不必惊动 worker 循环——绝大多数使用者根本没配 Hook，不该为
        一个空事件付出一条常驻线程的代价（也让"没装 Hook 时行为与以前完全一致"
        成为可验证的事实，而不是口头保证）。
        """
        engine = getattr(self, "hook_engine", None)
        if engine is None:
            return False
        return any(getattr(rule, "event", None) == event for rule in getattr(engine, "rules", ()))

    def _spawn_hook_chain(self, *steps: tuple[HookEvent, dict]) -> None:
        """按顺序派发一串会话事件，界面不等待 Hook 执行。

        用于 new_chat / 打开历史会话这类**同步**路径：SessionEnd 的 payload 在
        换掉 session_id 之前就抓好了，所以后台任务晚一步跑，看到的仍是旧会话的
        标识。拦截类事件不在这里——它们必须同步返回判定结果（见 _run_prompt_gate）。

        任务记在 worker 循环自己的集合里（不是在 GUI 线程里攒 future），退出时
        由 _drain_hook_chains 在**同一条循环**上等待，避免跨线程等待自己而死锁。
        """
        if not any(self._has_hook_rules(event) for event, _ in steps):
            return
        binding = HookBinding(self.hook_engine, self.context_runtime)
        self.worker_loop().call_soon_threadsafe(self._schedule_hook_chain, steps, binding)

    def _schedule_hook_chain(self, steps: tuple[tuple[HookEvent, dict], ...], binding) -> None:
        """在 worker 循环线程上把一个事件链变成任务。"""
        task = asyncio.ensure_future(binding.chain(steps))
        self._hook_chain_tasks.add(task)
        task.add_done_callback(self._hook_chain_tasks.discard)

    async def _drain_hook_chains(self, timeout: float = 1.5) -> None:
        """给还在飞的会话事件链一个有限的收尾窗口，超时就放弃。

        不加这一步，"刚切完会话就退出"会让 SessionEnd / SessionStart 双双丢失。
        """
        tasks = tuple(self._hook_chain_tasks)
        if not tasks:
            return
        try:
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            logging.getLogger(__name__).debug("hook chain did not finish before exit")

    async def _dispatch_hook(self, event: HookEvent, **extra) -> DispatchResult:
        """派发一个会话级事件；prompt 动作的文本进入下一轮 reminder 队列。"""
        return await self._dispatch_payload(event, self._hook_payload(event, **extra))

    async def _dispatch_payload(self, event: HookEvent, payload: dict) -> DispatchResult:
        """与 Agent 内部那套一致：Hook 自己的意外只记日志，绝不阻断界面流程。

        唯一的例外是拦截类事件——判定要同步返回给调用方，所以 CancelledError
        继续传播，其余意外由调用方（_run_prompt_gate）按"拦不住"处理。
        """
        return await HookBinding(self.hook_engine, self.context_runtime).dispatch(event, payload)

    async def _end_session_hooks(self, timeout: float = 1.5) -> None:
        """SessionEnd 只派发一次，并给还在跑的异步 Hook 一个收尾窗口。

        桌面端是区别于 TUI 的另一个宿主：没有这一步，退出时还在飞的 async Hook
        会随进程一起消失——用户脚本被杀、通知只发出半截。顺序与 TUI 的
        _close_and_exit 一致：先派发 SessionEnd，再等（有界），最后取消余下的。
        """
        if getattr(self, "_session_ended", False):
            return
        self._session_ended = True
        engine = getattr(self, "hook_engine", None)
        if engine is None:
            return
        # 先给"切换会话"留下的 SessionEnd / SessionStart 链一个窗口，再派发本次
        # 退出的 SessionEnd：否则刚 /clear 或刚打开一个历史会话就关窗，前一条链
        # 会整体消失。这个窗口单独限时，免得把后面 wait_for_pending 的预算挤掉。
        await self._drain_hook_chains(min(timeout, 1.0))
        await self._dispatch_hook(HookEvent.SESSION_END)
        wait = getattr(engine, "wait_for_pending", None)
        if callable(wait):
            try:
                await asyncio.wait_for(wait(), timeout=timeout)
            except asyncio.TimeoutError:
                logging.getLogger(__name__).debug("pending hook actions did not finish before exit")
            except Exception:
                logging.getLogger(__name__).warning("hook drain failed", exc_info=True)
        cancel = getattr(engine, "cancel_pending", None)
        if callable(cancel):
            cancel()

    async def _consume_task_done(self, manager, project, sink):
        """The manager and project stay bound for this consumer's lifetime."""
        queue = manager.subscribe_done()
        while True:
            task_id = await queue.get()
            task = manager.get(task_id)
            if task is None:
                continue
            runtime = getattr(self, "context_runtime", None)
            if runtime is not None and self.project == project:
                runtime.append_reminders([self._task_notification(task)])
            sink.put(events.TaskNotice(str(task.id), str(task.name)))

    @staticmethod
    def _task_notification(task):
        from codepulse.task import Status

        if task.status is Status.COMPLETED:
            body = task.result or "（子 Agent 没有返回文本）"
        elif task.err is not None:
            body = f"{type(task.err).__name__}: {task.err}"
        elif task.status is Status.CANCELLED:
            body = "（任务已取消）"
        else:
            body = task.result or "（没有结果）"
        name = f' (name="{task.name}")' if task.name else ""
        return f"<task-notification>\nTask {task.id}{name}: {task.status}\nResult: {body}\n</task-notification>"

    def _skill_summaries(self):
        from codepulse.command import SkillSummary

        return [
            SkillSummary(skill.meta.name, skill.meta.description, str(skill.source), skill.meta.mode)
            for skill in self.skills_catalog.list()
        ]

    def _reload_skill_commands(self):
        from codepulse.command import register_skills_as_commands, remove_skill_commands

        remove_skill_commands(self.command_registry)
        register_skills_as_commands(self.command_registry, self._skill_summaries(), self.skill_executor)

    def _open_session_by_id(self, session_id):
        return self.conversation_view._open_session_by_id(session_id)

    def _command_extension(self, name, arguments):
        if name == "memory":
            self._memory_command(arguments)
        elif name == "permission":
            requested = arguments.removeprefix("mode ").strip()
            if requested in {"trust project", "trust local"}:
                self.permission_menu.request_policy_review(requested.split()[1])
            elif requested == "policies" or requested.startswith(("trust ", "revoke ")):
                from codepulse.permission.review import policy_command
                from codepulse.permission.rule import RuleSet
                try:
                    self._command_output(policy_command(RuleSet(self.project), requested))
                    live = getattr(self, "live_permission", None)
                    if live is not None:
                        live.reload_rules()
                except (OSError, ValueError) as exc:
                    self._command_output(str(exc), True)
            elif requested in {"default", "acceptEdits", "plan", "bypassPermissions"}:
                # 只有真的应用成功才说"已切换"；旧档位会在这里如实说明原因。
                if self._apply_permission_mode(requested):
                    self._command_output(f"权限模式已切换为 {requested}。")
            elif requested == "reload":
                self._command_output("已重新读取权限规则（每轮请求都会重新加载规则文件）。")
            else:
                self._command_output(
                    "用法：/permission [mode default|acceptEdits|plan|bypassPermissions | reload | policies | trust project|local | revoke project|local]", True
                )
        elif name == "resume":
            self._resume_from_command(arguments)
        elif name == "rewind":
            self._rewind_command(arguments)
        elif name == "mcp":
            self._mcp_command(arguments)
        elif name == "doctor":
            self._doctor_command(arguments)
        elif name == "hooks_allow":
            self._hooks_allow_command(arguments)
        elif name == "skills_allow":
            self._skills_allow_command(arguments)
        elif name == "settings":
            self.open_settings()
        elif name == "teams":
            # 延后一拍再开模态窗：`_command_extension` 是在 `_drain` 的循环里被调的，
            # 直接在这里 exec() 会把队列的后续处理一起卡在嵌套事件循环里。
            QTimer.singleShot(0, self, self._show_teams)
        else:
            self._command_output(f"/{name} 在桌面端尚未接入。", True)

    def _memory_command(self, arguments):
        # memory_manager 由 _reset_session_resources() 无条件创建，桌面端长期记忆
        # 是接好的；这里不再留"尚未接入"的分支（那是终端版时代的过时文案）。
        manager = self.memory_manager
        if arguments in {"", "list"}:
            manager.rebuild_index()
            self._command_output(manager.build_system_reminder() or "尚无长期记忆。")
        elif arguments == "rebuild":
            manager.rebuild_index()
            self._command_output("已重建记忆索引。")
        elif arguments.startswith("clear"):
            scope = arguments.partition(" ")[2] or "project"
            if self._confirm("清空长期记忆", f"将删除 {scope} 范围的记忆笔记文件，此操作不可撤销。", "清空"):
                manager.clear(scope)
                self._command_output(f"已清空 {scope} 范围的长期记忆。")
        else:
            self._command_output("用法：/memory [list | rebuild | clear project | clear user | clear all]", True)

    # ── 本轮变更：差异 / 撤销 ────────────────────────────────
    def _backup_text(self, history, backup_name) -> str:
        if not backup_name or history is None:
            return ""
        try:
            return (history.directory / backup_name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def _undo_turn_changes(self):
        snapshots = list(getattr(getattr(self, "file_history", None), "snapshots", []))
        if not snapshots:
            self._set_status("没有可回滚的检查点")
            return
        self._rewind_command(str(len(snapshots) - 1))

    def _show_turn_diff(self, files, *, backups=None, title="本轮代码变更"):
        history = getattr(self, "file_history", None)
        snapshots = list(getattr(history, "snapshots", [])) if history is not None else []
        if backups is None:
            backups = (snapshots[-1].backups or {}) if snapshots else {}
        rows = []
        seen = set()
        for name, _added, _removed in files or []:
            if name in seen:
                continue
            seen.add(name)
            before = self._backup_text(history, backups.get(name))
            target = self.project / name
            after = ""
            if target.is_file():
                try:
                    after = target.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    after = ""
            rows.append((name, before, after))
        # Reuse the right-hand workspace for turn and checkpoint differences.
        from codepulse.desktop.workspace.desktop_diff import show_turn_diff
        show_turn_diff(self, title, rows)

    def _rewind_command(self, arguments):
        history = getattr(self, "file_history", None)
        snapshots = list(getattr(history, "snapshots", []))
        if not snapshots:
            self._command_output("当前会话没有可回滚的检查点（检查点在每轮用户消息前创建）。")
            return
        if not arguments.strip():
            lines = ["可回滚的检查点（用 /rewind <序号> 恢复代码与对话）："]
            lines.extend(f"  {index}  {snapshot.label}" for index, snapshot in enumerate(snapshots))
            self._command_output("\n".join(lines))
            return
        try:
            index = int(arguments.strip())
        except ValueError:
            self._command_output("用法：/rewind 或 /rewind <序号>", True)
            return
        if not 0 <= index < len(snapshots):
            self._command_output(f"序号需在 0–{len(snapshots) - 1} 之间。", True)
            return
        snapshot = snapshots[index]
        if not self._confirm("回滚检查点", f"恢复到检查点 {index}（{snapshot.label}），并回退对话历史。项目内的代码改动会被撤销。", "回滚"):
            return
        try:
            changes, messages = history.rewind(index, restore_files=True)
        except (OSError, ValueError) as exc:
            self._command_output(f"回滚失败：{exc}", True)
            return
        # Rewind stays in this session: publish the replacement through its
        # writer callback so reopening restores the same rewound history.
        self.conversation.replace_messages(messages)
        self._render_conversation()
        self._set_chat_mode(bool(messages))
        self._command_output(
            f"已回滚到检查点 {index}；恢复的文件：{', '.join(changes) if changes else '无'}"
        )
        if self.session_id is not None:
            try:
                self.session_controller.save()
            except (OSError, ValueError):
                pass

    def _start_compact(self):
        if self.busy:
            self._command_output("请等待当前任务完成。", True)
            return
        if not self.conversation.history:
            self._command_output("当前没有可压缩的对话。")
            return
        monitor = getattr(self, '_model_config_watch', None)
        if monitor is not None:
            monitor.check_now()
        self.session_controller.prepare_turn()
        self._cancel_requested.clear()
        provider_cfg = self._effective_provider_config(self.providers[self.provider_index])
        self.busy = True
        self._turn_started = time.monotonic()
        self._keep_animating()
        self._last_error = ""
        self._stopped = False
        self._set_status("正在压缩上下文…")
        overview = getattr(self, "overview_store", None)
        if overview is not None:
            overview.on_turn_state_sync()
        # 空输入该是禁用的发送钮 + 停止钮；压缩期间用户仍可打字排队。
        self._input_changed()
        self.session_runs.start("_run_compact", (provider_cfg,))

    def _mcp_command(self, arguments=""):
        """查看 / 增删 MCP 工具服务；子命令语义与终端版保持一致。

        增删改的是项目级 `.codepulse.yaml`，与终端版同一个文件。桌面端每轮请求都会
        重新连接，所以写入后下一条消息即可生效；这里额外连接一次只是为了当场告诉
        用户"能用/不能用"，验证完就断开，不留下长期存活的客户端。
        """
        parts = [item.strip('"') for item in shlex.split(arguments, posix=False)] if arguments else []
        sub = (parts[0] if parts else "list").lower()
        if sub in {"list", ""}:
            self._mcp_list_command()
        elif sub == "add":
            self._mcp_add_command(parts[1:])
        elif sub == "remove":
            self._mcp_remove_command(parts[1:])
        else:
            self._command_output(MCP_COMMAND_USAGE, True)

    def _mcp_list_command(self):
        rows = configured_mcp_servers(self.project)
        if not rows:
            self._command_output("当前项目未配置 MCP 工具服务。\n\n" + MCP_COMMAND_USAGE)
            return
        state = dict(getattr(self, "mcp_summary", []))
        # 停用的条目不会出现在本轮连接摘要里：不标出来会被读成"连过了但没成功"。
        disabled = {config.name for config in load_mcp_servers(
            self.project, user_config=getattr(self, "user_config_path", None),
            include_disabled=True) if not config.enabled}
        lines = ["MCP 工具服务："]
        for name, kind, target in rows:
            status = "已停用" if name in disabled else state.get(name, '本轮未连接')
            lines.append(f"  {name}  ·  {kind}  ·  {status}\n      {target}")
        lines.append(f"配置文件：{Path(self.project) / '.codepulse.yaml'}")
        self._command_output("\n".join(lines))

    @staticmethod
    def _split_mcp_definition(tokens):
        """把 `-e K=V` / `-H K=V` 从命令行里摘出来，返回 (endpoint 与参数, definition)。

        与终端版同一套解析：`-e/--env` 只对 stdio 有意义，`-H/--header` 只对 http
        有意义，所以按 endpoint 类型决定挂到哪一边。
        """
        env: dict[str, str] = {}
        headers: dict[str, str] = {}
        rest: list[str] = []
        pending = None
        for token in tokens:
            if pending == "env" and "=" in token:
                key, value = token.split("=", 1)
                env[key] = value
                pending = None
                continue
            if pending == "header" and "=" in token:
                key, value = token.split("=", 1)
                headers[key] = value
                pending = None
                continue
            if token in {"-e", "--env"}:
                pending = "env"
                continue
            if token in {"-H", "--header"}:
                pending = "header"
                continue
            rest.append(token)
        if not rest:
            return rest, None
        endpoint = rest[0]
        if endpoint.lower().startswith(("http://", "https://")):
            definition = {"type": "http", "url": endpoint}
            if headers:
                definition["headers"] = headers
        else:
            definition = {"type": "stdio", "command": endpoint, "args": rest[1:]}
            if env:
                definition["env"] = env
        return rest, definition

    def _mcp_add_command(self, rest):
        if len(rest) < 2:
            self._command_output(MCP_COMMAND_USAGE, True)
            return
        name = rest[0]
        if name in {row[0] for row in configured_mcp_servers(self.project)}:
            self._command_output(f"{name} 已在配置中；如需更换请先 /mcp remove {name}。", True)
            return
        _tokens, definition = self._split_mcp_definition(rest[1:])
        if definition is None:
            self._command_output(MCP_COMMAND_USAGE, True)
            return
        try:
            upsert_mcp_server(self.project, name, definition)
        except ValueError as exc:
            self._command_output(f"写入配置失败：{exc}", True)
            return
        path = Path(self.project) / ".codepulse.yaml"
        config = next((item for item in load_mcp_servers(self.project) if item.name == name), None)
        if config is None:
            self._command_output(f"配置校验未通过，已写入 {path} 但连接时会被跳过；修正后重试。", True)
            return
        # 用户刚刚亲手写下了启动命令，等于已经确认过来源：直接记住信任，
        # 免得下一条消息又为同一个服务弹一次确认框。
        remember_mcp_trust(self.mcp_trust_path, str(self.project.resolve()), name, server_fingerprint(config))
        self._command_output(f"已写入 {path}，正在验证连接 …")
        self._verify_mcp_connection(config)

    def _verify_mcp_connection(self, config):
        """连一次、报结果、立刻断开；真正的注册发生在下一轮请求里。

        必须另起线程：命令分派发生在 GUI 线程上（`_command_extension` 由 `_drain`
        调用），而连接一个 MCP Server 动辄几十秒，在这里同步等待会把整个界面冻住。
        完成后把结果投回队列，由 `_drain` 在 GUI 线程上渲染。
        """
        from codepulse.desktop.settings.desktop_mcp import probe_mcp_server

        project = self.project
        sink = self.messages.bind()
        def worker():
            future = None
            try:
                loop = self.worker_loop()
                future = asyncio.run_coroutine_threadsafe(probe_mcp_server(config, project), loop)
                ok, _badge_summary, message = future.result(timeout=MCP_PROBE_TIMEOUT)
            except Exception as exc:  # 超时 / 连接炸了都要给出结论，不能哑火
                if future is not None and not future.done():
                    future.cancel()
                ok, message = False, f"{config.name} 验证失败：{type(exc).__name__}: {exc}"
            suffix = "发送下一条消息时会自动加载。" if ok else "配置已保留，修正后重试。"
            sink.put(events.CommandOutput(f"{message}；{suffix}", not ok))

        threading.Thread(target=worker, name="mcp-probe", daemon=True).start()

    def _doctor_command(self, arguments=""):
        from codepulse.desktop.chat.desktop_doctor import run_doctor_check

        mode = arguments.strip().lower()
        if mode not in {"", "quick"}:
            self._command_output(
                "用法：/doctor [quick]\n"
                "  /doctor       运行完整自检（含并发探测已启用的 MCP 服务）\n"
                "  /doctor quick 仅检查运行环境、诊断日志与本地配置，不连接 MCP",
                True,
            )
            return
        probe_mcp = mode != "quick"
        self._command_output("正在运行自检 …" if probe_mcp else "正在检查本地环境与配置 …")
        project = self.project
        user_config = getattr(self, "user_config_path", None)
        active_cwd = getattr(self, "active_cwd", "") or project
        model_name = self.command_ui.model_name() if hasattr(self, "command_ui") else ""
        perm_mode = self.command_ui.mode() if hasattr(self, "command_ui") else getattr(self, "permission_mode", "")
        sink = self.messages.bind()

        def worker():
            try:
                report, _summary = asyncio.run(
                    run_doctor_check(
                        project,
                        user_config=user_config,
                        active_cwd=active_cwd,
                        model_name=model_name,
                        permission_mode=perm_mode,
                        probe_mcp=probe_mcp,
                    )
                )
                sink.put(events.CommandOutput(report, False))
            except Exception as exc:
                sink.put(events.CommandOutput(f"自检失败：{type(exc).__name__}: {exc}", True))

        threading.Thread(target=worker, name="doctor-check", daemon=True).start()

    def _mcp_remove_command(self, rest):
        if not rest:
            self._command_output(MCP_COMMAND_USAGE, True)
            return
        name = rest[0]
        if remove_mcp_server(self.project, name):
            from codepulse.desktop.settings.desktop_mcp import clear_mcp_summary

            clear_mcp_summary(self, name)
            self._command_output(f"已从 {Path(self.project) / '.codepulse.yaml'} 移除 {name}；下一条消息起不再连接。")
        else:
            self._command_output(f"项目配置里没有 {name}。")

    def _confirm(self, title, detail, accept_text="确认"):
        # 同一个紧凑骨架：标题一行、说明一段、动作条一行，宽度收到 408。
        # 走到这里的都是不可逆动作（删会话 / 清记忆 / 回滚检查点）：确认键
        # 走实心红（白字 + 深红描边），取消键补一圈边框，两个才读成一对。
        from codepulse.glass.form import FormDialog
        dialog = FormDialog(self, title, hint=detail, width=408)
        dialog.footer.addStretch(1)
        dialog.add_footer("取消", dialog.reject, "outline")
        dialog.add_footer(accept_text, dialog.accept, "dangerSolid")
        return dialog.exec() == QDialog.DialogCode.Accepted

    # ── 用量与压缩 ────────────────────────────────────────────
    def _usage_text(self):
        if not (self.total_input_tokens or self.total_output_tokens):
            return ""
        text = f"本次会话用量：输入 {self.total_input_tokens:,} · 输出 {self.total_output_tokens:,}"
        if self.cache_read_tokens or self.cache_write_tokens:
            text += f" · 缓存读 {self.cache_read_tokens:,} / 写 {self.cache_write_tokens:,}"
        return text

    def _refresh_usage(self):
        ring = getattr(self, "context_ring", None)
        if ring is not None:
            ring.refresh()
        self._persist_usage()
        if not self.busy:
            self._set_status("")

    def _persist_usage(self):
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
        if not any(usage) and not compactions:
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
        )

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
            ring = getattr(self, "context_ring", None)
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

    def _edit_view_from_top(self):
        """编辑长消息时视图停回开头，光标仍留在末尾。

        `moveCursor(End)` 之后 Qt 会把视图滚到光标处；行数一旦超过输入框的
        `MAX_VISIBLE_LINES`（12 行），开头那几行就被滚出去了，看着像原文被
        截断（2026-11-16 用户截图：气泡里有「使用Three.js…」，编辑框里从
        「action4 3D 拆解可视化页面：」开始）。光标位置不动，接着写还是续在末尾；
        高度自适应那一拍的 ensureCursorVisible 会再拉一次，所以压两拍。
        """
        editor = self.input
        editor.verticalScrollBar().setValue(0)
        for delay in (0, 40):
            QTimer.singleShot(delay, editor, lambda: editor.verticalScrollBar().setValue(0))

    def _edit_message(self, message):
        pending = getattr(message, 'pending_message', None)
        if pending is not None:
            # 已在对话里、但模型还没读到：编辑等于撤回后改回草稿（任务还在跑）。
            self._edit_pending_message(pending)
            return
        index = message.history_index
        if message.role != "user" or index is None or not 0 <= index < len(self.conversation.history):
            return
        if self.busy:
            # 正在回复时点编辑：先停下本轮，停稳后由 `_run_deferred_message_action` 接着走。
            self._defer_message_action(message, "edit")
            return
        target_msg = self.conversation.history[index]
        target_content = target_msg.content
        target_images = list(target_msg.images)
        history = getattr(self, "file_history", None)
        if history is None or not getattr(history, "snapshots", None):
            self._enter_message_edit(message, target_content, target_images)
            return
        if self._edit_probe_job is not None:
            # 上一条的检查点比对还在跑：不叠加任务，也不中途换编辑对象。
            self._set_status("正在比对检查点，请稍候")
            return
        # “这条消息之后改了哪些文件”要在工作线程里比对：备份读盘加全文
        # difflib，大仓库会卡住 UI。结果回来后再决定弹确认框还是直接编辑。
        self._edit_probe = (message, index, target_content, target_images, "edit")
        job = WorkspaceJob("edit_probe", 0, lambda cancelled: self._probe_checkpoint(history, index))
        job.signals.completed.connect(self._edit_probe_finished, Qt.ConnectionType.QueuedConnection)
        self._edit_probe_job = job
        QThreadPool.globalInstance().start(job)

    def _probe_checkpoint(self, history, index):
        """工作线程入口：定位检查点并汇总其后文件改动，不碰任何 Qt 对象。"""
        try:
            snap_idx = history.snapshot_for_history_index(index)
        except (OSError, ValueError):
            return None, []
        if snap_idx is None:
            return None, []
        backups = getattr(history.snapshots[snap_idx], "backups", None) or {}
        if not backups:
            return snap_idx, []
        return snap_idx, history.summarize_changes(snap_idx)

    def _recall_message(self, message):
        """页脚 ↩：整条撤回。未读补充直接摘掉；历史行先确认，确认后若本轮仍在跑
        再停下并回退到该消息之前——点「取消」绝不打断正在运行的回复。"""
        pending = getattr(message, 'pending_message', None)
        if pending is not None:
            self._withdraw_pending_message(pending)
            return
        index = message.history_index
        if message.role != "user" or index is None or not 0 <= index < len(self.conversation.history):
            return
        target_msg = self.conversation.history[index]
        target_content = target_msg.content
        target_images = list(target_msg.images)
        history = getattr(self, "file_history", None)
        if history is None or not getattr(history, "snapshots", None):
            # 没有检查点也要先确认：撤回是不可逆动作，绝不静默删轮，也不在确认前停掉运行中的回复。
            prompt = (
                "当前回复正在进行中，确认后将先停止并撤回这条消息及其后的对话（没有可还原的文件检查点）。"
                if self.busy else
                "撤回这条消息及其后的对话？没有可还原的文件检查点。"
            )
            if self._confirm("确认撤回", prompt, "撤回"):
                self._execute_confirmed_recall(message, index, target_content, None, False)
            return
        if self._edit_probe_job is not None:
            # 上一条的检查点比对还在跑：不叠加任务，也不中途换撤回对象。
            self._set_status("正在比对检查点，请稍候")
            return
        # “这条消息之后改了哪些文件”要在工作线程里比对（同编辑入口的探测），
        # 结果回来后先弹确认框；只有用户点确认后才停止运行中的回复并执行回退。
        self._edit_probe = (message, index, target_content, target_images, "recall")
        job = WorkspaceJob("edit_probe", 0, lambda cancelled: self._probe_checkpoint(history, index))
        job.signals.completed.connect(self._edit_probe_finished, Qt.ConnectionType.QueuedConnection)
        self._edit_probe_job = job
        QThreadPool.globalInstance().start(job)

    def _execute_confirmed_recall(self, message, index, target_content, snap_idx, restore):
        """用户已点「撤回」确认：若本轮仍在运行，此时才停下并在停稳后落账。"""
        if self.busy:
            self._deferred_message_action = (message, "recall_confirmed", index, target_content, snap_idx, restore)
            self.stop()
            self._set_status("正在停止，停止后完成撤回…")
            return
        self._finish_confirmed_recall(index, target_content, snap_idx, restore)

    def _finish_confirmed_recall(self, index, target_content, snap_idx, restore):
        if not 0 <= index < len(self.conversation.history):
            return
        current = self.conversation.history[index]
        if current.role != "user" or current.content != target_content:
            return
        if snap_idx is None:
            self._recall_truncate(index)
            return
        self._recall_rewind(snap_idx, restore)

    @Slot(object)
    def _edit_probe_finished(self, payload):
        _kind, _ticket, result, error = payload
        self._edit_probe_job = None
        probe = self._edit_probe
        self._edit_probe = None
        if probe is None:
            return
        message, index, target_content, target_images = probe[:4]
        mode = probe[4] if len(probe) > 4 else "edit"
        if error:
            logging.getLogger(__name__).warning("检查点比对失败：%s", error)
        snap_idx, changed_files = result if isinstance(result, tuple) else (None, [])
        # 比对期间会话可能已被改写（压缩 / 回滚 / 另一次编辑）：对象或内容
        # 对不上就丢掉这次结果，绝不能拿旧差异去还原文件。
        if not 0 <= index < len(self.conversation.history):
            return
        current = self.conversation.history[index]
        if current.role != "user" or current.content != target_content:
            return
        if mode == "recall":
            # 撤回必须先确认：有文件差异走「确认撤回」弹窗（列明改动、可选还原），
            # 无差异也过一道简单确认，绝不静默删轮；点取消不打断正在运行的回复。
            was_busy = self.busy
            restore = False
            if changed_files:
                from codepulse.desktop.chat.desktop_undo_dialog import UndoConfirmDialog
                dialog = UndoConfirmDialog(self, changed_files)
                if dialog.exec() != QDialog.DialogCode.Accepted:
                    return
                restore = dialog.restore_files()
            else:
                prompt = (
                    "当前回复正在进行中，确认后将先停止并撤回这条消息及其后的对话。"
                    if was_busy else
                    "撤回这条消息及其后的对话？本轮没有文件改动。"
                )
                if not self._confirm("确认撤回", prompt, "撤回"):
                    return
                # 弹窗期间仍在跑的回复可能刚改过文件：有检查点时一并还原，无改动则是空操作。
                restore = bool(was_busy and snap_idx is not None)
            self._execute_confirmed_recall(message, index, target_content, snap_idx, restore)
            return
        if snap_idx is not None and changed_files:
            from codepulse.desktop.chat.desktop_undo_dialog import UndoConfirmDialog
            dialog = UndoConfirmDialog(self, changed_files)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            if dialog.restore_files():
                self._rewind_to_checkpoint(snap_idx, target_content, target_images)
                return
        self._enter_message_edit(message, target_content, target_images)

    def _rewind_to_checkpoint(self, snap_idx, target_content, target_images):
        try:
            changes, messages = self.file_history.rewind(snap_idx, restore_files=True)
        except (OSError, ValueError) as exc:
            self._set_status(f"还原文件失败：{exc}")
            return
        self._finish_rewind(messages, changes)
        # 消息已随历史撤掉，正文回到输入框当作新草稿继续编辑。
        self.input.setPlainText(target_content)
        self._attached_files = {}
        self._attached_images = {f"history:{i}": image for i, image in enumerate(target_images)}
        self._refresh_attachments()
        self._layout_stage()
        self.input.setFocus()
        self.input.moveCursor(self.input.textCursor().MoveOperation.End)
        self._edit_view_from_top()

    def _recall_rewind(self, snap_idx, restore_files):
        """撤回：回退对话到该消息之前，按确认框的选择决定是否还原本轮文件。"""
        try:
            changes, messages = self.file_history.rewind(snap_idx, restore_files=restore_files)
        except (OSError, ValueError) as exc:
            self._set_status(f"撤回失败：{exc}")
            return
        self._finish_rewind(messages, changes)

    def _recall_truncate(self, index):
        """消息早于第一个检查点：没有文件可还原，只截断对话。"""
        self._finish_rewind(self.conversation.messages()[:index], [])

    def _finish_rewind(self, messages, changes):
        """撤回/回滚共用的收尾：截掉消息、刷新各处视图并落盘会话。"""
        self._editing_message = None
        self.edit_notice.hide()
        self.conversation.replace_messages(messages)
        self._render_conversation()
        self._set_chat_mode(bool(messages))
        ring = getattr(self, "context_ring", None)
        if ring is not None:
            ring.refresh()
        workspace = getattr(self, "file_workspace", None)
        if workspace is not None and hasattr(workspace, "refresh_changes"):
            try:
                workspace.refresh_changes()
            except Exception:
                pass
        if self.session_id is not None:
            try:
                self.session_controller.save()
            except (OSError, ValueError):
                pass
        if changes:
            self._set_status(f"已撤回并还原 {len(changes)} 个文件")

    def _enter_message_edit(self, message, target_content, target_images):
        if self._editing_message is None:
            self._edit_draft = self.input.toPlainText()
            self._edit_attachments = (dict(self._attached_files), dict(self._attached_images))
        self._editing_message = message
        # Historical rows may show a short preview. Edit the original message,
        # rather than the text currently laid out in its widget.
        self.input.setPlainText(target_content)
        self._attached_files = {}
        self._attached_images = {f"history:{i}": image for i, image in enumerate(target_images)}
        self._refresh_attachments()
        self.edit_notice.show()
        self._layout_stage()
        self.input.setFocus()
        self.input.moveCursor(self.input.textCursor().MoveOperation.End)
        self._edit_view_from_top()

    def _cancel_message_edit(self, restore=True):
        if self._editing_message is None:
            return
        self._editing_message = None
        self.edit_notice.hide()
        if restore:
            self.input.setPlainText(self._edit_draft)
            if self._edit_attachments is not None:
                self._attached_files, self._attached_images = self._edit_attachments
                self._refresh_attachments()
        self._input_changed()
        self._edit_draft = ""
        self._edit_attachments = None
        # edit_notice.hide() 只是把布局失效投递出去，此刻同步读
        # compose_layout.sizeHint() 拿到的仍是编辑态高度，输入卡会永远
        # 停在编辑时的尺寸。延后一拍再排，与输入框长高的处理一致。
        self._schedule_compose_relayout()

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

    # ── 忙时引导与排队（对齐 WorkBuddy「队列发送方式」）────────────

    def _dispatch_busy_prompt(self, prompt):
        """Stage drafts that are not in the conversation yet; never as history."""
        from codepulse.desktop.chat.desktop_pending_messages import PendingMessage
        if len(self._pending_prompt_queue) >= PROMPT_QUEUE_LIMIT:
            self._set_status(f'待处理消息已达 {PROMPT_QUEUE_LIMIT} 条上限。')
            return
        resolved_images = self._resolve_images_dict(self._attached_images)
        if resolved_images is None:
            return
        message = PendingMessage(prompt, dict(self._attached_files), resolved_images)
        self._pending_prompt_queue.append(message)
        self.input.clear()
        self._attached_files.clear()
        self._attached_images.clear()
        self._refresh_attachments()
        # 输入框空了：发送钮该收回禁用态，右侧按钮也从「发送」换回「停止」，
        # 否则这一轮还在跑，按钮却停在一个点不动的箭头上。
        self._input_changed()
        self._sync_pending_messages()
        if getattr(self.preferences, 'queue_send_mode', 'immediate') == 'immediate':
            self._guide_pending_message(message)
        else:
            self._set_status('消息已暂存；点击“引导”可立即补充当前任务，或等待本轮结束后发送。')

    def _sync_pending_messages(self):
        from codepulse.desktop.chat.desktop_pending_messages import PendingMessageRow
        # Widgets belong to the visible composer; only message data is session-owned.
        while self.pending_messages_layout.count():
            item = self.pending_messages_layout.takeAt(0)
            item.widget().hide()
            item.widget().deleteLater()
        self._pending_guidance_rows = []
        # 已提交（模型还没读到）的补充是对话里的消息，不占暂存区；暂存区只留
        # 真正还没进入对话的草稿——排队等本轮结束的，和被策略拦下的。
        staged = [message for message in self._pending_prompt_queue if message.kind != 'pending']
        for message in staged:
            row = PendingMessageRow(message, self._guide_pending_message,
                                    self._remove_pending_message, self._edit_pending_message,
                                    self.pending_messages_content)
            self.pending_messages_layout.addWidget(row)
            self._pending_guidance_rows.append((row, message.kind))
        self._sync_pending_transcript_rows()
        self.pending_messages_layout.invalidate()
        height = sum(row.sizeHint().height() for row, _kind in self._pending_guidance_rows)
        height += max(0, len(self._pending_guidance_rows) - 1) * self.pending_messages_layout.spacing()
        self.pending_messages_content.setMinimumHeight(height)
        self.pending_messages.setFixedHeight(min(ui_px(144), height))
        self.pending_messages.setVisible(bool(staged))
        self._schedule_compose_relayout()

    def _sync_pending_transcript_rows(self):
        """让每条已提交待读取的补充在对话末尾都有一行真实消息。"""
        for message in self._pending_prompt_queue:
            if message.kind != 'pending':
                continue
            row = getattr(message, 'row', None)
            if row is not None and row in self.transcript.messages:
                continue
            message.row = self.transcript.start_pending_message(
                message.text or '请查看我添加的图片或文件。',
                created_at=message.created_at,
                images=list(message.images.values()),
                files=list(message.files.keys()),
                pending=message)
            message.row.offer_withdraw(
                lambda _checked=False, message=message: self._withdraw_pending_message(message))

    def _remove_pending_row(self, message):
        """摘掉一条不再属于对话的行（撤回、被拦截，或改回草稿）。"""
        row = getattr(message, 'row', None)
        message.row = None
        if row is not None and row in self.transcript.messages:
            self.transcript.remove_message(row)

    def _guide_pending_message(self, message):
        if self._input_locked:
            return
        if message not in self._pending_prompt_queue:
            return
        if message.kind == 'pending':
            # 已经提交过：它在对话里，等的只是模型读到（见 _continue_pending_guidance）。
            return
        if not self.busy:
            self._send_pending_message(message)
            return
        import json
        kwargs = {}
        if message.files:
            kwargs['attachment_context'] = json.dumps([
                {'path': path, 'content': content} for path, content in message.files.items()], ensure_ascii=False)
        if message.images:
            resolved_images = self._resolve_images_dict(message.images)
            if resolved_images is None:
                return
            kwargs['images'] = list(resolved_images.values())
        result = self.session_runs.steer(message.text or '请查看我添加的图片或文件。', **kwargs)
        if result and getattr(result, 'steered', False):
            message.kind = 'pending'
            message.steering_id = getattr(result, 'steering_id', '')
            self._sync_pending_messages()
            self._cut_for_steering(message)
            self._set_status('补充已提交：模型会先读懂它，正在跑的步骤会尽快让路。')
        else:
            # Preparation/finalization can race with Enter; keep the complete
            # staged draft so Finished can dispatch it instead of stranding it.
            if getattr(result, 'reason', '') == 'invalid':
                message.kind = 'held'
                self._set_status('消息未能提交，请编辑后重试。')
            else:
                self._set_status('当前任务正在准备或结束，消息已保留，将在本轮结束后发送。')

    def _cut_for_steering(self, message):
        """插话提交后留在同一轮连续对话里：不封「已完成」，只把后续阶段移到气泡下面。"""
        previous = self.transcript.current
        if previous is None or previous.role != 'assistant' or previous.activity is None:
            return None
        if previous.activity._streaming_response or previous.activity._response_kind == 'text':
            # 模型正在出字：等 agent 停流后再切段，避免把同一句话劈成两半。
            return None
        head = previous.turn_head or previous
        provisional = False
        for key, row in list(self._steering_rows.items()):
            if row is previous:
                self._steering_rows.pop(key, None)
                self._steering_cut.add(key)
                provisional = True
        if provisional and previous.is_blank():
            self.transcript.remove_message(previous)
            previous = next((seg for seg in reversed([head, *head.turn_segments])
                             if seg in self.transcript.messages), head)
        previous.suppress_footer = True
        previous.stream.feed(previous.stream.adapter.close('text'), immediate=True)
        previous.stream.flush()
        previous.set_generating(False)
        previous._refresh_footer()
        if previous.activity is not None:
            previous.activity.phase_label.setVisible(False)
        started = getattr(self, '_turn_started', time.monotonic())
        segment = self._start_message('assistant', supersede=False, continuation=True, turn_head=head)
        self.transcript.start_activity(started, continuation=True)
        segment.stream.flush()
        has_waiting = any(
            record.state == 'waiting'
            for seg in (head, *head.turn_segments)
            if seg.activity is not None
            for record in seg.activity._records.values()
        )
        has_running = any(
            record.state in {'requested', 'start'}
            for seg in (head, *head.turn_segments)
            if seg.activity is not None
            for record in seg.activity._records.values()
        )
        if has_waiting:
            segment.activity._response_kind = 'tool'
            segment.activity.phase_label.start('等待你的授权')
        elif has_running:
            segment.activity._response_kind = 'tool'
            segment.activity.phase_label.start('正在执行工具…')
        else:
            segment.activity.begin_waiting()
        if message.steering_id:
            self._steering_rows[message.steering_id] = segment
            self._steering_cut.add(message.steering_id)
        return segment

    def _withdraw_pending_message(self, message):
        if message not in self._pending_prompt_queue:
            return False
        if message.kind == 'pending':
            if not self.busy:
                persisted = next((item for item in self.conversation.history
                                  if item.steering_id == message.steering_id
                                  and item.turn_status == 'steering_pending'), None)
                if persisted is None:
                    return False
                from codepulse.execution import ExecutionJournal
                import sqlite3
                try:
                    ExecutionJournal(self.project).reject_steering(message.steering_id)
                    self.conversation.replace_messages([item for item in self.conversation.history if item is not persisted])
                    if self.session_id is not None:
                        self.session_controller.save()
                except (OSError, sqlite3.Error):
                    self._set_status('消息未能撤回，请稍后重试。')
                    return False
            elif not message.steering_id or not self.session_runs.unsteer(message.steering_id):
                self._set_status('这条补充已开始读取，请在输入框继续补充修改。')
                return False
            seg = self._steering_rows.pop(message.steering_id, None)
            self._steering_cut.discard(message.steering_id)
            if seg is not None and seg is self.transcript.current and seg.is_blank() and seg.turn_head is not None:
                chain = [seg.turn_head, *seg.turn_head.turn_segments]
                idx = chain.index(seg) if seg in chain else -1
                prev = chain[idx - 1] if idx > 0 else seg.turn_head
                self.transcript.remove_message(seg)
                if prev in self.transcript.messages:
                    self.transcript.current = prev
                    prev.suppress_footer = False
                    prev.set_generating(self.busy)
                    prev._refresh_footer()
                    if prev.activity is not None and prev.activity.running:
                        if any(r.state in {'requested', 'start'} for r in prev.activity._records.values()):
                            prev.activity.phase_label.start('正在执行工具…')
                        else:
                            prev.activity.begin_waiting()
        self._pending_prompt_queue.remove(message)
        self._remove_pending_row(message)
        self._sync_pending_messages()
        return True

    def _remove_pending_message(self, message):
        self._withdraw_pending_message(message)

    def _edit_pending_message(self, message):
        if self._document_imports.pending_paths():
            self._set_status('正在读取当前草稿的附件，请完成后再编辑消息。')
            return
        # Keep an existing new draft as its own staged item instead of silently
        # overwriting text or merging different attachment identities.
        from codepulse.desktop.chat.desktop_pending_messages import PendingMessage
        draft = self.input.toPlainText()
        replacement = (PendingMessage(draft, dict(self._attached_files), dict(self._attached_images), kind='held')
                       if draft or self._attached_files or self._attached_images else None)
        if not self._withdraw_pending_message(message):
            return
        if replacement is not None:
            self._pending_prompt_queue.append(replacement)
        self.input.setPlainText(message.text)
        self._attached_files = dict(message.files)
        self._attached_images = dict(message.images)
        self._refresh_attachments()
        # 只有附件、没有文字时 setPlainText("") 不会发 textChanged：显式重算，
        # 否则运行中点「编辑」后右侧还停在「停止」，改完的这句没地方提交。
        self._input_changed()
        self._sync_pending_messages()
        self.input.setFocus()
        self.input.moveCursor(self.input.textCursor().MoveOperation.End)
        self._edit_view_from_top()

    def _drop_pending_guidance(self, kind=None):
        kept = deque(message for message in self._pending_prompt_queue
                     if kind is not None and message.kind != kind)
        for message in self._pending_prompt_queue:
            if message not in kept:
                self._remove_pending_row(message)
        self._pending_prompt_queue = kept
        self._sync_pending_messages()

    def _pop_pending_guidance(self, kind, steering_id=''):
        for message in self._pending_prompt_queue:
            if message.kind == kind and (not steering_id or message.steering_id == steering_id):
                self._pending_prompt_queue.remove(message)
                self._remove_pending_row(message)
                self._sync_pending_messages()
                return True
        return False

    def _take_pending_steering(self, steering_id=''):
        """模型读到了这条补充：队列出队，但保留它在对话里的那一行。

        与 `_pop_pending_guidance` 的区别就是这个「保留」：消息进入历史后仍然
        是同一行，只是不再有「撤回」入口。
        """
        message = next((item for item in self._pending_prompt_queue
                        if item.kind == 'pending'
                        and (not steering_id or item.steering_id == steering_id)), None)
        if message is None:
            return None, None
        self._pending_prompt_queue.remove(message)
        row = getattr(message, 'row', None)
        message.row = None
        if row is not None:
            row.clear_withdraw()
            row.pending_message = None
            row.refresh_edit_action(self.busy)
        return message, row

    def _send_pending_message(self, message):
        if self.busy or message not in self._pending_prompt_queue or message.kind == 'pending':
            return
        # The staged message has its own attachment snapshot. Preserve the new
        # draft even through a prompt hook, which may complete asynchronously.
        draft = self.input.toPlainText()
        files, images = self._attached_files, self._attached_images
        self._attached_files, self._attached_images = dict(message.files), dict(message.images)
        self._pending_prompt_queue.remove(message)
        self._sync_pending_messages()
        try:
            self._submit(message.text or '请查看我添加的图片或文件。', draft=message.text)
            run = self.session_runs.current()
            if run is not None and run.gate is not None:
                run.gate['staged_message'] = message
        finally:
            self.input.setPlainText(draft)
            self._attached_files, self._attached_images = files, images
            self._refresh_attachments()

    def _flush_queued_prompts(self):
        if self.busy or self._last_error or self._stopped:
            return
        message = next((item for item in self._pending_prompt_queue if item.kind == 'queued'), None)
        if message is not None:
            self._send_pending_message(message)

    def _continue_pending_guidance(self):
        pending = [message for message in self._pending_prompt_queue if message.kind == 'pending']
        if not pending:
            return
        saved = {message.steering_id: message for message in self.conversation.history if message.steering_id}
        resume = False
        for message in pending:
            persisted = saved.get(message.steering_id)
            if persisted is None:
                # 历史里已经没有这条补充（被拦下或没落盘）：退回草稿区，等本轮结束再发。
                message.kind = 'queued'
                self._remove_pending_row(message)
            elif persisted.turn_status == 'steering_pending':
                resume = True
            else:
                self._pending_prompt_queue.remove(message)
                self._remove_pending_row(message)
        self._sync_pending_messages()
        if resume and not self.busy and not self._last_error and not self._stopped:
            prev = next((m for m in reversed(self.transcript.messages) if m.role == 'assistant'), None)
            head = (prev.turn_head or prev) if prev is not None else None
            if head is not None:
                self._start_message('assistant', supersede=False, continuation=True, turn_head=head)
                self._launch_turn(resuming_head=head)
            else:
                self._start_message('assistant')
                self._launch_turn()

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
        monitor = getattr(self, '_model_config_watch', None)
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

    def _prompt_gate_done(self, future, sink=None) -> None:
        """在 worker 循环线程上回调，结果经队列回到 GUI 线程。"""
        try:
            blocked = future.result()
        except Exception:
            logging.getLogger(__name__).warning("prompt gate failed", exc_info=True)
            blocked = None
        (sink or self.messages.bind()).put(events.PromptGateDone(blocked))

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
        prompt_history.append(self.project / ".codepulse", prompt)
        self.prompt_history = prompt_history.load(self.project / ".codepulse")
        self.input.history = self.prompt_history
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
        if getattr(self, "_closing", False):
            return
        timer = getattr(self, "_drain_timer", None)
        if timer is not None and not timer.isActive():
            timer.start(0)

    def _drain(self):
        return self.conversation_view._drain()

    def _show_permission(self, request, future, loop):
        from codepulse.desktop.chat.desktop_approval import ApprovalQueue
        if getattr(self, '_approvals', None) is None:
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
        approvals = getattr(self, '_approvals', None)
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

    def _restore_sidebar_state(self):
        """启动时按上次记录恢复左栏开合；没有记录就默认展开。

        写入方只有用户手势（工具栏按钮 / Ctrl+\\ / 视图菜单 / 拖拽收起），
        所以这里读的键必须与它们写的是同一个，否则重启后的状态会和用户
        最后一次操作对不上。
        """
        collapsed = self._settings.value("navigation/collapsed", False, type=bool)
        self.navigation_sidebar.setVisible(not collapsed)
        resize = getattr(self, 'navigation_resize', None)
        if resize is not None:
            resize.sync_geometry()
        self._sync_sidebar_toggle()
        # 窗口条（菜单栏）晚于本方法装配，等它建好再对一次菜单勾选态。
        QTimer.singleShot(0, self, self._sync_sidebar_toggle)

    def _sync_sidebar_toggle(self):
        """把工具栏按钮的勾选态对齐到左栏真实状态。

        按钮是 checkable 的：按下 = 已收起。以前只靠 `ReferenceChrome`
        每 500 毫秒轮询纠正，启动后或从设置页返回时会有一段时间图标与实际
        状态相反——用户照着图标点，得到的是相反的效果。
        """
        toggle = getattr(self, 'side_toggle', None)
        if toggle is not None:
            with QSignalBlocker(toggle):
                toggle.setChecked(self.navigation_sidebar.isHidden())

    def _toggle_sidebar(self):
        resize = getattr(self, 'navigation_resize', None)
        if resize is not None:
            resize.cancel_drag()
        self._set_sidebar_visible(self.navigation_sidebar.isHidden())

    def _set_sidebar_visible(self, opening):
        resize = getattr(self, 'navigation_resize', None)
        if resize is not None:
            resize.cancel_drag()
            self.navigation_sidebar.setFixedWidth(resize.expanded_width)
        crowded_width = resize.crowded_width if resize is not None else 1128
        if opening and self.width() < crowded_width and self.file_workspace.requested_open:
            self.file_workspace.set_open(False)
        self.navigation_sidebar.setVisible(opening)
        self._settings.setValue("navigation/collapsed", self.navigation_sidebar.isHidden())
        # 立刻落盘：`QSettings` 默认要等事件循环空闲才写，被强杀或崩溃时
        # 这次手势就丢了，下次启动读到的是上一版状态。
        self._settings.sync()
        self._sync_sidebar_toggle()
        if resize is not None:
            resize.sync_geometry()
        QTimer.singleShot(0, self, self._layout_stage)

    def _toggle_recent_section(self, expanded):
        """侧栏「最近」区的折叠开关；状态记进设置，重开应用保持。"""
        self._settings.setValue("navigation/recentExpanded", bool(expanded))
        self.recent_reveal.set_expanded(expanded, max(0, self.recent_reveal.extent), animate=True)
        # 「查看更多」行跟着「最近」区一起藏/现。
        navigation = self.sidebar_navigation
        if navigation is not None:
            navigation.sync_recent_more_row()

    def _toggle_spaces_section(self, expanded):
        """侧栏「空间」树的折叠开关；状态记进设置，重开应用保持。"""
        self._settings.setValue("navigation/spacesExpanded", bool(expanded))
        self.sidebar_navigation.fit_projects(animate=True)

    def _show_chat(self):
        """Return from the settings page to the current task."""
        stage = getattr(self, "main_card", None)
        prev_updates = stage.updatesEnabled() if stage is not None else True
        if stage is not None:
            stage.setUpdatesEnabled(False)
        try:
            self._plugin_return = False
            from codepulse.desktop.settings.desktop_plugins import close_plugins
            close_plugins(self)
            from codepulse.desktop.automation.desktop_automation import close_automation
            close_automation(self)
            settings = getattr(self, "_settings_dialog", None)
            if settings is not None:
                settings.reject()
            self.file_workspace.sync_visibility()
            self.reference_chrome.sync()
            self.main_stack.setCurrentWidget(self.chat_panel)
            self._sync_sidebar_toggle()
            self._layout_stage()
            if self.input.isVisibleTo(self):
                self.input.setFocus()
        finally:
            if stage is not None:
                stage.setUpdatesEnabled(prev_updates)
        QTimer.singleShot(0, self, self._layout_stage)
        QTimer.singleShot(0, self.input, self.input.setFocus)

    def _toggle_file_workspace(self):
        if getattr(self, '_automation_active', False) or getattr(self, '_plugins_active', False):
            return
        workspace = getattr(self, "file_workspace", None)
        if workspace is not None:
            workspace.toggle_button.click()

    def _close_settings_page(self):
        settings = getattr(self, "_settings_dialog", None)
        if settings is not None:
            settings.reject()

    def change_project(self):
        selected = QFileDialog.getExistingDirectory(self, "选择工作目录", str(self.selected_project or Path.home()))
        if selected:
            self._set_project(Path(selected).resolve(), opened=True)

    def open_create_project_dialog(self, *, prepare_new_session: bool = False):
        """Open the centered Create Project modal to pick a folder and optional display name."""
        from shiboken6 import isValid
        from codepulse.desktop.shell.desktop_create_project_dialog import CreateProjectDialog

        existing = getattr(self, "_create_project_dialog", None)
        if existing is not None and isValid(existing) and existing.isVisible():
            existing.raise_()
            existing.activateWindow()
            return existing
        dialog = CreateProjectDialog(self, initial_dir=self.selected_project or Path.home())
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self._create_project_dialog = dialog

        def _on_created(target: Path, custom_name: str):
            resolved = Path(target).resolve()
            if custom_name:
                self.project_registry.rename(resolved, custom_name)
            if prepare_new_session:
                self._set_project(resolved, opened=True, silent=True, reveal_in_sidebar=False)
                if self.project == resolved:
                    self._prepare_new_workspace_session()
            else:
                self._set_project(resolved, opened=True)

        def _on_destroyed():
            if getattr(self, "_create_project_dialog", None) is dialog:
                self._create_project_dialog = None

        dialog.projectCreated.connect(_on_created)
        dialog.destroyed.connect(_on_destroyed)
        dialog.show()
        return dialog

    # ── 新会话的空间选择器 ────────────────────────────────────────
    def _sync_workspace_picker(self):
        """把当前空间名同步到输入框上方的胶囊。"""
        picker = getattr(self, "workspace_picker", None)
        if picker is None:
            return
        project = self.selected_project
        title = self.project_registry.display_name(project) if project is not None else "默认工作区"
        picker.set_title(title)
        picker.set_clearable(project is not None)

    def _workspace_entries(self):
        """菜单项：已登记的空间 + 默认工作区。`None` 代表默认工作区。"""
        entries = [(path, self.project_registry.display_name(path))
                   for path in self.project_registry.ordered_projects()]
        entries.append((None, "默认工作区"))
        return entries

    def _choose_workspace(self):
        self.workspace_picker.open_menu(
            self._workspace_entries(), self.selected_project,
            self._select_workspace, self._add_workspace)

    def _clear_workspace(self):
        """胶囊左侧的叉号：回到默认工作区（普通聊天）。"""
        if self.selected_project is None:
            return
        self._select_workspace(None)

    def _prepare_new_workspace_session(self):
        """切换空间后仍停在一张干净的新会话页，而不是恢复该空间的上一条聊天。"""
        self.transcript.clear()
        self._set_chat_title("新会话")
        self._set_chat_mode(False)
        self._sync_workspace_picker()
        self.input.setFocus()

    def _select_workspace(self, project):
        if project == self.selected_project:
            return
        if project is None:
            self.clear_project_selection(silent=True, reveal_in_sidebar=False)
        else:
            self._set_project(Path(project).resolve(), opened=False, silent=True,
                              reveal_in_sidebar=False)
        if self.selected_project == project:
            self._prepare_new_workspace_session()

    def _add_workspace(self):
        self.open_create_project_dialog(prepare_new_session=True)

    def _refresh_projects(self):
        # 侧栏空间树由 SidebarNavigation 全权重建（一行一空间 + 展开的会话子列表）；
        # 原先的总览页平铺列表已随总览页一起删除。
        navigation = getattr(self, "sidebar_navigation", None)
        if navigation is not None:
            navigation.refresh(self._iter_recent_sessions())
            return
        self.project_registry.persist()

    @staticmethod
    def _project_session_key(project):
        return ProjectRegistry.session_key(project)

    # 「新任务」落盘时的默认标题：一句话没说就走的空会话只有这些名字。
    BLANK_SESSION_TITLES = frozenset({"新任务", "新会话", "未命名会话"})

    def _discard_blank_session(self):
        """丢掉「一句话没说就离开」的空会话档案。

        桌面端点「新任务」会立刻落一条空会话（侧栏要看得见、能改名），可用户
        如果没开始对话就切空间 / 切会话 / 退出，这条档案留着没有任何价值——
        下次进来还会被当成"上次的会话"恢复出来。这里在离开前把它删掉，
        连同记住的会话标识一起忘掉，免得下次又去加载一个不存在的档案。

        改过名的空会话不动：那是用户有意留下的草稿。
        """
        session_id = self.session_id
        if not session_id or self.conversation.history:
            return False
        # 标题只有被截断时才挂在 tooltip 上（`_set_chat_title`），短标题必须回落到
        # 文字本身——只看 tooltip 会把「新任务」读成空串，空会话就再也丢不掉了。
        title = (self._current_session_title() if getattr(self, "chat_title", None) is not None else "") or ""
        if title.strip() not in self.BLANK_SESSION_TITLES:
            return False
        # 输入框里有字、或者挂着附件，也算"有东西要留"：那不是空壳。
        composer = getattr(self, "input", None)
        if ((composer is not None and composer.toPlainText().strip())
                or getattr(self, "_attached_files", None) or getattr(self, "_attached_images", None)):
            return False
        project = self.project
        # 先松手：writer 还握着会话目录里的文件句柄时，Windows 删不掉目录。
        self.session_controller.close()
        self.session_id = None
        try:
            delete_session(str(project), session_id)
        except (OSError, ValueError):
            # 删不掉也不影响切走：只是留了一条空档案，不该打断导航。
            pass
        self._settings.remove(self._project_session_key(project))
        self._settings.remove("recent/" + self.project_registry.session_key(project) + "/" + session_id)
        view = self.project_registry.views.get(project)
        if view is not None and view.session_id == session_id:
            view.session_id = None
        return True

    def _remember_project_view(self, *, save=False):
        if (self.session_id is None
                and self.conversation is getattr(self, "_startup_home_conversation", None)):
            return
        if save:
            self.session_controller.save()
            # 切项目/关会话前把累计用量一并落盘：它不在消息流里，
            # `save()` 只写消息，不带这两个服务端读数。
            self._persist_usage()
        if hasattr(self, "conversation_view"):
            self.conversation_view.remember_current_state()
        self.project_registry.remember(self.project, ProjectView(
            self.conversation, self.session_id,
            self.chat_title.toolTip() or self.chat_title.text(), self.input.toPlainText(),
            dict(self._attached_files), dict(self._attached_images),
            (self.total_input_tokens, self.total_output_tokens, self.cache_read_tokens, self.cache_write_tokens),
        ))

    def _restore_project_view(self):
        self._project_restore_done = False
        view = self.project_registry.views.get(self.project)
        run = self.session_runs.find(self.project, view.session_id) if view is not None else None
        if run is not None and (run.page is not None or run.running):
            self.session_runs.restore(run, view.title)
            self._finish_project_restore()
            return
        if view is not None:
            self.conversation = view.conversation
            if view.session_id:
                self._adopt_session(view.session_id)
            self._render_conversation()
            self._set_chat_mode(bool(self.conversation.history))
            self._set_chat_title(view.title)
            self._attached_files = dict(view.files)
            self._attached_images = dict(view.images)
            self.total_input_tokens, self.total_output_tokens, self.cache_read_tokens, self.cache_write_tokens = view.usage
            self.input.setPlainText(view.draft)
            self._refresh_attachments()
            self._set_status("")
            self._finish_project_restore()
            return
        self.input.clear()
        self._attached_files.clear()
        self._attached_images.clear()
        self._popped_image_keys.clear()
        self.total_input_tokens = self.total_output_tokens = 0
        self.cache_read_tokens = self.cache_write_tokens = 0
        self._refresh_attachments()
        session_id = self._settings.value(self._project_session_key(self.project), "")
        if isinstance(session_id, str) and session_id:
            # 走侧栏打开的同一条路径：首屏有界、超大档案交给后台线程读。
            # 项目恢复因此不再取决于它上次会话的上下文有多大。
            accepted = self.conversation_view._request_session_open(
                self.project, session_id, title=None, from_sidebar=False, announce=False,
                on_opened=self._finish_project_restore,
                on_failure=self._forget_restored_session)
            if not accepted:
                self._finish_project_restore()
        else:
            self._finish_project_restore()

    def _finish_project_restore(self):
        """Close out a project restore once its conversation is actually bound.

        The archive may still be loading in the background, so the restore
        callback calls this again when it lands; the local flag keeps the
        refresh and the SessionResume hook to exactly one run per restore.
        """
        if self._project_restore_done:
            return
        self._project_restore_done = True
        if getattr(self, "_defer_restore_refresh", False):
            self._defer_restore_refresh = False
            QTimer.singleShot(0, self, self._refresh_sessions)
        else:
            # Interactive project switches expose their session list immediately.
            self._refresh_sessions()
        if self.session_id:
            self._session_hooks_started = True
            self._spawn_hook_chain((HookEvent.SESSION_RESUME, self._hook_payload(HookEvent.SESSION_RESUME)))
            from codepulse.desktop.chat.desktop_clarification import show_question
            show_question(self)

    def _forget_restored_session(self, _error=None):
        """A remembered session that no longer loads must not be retried."""
        self._settings.remove(self._project_session_key(self.project))
        self._finish_project_restore()

    def warm_chat_surface(self):
        """启动后闲时预热一次富文本行、字体枚举与 Markdown 解析，消除首次打开会话的冷启动卡顿。"""
        if getattr(self, "_chat_warmed", False):
            return
        self._chat_warmed = True
        from codepulse.desktop.chat import desktop_clarification  # noqa: F401
        from codepulse.desktop.chat.desktop_chat import ChatMessage, ChatTranscript

        scratch = ChatTranscript()
        scratch.hide()
        try:
            scratch.apply_appearance(self._appearance_preferences)
            row = ChatMessage("assistant", "", scratch, historical=True,
                              appearance=self._appearance_preferences)
            row.add_activity()
            row.stream.begin_history()
            row.append("`ok`")
            row.stream.finish()
        finally:
            scratch.deleteLater()

    def _prepare_for_session_switch(self):
        """跨项目切到目标会话前，原地复位旧会话的瞬态字段，避免白建一套空对话与技能目录。"""
        self._close_settings_page()
        self._end_session_hooks_for_switch()
        self._cancel_message_edit(restore=False)
        self.memory_manager = MemoryManager(self.project)
        self.instruction_text = load_instructions(self.project)
        self.session_id = None
        self._session_ended = False
        self._session_hooks_started = False
        self._turn_attachment_context = ""
        self._turn_stage = self._last_error = self._turn_outcome = ""
        self._steering_segments.clear()
        self._steering_rows.clear()
        self._steering_cut.clear()
        self._stopped = self._input_locked = False
        self._pending_prompt_queue.clear()
        self._drop_pending_guidance()
        self.input.clear()
        self._attached_files.clear()
        self._attached_images.clear()
        self._popped_image_keys.clear()
        self._refresh_attachments()
        self.sessions_box.clearSelection()
        menu = getattr(self, "permission_menu", None)
        if menu is not None:
            QTimer.singleShot(0, menu, lambda: menu.review_pending(automatic=True))

    def _set_project(self, project: Path, *, opened: bool, silent: bool = False,
                     reveal_in_sidebar: bool = False, for_session: bool = False):
        # `opened` 原本决定要不要在输入框里显示「当前工作文件夹」胶囊。那个胶囊已经删掉
        # （它把系统已知的项目回显进输入框，而输入框的内容是要发给 agent 的），所以这个
        # 参数现在不再影响界面；保留签名是因为调用点很多（侧栏 / 顶部菜单 / 测试）。
        project = project.resolve()
        if not project.is_dir():
            self._set_status(f"项目目录不可用：{project}")
            return
        changed = project != self.project
        previous_model_source = self._model_config_path()
        config = None
        origin = ""
        if changed:
            try:
                project, config, origin = self.project_registry.prepare(
                    project, self.config, self.user_config_path,
                    loader=self._load_model_config_file, scope=self.model_scope)
            except (OSError, ValueError, ConfigError) as exc:
                self._set_status(f"无法切换项目：{exc}")
                return
            try:
                self._cancel_message_edit()
                # 换空间前把没开始对话的「新任务」清掉：它不该跟着进历史。
                self._discard_blank_session()
                self._remember_project_view(save=True)
            except OSError as exc:
                # 当前项目的对话落不了盘就不能切——切过去历史就丢了。
                # （PermissionError 也是 OSError，原来的语义就是在这里拦住。）
                self._set_status(f"无法切换项目：{exc}")
                return
            self._plugin_return = False
            from codepulse.desktop.settings.desktop_plugins import close_plugins
            close_plugins(self)
            self._close_settings_page()
            from codepulse.desktop.automation.desktop_automation import close_automation
            close_automation(self)
            self._end_session_hooks_for_switch()
            self.session_runs.park()
            self._session_hooks_started = False
        self.project = project
        workspace = getattr(self, "file_workspace", None)
        if workspace is not None:
            workspace.sync_context()
        self.project_registry.add(project)
        # 选中/切换项目默认不再替用户在左侧空间树里自动展开，保持侧栏原有的折叠态；
        # 只有显式传入 `reveal_in_sidebar=True` 时才展开并持久化。
        if changed and reveal_in_sidebar:
            navigation = getattr(self, "sidebar_navigation", None)
            if navigation is not None:
                navigation.collapsed_projects.discard(project)
                navigation.expanded.add(project)
                navigation.save_expanded()
        self._settings.setValue("chat/project_unselected", self.selected_project is None)
        self.goal_text = str(self._settings.value(self._goal_key(project), ""))
        if not for_session:
            self._refresh_projects()
        elif getattr(self, "sidebar_navigation", None) is None:
            self.project_registry.persist()
        self._sync_workspace_picker()
        self._refresh_attachments()
        if changed:
            self._pending_team_messages.clear()
            # 排队消息与乐观引导行属于旧项目/旧会话，换空间时一并作废。
            self._pending_prompt_queue.clear()
            self._drop_pending_guidance()
            self.live_provider = self.live_summary_provider = self.live_registry = self.live_permission = None
            # Reload config + preferences before new_chat(), because new_chat()
            # rebuilds the skill executor from self.providers[self.provider_index].
            # 沿用当前配置时这里显式传 self.config（此刻它还是旧项目的），
            # 不能传 None——那会去加载新项目的 config.yaml，又撞回"不存在"。
            # 「所有工作区统一」档下不许借用上一个工作区的清单，否则统一就成了看运气。
            self._model_source_override = (previous_model_source
                                           if origin == "current"
                                           and self.model_scope == model_scope.WORKSPACE
                                           else None)
            self._load_project_context(config if config is not None else self.config)
            if origin == "current":
                # 目标空间没有自己的清单：优先沿用"上次选的模型来自哪份文件"，
                # 而不是刚离开的那个空间——两者常常不是同一份。
                self._adopt_remembered_catalogue()
            self._rebuild_provider_menu()
            self._restore_preferences()
            if for_session:
                self._prepare_for_session_switch()
            else:
                self.new_chat(silent=silent)
            self._setup_worktree()
            self._setup_subagents()
            if not silent:
                self._restore_project_view()
            if self.selected_project is None:
                self._set_status("")
            elif self.model_scope == model_scope.GLOBAL:
                self._set_status(f"所有工作区统一使用全局模型配置（{len(self.providers)} 个模型）")
            elif origin == "global":
                self._set_status(f"{project.name} 没有自己的配置，已沿用全局默认配置")
            elif origin == "current":
                self._set_status(f"{project.name} 还没有自己的配置，沿用当前模型设置")

    def clear_project_selection(self, *, silent=False, reveal_in_sidebar=False):
        """Leave project chats intact and switch to the separate general workspace.

        `reveal_in_sidebar=False` 给**程序性**恢复用（启动时 `project_unselected`
        的回位、非首页启动的项目回放）：那不是用户手势，不得把「默认工作区」在
        空间树里撑开——否则每次启动都会把它撑开并把记录写回，用户收起也白收
        （2026-11-19 用户录屏坐实）。显式切空间（胶囊选择器等）仍默认展开。
        """
        if self.selected_project is None:
            return
        try:
            self._general_project.mkdir(parents=True, exist_ok=True)
            if not desktop_panels.preferences_path(self._general_project).exists():
                desktop_panels.save_window_preferences(
                    self._general_project, replace(self.preferences), settings=self._settings,
                    appearance=False, changed_fields=())
        except OSError as exc:
            self._set_status(f"无法取消项目选择：{exc}")
            return
        self._set_project(self._general_project, opened=False, silent=silent,
                          reveal_in_sidebar=reveal_in_sidebar)

    def closeEvent(self, event):
        session_events = getattr(self, "_account_session_events", None)
        if session_events is not None:
            session_events.close()
        timer = getattr(self, "_login_switch_timer", None)
        if timer is not None:
            timer.stop()
        login = getattr(self, "_browser_login", None)
        if login is not None:
            login.cancel()
        overview_ctrl = getattr(self, "overview_controller", None)
        if overview_ctrl is not None:
            overview_ctrl.shutdown()
        overview_store = getattr(self, "overview_store", None)
        if overview_store is not None:
            overview_store.shutdown()
        board = getattr(self, "background_board", None)
        if board is not None:
            # 后台任务属于这个会话，窗口关了就不该留孤儿进程。
            board.shutdown()
        self.session_runs.cancel_all()
        approvals = getattr(self, '_approvals', None)
        if approvals is not None:
            approvals.cancel_all()
        monitor = getattr(self, '_model_config_watch', None)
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
        self._remember_project_view()
        navigation = getattr(self, "sidebar_navigation", None)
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
        self.messages.on_put = None
        self._drain_timer.stop()
        self._light_timer.stop()
        self._status_timer.stop()
        self.file_workspace.shutdown()
        ring = getattr(self, "context_ring", None)
        if ring is not None:
            ring.hide_popup()
        self._plugin_return = False
        plugins = getattr(self, '_plugins_page', None)
        if plugins is not None:
            plugins.timer.stop()
        settings = getattr(self, "_settings_dialog", None)
        if settings is not None:
            settings.close()
        automation = getattr(self, '_automation_page', None)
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

    from codepulse.desktop.shell.desktop_boot_animation import create_boot_splash
    from codepulse.desktop.shell.desktop_splash import SplashScreen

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
        if not animated_startup:
            from codepulse.desktop.workspace.desktop_workspace_browser import prewarm_web_engine
            prewarm_web_engine()

        try:
            splash.bump(0.35, "正在读取设置…")
            app.processEvents()
            window = SilverDesktopApp(PROJECT_ROOT, start_on_home=True,
                                      account_store=account_store)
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
        splash.bump(0.75, "正在准备界面…")
        app.processEvents()
        # With animated startup the terminal renders on its first actual use.
        workspace_panel = getattr(window, "file_workspace", None)
        if not animated_startup:
            if workspace_panel is not None:
                workspace_panel.warm_terminal()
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
        if animated_startup:
            def deferred_prewarm():
                # finish() starts an asynchronous handoff; wait for it to end.
                if splash.isVisible():
                    QTimer.singleShot(100, window, deferred_prewarm)
                    return
                from codepulse.desktop.workspace.desktop_workspace_browser import prewarm_web_engine
                prewarm_web_engine()
                if workspace_panel is not None:
                    workspace_panel.warm_terminal()
                warm_chat = getattr(window, "warm_chat_surface", None)
                if callable(warm_chat):
                    warm_chat()
            QTimer.singleShot(1500, window, deferred_prewarm)
        from codepulse.desktop.settings.desktop_appearance_audit import record_appearance_event

        def record_startup():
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
