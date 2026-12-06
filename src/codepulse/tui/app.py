"""CodePulse 终端应用：Codex 风格极简界面。

布局（自上而下）：
  Transcript#log     同一个滚动区包含历史消息和当前流式回复
    Static#streaming  紧接最后一条消息的等待动画与回复增量
  Horizontal#inputbar 输入行：独立的 ❯ 提示符 + 多行输入框
  Static#capability-menu 性能挡位选择器（Ctrl+G，默认隐藏）
  Static#statusbar    底部状态栏：左 模型 / 权限 / 上下文 / 用量，右 ⚡ 挡位 + Shift+Tab 权限

状态与职责边界：本文件持有**全部**可变状态（provider / conversation /
cur_reply / stream_task / turn_thinking）；stream.py 只是"事件 → 界面"的
搬运工，通过 app 对象回写状态。找状态相关的代码，先来这里。

一轮对话的完整数据流：
  输入框 Enter → InputArea.Submitted → _submit()
    → conversation.add_user(text)                # 历史先落账
    → asyncio.create_task(consume_stream(self))  # 后台消费事件流
    → TextDelta   → append_reply（动态区逐字显示）
      ThinkingComplete → collect_thinking（攒带签名的思考块）
      StreamEnd   → finish_with_success
    → conversation.add_assistant(reply, thinking_blocks)  # 回复入库
    → conversation.update_usage(end.input_tokens)          # token 估算锚点
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from datetime import datetime, timedelta
import json
import logging
from pathlib import Path

from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.timer import Timer
from textual.widgets import Static, TextArea

from dataclasses import replace

from .. import __version__, prompt, sessions
from ..agent import PlanMode, ToolEvent
from ..capability import (
    CAPABILITY_DIRECTIVES,
    normalize_capability,
)
from ..agent.agent_tool import AgentTool, SubAgentHost
from ..permission import PermissionEngine, PermissionRequest
from ..permission.persist import persist_default_mode
from ..config import ProviderConfig
from ..config import MCPServerConfig
from ..mcp.trust import DEFAULT_TRUST_PATH as MCP_TRUST_PATH  # noqa: F401
from ..command import AgentSummary, HookSummary, SkillSummary, TaskSummary, register_skills_as_commands, remove_skill_commands
from ..command.builtin_hook import _describe as describe_hook_rule
from ..command.builtin_skill import _describe as describe_skill
from ..conversation import Conversation
from ..session.controller import SessionController, SessionHost
from ..session.hooks import HookBinding
from ..compact import ContextCompactionError, ContextManager, new_session_runtime
from ..compact.budget import compaction_threshold
from ..hook import DispatchResult, Engine as HookEngine, Event as HookEvent
from ..hook.loader import load_with_pending as load_hooks_with_pending
from ..hook.trust import remember_trust as remember_hook_trust, rule_fingerprint as hook_rule_fingerprint
from ..skills.trust import remember_trust as remember_skill_trust, skill_fingerprint, warn_pending as warn_pending_skills
from ..preferences import load_preferences, save_preferences
from ..llm import Provider, ThinkingBlock, new_provider, summary_provider_for
from ..skills import ActiveSkills, load_catalog_with_pending
from ..skills.executor import Executor
from ..subagent import Catalog as SubAgentCatalog
from ..team import TeamManager
from ..team.runtime import TeamRuntime
from ..team import tools as team_tools
from ..team.coordinator import is_enabled as coordinator_enabled, COORDINATOR_TOOLS
from ..task import Manager as TaskManager, SendMessageTool, TaskGetTool, TaskListTool, TaskStopTool, task_detail
from ..tool import InstallSkillTool, LoadSkillTool, Registry, SkillTool, new_default_registry
from ..worktree import Manager as WorktreeManager, DEFAULT_STALE_HOURS
from ..mcp import MCPManager
from .. import history as prompt_history
from ..memory import MemoryManager, MemoryExtractor, load_instructions
from ..filehistory import FileHistory
from .clipboard_image import (
    ClipboardImageError,
    attachments_dir,
    clipboard_text_available as clipboard_text_available,  # noqa: F401
    display_path,
    store_pasted_image,
)
from .commands import CommandUI, dispatch_slash, new_command_registry
from .complete import CapabilityMenu, CompletionMenu
from .model_menu import ModelMenu
from .settings import ConfirmScreen, HelpScreen, InlinePermission, SettingsResult, SettingsScreen
from .select import ProviderSelectScreen
from .stream import consume_stream, tick
from .tasks import consume_task_done
from .transcript import Transcript
from .worktree_adapter import WorktreeAdapter
from .view import (
    MARKDOWN_THEME,
    assistant_block,
    error_block,
    hint_block,
    permission_strip,
    startup_block,
    status_bar,
    topbar_view,
    user_block,
)


# 没有任何 provider 时的统一提示：设置页、/model 面板与 /model <名称> 共用一份文案，
# 免得同一件事在不同入口说法不一致。
NO_PROVIDER_HINT = (
    "尚未配置任何 provider：请在 config.yaml 的 providers 段添加至少一项"
    "（含 name / model / api_key），保存后重启。"
)


from .app_commands import _TuiCommandsMixin  # noqa: E402
from .app_transcript import _TuiTranscriptMixin  # noqa: E402
from .input_area import InputArea as InputArea  # noqa: E402


class CodePulseApp(_TuiCommandsMixin, _TuiTranscriptMixin, SessionHost, App):
    TITLE = "CodePulse"

    # Textual 默认把 Ctrl+P 绑给自带的命令面板，而且是 priority 绑定——App 层先于
    # 输入框执行，会把图片粘贴的 Ctrl+P 整个吃掉。面板在这个应用里还只进不出：
    # 关闭它的 Esc 会被本应用的取消绑定先接走（cancel_turn 只认带 action_cancel 的
    # 模态屏，面板没有），按下 Ctrl+P 就卡在面板里。CodePulse 自己的入口是 `/` 补全、
    # Ctrl+K 总览和设置里的帮助，用不到 Textual 面板，直接关掉，把 Ctrl+P 让给
    # 图片粘贴（见 InputArea）。
    ENABLE_COMMAND_PALETTE = False

    def _background_for_theme(self) -> str:
        # 深色是终端版的默认形态（顶栏 / 状态栏的 chrome 色基于它取对比度）；
        # light 保留给浅底终端，system 与 dark 同色。
        if self.preferences.theme == "light":
            return "#f6f8fa"
        return "#090e16"

    def _apply_theme(self) -> None:
        is_light = self.preferences.theme == "light"
        background = self._background_for_theme()
        foreground = "#1f2328" if is_light else "#e4eaf4"
        chrome_bg = "#eaeef2" if is_light else "#0d1420"
        input_bg = background if is_light else "#0b111b"
        input_border = "#d0d7de" if is_light else "#293443"

        self.screen.styles.background = background
        self.screen.styles.color = foreground
        for selector in ("#topbar", "#statusrow"):
            try:
                bar = self.query_one(selector)
                bar.styles.background = chrome_bg
                bar.styles.color = foreground
            except Exception:
                logging.getLogger(__name__).debug("跳过未挂载控件样式：%s", selector, exc_info=True)
        for selector in ("#log", "#streaming"):
            try:
                self.query_one(selector).styles.color = foreground
            except Exception:
                logging.getLogger(__name__).debug("跳过未挂载控件样式：%s", selector, exc_info=True)
        try:
            input_bar = self.query_one("#inputbar")
            input_bar.styles.border = ("round", input_border)
        except Exception:
            logging.getLogger(__name__).debug("跳过未挂载控件样式：#inputbar", exc_info=True)
        try:
            input_area = self.query_one("#input", InputArea)
            input_area.styles.background = input_bg
            input_area.styles.color = foreground
            input_area.styles.background_tint = input_bg + " 0%"
        except Exception:
            logging.getLogger(__name__).debug("跳过未挂载控件样式：#input", exc_info=True)

    def _apply_stream_animation(self) -> None:
        """把「流式动画」偏好同步到转录流：关闭时收到即显示，不做逐字揭示。"""
        try:
            self.query_one("#log", Transcript).instant = not self.preferences.stream_animation
        except Exception:
            return

    # 流式等待动画的帧序列（braille 字符轮播）
    FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]

    # priority=True：Ctrl+C 抢在 TextArea 的按键处理之前，保证任何状态能退出
    BINDINGS = [
        Binding("escape", "cancel_turn", "取消", priority=True),
        Binding("ctrl+t", "open_teams", "团队", priority=True),
        Binding("ctrl+o", "load_earlier", "更早记录", priority=True),
        Binding("ctrl+c", "quit", "退出", priority=True),
        Binding("shift+tab", "cycle_permission_mode", "权限模式", priority=True),
        # 性能挡位（能力模式）：Ctrl+G 打开输入框内的纯键盘选择器。
        Binding("ctrl+g", "open_capability", "性能挡位", priority=True),
        # 命令与快捷键总览：和设置页里的「帮助」是同一个屏，但不必先开设置。
        Binding("ctrl+k", "show_help", "帮助", priority=True),
        # 长篇回答翻页：priority 抢在 TextArea 之前，输入框只有几行不需要翻页。
        Binding("pageup", "scroll_page_up", "上翻", priority=True),
        Binding("pagedown", "scroll_page_down", "下翻", priority=True),
    ]

    CSS = """
    /* 深色主背景；chrome 行（顶栏 / 状态栏）用略亮的 #0d1420 区分层级。 */
    App {
        background: #090e16;
        /* 默认前景：正文块用 Rich 样式覆盖，这里兜住没有显式着色的文本。 */
        color: #e4eaf4;
        &:ansi {
            background: ansi_default;
        }
    }
    Screen {
        background: #090e16;
        color: #e4eaf4;
        width: 100%;
        height: 100%;
    }
    /* 固定顶栏：品牌与全局快捷键，不参与转录流滚动。 */
    #topbar {
        height: 1;
        width: 100%;
        padding: 0 1;
        background: #0d1420;
    }
    #log {
        height: 1fr;
        width: 100%;
        overflow-x: hidden;
        scrollbar-visibility: hidden;
        scrollbar-size-vertical: 0;
        scrollbar-size-horizontal: 0;
        background: transparent;
        padding: 0 1;
    }
    #streaming {
        height: auto;
        display: none;
        padding: 0;
        background: transparent;
    }
    /* 首屏之上还有更早记录时，顶部这一行是可点击入口（加载更早的一页）。 */
    #earlier {
        height: auto;
        display: none;
        padding: 0;
        background: transparent;
    }
    .transcript-block {
        height: auto;
        width: 100%;
        padding: 0;
        background: transparent;
    }
    /* 输入区：圆角描边，聚焦时描边转品牌蓝。 */
    #inputbar {
        height: auto;
        min-height: 3;
        max-height: 8;
        width: 100%;
        margin: 0 1;
        padding: 0 1;
        align: left top;
        background: transparent;
        border: round #293443;
    }
    #inputbar:focus-within {
        border: round #319cff;
    }
    #glyph {
        width: 2;
        height: 1;
        color: #319cff;
        background: transparent;
    }
    #input {
        width: 1fr;
        height: auto;
        min-height: 1;
        max-height: 6;
        border: none;
        outline: none;
        /* TextArea 的语法主题需要具体背景；用主背景色让圆角内部看起来是镂空的。 */
        background: #0b111b !important;
        background-tint: #0b111b 0% !important;
        padding: 0;
    }
    #input:focus {
        border: none;
        background: #0b111b !important;
    }
    #input .text-area--cursor-line {
        background: transparent;
    }
    #completion {
        height: auto;
        max-height: 8;
        width: 100%;
        display: none;
        background: transparent;
        padding: 0;
    }
    /* 性能挡位选择器：Ctrl+G 打开，纯键盘操作，位于输入框与状态栏之间。 */
    #capability-menu {
        height: auto;
        width: 100%;
        display: none;
        padding: 0 0 0 3;
        background: transparent;
    }
    /* 权限切换回显条：Shift+Tab 后亮几秒，单行无边框，不接管任何按键。 */
    #permission-strip {
        height: auto;
        width: 100%;
        display: none;
        padding: 0;
        background: transparent;
    }
    /* 模型选择器：/model 打开，位于转录区与输入框之间（与输入框同宽的圆角面板）。 */
    #model-menu {
        height: auto;
        width: 100%;
        display: none;
        margin: 1 1 0 1;
        padding: 0;
        background: transparent;
    }
    /* 底部状态栏：与顶栏同色，上下 chrome 夹住内容区。 */
    #statusrow {
        height: 1;
        width: 100%;
        align: left middle;
        background: #0d1420;
    }
    #statusbar {
        height: 1;
        width: 1fr;
        padding: 0 1 0 0;
        background: transparent;
    }
    """

    def __init__(self, providers: list[ProviderConfig], registry: Registry | None = None, preferences_path: str | None = None, mcp_servers: list[MCPServerConfig] | None = None, hook_engine: HookEngine | None = None, pending_hook_rules: list | None = None, task_mgr: TaskManager | None = None, subagent_catalog: SubAgentCatalog | None = None, subagent_background: bool = True, worktree_mgr: WorktreeManager | None = None, team_mgr: TeamManager | None = None, coordinator_mode: bool = False, user_dir: str | None = None) -> None:
        super().__init__()
        self.cwd = os.getcwd()
        self.version = __version__
        self.registry = registry if registry is not None else new_default_registry(self.cwd)
        self.cmd_registry = new_command_registry()
        self.command_ui = CommandUI(self)
        self.completion = CompletionMenu()
        # 性能挡位（能力模式）：输入框内的键盘选择器状态 + 当前档位。
        self.capability_menu = CapabilityMenu()
        # 模型选择器（/model）：与挡位同属输入框上方的键盘面板，状态独立。
        self.model_menu = ModelMenu()
        self.cwd = str(self.registry.cwd)
        # 终端是本进程的客户端作用域：会话只写进终端自己的存储根，桌面端的记录
        # 不会出现在 `/resume` 列表里（反之亦然）。必须在建 `SessionController`
        # 之前定下来——它构造 `SessionRuntime` 时就会用到会话目录。
        sessions.set_client(sessions.CLIENT_TERMINAL)
        self.session_controller = SessionController(self.cwd)
        self.current_tools: dict[str, ToolEvent] = {}
        # 工具行 widget：状态（⠋ → ✓/✗）在同一行里原地更新，避免重复打印。
        self._tool_widgets: dict[str, Static] = {}
        self._tool_outcomes: dict[str, ToolEvent] = {}
        self._finished_tool_widgets: dict[str, tuple[Static | None, Static | None]] = {}
        self.providers = providers
        self.preferences_path = preferences_path or os.path.join(self.cwd, ".codepulse", "settings.yaml")
        self.permission_engine = PermissionEngine(self.cwd, user_dir=user_dir,
                                                  sandbox=getattr(self.registry, "sandbox", None))
        # 权限模式是用户级意图：项目 settings.yaml 随仓库分发，绝不能决定
        # 首次启动是否直接进入全自动模式。默认值只来自用户自己的
        # permissions.yaml（RuleSet 的 user 层），项目层写入一律忽略。
        self.preferences = load_preferences(
            self.preferences_path, len(providers),
            default_permission_mode=self.permission_engine.mode,
            allow_permission_mode=False,
        )
        self.permission_engine.set_mode(self.preferences.permission_mode)
        # 钳制到当前 providers 范围：preferences 里可能残留被删掉的 provider 序号
        # （config 从 3 条减到 1 条后旧 index=2 会在启动时 IndexError）。
        self.current_provider_index = (
            min(max(self.preferences.provider_index, 0), len(providers) - 1) if providers else 0
        )
        # 性能挡位：与权限模式一样，是"应用级偏好"，跨会话 / 换项目保持不变。
        self.capability_mode = normalize_capability(self.preferences.capability_mode)
        # 权限切换回显条的自动消失计时器：同一时间最多一个（新切换会覆盖旧的）。
        self._permission_strip_timer: Timer | None = None
        # provider 出厂时的单轮输出预算，用于均匀档恢复原值（见 _apply_capability_budget）。
        self._base_max_output_tokens: int | None = None
        # 上下文占用可视化：只在 token 事件 / 回合边界重算，避免每帧遍历历史。
        self._context_tokens = 0
        self._context_window = 0
        self._context_threshold = 0
        # 本轮写文件类工具的行数增减，回合结束时汇总成变更卡。
        self._turn_edits: list[tuple[str, int, int]] = []
        # 子 Agent：角色目录与后台任务管理器都由 cli 在启动期构造好传进来；
        # 两个都为 None 时（部分测试）相关命令退化成空列表，不影响主流程。
        self.subagent_catalog = subagent_catalog
        self.task_mgr = task_mgr
        self.subagent_background = subagent_background
        self.team_mgr = team_mgr
        self.team_runtime = None
        self.coordinator_mode = coordinator_enabled(coordinator_mode)
        self.agent_tool: AgentTool | None = None
        # Worktree 隔离：active_cwd 非空时，主 Agent 的工具调用都以它为工作目录。
        # 启动时若还有没结束的会话（上次进程被强杀），直接恢复到那个副本里继续。
        self.worktree_mgr = worktree_mgr
        self.active_cwd = ""
        if worktree_mgr is not None:
            session = worktree_mgr.current_session()
            if session is not None:
                self.active_cwd = session.worktree_path
        # 信任库路径（hook / 项目级 Skill，见 hook/trust.py 与 skills/trust.py）：
        # 与桌面端一样可被测试覆盖，避免污染用户目录里的真实信任记录。必须在
        # `_setup_skills()` 之前就位——它要拿这个路径去读信任门。
        self.hook_trust_path = None
        self.skill_trust_path = None
        self._setup_subagent_tools()
        self._setup_skills()
        self._apply_tool_preferences()
        self.provider: Provider | None = None       # 当前选定的协议适配器
        self.conversation = Conversation()          # 多轮历史（生命线）
        # Hook 引擎由 cli.main 在启动期加载一次并注入；为 None 时全部 Hook 路径
        # 都是空操作（测试默认走这条路径，不受用户级 hooks.yaml 影响）。
        self.hook_engine = hook_engine
        # 被信任门挡下的项目级规则（见 hook/trust.py）；allow_hook 确认后随引擎
        # 一起重算。
        self.pending_hook_rules = list(pending_hook_rules or [])
        self._session_ended = False
        self.context_runtime = new_session_runtime(self.cwd)
        self.context_runtime.active_skills = self.active_skills
        self.context_runtime.hook_engine = hook_engine
        self.compacting = False
        self._session_closing = False
        self.cur_reply = ""                         # 本轮流式回复的增量缓冲
        self.cur_thinking = ""                      # 本轮模型推理缓冲（展示用）
        self.turn_start = 0.0                       # 本轮计时起点（time.monotonic）
        self.turn_iteration = 0                     # 本轮已开始的循环轮次（第几轮请求）
        self.first_output_at: float | None = None   # 本轮第一个输出事件时刻（首字延迟）
        self.turn_input_tokens = 0                  # 本轮累计输入 token（跨轮次累加）
        self.turn_output_tokens = 0                 # 本轮累计输出 token（跨轮次累加）
        self._tool_started_at: dict[str, float] = {}  # 工具开始执行时刻（tool_id → monotonic）
        self.stream_task: asyncio.Task | None = None  # 非空 = 正在流式（拒绝新提交）
        self._active_prompt: InlinePermission | None = None  # 当前待回答的内联权限确认条
        self._prompt_lock = asyncio.Lock()  # 并发只读确认逐个出现，避免焦点争夺
        self.refresh_timer: Timer | None = None     # 计时动画的定时器
        self.frame_index = 0                        # 动画帧下标
        self.turn_thinking: list[ThinkingBlock] = []  # 本轮攒下的思考块（带签名）
        self.input_tokens = 0
        self.output_tokens = 0
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.cache_read = 0
        self.cache_write = 0
        self.plan_mode = self.permission_engine.mode == "plan"
        self.turn_mode = PlanMode.NORMAL
        self.session_id: str | None = None          # 当前会话落盘 id（首轮结束后生成）
        self.session_title = ""                     # 会话标题：本会话的第一条用户消息
        # 恢复会话的分页窗口：只回放 history[_history_start:]，更早的记录留在
        # Conversation 里按需上翻。打开一个会话的耗时因此不再取决于历史多长。
        self._history_start = 0
        self._history_conversation: Conversation | None = None
        self._history_eval_cache: tuple[int, int, dict, set, dict] | None = None
        self._last_statusbar_key: tuple | None = None
        self._last_stream_sig: tuple | None = None
        self._tool_render_sigs: dict[str, tuple] = {}
        self._opening_history = False
        self.mcp_servers = list(mcp_servers or [])
        self.mcp_manager: MCPManager | None = MCPManager(self.mcp_servers) if self.mcp_servers else None
        self.instruction_text = load_instructions(self.cwd)
        self.memory_manager = MemoryManager(self.cwd)
        self.memory_extractor: MemoryExtractor | None = None
        self.writer: sessions.Writer | None = None
        self.file_history = FileHistory(self.cwd, self.context_runtime.session_id)
        self.memory_tasks: set[asyncio.Task] = set()
        self.turn_count = 0
        self._background_tasks: set[asyncio.Task] = set()
        # 后台异步落盘任务：顺序串联并仅在退出前 flush，不与清理任务一起取消。
        self._pending_save_tasks: set[asyncio.Task] = set()
        self._save_task_tail: asyncio.Task | None = None
        # 会话事件链单独记账：退出前要给它们收尾窗口（见 _drain_hook_tasks）。
        self._hook_tasks: set[asyncio.Task] = set()

    # ── SubAgent 接入 ──────────────────────────────────

    def _setup_subagent_tools(self) -> None:
        """注册 Agent 工具与 4 个后台任务工具。

        主 Agent 是每轮新建的，工具却要长期活着，所以这里传一个回调：真正调用
        发生时才去读当时的 provider / 权限引擎 / 界面状态。
        """
        if self.subagent_catalog is None or self.task_mgr is None:
            return
        self.agent_tool = AgentTool(
            self.subagent_catalog,
            self.task_mgr,
            self.subagent_host,
            bg_enabled=self.subagent_background,
            worktree_mgr=self.worktree_mgr,
            team_mgr=self.team_mgr,
        )
        if self.team_mgr is not None:
            self.team_runtime = TeamRuntime(self.team_mgr, self.agent_tool)
        for tool in (
            self.agent_tool,
            team_tools.TaskListTool(self.team_mgr, TaskListTool(self.task_mgr)) if self.team_mgr else TaskListTool(self.task_mgr),
            team_tools.TaskGetTool(self.team_mgr, TaskGetTool(self.task_mgr)) if self.team_mgr else TaskGetTool(self.task_mgr),
            TaskStopTool(self.task_mgr),
            team_tools.SendMessageTool(self.team_mgr, SendMessageTool(self.task_mgr)) if self.team_mgr else SendMessageTool(self.task_mgr),
        ):
            try:
                self.registry.register(tool)
            except ValueError:
                pass  # 已经注册过（例如测试自己注册了），不重复
            self.permission_engine.register_agent_tool(tool.name, bool(getattr(tool, "read_only", False)))

        if self.team_mgr is not None:
            for cls in (team_tools.TeamCreateTool, team_tools.TeamDeleteTool, team_tools.SpawnTeammateTool, team_tools.ListTeamsTool, team_tools.TaskCreateTool, team_tools.TaskUpdateTool):
                tool = cls(self.team_mgr)
                self.registry.register(tool)
                self.permission_engine.register_agent_tool(tool.name, tool.read_only)

    def team_tool_filter(self, name: str) -> bool:
        if self.coordinator_mode and name not in COORDINATOR_TOOLS:
            return False
        if self.team_mgr is None:
            return True
        if name in team_tools.TEAM_ONLY_TOOLS and not self.team_mgr.list():
            return False
        return True

    def action_open_teams(self) -> None:
        from .teams import TeamsScreen
        if isinstance(self.screen, TeamsScreen):
            return
        self.push_screen(TeamsScreen(self.team_mgr, self.task_mgr))

    async def _consume_team_messages(self) -> None:
        while True:
            await asyncio.sleep(0.5)
            try:
                members = [m for t in self.team_mgr.list() for m in t.members.values() if m.name != "lead" and m.status != "stopped"]
                self.query_one("#team-status", Static).update(f"● {len(members)} teammate(s) · {sum(m.active for m in members)} running" if members else "")
                if self.stream_task is not None or self.compacting or self._session_closing or self.provider is None:
                    continue  # leave messages unread until the lead can safely resume
                messages = await asyncio.to_thread(self.team_mgr.drain_leads)
                if not messages:
                    continue
                self.conversation.add_user("\n".join(messages))
                self.query_one("#log", Transcript).write(assistant_block("[团队] 收到队员消息，Lead 正在处理。"))
                # Completion resumes the lead without submitting or clearing user drafts.
                if self.stream_task is None and self.provider is not None and not self._session_closing:
                    self.turn_mode = PlanMode.PLAN if self.plan_mode else PlanMode.NORMAL
                    self.turn_start = time.monotonic()
                    self.turn_iteration = 0
                    self.first_output_at = None
                    self.turn_input_tokens = self.turn_output_tokens = 0
                    self._tool_started_at.clear()
                    self.query_one("#log", Transcript).begin_stream()
                    self.cur_reply = ""
                    self.frame_index = 0
                    self.input_tokens = self.output_tokens = self.cache_read = self.cache_write = 0
                    self.stream_task = asyncio.create_task(consume_stream(self))
                    self.refresh_timer = self.set_interval(0.1, lambda: tick(self))
                    self.refresh_streaming_view()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[team] warning: 团队消息消费异常：{exc}", file=sys.stderr)

    def subagent_host(self) -> SubAgentHost | None:
        """给子 Agent 的可共享基础设施；模型未就绪时返回 None。"""
        if self.provider is None:
            return None
        return SubAgentHost(
            provider=self.provider,
            registry=self.registry,
            permission_engine=self.permission_engine,
            permission_prompt=self.permission_prompt,
            hook_engine=self.hook_engine,
            version=self.version,
            cwd=self.cwd,
            system_prompt=self.agent_system_prompt(),
            file_history=self.file_history,
            max_iterations=self.preferences.max_iterations,
            provider_factory=self._provider_for_model,
            summary_provider=getattr(self, "summary_provider", None),
        )

    def _provider_for_model(self, model: str) -> Provider | None:
        """按角色定义里的 model 新建 provider；拿不到配置或跨协议档位别名时返回 None（沿用父 provider）。"""
        if not model or not self.providers:
            return None
        index = min(max(self.current_provider_index, 0), len(self.providers) - 1)
        switched = self.providers[index].for_subagent_model(model)
        return new_provider(switched) if switched is not None else None

    def list_agents(self) -> list[AgentSummary]:
        if self.subagent_catalog is None:
            return []
        return [
            AgentSummary(
                name=definition.name,
                description=definition.description,
                source=str(definition.source),
                model=definition.model,
                max_turns=definition.max_turns,
                disallowed=tuple(definition.disallowed_tools),
            )
            for definition in self.subagent_catalog.list()
        ]

    def agent_catalog(self):
        """`/agents allow` 用它确认项目级角色定义（见 subagent/trust.py）。"""
        return self.subagent_catalog

    def task_summaries(self) -> list[TaskSummary]:
        if self.task_mgr is None:
            return []
        summaries: list[TaskSummary] = []
        for task in self.task_mgr.list():
            detail = task_detail(task)
            summaries.append(
                TaskSummary(
                    id=str(detail["id"]),
                    status=str(detail["status"]),
                    name=str(detail["name"]),
                    task=str(detail["task"]),
                    tool_count=int(detail["tool_count"]),
                    last_activity=str(detail["last_activity"]),
                    duration=float(detail["duration"]),
                    result=str(detail["result"]),
                    error=str(detail["error"]),
                )
            )
        return summaries

    async def cancel_task(self, task_id: str) -> bool:
        if self.task_mgr is None:
            return False
        return await self.task_mgr.stop(task_id)

    # ── Worktree 隔离 ──────────────────────────────────

    def effective_cwd(self) -> str:
        """主 Agent 这一轮的工作目录：进入 Worktree 后就是副本路径。"""
        return self.active_cwd or self.cwd

    def worktree_accessor(self) -> WorktreeAdapter | None:
        if self.worktree_mgr is None:
            return None
        return WorktreeAdapter(self.worktree_mgr, self._set_active_cwd)

    def _set_active_cwd(self, path: str) -> None:
        self.active_cwd = path

    async def _sweep_stale_worktrees(self) -> None:
        """后台清理过期的临时 Worktree（只认 agent-a* 命名 + fail-closed 变更检查）。"""
        if self.worktree_mgr is None:
            return
        cutoff = datetime.now() - timedelta(hours=DEFAULT_STALE_HOURS)
        try:
            removed = await self.worktree_mgr.sweep_stale(cutoff)
        except Exception:
            logging.getLogger(__name__).warning("worktree sweep failed", exc_info=True)
            return
        if removed:
            logging.getLogger(__name__).info("worktree sweep removed: %s", ", ".join(removed))

    async def _close_task_manager(self) -> None:
        """退出时收掉还在跑的后台子 Agent。"""
        if self.task_mgr is None:
            return
        self.task_mgr.cancel_all()
        try:
            await asyncio.wait_for(self.task_mgr.wait_all(), timeout=3)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            logging.getLogger(__name__).debug("background subagents did not stop in time")

    # ── Hook 接入 ──────────────────────────────────────
    def _hook_payload(self, event: HookEvent, **extra) -> dict:
        payload = {
            "event": event.value,
            "session_id": self.context_runtime.session_id,
            "cwd": self.cwd,
            "mode": self.permission_engine.mode,
        }
        payload.update(extra)
        return payload

    async def _dispatch_hook(self, event: HookEvent, **extra) -> DispatchResult:
        """派发会话级事件；prompt 动作的文本进入下一轮 reminder 队列。"""
        return await self._dispatch_payload(event, self._hook_payload(event, **extra))

    async def _dispatch_payload(self, event: HookEvent, payload: dict) -> DispatchResult:
        return await HookBinding(self.hook_engine, self.context_runtime).dispatch(event, payload)

    def _spawn_hook_chain(self, *steps: tuple[HookEvent, dict]) -> None:
        """按顺序派发一串会话事件，界面不等待 Hook 执行。

        用于 /clear 与 /resume 这类同步路径：SessionEnd 的 payload 在切换之前
        就抓好了，所以即使后台任务晚一步跑，看到的仍是旧会话的标识。拦截类
        事件不在这里——它们必须同步返回判定结果。

        这些任务单独记账（不混进 _background_tasks），退出前先给它们一个有限的
        收尾窗口，免得刚 /clear 就退出导致 SessionEnd / SessionStart 双双丢失。
        """
        if self.hook_engine is None:
            return
        bound_steps = [(step[2] if len(step) == 3 else HookBinding(self.hook_engine, self.context_runtime),
                        step[0], step[1]) for step in steps]
        task = asyncio.create_task(self._run_hook_chain(bound_steps))
        self._hook_tasks.add(task)
        task.add_done_callback(self._hook_tasks.discard)

    async def _run_hook_chain(self, steps: tuple[tuple[HookEvent, dict], ...]) -> None:
        for binding, event, payload in steps:
            await binding.dispatch(event, payload)

    async def _drain_hook_tasks(self, timeout: float = 3.0) -> None:
        """给待发的会话事件一个有限的收尾窗口，超时就放弃。"""
        if not self._hook_tasks:
            return
        try:
            await asyncio.wait_for(asyncio.gather(*tuple(self._hook_tasks), return_exceptions=True), timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            logging.getLogger(__name__).debug("hook chain did not finish before exit")

    def hook_summaries(self) -> list[HookSummary]:
        engine = self.hook_engine
        if engine is None:
            return []
        return [
            HookSummary(rule.name, rule.event.value, rule.action.type, rule.only_once, rule.is_async, rule.reject)
            for rule in engine.rules
        ]

    def hook_sources(self) -> list[str]:
        return list(self.hook_engine.sources) if self.hook_engine is not None else []

    def allow_hook(self, name: str) -> "str | None":
        """确认一条待信任的项目 hook；成功返回回显文案，名称无效返回 None。

        终端是单线程事件循环，这里直接写信任库并重载引擎，不像桌面端那样
        走意图队列。
        """
        rule = next((item for item in self.pending_hook_rules if item.name == name), None)
        if rule is None:
            return None
        # 信任键与 loader 口径一致：loader 内部对 project_root 做 resolve()。
        remember_hook_trust(self.hook_trust_path, str(Path(self.cwd).resolve()),
                            rule.name, hook_rule_fingerprint(rule))
        self.hook_engine, self.pending_hook_rules = load_hooks_with_pending(
            self.cwd, trust_path=self.hook_trust_path)
        self.context_runtime.hook_engine = self.hook_engine
        return describe_hook_rule(rule)

    def _register_skill_tool_specs(self) -> None:
        """注册各 Skill 的 tool.json 专属工具并做 allowed_tools 依赖校验。

        先注册工具再做校验，否则 Skill 无法声明自己的专属工具；启动扫描与
        /skill allow 确认后的重扫共用这段。
        """
        for skill in self.skills_catalog.list():
            for spec in skill.tool_specs:
                try:
                    self.registry.register_skill_tool(SkillTool(spec))
                except ValueError as exc:
                    print(f"[skills] warning: {skill.meta.name}: {exc}", file=sys.stderr)
        for issue in self.skills_catalog.validate_tools(self.registry):
            print(f'[skills] error: skill {issue.skill_name}: allowed_tool "{issue.tool_name}" not registered, skipped', file=sys.stderr)
            self.skills_catalog.remove(issue.skill_name)

    def allow_skill(self, name: str) -> "str | None":
        """确认一条待信任的项目 Skill；成功返回回显文案，名称无效返回 None。

        终端是单线程事件循环，这里直接写信任库并重扫目录，不像桌面端那样
        走意图队列。重扫只补注册专属工具与斜杠命令，不重建 Executor。
        """
        skill = next((item for item in getattr(self, "pending_skills", [])
                      if item.meta.name == name), None)
        if skill is None:
            return None
        # 信任键与 loader 口径一致：loader 内部对 project_root 做 resolve()。
        remember_skill_trust(self.skill_trust_path, str(Path(self.cwd).resolve()),
                             skill.meta.name, skill_fingerprint(skill))
        self.skills_catalog, self.pending_skills = load_catalog_with_pending(
            self.cwd, trust_path=self.skill_trust_path)
        self._register_skill_tool_specs()
        self._reload_skill_commands()
        return describe_skill(skill)

    # ── 界面组装 ──────────────────────────────────────────────

    def compose(self) -> ComposeResult:
        # 顶栏是固定 chrome：品牌与全局快捷键任何时候都可见，不随转录流滚走。
        yield Static(id="topbar", markup=False)
        yield Transcript(id="log")
        # 补全菜单位于输入框上方，和常见终端 Composer 的交互一致。
        # 常驻的命令提示行不再提供：帮助入口收在 Ctrl+K 总览与 /help 命令里，
        # chrome 只挂不显然的开关，不铺提示。
        yield Static("", id="team-status", markup=False)
        # 模型选择面板：/model 打开，压在输入框上方（与补全菜单同一层，互斥）。
        yield Static(id="model-menu", markup=False)
        yield Static(id="completion", markup=False)
        with Horizontal(id="inputbar"):
            yield Static("❯", id="glyph")
            yield InputArea(id="input", placeholder="输入问题，按 Enter 发送…")
        # 性能挡位选择器：Ctrl+G 打开，纯键盘操作，位于输入框与状态栏之间。
        # 当前档位不在这里常驻——它已经收进状态栏右侧的 ⚡ 徽标，省一行高度。
        yield Static(id="capability-menu", markup=False)
        # 权限模式的切换回显条：Shift+Tab 拨一档时亮出来看一眼，几秒后自动消失。
        # 与模型面板（输入框上方、带边框、接管按键）刻意是两种交互。
        yield Static(id="permission-strip", markup=False)
        with Horizontal(id="statusrow"):
            # 状态栏最左就是运行指示（模型名前的绿点），不再放设置入口——
            # 设置已由命令面板承担（设计稿 status-left 同样只有 led + 模型名）。
            yield Static(id="statusbar")

    async def on_mount(self) -> None:
        self._apply_input_height_cap()
        from ..automation.paths import automation_home
        if (automation_home() / 'tasks.sqlite3').exists():
            async def resume_automation():
                from ..automation.client import ensure_service
                try:
                    await asyncio.to_thread(ensure_service)
                except Exception as exc:
                    self.notify(str(exc), title='自动化后台', severity='warning')
            automation_start = asyncio.create_task(resume_automation())
            self._background_tasks.add(automation_start)
            automation_start.add_done_callback(self._background_tasks.discard)
        self.query_one("#input", InputArea).load_history(prompt_history.load(Path(self.cwd) / ".codepulse"))
        try:
            self.memory_manager.rebuild_index()
        except OSError as exc:
            print(f"[memory] warning: 无法重建记忆索引：{exc}", file=sys.stderr)
        cleanup = asyncio.create_task(asyncio.to_thread(sessions.clean_expired_sessions, self.cwd, current_session=self.context_runtime.session_id))
        self._background_tasks.add(cleanup)
        cleanup.add_done_callback(self._background_tasks.discard)
        if self.worktree_mgr is not None:
            sweep = asyncio.create_task(self._sweep_stale_worktrees())
            self._background_tasks.add(sweep)
            sweep.add_done_callback(self._background_tasks.discard)
        # Markdown 的标题 / 代码块配色靠 console 主题覆盖 Rich 默认值
        # （默认 h2 是洋红，与品牌蓝的主调冲突）。
        self.console.push_theme(MARKDOWN_THEME)
        self._apply_theme()
        self._apply_stream_animation()
        self.query_one("#topbar", Static).update(topbar_view(__version__))
        self.query_one("#log", Transcript).write(startup_block(self.cwd))
        from ..permission.review import pending_notice
        notice = pending_notice(self.permission_engine.rules)
        if notice:
            self.command_ui.println(notice)
        self._render_capability()
        self._refresh_statusbar()
        if self.mcp_manager is not None:
            # 只发起，不等待。连接 MCP 会弹信任确认屏并等用户点击，而弹屏本身也要靠
            # 消息泵挂载和绘制：在 on_mount 里 await「等界面回应」，泵就停转，首帧永远
            # 画不出来——终端只剩一块全黑窗口（工具表和状态栏都在，但看不见）。
            mcp_task = asyncio.create_task(self._connect_mcp_servers())
            self._background_tasks.add(mcp_task)
            mcp_task.add_done_callback(self._background_tasks.discard)
        # 单 provider 直接就绪；多条先弹选择屏，选定后回调 _setup_provider
        if len(self.providers) == 1:
            self._setup_provider(0)
        elif self.providers and not Path(self.preferences_path).exists():
            self.push_screen(ProviderSelectScreen(self.providers), self._setup_provider)
        elif self.providers:
            self._setup_provider(self.current_provider_index)
        self.query_one("#input", InputArea).focus()
        # 后台子 Agent 的完成通知：常驻协程把终态转成 reminder 注入主对话。
        if self.task_mgr is not None:
            consumer = asyncio.create_task(consume_task_done(self))
            self._background_tasks.add(consumer)
            consumer.add_done_callback(self._background_tasks.discard)
        if self.team_mgr is not None:
            consumer = asyncio.create_task(self._consume_team_messages())
            self._background_tasks.add(consumer)
            consumer.add_done_callback(self._background_tasks.discard)
        # SessionStart 在首条用户消息进入对话历史之前派发：这一步注入的 prompt
        # 会落进 reminder 队列，被第一轮请求带上。
        await self._dispatch_hook(HookEvent.SESSION_START)

    async def _confirm_modal(self, message: str) -> bool:
        """弹 ConfirmScreen 并异步等待结果。

        只能在后台任务 / worker 里 await。弹屏要等消息泵把它挂载出来、用户点击后
        才 dismiss，而 on_mount 里 await 它会把消息泵堵死：弹屏挂不上、首帧也画不出，
        表现为启动后一块全黑的终端窗口（Textual 的 push_screen_wait 同样要求有
        active worker，是同一个道理）。
        """
        fut = asyncio.get_running_loop().create_future()
        self.push_screen(ConfirmScreen(message), lambda ok: fut.set_result(bool(ok)))
        return await fut

    @staticmethod
    async def _close_provider_clients(*providers) -> None:
        seen: set[int] = set()
        for item in providers:
            if item is None:
                continue
            for target in (item, getattr(item, "provider", None), getattr(item, "_client", None),
                           getattr(getattr(item, "provider", None), "_client", None)):
                if target is None or id(target) in seen:
                    continue
                seen.add(id(target))
                closer = getattr(target, "aclose", None) or getattr(target, "close", None)
                if callable(closer):
                    try:
                        outcome = closer()
                        if asyncio.iscoroutine(outcome):
                            await outcome
                    except Exception:
                        logging.getLogger(__name__).debug("关闭旧 provider 客户端失败", exc_info=True)

    def _schedule_close_providers(self, *providers) -> None:
        if not any(providers):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._close_provider_clients(*providers))
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    def _setup_provider(self, index: int | None) -> None:
        if index is None:
            # 选择屏被 Esc 关掉：没有 provider 就没有可运行的后端，直接退出，
            # 不能留一个"看起来卡死"的空壳界面。
            self.exit()
            return
        previous_provider = getattr(self, "provider", None)
        previous_summary = getattr(self, "summary_provider", None)
        self.current_provider_index = index
        cfg = self.providers[index]
        self.provider_config = cfg
        self.provider = new_provider(cfg)
        self.summary_provider = summary_provider_for(cfg)
        if previous_provider is not self.provider or previous_summary is not self.summary_provider:
            self._schedule_close_providers(previous_provider, previous_summary)
        self.memory_extractor = MemoryExtractor(self.provider, self.memory_manager)
        if self.writer is not None:
            self.writer.model, self.writer.provider = self.provider.model, self.provider.name
        # 记下新 provider 出厂时的输出预算，再按当前性能挡位覆盖（均匀档恢复原值）。
        underlying = getattr(self.provider, "provider", self.provider)
        self._base_max_output_tokens = getattr(underlying, "_max_output_tokens", None)
        self._apply_capability_budget()
        self._update_context_meter()
        self._render_capability()
        self._refresh_statusbar()

    # ── 图片粘贴 ──────────────────────────────────────────────

    def paste_clipboard_image(self, *, quiet: bool = False) -> bool:
        """Ctrl+P / `/paste` / 能收到 Ctrl+V 的终端：剪贴板图片 → 文件 → 插路径。

        返回是否插入成功。`quiet=True` 是 Ctrl+V 的兜底路径用的：剪贴板里没有
        图片时不要报错（那种情况该让 TextArea 的普通文本粘贴接管）。
        """
        log = self.query_one("#log", Transcript)
        input_area = self.query_one("#input", InputArea)
        try:
            stored = store_pasted_image(attachments_dir(self.cwd))
        except ClipboardImageError as exc:
            log.write(error_block(str(exc)))
            return False
        if stored is None:
            if not quiet:
                log.write(error_block(
                    "剪贴板里没有图片。截图或复制图片后按 Ctrl+P（也可以输入 /paste）；"
                    "剪贴板的文本粘贴由终端负责，Ctrl+V 只在终端不接管它时才会走到这里。"
                ))
            return False
        shown = display_path(stored, self.cwd)
        # 尾随一个空格：接着打字时路径和后面的正文不会粘在一起（提交前会 strip）。
        input_area.insert_path(shown + " ")
        log.write(hint_block(f"图片已存为 {shown}；当前模型声明视觉能力时可用 read_image 读取"))
        return True

    # ── 提交与流式 ────────────────────────────────────────────

    @on(TextArea.Changed, "#input")
    def _sync_completion_from_input(self, event: TextArea.Changed) -> None:
        self.completion.update(event.text_area.text, self.cmd_registry)
        self._render_completion()

    def _render_completion(self) -> None:
        widget = self.query_one("#completion", Static)
        widget.display = self.completion.active
        widget.update(self.completion.render(self.size.width) if self.completion.active else "")

    def _handle_completion_key(self, event: events.Key) -> bool:
        input_area = self.query_one("#input", InputArea)
        if "\n" in input_area.text:
            self.completion.hide()
            self._render_completion()
        if not self.completion.active or len(self.screen_stack) > 1:
            return False
        if event.key in {"up", "down"}:
            self.completion.move(-1 if event.key == "up" else 1)
            self._render_completion()
            return True
        if event.key in {"enter", "tab"}:
            command = self.completion.selected()
            text = "/" + command.name if command else input_area.text
            self.completion.hide()
            self._render_completion()
            if command is not None or event.key == "enter":
                self.post_message(InputArea.Submitted(text))
            return True
        return False

    @on(InputArea.Submitted)
    async def _submit(self, event: InputArea.Submitted) -> None:
        text = event.value.strip()
        if not text:
            return
        # fork 型 Skill 执行期间（compacting 占位）同样拒绝新提交。
        if (self.stream_task is not None or self.compacting) and not text.startswith("/"):
            agent = getattr(self, '_active_agent', None)
            steer = getattr(agent, 'steer', None)
            if not self.compacting and callable(steer) and steer(text):
                self.query_one('#input', InputArea).clear()
                self.show_notice('补充要求已排入当前任务，将在安全步骤边界处理。')
            else:
                self.show_notice('当前任务正在准备或结束，输入已保留，请稍后发送。')
            return
        input_area = self.query_one("#input", InputArea)
        if not text.startswith("/"):
            # UserPromptSubmit 在写入对话历史之前派发：Hook 拦下这条消息时不消费
            # 输入框内容，用户改完可以直接重发。
            blocked = await self._dispatch_hook(HookEvent.USER_PROMPT_SUBMIT, prompt=text)
            if blocked.blocked:
                self.query_one("#log", Transcript).write(error_block(blocked.blocked_result()))
                input_area.focus()
                return
        input_area.remember_submission(text)
        history_dir = Path(self.cwd) / ".codepulse"

        async def _append_prompt_history() -> None:
            try:
                await asyncio.to_thread(prompt_history.append, history_dir, text)
            except OSError:
                logging.getLogger(__name__).debug("输入历史保存失败", exc_info=True)

        history_task = asyncio.create_task(_append_prompt_history())
        self._pending_save_tasks.add(history_task)
        history_task.add_done_callback(self._pending_save_tasks.discard)
        if text.startswith("/"):
            input_area.clear()
            self.completion.hide()
            self._render_completion()
            await dispatch_slash(text, self.cmd_registry, self.command_ui)
            return
        if self.provider is None:
            # 静默 return 会让用户以为"卡死没反应"——至少要告诉为什么不动。
            self.query_one("#log", Transcript).write(error_block(
                "模型尚未就绪：当前没有可用的 provider。用 ← 或 /settings 打开设置选择模型。"
            ))
            input_area.focus()
            return
        self._send_user_message(text, text)

    def _send_user_message(self, text: str, visible_text: str) -> None:
        """Normal prompts and preset commands share persistence and streaming."""
        self.turn_mode = PlanMode.PLAN if self.plan_mode else PlanMode.NORMAL
        log = self.query_one("#log", Transcript)
        log.finish_typing()
        self.query_one("#input", InputArea).clear()  # 接受提交后才清空，忙碌时保留草稿。

        # ⓪ 本会话第一条消息：作为会话历史列表里显示的标题
        if not self.conversation.history:
            self.session_title = " ".join(visible_text.split())

        # ① 历史先落账（失忆实验注释的就是 app.py 里的 add_assistant，
        #    这两行是一对：user 进、assistant 回，缺一不可）
        self.session_controller.submit_user(text, checkpoint_text=visible_text, defer_checkpoint=True)
        log.write(user_block(visible_text))
        # ② 开新一轮的临时状态
        self.cur_reply = ""
        self.cur_thinking = ""
        self.turn_start = time.monotonic()
        self.turn_iteration = 0
        self.first_output_at = None
        self.turn_input_tokens = 0
        self.turn_output_tokens = 0
        self._tool_started_at.clear()
        self.frame_index = 0
        self.turn_thinking = []
        self._turn_edits = []
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_read = 0
        self.cache_write = 0
        self._update_context_meter()
        # ③ 后台任务消费事件流（界面不被网络阻塞的关键）
        self.stream_task = asyncio.create_task(consume_stream(self))
        # ④ 计时动画：0.1s 一跳，顺便推进动画帧
        self.refresh_timer = self.set_interval(0.1, lambda: tick(self))
        self.refresh_streaming_view()


    async def _compact_now(self, reason: str = "manual") -> None:
        # trigger 会进 PreCompact / PostCompact 的 payload：手动 /compact 是 manual，
        # 恢复会话时的自动压缩是 auto。
        trigger = "auto" if reason == "auto" else "manual"
        try:
            if not self.conversation.history:
                self.query_one("#log", Transcript).write(assistant_block("当前没有可压缩的对话。"))
                return
            manager = ContextManager(self.provider, self.context_runtime, summary_provider=getattr(self, 'summary_provider', None))
            before = self.conversation.estimate_tokens()
            self.query_one("#log", Transcript).write(assistant_block(f"正在压缩上下文（约 {before:,} tokens）… Esc 可取消。"))
            await self._dispatch_hook(HookEvent.PRE_COMPACT, trigger=trigger)
            try:
                replaced = await manager.acompact(self.conversation, self.registry.definitions(read_only_only=self.plan_mode), reason=reason)
            finally:
                # 压缩被取消或失败时同样收尾，保证 Pre / Post 成对。
                await self._dispatch_hook(
                    HookEvent.POST_COMPACT, trigger=trigger,
                    before_tokens=before, after_tokens=self.conversation.estimate_tokens(),
                )
            if self._session_closing:
                return
            if not replaced:
                # 压缩必须真的变小才替换；否则如实说明，别报"已压缩"。
                self.query_one("#log", Transcript).write(assistant_block(f"未压缩：{manager.last_error or '压缩未产生更小的上下文。'}"))
                return
            reader = self.registry.get("read")
            if hasattr(reader, "clear_read_cache"):
                reader.clear_read_cache()
            after = self.conversation.estimate_tokens()
            self.query_one("#log", Transcript).write(assistant_block(f"已压缩上下文：约 {before:,} → {after:,} tokens。"))
            self._save_session()
        except ContextCompactionError as exc:
            if not self._session_closing:
                self.query_one("#log", Transcript).write(error_block(exc))
        except asyncio.CancelledError:
            if not self._session_closing:
                self.query_one("#log", Transcript).write(assistant_block("已取消压缩，原对话已保留。"))
        except Exception as exc:
            if not self._session_closing:
                self.query_one("#log", Transcript).write(error_block(exc))
        finally:
            self.stream_task = None
            self.compacting = False
            self._update_context_meter()
            self._refresh_statusbar()
            if not self._session_closing:
                self.query_one("#input", InputArea).focus()

    def action_open_settings(self) -> None:
        if self.stream_task is not None:
            return
        providers = [(provider.name, provider.model) for provider in self.providers]
        if not providers:
            # 空列表会让设置页的 Select 抛 EmptySelectError（弹屏构建即崩溃）；
            # 先把配置方法写在转录里，而不是把用户推进一个必崩的界面。
            self.query_one("#log", Transcript).write(error_block(NO_PROVIDER_HINT))
            return
        self.push_screen(
            SettingsScreen(
                providers,
                self.current_provider_index,
                self.preferences.show_usage,
                self.preferences.theme,
                self.preferences.max_iterations,
                self.preferences.show_elapsed,
                self.preferences.enabled_tools,
                self.preferences.permission_mode,
                show_thinking=self.preferences.show_thinking,
                stream_animation=self.preferences.stream_animation,
            ),
            self._handle_settings_action,
        )

    def _handle_settings_action(self, result: tuple[str, SettingsResult | None]) -> None:
        action, values = result
        if action == "help":
            self.push_screen(HelpScreen(self.cmd_registry), lambda _: self.action_open_settings())
            return
        if action == "clear":
            self.push_screen(
                ConfirmScreen("清空当前会话？这会删除本次运行中的对话上下文。"),
                self._clear_conversation_if_confirmed,
            )
            return
        if action != "save" or values is None:
            return
        if values.provider_index != self.current_provider_index and self.conversation.history:
            self.push_screen(
                ConfirmScreen("切换模型会清空当前会话，是否继续？"),
                lambda confirmed: self._apply_settings(values, clear_history=confirmed)
                if confirmed else None,
            )
            return
        self._apply_settings(values)

    def _apply_settings(self, values: SettingsResult, clear_history: bool = False) -> None:
        if clear_history:
            self._clear_and_new_session()
        provider_changed = values.provider_index != self.current_provider_index
        # replace 只覆盖设置页管辖的字段，能力模式等应用级偏好原样保留。
        self.preferences = replace(
            self.preferences,
            provider_index=values.provider_index,
            show_usage=values.show_usage,
            theme=values.theme,
            max_iterations=values.max_iterations,
            show_elapsed=values.show_elapsed,
            enabled_tools=values.enabled_tools,
            permission_mode=values.permission_mode,
            show_thinking=values.show_thinking,
            stream_animation=values.stream_animation,
        )
        self._save_preferences()
        self.permission_engine.set_mode(values.permission_mode)
        self._persist_permission_default(values.permission_mode)
        self.plan_mode = values.permission_mode == "plan"
        self._apply_tool_preferences()
        self._apply_stream_animation()
        self._apply_theme()
        if provider_changed:
            self._setup_provider(values.provider_index)
        elif self.provider is not None:
            self._update_context_meter()
            self._refresh_statusbar()

    def _setup_skills(self) -> None:
        """启动期 Skill 接线：三层扫描 → 注册 LoadSkill/InstallSkill → fail-fast 校验 → 注册命令。

        单个 Skill 的问题（解析失败、依赖缺失、与内置命令重名）只跳过它自己，
        全部打到 stderr，不阻断启动。
        """
        self.active_skills = ActiveSkills()
        # 信任门与 hooks 同构：项目级 Skill 在 /skill allow 确认前不进目录。
        self.skills_catalog, self.pending_skills = load_catalog_with_pending(
            self.cwd, trust_path=self.skill_trust_path)
        warn_pending_skills(self.pending_skills)
        self.registry.register_skill_tool(LoadSkillTool(self.skills_catalog, self.active_skills, self.registry))
        self.registry.register_skill_tool(InstallSkillTool(self.skills_catalog, self.cwd, self._reload_skill_commands))
        self._register_skill_tool_specs()
        self.skill_executor = Executor(
            self.skills_catalog,
            self.active_skills,
            self.registry,
            # 0 providers 时这里是 None：Executor 只在 _ready()（provider 就绪）
            # 之后才真正用它创建 provider，占位不会被执行路径碰到。
            self.providers[self.current_provider_index] if self.providers else None,
            self.agent_system_prompt,
            permission_engine=self.permission_engine,
            permission_prompt=self.permission_prompt,
            # 与 Agent 工具子代理同构：fork 也走当前 Hook 引擎（/hooks allow
            # 会整体重载引擎，用 lambda 取最新实例）。
            hook_engine=lambda: self.hook_engine,
            version=self.version,
            max_iterations=self.preferences.max_iterations,
            # 运行期取模块级 new_provider：测试 monkeypatch 的是 codepulse.tui.app 的名字。
            provider_factory=new_provider,
            ready=lambda: self.provider is not None,
            file_history=lambda: self.file_history,
            make_checkpoint=lambda label: self.session_controller.checkpoint(label),
        )
        expected = set(self.skills_catalog.names())
        registered = set(register_skills_as_commands(self.cmd_registry, self.skill_summaries(), self.skill_executor))
        for name in sorted(expected - registered):
            print(f"[skills] warning: skill {name} 与既有命令重名，未注册为斜杠命令", file=sys.stderr)

    def skill_summaries(self) -> list[SkillSummary]:
        return [
            SkillSummary(skill.meta.name, skill.meta.description, str(skill.source), skill.meta.mode)
            for skill in self.skills_catalog.list()
        ]

    def _reload_skill_commands(self) -> None:
        """InstallSkill 之后的命令同步：摘掉旧 skill 命令再按最新 Catalog 注册。"""
        remove_skill_commands(self.cmd_registry)
        register_skills_as_commands(self.cmd_registry, self.skill_summaries(), self.skill_executor)

    def agent_system_prompt(self) -> str:
        """consume_stream 与 fork 子 Agent 共用的系统提示装配点。

        第一阶段 Skill 清单（只有名字和描述）落在这里，位于 prompt cache
        稳定前缀区；完整 SOP 由 LoadSkill 激活后走环境上下文。
        性能挡位（能力模式）的行为约束也拼进 instructions——与桌面端 desktop_loop
        同一份 CAPABILITY_DIRECTIVES，保证两端档位语义一致。
        """
        instructions = self.instruction_text
        directive = CAPABILITY_DIRECTIVES.get(self.capability_mode, "")
        if directive:
            instructions = f"{instructions}\n\n{directive}".strip()
        return prompt.build_system_prompt(
            self.cwd,
            self.provider.model if self.provider else "",
            self.provider.name if self.provider else "",
            instructions=instructions,
            memory=self.memory_manager.build_system_reminder(),
            skills_catalog=prompt.render_skills_catalog(self.skills_catalog.to_prompt_records()),
        )

    def _apply_tool_preferences(self) -> None:
        # 设置页只管理内置工具；MCP 与 Skill 相关工具不在这份清单的管辖
        # 范围内，按旧逻辑全量比对会把后接入的工具整批误关。
        enabled = set(self.preferences.enabled_tools)
        from ..tool_catalog import BUILTIN_TOOLS
        for name in BUILTIN_TOOLS:
            if name in enabled:
                self.registry.enable(name)
            else:
                self.registry.disable(name)

    def _clear_conversation_if_confirmed(self, confirmed: bool) -> None:
        if confirmed:
            self._clear_and_new_session()

    def _clear_and_new_session(self) -> None:
        for task in tuple(self.memory_tasks):
            task.cancel()
        # SessionEnd 的 payload 必须在旧会话状态被清掉之前构造好。
        ended = self._hook_payload(HookEvent.SESSION_END)
        ended_binding = HookBinding(self.hook_engine, self.context_runtime)
        # 旧会话激活的 SOP 不能带进新会话。
        self.active_skills.clear()
        self.conversation = Conversation()
        self._reset_session_state()
        self._ensure_writer()
        self.input_tokens = self.output_tokens = 0
        self.total_input_tokens = self.total_output_tokens = 0
        self.turn_input_tokens = self.turn_output_tokens = 0
        self.turn_iteration = 0
        self.first_output_at = None
        self._tool_started_at.clear()
        self.cache_read = self.cache_write = 0
        self.cur_reply = ""
        self.turn_thinking = []
        self.current_tools.clear()
        self._tool_widgets.clear()
        log = self.query_one("#log", Transcript)
        log.clear()
        log.update_stream()
        log.write(assistant_block("已结束当前会话并开启新会话；旧会话可通过 /resume 恢复。"))
        # 新会话没有可上翻的历史：清掉分页窗口，避免 Ctrl+O 指向已废弃的会话。
        self._history_start = 0
        self._history_conversation = None
        self._turn_edits = []
        self._update_context_meter()
        self._refresh_statusbar()
        self._session_ended = False
        self._spawn_hook_chain((HookEvent.SESSION_END, ended, ended_binding), (HookEvent.SESSION_START, self._hook_payload(HookEvent.SESSION_START)))

    # ── 会话历史（落盘 / 列表 / 恢复）─────────────────────────

    def _save_session(self, *, sync: bool = False) -> None:
        """Messages have already been appended; flush without rewriting history."""
        if not self.conversation.history or self.provider is None:
            return
        model = self.provider.model
        provider = self.provider.name
        if not sync and not self._session_closing:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                prev = self._save_task_tail
                controller = self.session_controller
                expected_conv = self.conversation

                async def _save_async() -> None:
                    if prev is not None and not prev.done():
                        await asyncio.gather(prev, return_exceptions=True)
                    if controller.conversation is not expected_conv:
                        return
                    try:
                        await asyncio.to_thread(controller.save, model=model, provider=provider)
                    except OSError:
                        logging.getLogger(__name__).warning("会话保存失败", exc_info=True)

                task = asyncio.create_task(_save_async())
                self._save_task_tail = task
                self._pending_save_tasks.add(task)
                task.add_done_callback(self._pending_save_tasks.discard)
                return
        try:
            self.session_controller.save(model=model, provider=provider)
        except OSError:
            logging.getLogger(__name__).warning("会话保存失败", exc_info=True)

    async def _flush_save_tasks(self) -> None:
        pending = list(self._pending_save_tasks)
        self._save_task_tail = None
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def _ensure_writer(self) -> sessions.Writer:
        return self.session_controller.ensure_writer(model=self.provider.model if self.provider else "",
                                                     provider=self.provider.name if self.provider else "")

    def _persist_message(self, message) -> None:
        self._ensure_writer().append(message)

    def _persist_replacement(self, messages) -> None:
        self._ensure_writer().replace_all(messages)
        # 压缩替换历史后顺手把次数记上：次数只在真压缩时由 ContextManager 累加，
        # 这里幂等写一次，重开这个会话「已压缩 N 次」还在。
        self.session_controller.save_compactions(getattr(self.conversation, "compactions", 0))

    def _reset_session_state(self) -> None:
        """清空/新会话后重置落盘身份，下一条消息开启全新会话。"""
        self.session_title = ""
        self.session_controller.bind(self.cwd, self.conversation,
                                     active_skills=self.active_skills, hook_engine=self.hook_engine)
        # 新会话清空 Hook 的会话级状态与已读文件缓存：旧会话读过的文件不在新上下文里。
        self.context_runtime.reset_for_new_session()
        reader = self.registry.get("read")
        if hasattr(reader, "clear_read_cache"):
            reader.clear_read_cache()
        self.turn_count = 0
        self.total_input_tokens = self.total_output_tokens = 0


    # ── 退出 ──────────────────────────────────────────────────

    async def action_quit(self) -> None:
        # 先取消进行中的流（触发适配器里 CancelledError 放行 → 连接清理），
        # 再退出；顺序反了会让后台任务拿着死掉的 UI 引用写状态
        if self.stream_task is not None:
            self.stream_task.cancel()
            return
        await self._close_and_exit()

    async def _close_and_exit(self) -> None:
        self._session_closing = True
        if self.stream_task is not None:
            self.stream_task.cancel()
            await asyncio.gather(self.stream_task, return_exceptions=True)
        await self._end_session_hooks()
        await self._drain_hook_tasks()
        self._cancel_pending_hooks()
        if self.team_runtime is not None:
            await self.team_runtime.close()
        await self._close_task_manager()
        # 后台 run_in_background 起的是真实子进程：退出 TUI 不能把它们留成孤儿。
        from ..background import background_hub
        # 全量清理而不是只清当前会话：切过项目 / 会话之后，别的会话的后台进程
        # 仍登记在同一个 hub 里，退出时它们不该活下来（与桌面端同一口径）。
        background_hub().kill_all(budget=2.0)
        await self._close_memory_resources()
        await self._close_provider_clients(getattr(self, "provider", None), getattr(self, "summary_provider", None))
        if self.mcp_manager is not None:
            await self.mcp_manager.close()
        self.exit()

    def _cancel_pending_hooks(self) -> None:
        """退出时取消还在跑的异步 Hook：执行器会把子进程组一起收掉。"""
        engine = self.hook_engine
        cancel = getattr(engine, "cancel_pending", None)
        if callable(cancel):
            cancel()

    async def _end_session_hooks(self) -> None:
        """SessionEnd 只派发一次：/exit、ctrl+c、on_unmount 三条路径都可能走到。"""
        if self._session_ended or self.hook_engine is None:
            return
        self._session_ended = True
        await self._dispatch_hook(HookEvent.SESSION_END)

    async def on_unmount(self) -> None:
        self._session_closing = True
        if self.stream_task is not None:
            self.stream_task.cancel()
            await asyncio.gather(self.stream_task, return_exceptions=True)
        # 兜底：ctrl+c 之类的路径可能绕过 _close_and_exit。慢的 SessionEnd Hook
        # 不该拖住退出，所以给一个上限。
        try:
            await asyncio.wait_for(self._end_session_hooks(), timeout=5)
        except Exception:
            logging.getLogger(__name__).debug("SessionEnd hooks skipped on unmount", exc_info=True)
        await self._drain_hook_tasks()
        self._cancel_pending_hooks()
        if self.team_runtime is not None:
            await self.team_runtime.close()
        await self._close_task_manager()
        from ..background import background_hub
        # 全量清理而不是只清当前会话：切过项目 / 会话之后，别的会话的后台进程
        # 仍登记在同一个 hub 里，退出时它们不该活下来（与桌面端同一口径）。
        background_hub().kill_all(budget=2.0)
        await self._close_memory_resources()
        await self._close_provider_clients(getattr(self, "provider", None), getattr(self, "summary_provider", None))
        if self.mcp_manager is not None:
            await self.mcp_manager.close()

    async def _close_memory_resources(self) -> None:
        await self._flush_save_tasks()
        tasks = [*self.memory_tasks, *self._background_tasks, *self._hook_tasks]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.session_controller.close(close_journals=True)
        if self.writer is not None:
            self.writer.close()
            self.writer = None

    def on_loop_complete(self, conversation: Conversation) -> None:
        self.turn_count += 1
        latest_user = next((m.content for m in reversed(conversation.messages()) if m.role == "user" and m.content), "")
        signals = ("记住", "记忆", "别忘", "以后", "偏好", "remember", "memo", "prefer")
        if self.turn_count % 5 != 0 and not any(word in latest_user.lower() for word in signals):
            return
        if self.memory_extractor is None:
            return
        # A snapshot, never the mutable live conversation, crosses the async boundary.
        # Drop oldest whole records instead of slicing raw JSON text, so json.loads
        # in MemoryExtractor never receives truncated/invalid JSON on long histories.
        records = [{"role": m.role, "content": m.content} for m in conversation.messages()[-40:] if m.content]
        summary = json.dumps(records, ensure_ascii=False)
        while len(summary) > 60_000 and len(records) > 1:
            records.pop(0)
            summary = json.dumps(records, ensure_ascii=False)
        if len(summary) > 60_000 and records:
            records[0] = {**records[0], "content": records[0]["content"][-58_000:]}
            summary = json.dumps(records, ensure_ascii=False)
        extractor = self.memory_extractor
        async def extract() -> None:
            saved = await extractor.extract(summary)
            if saved and self.is_running:
                self.query_one("#log", Transcript).write(assistant_block("💾 已保存记忆：" + "、".join(saved)))
        task = asyncio.create_task(extract())
        self.memory_tasks.add(task)
        task.add_done_callback(self.memory_tasks.discard)

    def _memory_command(self, arguments: str) -> None:
        log = self.query_one("#log", Transcript)
        if arguments in {"", "list"}:
            self.memory_manager.rebuild_index()
            log.write(assistant_block(self.memory_manager.build_system_reminder() or "尚无长期记忆。"))
        elif arguments == "rebuild":
            self.memory_manager.rebuild_index()
            log.write(assistant_block("已重建记忆索引。"))
        elif arguments in {"clear", "clear project", "clear user", "clear all"}:
            scope = arguments.partition(" ")[2] or "project"
            self.push_screen(ConfirmScreen(f"清空 {scope} 范围的长期记忆？这会删除对应笔记文件。"), lambda confirmed: self._clear_memory(scope) if confirmed else None)
        else:
            log.write(assistant_block("用法：/memory [list | rebuild | clear project | clear user | clear all]"))

    def _clear_memory(self, scope: str) -> None:
        for task in self.memory_tasks:
            task.cancel()
        self.memory_manager.clear(scope)
        self.query_one("#log", Transcript).write(assistant_block("已清空指定范围的长期记忆。"))

    def _handle_rewind(self, choice: tuple[int, str] | None) -> None:
        if choice is None:
            return
        index, mode = choice
        task = asyncio.create_task(self._apply_rewind(index, mode))
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _apply_rewind(self, index: int, mode: str) -> None:
        try:
            changed, messages = await asyncio.to_thread(
                self.file_history.rewind, index, restore_files=mode != "conversation"
            )
            if mode != "code":
                await asyncio.to_thread(self.conversation.replace_messages, messages)
                # 回滚后的上下文回到检查点，自动压缩的连续失败计数一并清零：
                # 否则 tripped 状态会让回滚后的会话永久失去 auto-compact。
                # 注意 auto_compact 挂在 SessionRuntime 上，不在 Agent 的
                # ContextManager 上——App 侧只有 context_runtime。
                self.context_runtime.auto_compact.succeeded()
                # Replay through the same durable resume path, even for an empty checkpoint.
                self._resume_session(self.context_runtime.session_id)
            self.query_one("#log", Transcript).write(assistant_block(f"⟲ 已回滚到检查点，恢复 {len(changed)} 个文件（{mode}）。"))
        except (OSError, ValueError, IndexError, KeyError) as exc:
            self.query_one("#log", Transcript).write(error_block(exc))

    async def action_cancel_turn(self) -> None:
        """取消当前 Agent Loop；待确认时 Esc 等价于拒绝该次请求；空闲时不做任何事。"""
        if self._active_prompt is not None:
            self._active_prompt.answer_deny()
            return
        if len(self.screen_stack) > 1:
            cancel = getattr(self.screen, "action_cancel", None)
            if cancel is not None:
                cancel()
            return
        if self.model_menu.active:
            self._close_model_menu()
            return
        if self.capability_menu.active:
            self.capability_menu.hide()
            self._render_capability()
            self.query_one("#input", InputArea).focus()
            return
        if self.completion.active:
            self.completion.hide()
            self._render_completion()
            self.query_one("#input", InputArea).focus()
            return
        if self.stream_task is not None:
            self.stream_task.cancel()
            # 本轮被取消，Hook 注入的提醒也属于本轮：留着会串到下一次对话
            # reminder 队列仅本轮有效。
            self.context_runtime.take_reminders()
        else:
            self.query_one("#log", Transcript).finish_typing()

    def action_cycle_permission_mode(self) -> None:
        if self.stream_task is not None or len(self.screen_stack) > 1:
            return
        # 模型面板开着时 Shift+Tab 不该在背后改权限档。
        if self.model_menu.active:
            return
        mode = self.permission_engine.cycle_mode()
        self._set_permission_mode(mode)

    def _set_permission_mode(self, mode: str) -> None:
        self.permission_engine.set_mode(mode)
        self.plan_mode = mode == "plan"
        # 用 replace 只改权限字段：手工重建 Preferences 时漏掉能力模式，会把用户
        # 选的性能挡位悄悄打回默认档（终端版早期的坑，桌面端同样要避免）。
        self.preferences = replace(self.preferences, permission_mode=mode)
        self._save_preferences()
        self._persist_permission_default(mode)
        self._refresh_statusbar()
        self._flash_permission_strip()

    def _save_preferences(self) -> None:
        try:
            save_preferences(self.preferences_path, self.preferences, include_permission_mode=False)
        except OSError as exc:
            print(f"[preferences] warning: 无法保存偏好设置：{exc}", file=sys.stderr)

    def _persist_permission_default(self, mode: str) -> None:
        """把默认权限写进用户级 permissions.yaml（项目文件不携带该意图）。"""
        try:
            persist_default_mode(self.permission_engine.rules.user_dir, mode)
        except (OSError, ValueError) as exc:
            print(f"[permission] warning: 无法保存默认权限模式：{exc}", file=sys.stderr)

    # ── 权限切换的回显条 ─────────────────────────────────────

    PERMISSION_STRIP_SECONDS = 2.5

    def _flash_permission_strip(self, seconds: float | None = None) -> None:
        """切档后把四个档位亮在输入框下方几秒：看得见改了什么，又不打断打字。

        与模型面板（接管全部按键、要按 Enter 确认）不同——这条本身**不接管任何按键**，
        纯粹是状态的回声；用户切完直接继续打字，条自己消失，等不及就按 Enter 收起。
        """
        try:
            strip = self.query_one("#permission-strip", Static)
        except Exception:  # 组件尚未挂载（早期测试）时静默跳过
            return
        strip.update(permission_strip(self.permission_engine.mode, self.size.width))
        strip.display = True
        if self._permission_strip_timer is not None:
            self._permission_strip_timer.stop()
        self._permission_strip_timer = self.set_timer(
            self.PERMISSION_STRIP_SECONDS if seconds is None else seconds,
            self._hide_permission_strip,
        )

    def _hide_permission_strip(self) -> None:
        self._permission_strip_timer = None
        try:
            strip = self.query_one("#permission-strip", Static)
        except Exception:
            return
        strip.display = False
        strip.update("")

    def dismiss_permission_strip(self) -> None:
        """Enter：选好档位立刻收起回显条，不等它自己消失。

        只在回显条亮着时动手——平时 Enter 的语义（发送）完全不变。
        """
        if self._permission_strip_timer is None:
            return
        timer, self._permission_strip_timer = self._permission_strip_timer, None
        timer.stop()
        self._hide_permission_strip()

    # ── 性能挡位（能力模式）────────────────────────────────────

    def action_show_help(self) -> None:
        """Ctrl+K：命令与快捷键总览。

        和设置页里的「帮助」是同一个屏，区别只是不必先进设置——顶栏把
        ``Ctrl+K 帮助`` 当常驻入口，点开就该直接看到。
        """
        if len(self.screen_stack) > 1:
            return
        self.push_screen(HelpScreen(self.cmd_registry))

    # ── 状态栏与上下文占用 ─────────────────────────────────────

    def _refresh_statusbar(self) -> None:
        """渲染状态栏：模型 · 权限 · 上下文占用 · 用量 + 挡位与命令入口。

        降级按**实际宽度**选档（见 ``view.status_bar``），不再写死列数阈值——
        模型名长度不受控，阈值一写死就会溢出。
        """
        model = self.provider.model if self.provider is not None else "未连接"
        provider = self.provider.name if self.provider is not None else "-"
        key = (
            model, provider, self.input_tokens, self.output_tokens,
            self.cache_read, self.cache_write, self.preferences.show_usage,
            self.preferences.permission_mode, self._context_tokens,
            self._context_window, self._context_threshold,
            self.capability_mode, self.size.width,
        )
        if key == self._last_statusbar_key:
            return
        try:
            self.query_one("#statusbar", Static).update(
                status_bar(
                    model, provider, self.input_tokens, self.output_tokens,
                    self.cache_read, self.cache_write, self.preferences.show_usage,
                    self.preferences.permission_mode,
                    context_tokens=self._context_tokens,
                    context_window=self._context_window,
                    context_threshold=self._context_threshold,
                    capability=self.capability_mode,
                    width=self.size.width,
                )
            )
            self._last_statusbar_key = key
        except Exception:
            return

    def _apply_input_height_cap(self) -> None:
        """按窗口高度收紧输入区上限：大窗口维持 8 行，矮窗口按比例缩小到最少 3 行。

        纯 CSS 的固定 max-height（3~8 行）在小窗口下占比过大，会挤掉对话流；
        这里在 resize 时动态改写行数上限，保证输入框始终只占屏幕的一小部分。
        """
        cap = max(3, min(8, self.size.height // 4))
        try:
            self.query_one("#inputbar").styles.max_height = cap
            self.query_one("#input", InputArea).styles.max_height = max(1, cap - 2)
        except Exception:
            return

    def on_resize(self, event: events.Resize) -> None:
        """宽度变化只影响状态栏的降级档位（顶栏文案固定），重画一次即可。"""
        self._apply_input_height_cap()
        self._refresh_statusbar()
        self._render_model_menu()

    def _update_context_meter(self) -> None:
        """重算上下文窗口占用，只在 token 事件与回合边界调用。"""
        provider = self.provider
        if provider is None:
            self._context_tokens = self._context_window = self._context_threshold = 0
            return
        window = int(getattr(provider, "context_window", 0) or 0)
        output_budget = int(getattr(provider, "_max_output_tokens", 0) or 0)
        self._context_window = window
        self._context_tokens = self.conversation.estimate_tokens() if window else 0
        self._context_threshold = int(compaction_threshold(window, output_budget if output_budget > 0 else None)) if window else 0

    async def permission_prompt(self, request: PermissionRequest) -> str:
        """内联权限确认：挂在对话流当前工具行下方，答完即移除，不在会话中留痕。"""
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        prompt = InlinePermission(request, engine=self.permission_engine, future=future)
        # 并发只读批次可能同时产生多个确认，逐个出现避免焦点争夺。
        async with self._prompt_lock:
            self.query_one("#log", Transcript).mount_prompt(prompt)
            self._active_prompt = prompt
            try:
                return await future
            finally:
                self._active_prompt = None
                prompt.remove()
                try:
                    self.query_one("#input", InputArea).focus()
                except Exception:
                    logging.getLogger(__name__).debug("权限提示关闭后恢复输入框焦点失败", exc_info=True)
