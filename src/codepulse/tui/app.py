"""CodePulse 终端应用：Codex 风格极简界面。

布局（自上而下）：
  Transcript#log     同一个滚动区包含历史消息和当前流式回复
    Static#streaming  紧接最后一条消息的等待动画与回复增量
  Horizontal#inputbar 输入行：独立的 › 提示符 + 多行输入框
  Static#command-hint 命令入口提示；展开补全菜单时隐藏
  Static#statusbar    底部状态栏：左 模型名 · provider，右 快捷键提示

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
import shlex
import sys
import time
from datetime import datetime, timedelta
from typing import Any
import json
import logging
from pathlib import Path

from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.message import Message
from textual.timer import Timer
from textual.widgets import Static, TextArea

from .. import __version__, prompt, sessions
from ..agent import Phase, PlanMode, ToolEvent
from ..agent.agent_tool import AgentTool, SubAgentHost
from ..permission import PermissionEngine, PermissionRequest
from ..config import ProviderConfig
from ..config import MCPServerConfig, load_mcp_servers, project_mcp_server_names, remove_mcp_server, upsert_mcp_server
from ..mcp.trust import DEFAULT_TRUST_PATH as MCP_TRUST_PATH
from ..mcp.trust import is_trusted as mcp_is_trusted
from ..mcp.trust import load_trust as load_mcp_trust
from ..mcp.trust import remember_trust as remember_mcp_trust
from ..mcp.trust import server_fingerprint as mcp_server_fingerprint
from ..command import AgentSummary, HookSummary, SkillSummary, TaskSummary, register_skills_as_commands, remove_skill_commands
from ..conversation import Conversation
from ..session.controller import SessionController, SessionHost
from ..session.hooks import HookBinding
from ..compact import ContextCompactionError, ContextManager, SessionRuntime, new_session_runtime
from ..hook import DispatchResult, Engine as HookEngine, Event as HookEvent
from ..history_window import INITIAL_HISTORY_RECORDS, HISTORY_PAGE_RECORDS, history_window_start
from ..preferences import Preferences, load_preferences, save_preferences
from ..llm import Provider, StreamEnd, ThinkingBlock, new_provider
from ..skills import ActiveSkills, load_catalog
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
from .rewind import RewindScreen
from .history import SessionScreen
from .commands import CommandUI, dispatch_slash, new_command_registry
from .complete import CompletionMenu
from .settings import ConfirmScreen, HelpScreen, InlinePermission, SettingsResult, SettingsScreen
from .select import ProviderSelectScreen
from .stream import consume_stream, tick
from .tasks import consume_task_done
from .transcript import Transcript
from .worktree_adapter import WorktreeAdapter
from .view import (
    elapsed_block,
    assistant_block,
    error_block,
    header_block,
    status_bar,
    streaming_view,
    user_block,
    tool_line,
    tool_result_summary,
    tool_running_view,
)


class InputArea(TextArea):
    """Enter 提交、Alt+Enter 换行的输入框（拦截 TextArea 默认的 Enter 换行）。

    TextArea 默认把 Enter 当作"插入换行"，所以必须拦截：
    stop + prevent_default 之后自己 post_message 给 app 处理。
    """

    class Submitted(Message):
        def __init__(self, value: str) -> None:
            super().__init__()
            self.value = value

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._input_history: list[str] = []
        self._history_index: int | None = None
        self._history_draft = ""
        self._history_change_pending = False

    def remember_submission(self, text: str) -> None:
        """Remember a submitted prompt for arrow-key history navigation."""
        text = text.strip()
        if not text:
            return
        # Avoid making repeated submissions of the same prompt consume several
        # consecutive history slots, as terminal readline implementations do.
        if not self._input_history or self._input_history[-1] != text:
            self._input_history.append(text)
        self._history_index = None
        self._history_draft = ""

    def _load_history_entry(self, text: str) -> None:
        self._history_change_pending = True
        TextArea.load_text(self, text)
        self.move_cursor(self.document.end)

    def _navigate_history(self, direction: int) -> None:
        if not self._input_history:
            return
        if self._history_index is None:
            if direction > 0:
                return
            self._history_draft = self.text
            self._history_index = len(self._input_history) - 1
        elif direction < 0:
            if self._history_index == 0:
                return
            self._history_index -= 1
        elif self._history_index < len(self._input_history) - 1:
            self._history_index += 1
        else:
            self._history_index = None
            self._load_history_entry(self._history_draft)
            return
        self._load_history_entry(self._input_history[self._history_index])

    @on(TextArea.Changed)
    def _input_changed(self, event: TextArea.Changed) -> None:
        if self._history_change_pending:
            # Programmatic history replacement can emit more than one Changed
            # message (text and cursor). Keep suppression active until a real
            # editing key arrives; otherwise the second arrow would reset the
            # history index back to the newest entry.
            return
        self._history_index = None
        self._history_draft = ""

    async def _on_key(self, event: events.Key) -> None:
        handle_completion = getattr(self.app, "_handle_completion_key", None)
        if handle_completion is not None and handle_completion(event):
            event.stop()
            event.prevent_default()
            return
        if event.key in {"up", "down"}:
            row, _ = self.cursor_location
            at_boundary = row == 0 if event.key == "up" else row == self.document.line_count - 1
            if at_boundary and self._input_history:
                event.stop()
                event.prevent_default()
                self._navigate_history(-1 if event.key == "up" else 1)
                return
        # Any key that is not history navigation represents user editing and
        # resumes normal TextArea.Changed handling.
        self._history_change_pending = False
        if event.key == "enter":
            event.stop()
            event.prevent_default()
            text = self.text.strip()
            if text:
                # post_message 而非直接调用：让事件走 Textual 的消息循环，
                # 输入框组件不直接依赖 app 的内部方法（组件可独立复用）
                self.post_message(InputArea.Submitted(text))
        elif event.key == "alt+enter":
            event.stop()
            event.prevent_default()
            self.insert("\n")
        elif event.key == "left" and not self.text and self.cursor_location == (0, 0):
            # An empty prompt uses the left arrow as the settings entry point.
            # Once text exists, keep the normal cursor movement behavior.
            event.stop()
            event.prevent_default()
            open_settings = getattr(self.app, "action_open_settings", None)
            if open_settings is not None:
                open_settings()
        # 其他按键（含 ctrl+c，由 App 的 priority binding 接管）走默认处理


class CodePulseApp(SessionHost, App):
    TITLE = "CodePulse"

    @staticmethod
    def _host_background() -> str:
        """Choose the same kind of background as the terminal host."""
        emulator = os.environ.get("TERMINAL_EMULATOR", "").lower()
        term_program = os.environ.get("TERM_PROGRAM", "").lower()
        if (
            os.environ.get("PYCHARM_HOSTED")
            or "jetbrains" in emulator
            or "jetbrains" in term_program
        ):
            # Matches the dark gray used by JetBrains' integrated terminal.
            return "#191a1c"
        return "ansi_default"

    def _background_for_theme(self) -> str:
        if self.preferences.theme == "dark":
            return "#0d1117"
        if self.preferences.theme == "light":
            return "#f6f8fa"
        return self._host_background()

    def _apply_theme(self) -> None:
        background = self._background_for_theme()
        self.screen.styles.background = background
        input_area = self.query_one("#input", InputArea)
        input_area.styles.background = background
        input_area.styles.background_tint = background + " 0%"

    # 流式等待动画的帧序列（braille 字符轮播）
    FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]

    # priority=True：Ctrl+C 抢在 TextArea 的按键处理之前，保证任何状态能退出
    BINDINGS = [
        Binding("escape", "cancel_turn", "取消", priority=True),
        Binding("ctrl+t", "open_teams", "团队", priority=True),
        Binding("ctrl+o", "load_earlier", "更早记录", priority=True),
        Binding("ctrl+c", "quit", "退出", priority=True),
        Binding("shift+tab", "cycle_permission_mode", "权限模式", priority=True),
    ]

    CSS = """
    /* Let the host terminal or IDE terminal provide the background. */
    App {
        background: transparent;
        &:ansi {
            background: ansi_default;
        }
    }
    Screen {
        background: transparent;
        width: 100%;
        height: 100%;
    }
    #log {
        height: 1fr;
        width: 100%;
        overflow-x: hidden;
        scrollbar-visibility: hidden;
        scrollbar-size-vertical: 0;
        scrollbar-size-horizontal: 0;
        background: transparent;
        padding: 0;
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
    #inputbar {
        height: auto;
        min-height: 1;
        max-height: 6;
        width: 100%;
        padding: 0;
        align: left top;
        background: transparent;
    }
    #glyph {
        width: 2;
        height: 1;
        color: #7d8590;
        background: transparent;
    }
    #input {
        width: 1fr;
        height: auto;
        min-height: 1;
        max-height: 6;
        border: none;
        outline: none;
        /* TextArea's syntax theme needs a concrete background; ansi_default
           follows the terminal instead of painting a surface rectangle. */
        background: ansi_default !important;
        background-tint: ansi_default 0% !important;
        padding: 0;
    }
    #input:focus {
        border: none;
        background: ansi_default !important;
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
    #command-hint {
        height: 1;
        width: 100%;
        padding: 0 0 0 2;
        color: #7d8590;
        background: transparent;
    }
    #statusrow {
        height: 1;
        width: 100%;
        margin-top: 1;
        align: left middle;
        background: transparent;
    }
    #settings-button {
        /* 保留模型原来的起始位置，箭头在预留区右对齐靠近模型。 */
        width: 5;
        min-width: 5;
        height: 1;
        padding: 0;
        content-align: right middle;
        background: transparent;
        color: #7d8590;
    }
    #settings-button:hover { color: #58a6ff; background: transparent; }
    #statusbar {
        height: 1;
        width: 1fr;
        padding: 0 0 0 1;
        background: transparent;
    }
    """

    def __init__(self, providers: list[ProviderConfig], registry: Registry | None = None, preferences_path: str | None = None, mcp_servers: list[MCPServerConfig] | None = None, hook_engine: HookEngine | None = None, task_mgr: TaskManager | None = None, subagent_catalog: SubAgentCatalog | None = None, subagent_background: bool = True, worktree_mgr: WorktreeManager | None = None, team_mgr: TeamManager | None = None, coordinator_mode: bool = False) -> None:
        super().__init__()
        self.cwd = os.getcwd()
        self.version = __version__
        self.registry = registry if registry is not None else new_default_registry(self.cwd)
        self.cmd_registry = new_command_registry()
        self.command_ui = CommandUI(self)
        self.completion = CompletionMenu()
        self.cwd = str(self.registry.cwd)
        self.session_controller = SessionController(self.cwd)
        self.current_tools: dict[str, ToolEvent] = {}
        self.providers = providers
        self.preferences_path = preferences_path or os.path.join(self.cwd, ".codepulse", "settings.yaml")
        self.permission_engine = PermissionEngine(self.cwd, sandbox=getattr(self.registry, "sandbox", None))
        self.preferences = load_preferences(self.preferences_path, len(providers), default_permission_mode=self.permission_engine.mode)
        self.permission_engine.set_mode(self.preferences.permission_mode)
        self.current_provider_index = self.preferences.provider_index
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
        self._setup_subagent_tools()
        self._setup_skills()
        self._apply_tool_preferences()
        self.provider: Provider | None = None       # 当前选定的协议适配器
        self.conversation = Conversation()          # 多轮历史（生命线）
        # Hook 引擎由 cli.main 在启动期加载一次并注入；为 None 时全部 Hook 路径
        # 都是空操作（测试默认走这条路径，不受用户级 hooks.yaml 影响）。
        self.hook_engine = hook_engine
        self._session_ended = False
        self.context_runtime = new_session_runtime(self.cwd)
        self.context_runtime.active_skills = self.active_skills
        self.context_runtime.hook_engine = hook_engine
        self.compacting = False
        self._session_closing = False
        self.cur_reply = ""                         # 本轮流式回复的增量缓冲
        self.cur_thinking = ""                      # 本轮模型推理缓冲（展示用）
        self.turn_start = 0.0                       # 本轮计时起点（time.monotonic）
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
        self.push_screen(TeamsScreen(self.team_mgr, self.task_mgr))

    async def _consume_team_messages(self) -> None:
        while True:
            await asyncio.sleep(0.5)
            members = [m for t in self.team_mgr.list() for m in t.members.values() if m.name != "lead" and m.status != "stopped"]
            self.query_one("#team-status", Static).update(f"● {len(members)} teammate(s) · {sum(m.active for m in members)} running" if members else "")
            if self.stream_task is not None or self.compacting or self._session_closing or self.provider is None:
                continue  # leave messages unread until the lead can safely resume
            messages = self.team_mgr.drain_leads()
            if not messages:
                continue
            self.conversation.add_user("\n".join(messages))
            self.query_one("#log", Transcript).write(assistant_block("[团队] 收到队员消息，Lead 正在处理。"))
            # Completion resumes the lead without submitting or clearing user drafts.
            if self.stream_task is None and self.provider is not None and not self._session_closing:
                self.turn_mode = PlanMode.PLAN if self.plan_mode else PlanMode.NORMAL
                self.turn_start = time.monotonic()
                self.cur_reply = ""
                self.frame_index = 0
                self.input_tokens = self.output_tokens = self.cache_read = self.cache_write = 0
                self.stream_task = asyncio.create_task(consume_stream(self))
                self.refresh_timer = self.set_interval(0.1, lambda: tick(self))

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
            max_iterations=self.preferences.max_iterations,
            provider_factory=self._provider_for_model,
        )

    def _provider_for_model(self, model: str) -> Provider | None:
        """按角色定义里的 model 新建 provider；拿不到配置就返回 None。"""
        if not model or not self.providers:
            return None
        index = min(max(self.current_provider_index, 0), len(self.providers) - 1)
        return new_provider(self.providers[index].for_model(model))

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

    # ── 界面组装 ──────────────────────────────────────────────

    def compose(self) -> ComposeResult:
        yield Transcript(id="log")
        # 命令提示/补全位于输入框上方，和常见终端 Composer 的交互一致。
        yield Static("/help 帮助 · /skill 技能 · Ctrl+T 团队", id="command-hint", markup=False)
        yield Static("", id="team-status", markup=False)
        yield Static(id="completion", markup=False)
        with Horizontal(id="inputbar"):
            yield Static("›", id="glyph")
            yield InputArea(id="input", placeholder="Ask CodePulse to do anything…")
        with Horizontal(id="statusrow"):
            yield Static("←", id="settings-button")
            yield Static(id="statusbar")

    @on(events.Click, "#settings-button")
    def _settings_button_clicked(self, event: events.Click) -> None:
        event.stop()
        self.action_open_settings()

    async def on_mount(self) -> None:
        self.query_one("#input", InputArea)._input_history = prompt_history.load(Path(self.cwd) / ".codepulse")
        self.memory_manager.rebuild_index()
        cleanup = asyncio.create_task(asyncio.to_thread(sessions.clean_expired_sessions, self.cwd, current_session=self.context_runtime.session_id))
        self._background_tasks.add(cleanup)
        cleanup.add_done_callback(self._background_tasks.discard)
        if self.worktree_mgr is not None:
            sweep = asyncio.create_task(self._sweep_stale_worktrees())
            self._background_tasks.add(sweep)
            sweep.add_done_callback(self._background_tasks.discard)
        host_background = self._background_for_theme()
        # Textual renders terminal cells itself, so explicitly paint the host
        # color when the IDE exposes its terminal identity.
        self.screen.styles.background = host_background
        self.query_one("#input", InputArea).styles.background = host_background
        self.query_one("#input", InputArea).styles.background_tint = host_background + " 0%"
        self.query_one("#log", Transcript).write(
            header_block(__version__, prompt.TAGLINE, self.cwd)
        )
        self.query_one("#statusbar", Static).update(status_bar("未连接", "-", permission_mode=self.preferences.permission_mode))
        if self.mcp_manager is not None:
            await self._connect_mcp_servers()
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
        """弹 ConfirmScreen 并异步等待结果（on_mount 阶段可安全 await）。"""
        fut = asyncio.get_running_loop().create_future()
        self.push_screen(ConfirmScreen(message), lambda ok: fut.set_result(bool(ok)))
        return await fut

    async def _connect_mcp_servers(self) -> None:
        """连接 MCP 服务器；项目级配置首次使用需用户确认。

        项目 .codepulse.yaml 随仓库分发，等于"打开这个项目就执行里面的
        command"，因此只对项目层定义的 server 弹确认；确认结果连同配置
        指纹记在用户目录，之后同配置不再打扰，配置一变即重新确认。
        """
        manager = self.mcp_manager
        if manager is None:
            return
        project_names = project_mcp_server_names(self.cwd)
        if project_names:
            trust = load_mcp_trust(MCP_TRUST_PATH)
            for config in list(manager.servers):
                if config.name not in project_names:
                    continue
                fingerprint = mcp_server_fingerprint(config)
                if mcp_is_trusted(trust, self.cwd, config.name, fingerprint):
                    continue
                source = config.command if config.type == "stdio" else config.url
                message = (
                    f"项目的 .codepulse.yaml 定义了 MCP 服务器「{config.name}」，启动时将在本机执行：\n"
                    f"{source}\n\n"
                    "来源不明的项目配置可能包含恶意命令。允许并记住该配置吗？"
                )
                if await self._confirm_modal(message):
                    remember_mcp_trust(MCP_TRUST_PATH, self.cwd, config.name, fingerprint)
                else:
                    manager.servers.remove(config)
                    self.query_one("#log", Transcript).write(
                        assistant_block(f"MCP：已跳过未确认的服务器「{config.name}」（可通过 /mcp add 重新添加）。")
                    )
        tools = await manager.connect_all()
        for tool in tools:
            try:
                self.registry.register(tool)
            except ValueError as exc:
                print(f"[mcp] warning: skip tool {tool.name}: {exc}")
                continue
            self.permission_engine.register_external_tool(tool.name, tool.read_only)
        if not manager.clients:
            self.query_one("#log", Transcript).write(assistant_block("MCP：没有成功连接的服务器，内置工具仍可用。"))

    def _setup_provider(self, index: int) -> None:
        self.current_provider_index = index
        cfg = self.providers[index]
        self.provider = new_provider(cfg)
        self.memory_extractor = MemoryExtractor(self.provider, self.memory_manager)
        if self.writer is not None:
            self.writer.model, self.writer.provider = self.provider.model, self.provider.name
        self.query_one("#statusbar", Static).update(
            status_bar(self.provider.model, self.provider.name, self.input_tokens, self.output_tokens, self.cache_read, self.cache_write, self.preferences.show_usage, self.preferences.permission_mode)
        )

    # ── 提交与流式 ────────────────────────────────────────────

    @on(TextArea.Changed, "#input")
    def _sync_completion_from_input(self, event: TextArea.Changed) -> None:
        self.completion.update(event.text_area.text, self.cmd_registry)
        self._render_completion()

    def _render_completion(self) -> None:
        widget = self.query_one("#completion", Static)
        widget.display = self.completion.active
        self.query_one("#command-hint", Static).display = not self.completion.active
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
        try:
            prompt_history.append(Path(self.cwd) / ".codepulse", text)
        except OSError:
            logging.getLogger(__name__).debug("输入历史保存失败", exc_info=True)
        if text.startswith("/"):
            input_area.clear()
            self.completion.hide()
            self._render_completion()
            await dispatch_slash(text, self.cmd_registry, self.command_ui)
            return
        if self.provider is None:
            return
        self._send_user_message(text, text)

    def _send_user_message(self, text: str, visible_text: str) -> None:
        """Normal prompts and preset commands share persistence and streaming."""
        self.turn_mode = PlanMode.PLAN if self.plan_mode else PlanMode.NORMAL
        log = self.query_one("#log", Transcript)
        self.query_one("#input", InputArea).clear()  # 接受提交后才清空，忙碌时保留草稿。

        # ⓪ 本会话第一条消息：作为会话历史列表里显示的标题
        if not self.conversation.history:
            self.session_title = " ".join(visible_text.split())

        # ① 历史先落账（失忆实验注释的就是 app.py 里的 add_assistant，
        #    这两行是一对：user 进、assistant 回，缺一不可）
        self.session_controller.submit_user(text, checkpoint_text=visible_text)
        log.write(user_block(visible_text))
        # ② 开新一轮的临时状态
        self.cur_reply = ""
        self.cur_thinking = ""
        self.turn_start = time.monotonic()
        self.frame_index = 0
        self.turn_thinking = []
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_read = 0
        self.cache_write = 0
        # ③ 后台任务消费事件流（界面不被网络阻塞的关键）
        self.stream_task = asyncio.create_task(consume_stream(self))
        # ④ 计时动画：0.1s 一跳，顺便推进动画帧
        self.refresh_timer = self.set_interval(0.1, lambda: tick(self))
        self.refresh_streaming_view()

    def append_reply(self, text: str) -> None:
        self.cur_reply += text
        self.refresh_streaming_view()

    def append_thinking(self, text: str) -> None:
        """模型推理增量：攒进本轮缓冲，随流式视图实时显示。"""
        self.cur_thinking += text
        self.refresh_streaming_view()

    def collect_thinking(self, thinking: str, signature: str) -> None:
        """ThinkingComplete 到达：把完整思考块（带签名）攒进本轮，随回复入库。"""
        self.turn_thinking.append(
            ThinkingBlock(thinking=thinking, signature=signature)
        )

    def refresh_streaming_view(self) -> None:
        elapsed = max(0, int(time.monotonic() - self.turn_start))
        frame = self.FRAMES[self.frame_index % len(self.FRAMES)]
        thinking = self.cur_thinking if self.preferences.show_thinking else ""
        view = tool_running_view(list(self.current_tools.values()), elapsed, frame, thinking) if self.current_tools else streaming_view(self.cur_reply, elapsed, frame, thinking)
        self.query_one("#log", Transcript).update_stream(view)
        if self.provider is not None:
            self.query_one("#statusbar", Static).update(status_bar(self.provider.model, self.provider.name, self.input_tokens, self.output_tokens, self.cache_read, self.cache_write, self.preferences.show_usage, self.preferences.permission_mode))

    def commit_reply(self) -> None:
        if self.cur_reply:
            self.query_one("#log", Transcript).update_stream()
            self.query_one("#log", Transcript).write(assistant_block(self.cur_reply))
            self.cur_reply = ""

    def show_tool(self, tool: ToolEvent) -> None:
        if tool.phase == Phase.START:
            self.current_tools[tool.tool_id] = tool
            self.query_one("#log", Transcript).write(tool_line(tool.name, tool.arguments))
        self.refresh_streaming_view()

    def finish_tool(self, tool: ToolEvent) -> None:
        self.query_one("#log", Transcript).write(tool_result_summary(tool.result))
        self.current_tools.pop(tool.tool_id, None)
        self.refresh_streaming_view()

    def finish_with_success(self) -> None:
        total = int(time.monotonic() - self.turn_start)
        self.commit_reply()
        log = self.query_one("#log", Transcript)
        if self.preferences.show_elapsed:
            log.write(elapsed_block(total))
        self._end_turn()

    def finish_with_error(self, err: Exception) -> None:
        # 到这里的 err 已是分类后的业务异常（AuthenticationError / NetworkError…）
        # 红色显示、程序不退出，用户可以继续下一轮
        self.query_one("#log", Transcript).write(error_block(err))
        self._end_turn()

    def _end_turn(self) -> None:
        """收尾一轮回的公共清理：停计时、清缓冲、回空闲态。"""
        if self.refresh_timer is not None:
            self.refresh_timer.stop()
            self.refresh_timer = None
        self.stream_task = None
        self.cur_reply = ""
        self.cur_thinking = ""
        self.turn_thinking = []
        self.current_tools.clear()
        self.query_one("#log", Transcript).update_stream()
        self._save_session()  # 每轮结束自动落盘，会话历史列表因此总是最新
        if self.provider is not None:
            self.query_one("#statusbar", Static).update(
                status_bar(self.provider.model, self.provider.name, self.input_tokens, self.output_tokens, self.cache_read, self.cache_write, self.preferences.show_usage, self.preferences.permission_mode)
            )

    async def _compact_now(self, reason: str = "manual") -> None:
        # trigger 会进 PreCompact / PostCompact 的 payload：手动 /compact 是 manual，
        # 恢复会话时的自动压缩是 auto。
        trigger = "auto" if reason == "auto" else "manual"
        try:
            if not self.conversation.history:
                self.query_one("#log", Transcript).write(assistant_block("当前没有可压缩的对话。"))
                return
            manager = ContextManager(self.provider, self.context_runtime)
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
            if not self._session_closing:
                self.query_one("#input", InputArea).focus()

    def action_open_settings(self) -> None:
        if self.stream_task is not None:
            return
        providers = [(provider.name, provider.model) for provider in self.providers]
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
        self.preferences = Preferences(
            provider_index=values.provider_index,
            show_usage=values.show_usage,
            theme=values.theme,
            max_iterations=values.max_iterations,
            show_elapsed=values.show_elapsed,
            enabled_tools=values.enabled_tools,
            permission_mode=values.permission_mode,
            show_thinking=values.show_thinking,
        )
        save_preferences(self.preferences_path, self.preferences)
        self.permission_engine.set_mode(values.permission_mode)
        self.plan_mode = values.permission_mode == "plan"
        self._apply_tool_preferences()
        self._apply_theme()
        if provider_changed:
            self._setup_provider(values.provider_index)
        elif self.provider is not None:
            self.query_one("#statusbar", Static).update(
                status_bar(self.provider.model, self.provider.name, self.input_tokens, self.output_tokens, self.cache_read, self.cache_write, self.preferences.show_usage, self.preferences.permission_mode)
            )

    def _setup_skills(self) -> None:
        """启动期 Skill 接线：三层扫描 → 注册 LoadSkill/InstallSkill → fail-fast 校验 → 注册命令。

        单个 Skill 的问题（解析失败、依赖缺失、与内置命令重名）只跳过它自己，
        全部打到 stderr，不阻断启动。
        """
        self.active_skills = ActiveSkills()
        self.skills_catalog = load_catalog(self.cwd)
        self.registry.register_skill_tool(LoadSkillTool(self.skills_catalog, self.active_skills, self.registry))
        self.registry.register_skill_tool(InstallSkillTool(self.skills_catalog, self.cwd, self._reload_skill_commands))
        # 先注册 tool.json 工具，再做 allowed_tools 依赖校验；否则 Skill 无法声明自己的专属工具。
        for skill in self.skills_catalog.list():
            for spec in skill.tool_specs:
                try:
                    self.registry.register_skill_tool(SkillTool(spec))
                except ValueError as exc:
                    print(f"[skills] warning: {skill.meta.name}: {exc}", file=sys.stderr)
        for issue in self.skills_catalog.validate_tools(self.registry):
            print(f'[skills] error: skill {issue.skill_name}: allowed_tool "{issue.tool_name}" not registered, skipped', file=sys.stderr)
            self.skills_catalog.remove(issue.skill_name)
        self.skill_executor = Executor(
            self.skills_catalog,
            self.active_skills,
            self.registry,
            self.providers[self.current_provider_index],
            self.agent_system_prompt,
            permission_engine=self.permission_engine,
            permission_prompt=self.permission_prompt,
            version=self.version,
            max_iterations=self.preferences.max_iterations,
            # 运行期取模块级 new_provider：测试 monkeypatch 的是 codepulse.tui.app 的名字。
            provider_factory=new_provider,
            ready=lambda: self.provider is not None,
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
        """
        return prompt.build_system_prompt(
            self.cwd,
            self.provider.model if self.provider else "",
            self.provider.name if self.provider else "",
            instructions=self.instruction_text,
            memory=self.memory_manager.build_system_reminder(),
            skills_catalog=prompt.render_skills_catalog(self.skills_catalog.to_prompt_items()),
        )

    def _apply_tool_preferences(self) -> None:
        # 设置页只管理内置工具；MCP 与 Skill 相关工具不在这份清单的管辖
        # 范围内，按旧逻辑全量比对会把后接入的工具整批误关。
        enabled = set(self.preferences.enabled_tools)
        for name in ("read_file", "read_image", "write_file", "edit_file", "bash", "glob", "grep"):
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
        # 旧会话激活的 SOP 不能带进新会话（：发生在新建会话状态前）。
        self.active_skills.clear()
        self.conversation = Conversation()
        self._reset_session_state()
        self._ensure_writer()
        self.input_tokens = self.output_tokens = 0
        self.total_input_tokens = self.total_output_tokens = 0
        self.cache_read = self.cache_write = 0
        self.cur_reply = ""
        self.turn_thinking = []
        self.current_tools.clear()
        log = self.query_one("#log", Transcript)
        log.clear()
        log.update_stream()
        log.write(header_block(self.version, prompt.TAGLINE, self.cwd))
        log.write(assistant_block("已结束当前会话并开启新会话；旧会话可通过 /resume 恢复。"))
        # 新会话没有可上翻的历史：清掉分页窗口，避免 Ctrl+O 指向已废弃的会话。
        self._history_start = 0
        self._history_conversation = None
        model = self.provider.model if self.provider else "未连接"
        provider = self.provider.name if self.provider else "-"
        self.query_one("#statusbar", Static).update(status_bar(model, provider, 0, 0, 0, 0, self.preferences.show_usage, self.preferences.permission_mode))
        self._session_ended = False
        self._spawn_hook_chain((HookEvent.SESSION_END, ended, ended_binding), (HookEvent.SESSION_START, self._hook_payload(HookEvent.SESSION_START)))

    # ── 会话历史（落盘 / 列表 / 恢复）─────────────────────────

    def _save_session(self) -> None:
        """Messages have already been appended; flush without rewriting history."""
        if not self.conversation.history or self.provider is None:
            return
        try:
            self.session_controller.save(model=self.provider.model, provider=self.provider.name)
        except OSError:
            logging.getLogger(__name__).warning("会话保存失败", exc_info=True)

    def _ensure_writer(self) -> sessions.Writer:
        return self.session_controller.ensure_writer(model=self.provider.model if self.provider else "",
                                                     provider=self.provider.name if self.provider else "")

    def _persist_message(self, message) -> None:
        self._ensure_writer().append(message)

    def _persist_replacement(self, messages) -> None:
        self._ensure_writer().replace_all(messages)

    def _reset_session_state(self) -> None:
        """清空/新会话后重置落盘身份，下一条消息开启全新会话。"""
        self.session_title = ""
        self.session_controller.bind(self.cwd, self.conversation,
                                     active_skills=self.active_skills, hook_engine=self.hook_engine)
        # 新会话清空 Hook 的会话级状态：待注入提醒 + only_once 标记。
        self.context_runtime.reset_for_new_session()
        self.turn_count = 0
        self.total_input_tokens = self.total_output_tokens = 0

    def action_open_history(self) -> None:
        if self.stream_task is not None:
            return
        self.push_screen(
            SessionScreen(sessions.list_sessions(self.cwd), self.cwd),
            self._handle_session_open,
        )

    def _handle_session_open(self, result: tuple[str, str | None]) -> None:
        action, session_id = result
        if action == "open" and session_id:
            self._resume_session(session_id)

    def _resume_session(self, session_id: str) -> None:
        if self.stream_task is not None:
            return
        try:
            meta, conversation = sessions.load_session(self.cwd, session_id)
        except Exception:
            self.query_one("#log", Transcript).write(
                assistant_block("恢复会话失败：会话文件可能已损坏。")
            )
            return
        # 离开旧会话之前抓下 SessionEnd 的 payload（切换后 session_id 就变了）。
        ended = self._hook_payload(HookEvent.SESSION_END)
        ended_binding = HookBinding(self.hook_engine, self.context_runtime)
        # 恢复历史会话同样从空的激活 Skill 集合开始。
        self.active_skills.clear()
        self.conversation = conversation
        self.session_id = meta.session_id
        self.session_title = meta.title
        self.session_controller.bind(self.cwd, conversation, meta.session_id,
                                     active_skills=self.active_skills, hook_engine=self.hook_engine)
        self.context_runtime.reset_for_new_session()
        self.turn_count = 0
        try:
            self._ensure_writer()
        except OSError:
            logging.getLogger(__name__).warning("恢复会话的写入器失败", exc_info=True)
        if time.time() - meta.updated_at > 6 * 3600:
            conversation.add_user(f"[系统提示] 本会话已暂停 {sessions.time_ago(meta.updated_at)}。部分上下文可能已过时，如需最新信息请重新读取相关文件。")
        # 重置本轮临时状态与 token 统计（锚点随新 Conversation 从零开始）
        self.cur_reply = ""
        self.turn_thinking = []
        self.current_tools.clear()
        self.turn_start = time.monotonic()
        self.input_tokens = 0
        self.output_tokens = 0
        self.total_input_tokens = self.total_output_tokens = 0
        self.cache_read = 0
        self.cache_write = 0
        # 回放转录：清屏 → 头部 → 首屏（最近若干条记录）。更早的消息不落屏，
        # 由 _load_earlier 按页向上补齐——恢复耗时因此与上下文长度解耦。
        log = self.query_one("#log", Transcript)
        start = history_window_start(conversation.history, len(conversation.history),
                                     record_limit=INITIAL_HISTORY_RECORDS)
        self._history_conversation = conversation
        self._history_start = start
        log.clear()
        log.write_many(self._history_blocks(start, header=True))
        log.write(assistant_block(f"已恢复会话「{meta.title}」，可继续对话。"))
        log.set_earlier_count(start)
        if self.provider is not None:
            manager = ContextManager(self.provider, self.context_runtime)
            if conversation.estimate_tokens() >= manager.auto_threshold:
                self.compacting = True
                self.stream_task = asyncio.create_task(self._compact_now("auto"))
        if self.provider is not None:
            self.query_one("#statusbar", Static).update(
                status_bar(
                    self.provider.model, self.provider.name, 0, 0, 0, 0,
                    self.preferences.show_usage, self.preferences.permission_mode,
                )
            )
        self._session_ended = False
        self._spawn_hook_chain((HookEvent.SESSION_END, ended, ended_binding), (HookEvent.SESSION_RESUME, self._hook_payload(HookEvent.SESSION_RESUME)))

    def _history_blocks(self, start: int, end: int | None = None, *, header: bool = False):
        """Build the renderables for ``history[start:end]`` — one page of history.

        Pure rendering: it never appends the "已恢复会话" notice, so the same
        helper serves the first page (which adds the notice afterwards) and the
        earlier pages (which must not repeat it). ``end`` defaults to the end of
        history; paging passes the previous window edge so it renders only the
        records that are not on screen yet.
        """
        blocks = []
        if header:
            blocks.append(header_block(self.version, prompt.TAGLINE, self.cwd))
        history = self.conversation.history
        for m in history[max(0, start):end]:
            if m.role == "user" and m.content:
                if m.content.startswith("<context-summary>"):
                    summary = m.content.partition("<context-summary>")[2].partition("</context-summary>")[0].strip()
                    blocks.append(assistant_block(f"已恢复压缩后的上下文：\n{summary}"))
                else:
                    blocks.append(user_block(m.content))
            elif m.role == "assistant":
                if m.content:
                    blocks.append(assistant_block(m.content))
                for tool_use in m.tool_uses:
                    blocks.append(tool_line(tool_use.name, tool_use.input))
        return blocks

    def action_load_earlier(self) -> None:
        self._load_earlier()

    def on_transcript_load_earlier_requested(self, event: Transcript.LoadEarlierRequested) -> None:
        event.stop()
        self._load_earlier()

    def _load_earlier(self) -> None:
        """Prepend the previous page, keeping the reader's place in the flow."""
        if self.stream_task is not None:
            return
        if self._history_conversation is not self.conversation or self._history_start <= 0:
            return
        log = self.query_one("#log", Transcript)
        previous = self._history_start
        start = history_window_start(self.conversation.history, previous,
                                     record_limit=HISTORY_PAGE_RECORDS)
        if start >= previous:
            return
        # A page of history goes *above* the current first block, so mount each
        # block before the current head (the streaming area's predecessor, or the
        # streaming area itself when the transcript is otherwise empty). Only the
        # records that are not on screen yet are built — re-rendering the visible
        # page would double it.
        head = log.query_one("#streaming", Static)
        existing = log.query(".transcript-block")
        if existing:
            head = existing.first()
        for block in self._history_blocks(start, previous):
            log.mount(Static(block, classes="transcript-block", markup=False), before=head)
        self._history_start = start
        log.set_earlier_count(start)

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
        await self._close_memory_resources()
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
        await self._close_memory_resources()
        if self.mcp_manager is not None:
            await self.mcp_manager.close()

    async def _close_memory_resources(self) -> None:
        tasks = [*self.memory_tasks, *self._background_tasks, *self._hook_tasks]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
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
        summary = json.dumps([{"role": m.role, "content": m.content} for m in conversation.messages()[-40:] if m.content], ensure_ascii=False)[-60_000:]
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

    def _mcp_command(self, arguments: str) -> None:
        log = self.query_one("#log", Transcript)
        usage = (
            "用法：\n"
            "  /mcp                          查看已连接的服务器与工具\n"
            "  /mcp add <名称> <命令> [参数...] [-e KEY=VALUE ...]\n"
            "                                添加本地 stdio 服务器并立即连接\n"
            "  /mcp add <名称> <http(s)://地址> [-H KEY=VALUE ...]\n"
            "                                添加远程 HTTP 服务器并立即连接\n"
            "  /mcp remove <名称>            断开并从配置移除\n"
            "示例：/mcp add github npx -y @modelcontextprotocol/server-github -e GITHUB_TOKEN=xxx\n"
            "注意：Server 会以你的身份在本机运行，只添加可信来源。"
        )
        parts = shlex.split(arguments, posix=False) if arguments else []
        parts = [item.strip('"') for item in parts]
        sub = parts[0] if parts else "list"

        def report(lines: list[str]) -> None:
            log.write(assistant_block("\n".join(lines)))

        if sub in {"list", ""}:
            lines = []
            if self.mcp_manager is not None and self.mcp_manager.clients:
                for name, client in sorted(self.mcp_manager.clients.items()):
                    lines.append(f"● {name}（已连接，{len(client.tools)} 个工具）")
                    for tool in client.tools:
                        lines.append(f"    - {tool.name}" + ("（只读）" if tool.read_only else ""))
            else:
                lines.append("尚无已连接的 MCP 服务器。")
            lines.append(f"配置文件：{Path(self.cwd) / '.codepulse.yaml'}")
            lines.append(usage)
            report(lines)
            return

        if sub == "add":
            if len(parts) < 3:
                report([usage])
                return
            name = parts[1]
            if self.mcp_manager is not None and name in self.mcp_manager.clients:
                report([f"服务器 {name} 已连接；如需更换请先 /mcp remove {name}。"])
                return
            env: dict[str, str] = {}
            headers: dict[str, str] = {}
            rest: list[str] = []
            pending = None
            for token in parts[2:]:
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
                report([usage])
                return
            target = rest[0]
            if target.lower().startswith(("http://", "https://")):
                definition: dict[str, Any] = {"type": "http", "url": target}
                if headers:
                    definition["headers"] = headers
            else:
                definition = {"type": "stdio", "command": target, "args": rest[1:]}
                if env:
                    definition["env"] = env
            try:
                upsert_mcp_server(self.cwd, name, definition)
            except ValueError as exc:
                report([f"写入配置失败：{exc}"])
                return
            config_path = Path(self.cwd) / ".codepulse.yaml"
            log.write(assistant_block(f"[MCP] 已写入 {config_path}，正在连接 {name} …"))
            if self.mcp_manager is None:
                self.mcp_manager = MCPManager([])
            manager = self.mcp_manager
            servers = load_mcp_servers(self.cwd)
            config = next((item for item in servers if item.name == name), None)
            if config is None:
                report([f"[MCP] 配置校验未通过（详见 stderr），已保留在文件中，重启后会重试。"])
                return

            async def connect_and_register() -> None:
                tools = await manager.connect_one(config)
                if not tools:
                    report([f"[MCP] {name} 连接失败；配置已保留，重启 CodePulse 后会自动重试。"])
                    return
                for tool in tools:
                    try:
                        self.registry.register(tool)
                    except ValueError:
                        continue
                    self.permission_engine.register_external_tool(tool.name, tool.read_only)
                names = "、".join(tool.name for tool in tools)
                report([f"[MCP] {name} 已连接，注册 {len(tools)} 个工具：{names}", "立即生效，无需重启。"])

            task = asyncio.create_task(connect_and_register())
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
            return

        if sub == "remove":
            if len(parts) < 2:
                report([usage])
                return
            name = parts[1]
            removed_from_config = remove_mcp_server(self.cwd, name)
            lines = []
            if self.mcp_manager is not None and name in self.mcp_manager.clients:
                for tool in self.mcp_manager.tools_of(name):
                    if self.registry.get(tool.name) is not None:
                        self.registry.disable(tool.name)
                lines.append(f"[MCP] {name} 已断开，其 {len(self.mcp_manager.tools_of(name))} 个工具已停用。")
                task = asyncio.create_task(self.mcp_manager.disconnect(name))
                self._background_tasks.add(task)
                task.add_done_callback(self._background_tasks.discard)
            if removed_from_config:
                lines.append(f"[MCP] 已从 {Path(self.cwd) / '.codepulse.yaml'} 移除 {name}。")
            elif not lines:
                lines.append(f"[MCP] 配置与连接中都没有 {name}。")
            report(lines)
            return

        report([usage])

    def _handle_rewind(self, choice: tuple[int, str] | None) -> None:
        if choice is None:
            return
        index, mode = choice
        try:
            changed, messages = self.file_history.rewind(index, restore_files=mode != "conversation")
            if mode != "code":
                self.conversation.replace_messages(messages)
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

    def action_cycle_permission_mode(self) -> None:
        if self.stream_task is not None or len(self.screen_stack) > 1:
            return
        mode = self.permission_engine.cycle_mode()
        self._set_permission_mode(mode)

    def _set_permission_mode(self, mode: str) -> None:
        self.permission_engine.set_mode(mode)
        self.plan_mode = mode == "plan"
        self.preferences = Preferences(
            provider_index=self.preferences.provider_index,
            show_usage=self.preferences.show_usage,
            theme=self.preferences.theme,
            max_iterations=self.preferences.max_iterations,
            show_elapsed=self.preferences.show_elapsed,
            enabled_tools=self.preferences.enabled_tools,
            permission_mode=mode,
            show_thinking=self.preferences.show_thinking,
        )
        save_preferences(self.preferences_path, self.preferences)
        model = self.provider.model if self.provider else "未连接"
        provider = self.provider.name if self.provider else "-"
        self.query_one("#statusbar", Static).update(status_bar(model, provider, self.input_tokens, self.output_tokens, self.cache_read, self.cache_write, self.preferences.show_usage, mode))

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
                    pass
