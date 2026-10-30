"""TUI adapter and command dispatch, backed by one command registry."""
import asyncio
from rich.text import Text
from rich.padding import Padding

from ..command import AgentSummary, Command, HookSummary, Kind, Registry, SkillSummary, TaskSummary, parse, register_builtins
from .transcript import Transcript
from .view import assistant_block, error_block


def new_command_registry() -> Registry:
    registry = Registry()
    register_builtins(registry)
    for name, description, aliases, arguments in (
        ("settings", "打开设置中心", ("config",), False),
        # 模型切换：面板在输入框上方（/model 无参数），带参数则按序号或名称直接切换。
        ("model", "选择或切换对话使用的模型", ("models",), True),
        ("mcp", "查看或管理 MCP 服务器", (), True),
        ("rewind", "恢复代码与对话检查点", (), False),
        # 性能挡位（能力模式）：桌面端放在输入框下拉里，终端用 Ctrl+G 选择器 +
        # 这条斜杠命令（两者共享同一份状态）。
        ("capability", "查看或切换性能挡位：fast / balanced / thorough", ("cap",), True),
        # 图片粘贴：终端把 Ctrl+V 留给自己且只送文本，剪贴板里只有位图时没有入口，
        # 这条命令（与 Ctrl+P 同一实现）把图片存成文件、路径插进输入框。
        ("paste", "把剪贴板里的图片存为文件并插入路径（Ctrl+P）", ("image", "img"), False),
    ):
        async def handler(ui, args="", command_name=name):
            ui.extension(command_name, args)
        registry.register(Command(name, description, Kind.UI, handler, aliases, accepts_arguments=arguments))
    return registry


async def dispatch_slash(text: str, registry: Registry, ui) -> bool:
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
        except Exception as exc:
            ui.error(f"命令 /{command.name} 执行失败：{exc}")
    return True


class CommandUI:
    """Bridge existing application state without exposing it to handlers."""
    def __init__(self, app) -> None:
        self.app = app

    def println(self, message: str) -> None:
        # Markdown folds newlines and spaces; command tables need literal columns.
        log = self.app.query_one("#log", Transcript)
        log.write(Padding(Text(message + "\n"), (0, 0, 0, 2)))
        log.call_after_refresh(log.scroll_end, animate=False, immediate=True, x_axis=False)

    def error(self, message: str) -> None:
        log = self.app.query_one("#log", Transcript)
        log.write(error_block(message))
        log.call_after_refresh(log.scroll_end, animate=False, immediate=True, x_axis=False)

    def mode(self) -> str:
        return self.app.permission_engine.mode

    def set_mode(self, mode: str) -> None:
        self.app._set_permission_mode(mode)

    def inject_and_send(self, label: str, prompt: str) -> None:
        if self.app.provider is None:
            self.error("模型尚未就绪，请稍后重试。")
            return
        self.app._send_user_message(prompt, label)

    def usage_in(self) -> int:
        return self.app.total_input_tokens

    def usage_out(self) -> int:
        return self.app.total_output_tokens

    def model_name(self) -> str:
        return self.app.provider.model if self.app.provider else ""

    def cwd(self) -> str:
        return self.app.cwd

    def execution_cwd(self) -> str:
        return str(getattr(self.app, 'active_cwd', '') or self.app.cwd)

    def tool_count(self) -> int:
        return self.app.registry.count()

    def memory_files(self) -> list[str]:
        project, user = self.app.memory_manager.list_files()
        return [f"项目：{name}" for name in project] + [f"用户：{name}" for name in user]

    def session_path(self) -> str:
        return str(self.app.writer.path) if self.app.writer else ""

    def session_id(self) -> str:
        return self.app.session_id or self.app.context_runtime.session_id

    def idle(self) -> bool:
        return self.app.stream_task is None and not self.app.compacting

    def quit(self) -> None:
        asyncio.create_task(self.app._close_and_exit())

    def force_compact(self) -> None:
        if self.app.provider is None:
            self.error("模型尚未就绪，暂时无法压缩上下文。")
            return
        self.app.compacting = True
        self.app.stream_task = asyncio.create_task(self.app._compact_now())

    def open_resume_menu(self) -> None:
        self.app.action_open_history()

    def clear_and_new_session(self) -> None:
        self.app._clear_and_new_session()
    def extension(self, name: str, arguments: str) -> None:
        if name == "teams":
            self.app.action_open_teams()
        elif name == "resume":
            self.app._resume_session(arguments)
        elif name == "settings":
            self.app.action_open_settings()
        elif name == "model":
            self.app._model_command(arguments)
        elif name == "mcp":
            self.app._mcp_command(arguments)
        elif name == "memory":
            self.app._memory_command(arguments)
        elif name == "permission":
            requested = arguments.removeprefix("mode ").strip()
            if requested == "policies" or requested.startswith(("trust ", "revoke ")):
                from ..permission.review import policy_command
                try:
                    self.println(policy_command(self.app.permission_engine.rules, requested))
                    self.app.permission_engine.reload_rules()
                except (OSError, ValueError) as exc:
                    self.error(str(exc))
            elif requested in {"default", "acceptEdits", "plan", "bypassPermissions"}:
                self.set_mode(requested)
                self.println(f"权限模式已切换为 {requested}。")
            elif requested == "reload":
                self.app.permission_engine.reload_rules()
                self.println("已重新读取权限规则。")
            else:
                self.error("用法：/permission [mode default|acceptEdits|plan|bypassPermissions | reload | policies | trust project|local <指纹> | revoke project|local]")
        elif name == "rewind":
            from .rewind import RewindScreen
            if not self.app.file_history.snapshots:
                self.println("当前会话没有可回滚的检查点。")
            else:
                self.app.push_screen(RewindScreen(self.app.file_history.snapshots), self.app._handle_rewind)
        elif name == "capability":
            self.app._capability_command(arguments)
        elif name == "paste":
            self.app.paste_clipboard_image()

    # ── Skill 系统 ─────────────────────────────────────

    def list_catalog_skills(self) -> list[SkillSummary]:
        return self.app.skill_summaries()

    def list_active_skills(self) -> list[str]:
        return self.app.active_skills.names()

    def clear_active_skills(self) -> None:
        self.app.active_skills.clear()

    def recent_messages(self, count: int) -> list:
        return self.app.conversation.messages()[-count:]

    def add_usage(self, input_tokens: int, output_tokens: int) -> None:
        """fork 子 Agent 的用量计入状态栏累计值（/status 可见）。"""
        self.app.total_input_tokens += input_tokens
        self.app.total_output_tokens += output_tokens

    def lock_input(self) -> None:
        # 借用 compacting 占住 idle()：fork 执行期间拒绝新的命令与提交。
        self.app.compacting = True

    def unlock_input(self) -> None:
        self.app.compacting = False

    async def append_assistant_message(self, text: str) -> None:
        """fork 结果回流：进主对话历史（随 on_append 落盘）并显示在转录里。"""
        self.app.conversation.add_assistant(text)
        self.app.query_one("#log", Transcript).write(assistant_block(text))

    # ── Hook 系统 ──────────────────────────────────────

    def hook_summaries(self) -> list[HookSummary]:
        return self.app.hook_summaries()

    def hook_sources(self) -> list[str]:
        return self.app.hook_sources()

    # 信任门：项目级 shell / http hooks 在确认前不进引擎（见 hook/trust.py）。
    # app 上 pending_hook_rules 是属性（随引擎重算），直接读。
    def pending_hook_rules(self) -> list:
        return list(getattr(self.app, "pending_hook_rules", []) or [])

    def allow_hook(self, name: str) -> "str | None":
        return self.app.allow_hook(name)

    # ── Skill 信任门 ───────────────────────────────────

    def pending_skills(self) -> list:
        return list(getattr(self.app, "pending_skills", []) or [])

    def allow_skill(self, name: str) -> "str | None":
        return self.app.allow_skill(name)

    # ── SubAgent 系统 ──────────────────────────────────

    def list_agents(self) -> list[AgentSummary]:
        return self.app.list_agents()

    def task_summaries(self) -> list[TaskSummary]:
        return self.app.task_summaries()

    async def cancel_task(self, task_id: str) -> bool:
        return await self.app.cancel_task(task_id)

    # ── Worktree 隔离 ──────────────────────────────────

    def worktree_accessor(self):
        return self.app.worktree_accessor()
