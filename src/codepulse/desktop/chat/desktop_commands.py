"""Slash commands for the PySide6 desktop client.

The desktop reuses the framework-independent command registry in
``codepulse.command`` instead of re-implementing command rules.  Handlers run off
the Qt thread: :class:`DesktopCommandUI` never touches a widget, it only
enqueues intents on the window's existing worker queue, and
``SilverDesktopApp._drain`` applies them on the GUI thread.
"""
from __future__ import annotations

from codepulse.desktop import desktop_events as events

import asyncio
from contextvars import ContextVar
from pathlib import Path

from codepulse.command import AgentSummary, Command, Kind, Registry, TaskSummary, parse, register_builtins
from codepulse.config import load_mcp_servers
from codepulse.provider_catalog import model_display_name


def new_desktop_registry() -> Registry:
    """Builtins plus the desktop-specific entries.

    桌面端现在把内置命令全接上了：`/teams` 打开团队窗口，`/worktree` 管理隔离副本。
    这里不再需要给任何命令留「仅终端版可用」的占位说明——留着只会掩盖真正的缺口。
    """
    registry = Registry()
    register_builtins(registry)

    async def settings(ui, arguments: str = "") -> None:
        ui.extension("settings", arguments)

    async def mcp(ui, arguments: str = "") -> None:
        ui.extension("mcp", arguments)

    async def rewind(ui, arguments: str = "") -> None:
        ui.extension("rewind", arguments)

    async def doctor(ui, arguments: str = "") -> None:
        ui.extension("doctor", arguments)

    registry.register(Command("settings", "打开偏好设置", Kind.UI, settings))
    registry.register(Command("mcp", "管理 MCP 工具服务", Kind.UI, mcp, accepts_arguments=True))
    registry.register(Command("rewind", "恢复代码与对话检查点", Kind.UI, rewind, accepts_arguments=True))
    registry.register(Command("doctor", "运行环境、配置与 MCP 自检", Kind.LOCAL, doctor, accepts_arguments=True))
    return registry


def completion_candidates(registry: Registry, text: str) -> list[Command]:
    """Commands worth offering for the current draft; empty when not a slash input."""
    stripped = text.lstrip()
    if not stripped.startswith("/") or any(char.isspace() for char in stripped):
        return []
    return registry.prefix_match(stripped)


_command_events = ContextVar("desktop_command_events", default=None)

class DesktopCommandUI:
    """Command-side view of the window: read state directly, mutate by intent."""

    def __init__(self, window) -> None:
        self.window = window

    # ── 输出 ──────────────────────────────────────────────────
    def _events(self):
        return _command_events.get() or events.bind_events(self.window.messages)

    def println(self, message: str) -> None:
        self._events().put(events.CommandOutput(str(message), False))

    def error(self, message: str) -> None:
        self._events().put(events.CommandOutput(str(message), True))

    # ── 只读状态 ──────────────────────────────────────────────
    def mode(self) -> str:
        # Plan mode is a window toggle, not one of the three dropdown modes.
        if getattr(self.window, "plan_mode", False):
            return "plan"
        return self.window.permission_mode

    def usage_in(self) -> int:
        return getattr(self.window, "total_input_tokens", 0)

    def usage_out(self) -> int:
        return getattr(self.window, "total_output_tokens", 0)

    def model_name(self) -> str:
        providers = getattr(self.window, "providers", [])
        index = getattr(self.window, "provider_index", 0)
        if not providers or not 0 <= index < len(providers):
            return ""
        return model_display_name(providers[index])

    def cwd(self) -> str:
        return str(self.window.project)

    def execution_cwd(self) -> str:
        return str(getattr(self.window, 'active_cwd', '') or self.window.project)

    def tool_count(self) -> int:
        return getattr(self.window, "tool_count", 7)

    def memory_files(self) -> list[str]:
        manager = getattr(self.window, "memory_manager", None)
        if manager is None:
            return []
        project, user = manager.list_files()
        return [f"项目：{name}" for name in project] + [f"用户：{name}" for name in user]

    def session_path(self) -> str:
        session_id = self.window.session_id
        if not session_id:
            return "（尚未保存：发送第一条消息后生成）"
        from codepulse.sessions import get_session_file_path
        jsonl_path = get_session_file_path(self.window.project, session_id)
        if jsonl_path.exists():
            return str(jsonl_path)
        json_path = jsonl_path.parent.parent / f"{session_id}.json"
        if json_path.exists():
            return str(json_path)
        return str(jsonl_path)

    def session_id(self) -> str:
        return self.window.session_id or "（未开始）"

    def idle(self) -> bool:
        return not self.window.busy

    def recent_messages(self, count: int):
        return list(self.window.conversation.history)[-count:]

    # ── 变更（只投递意图，由 GUI 线程执行）────────────────────
    def set_mode(self, mode: str) -> None:
        self._events().put(events.CommandIntent(events.Action.MODE, mode))

    def inject_and_send(self, label: str, prompt: str) -> None:
        self._events().put(events.CommandIntent(events.Action.SEND, label, prompt))

    def quit(self) -> None:
        self._events().put(events.CommandIntent(events.Action.QUIT))

    def force_compact(self) -> None:
        self._events().put(events.CommandIntent(events.Action.COMPACT))

    def open_resume_menu(self) -> None:
        self._events().put(events.CommandIntent(events.Action.RESUME, ""))

    def clear_and_new_session(self) -> None:
        self._events().put(events.CommandIntent(events.Action.CLEAR))

    def extension(self, name: str, arguments: str) -> None:
        self._events().put(events.CommandIntent(events.Action.EXTENSION, name, arguments))

    def add_usage(self, input_tokens: int, output_tokens: int) -> None:
        self._events().put(events.Usage(int(input_tokens), int(output_tokens)))

    def lock_input(self) -> None:
        self._events().put(events.InputLock(True))

    def unlock_input(self) -> None:
        self._events().put(events.InputLock(False))

    async def append_assistant_message(self, text: str) -> None:
        """Skill fork results join the conversation and the transcript."""
        self._events().put(events.AssistantMessage(str(text)))

    # ── Skill 系统 ────────────────────────────────────────────
    def list_catalog_skills(self):
        return self.window._skill_summaries()

    def list_active_skills(self):
        active = getattr(self.window, "active_skills", None)
        return active.names() if active is not None else []

    def clear_active_skills(self) -> None:
        active = getattr(self.window, "active_skills", None)
        if active is not None:
            active.clear()

    # ── Hook 列表 ─────────────────────────────────────────────
    def hook_summaries(self):
        engine = getattr(self.window, "hook_engine", None)
        if engine is None:
            return []
        return [
            self._hook_summary(rule) for rule in getattr(engine, "rules", [])
        ]

    @staticmethod
    def _hook_summary(rule):
        from codepulse.command import HookSummary

        return HookSummary(
            name=getattr(rule, "name", "") or getattr(rule, "event", ""),
            event=str(getattr(rule, "event", "")),
            action_type=str(getattr(getattr(rule, "action", None), "type", "")),
            only_once=bool(getattr(rule, "only_once", False)),
            is_async=bool(getattr(rule, "is_async", False)),
            reject=bool(getattr(rule, "reject", False)),
        )

    def hook_sources(self) -> list[str]:
        engine = getattr(self.window, "hook_engine", None)
        sources = getattr(engine, "sources", None) if engine is not None else None
        return [str(item) for item in sources] if sources else []

    # ── Hook 信任门 ───────────────────────────────────────────
    def pending_hook_rules(self) -> list:
        """被信任门挡下的项目级规则；窗口还没绑项目时为空。"""
        return list(getattr(self.window, "pending_hook_rules", []) or [])

    def allow_hook(self, name: str) -> "str | None":
        """确认一条待信任的项目 hook；成功返回回显文案，名称无效返回 None。

        确认动作（写信任库、重载引擎、重绑 controller）必须落在 GUI 线程，
        这里只投递意图；回显文案由 /hooks 命令统一输出。
        """
        from codepulse.command.builtin_hook import _describe

        rule = next((item for item in self.pending_hook_rules() if item.name == name), None)
        if rule is None:
            return None
        self.extension("hooks_allow", name)
        return _describe(rule)

    # ── Skill 信任门 ──────────────────────────────────────────
    def pending_skills(self) -> list:
        """被信任门挡下的项目级 Skill；启动扫描后由窗口持有。"""
        return list(getattr(self.window, "pending_skills", []) or [])

    def allow_skill(self, name: str) -> "str | None":
        """确认一条待信任的项目 Skill；成功返回回显文案，名称无效返回 None。

        与 allow_hook 同构：写信任库与重扫目录落在 GUI 线程，这里只投递
        意图；回显文案由 /skill 命令统一输出。
        """
        from codepulse.command.builtin_skill import _describe

        skill = next((item for item in self.pending_skills() if item.meta.name == name), None)
        if skill is None:
            return None
        self.extension("skills_allow", name)
        return _describe(skill)

    def list_agents(self):
        catalog = getattr(self.window, "subagent_catalog", None)
        if catalog is None:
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
            for definition in catalog.list()
        ]

    def agent_catalog(self):
        """`/agents allow` 用它确认项目级角色定义（见 subagent/trust.py）。"""
        return getattr(self.window, "subagent_catalog", None)

    def task_summaries(self):
        manager = getattr(self.window, "task_manager", None)
        if manager is None:
            return []
        from codepulse.task import task_detail

        summaries = []
        for task in manager.list():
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
        manager = getattr(self.window, "task_manager", None)
        if manager is None:
            return False
        loop = getattr(self.window, "_worker_loop", None)
        if loop is None or loop.is_closed():
            return await manager.stop(task_id)
        # Tasks live on the shared worker loop; the command runs on its own loop.
        future = asyncio.run_coroutine_threadsafe(manager.stop(task_id), loop)
        return await asyncio.wrap_future(future)

    def worktree_accessor(self):
        return self.window.worktree_accessor()


def configured_mcp_servers(project: Path) -> list[tuple[str, str, str]]:
    """(name, type, target) for every server the project configures.

    含被停用的条目：`/mcp list` 要能把"配了但没连"的说清楚，`/mcp add` 的
    重名检查也不能因为对方停用就放行同名写入。
    """
    rows = []
    for config in load_mcp_servers(Path(project), include_disabled=True):
        if config.type == "stdio":
            target = " ".join([config.command, *config.args])
        else:
            target = config.url
        rows.append((config.name, config.type, target))
    return rows


async def dispatch(text: str, registry: Registry, ui: DesktopCommandUI) -> bool:
    """Run one slash command; returns False when the text is not a command."""
    name, arguments, slash = parse(text)
    if not slash:
        return False
    command = registry.lookup(name or ("help" if not arguments else ""))
    if command is None:
        ui.error(f"未知命令：/{name}。输入 /help 查看可用命令。")
    elif arguments and not command.accepts_arguments:
        ui.error(f"/{command.name} 不接受参数；输入 /help 查看可用命令。")
    elif command.execution_kind(arguments) != Kind.LOCAL and not ui.idle():
        ui.error("请等待当前任务完成。")
    else:
        try:
            await command.handler(ui, arguments)
        except Exception as exc:  # 命令失败只提示，不影响对话
            ui.error(f"命令 /{command.name} 执行失败：{exc}")
    return True


def run_command(text: str, registry: Registry, ui: DesktopCommandUI) -> None:
    """Entry point used from a worker thread; never raises."""
    token = _command_events.set(events.bind_events(ui.window.messages))
    try:
        asyncio.run(dispatch(text, registry, ui))
    except Exception as exc:  # pragma: no cover - defensive
        ui.error(f"命令执行失败：{exc}")
    finally:
        _command_events.reset(token)
