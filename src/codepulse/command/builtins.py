"""The course commands; handlers depend exclusively on the UI protocol."""
from ..permission.settings import MODE_DESCRIPTIONS, MODE_LABELS, PERMISSION_MODES
from ..prompt import EXECUTE_DIRECTIVE
from .builtin_agent import handle_agents, handle_task, handle_tasks
from .builtin_hook import handle_hooks
from .builtin_skill import handle_skill
from .builtin_worktree import handle_worktree
from .builtin_schedule import handle_schedules
from .builtin_continue import handle_continue
from .command import Command, Kind
from .registry import Registry
from .ui import UI


async def status(ui: UI, arguments: str = "") -> None:
    fields = [("Mode", ui.mode()), ("Tokens", f"输入 {ui.usage_in():,} / 输出 {ui.usage_out():,}"),
              ("Tools", ui.tool_count()), ("Memories", len(ui.memory_files())),
              ("Model", ui.model_name()), ("Directory", ui.cwd())]
    ui.println("\n".join(f"{key:<9}: {value}" for key, value in fields))


async def memory(ui: UI, arguments: str = "") -> None:
    if arguments:
        ui.extension("memory", arguments)
    else:
        ui.println("\n".join(ui.memory_files()) or "无已加载的记忆文件")


async def permission(ui: UI, arguments: str = "") -> None:
    if arguments:
        ui.extension("permission", arguments)
        return
    # 无参数：把四个档位连同解释摆出来（转录里的列表，不是弹层）——
    # 具体切换走 Shift+Tab 或 /permission mode <名称>，与 /model 的面板是两种交互。
    current = ui.mode()
    lines = [f"当前权限模式：{MODE_LABELS.get(current, current)}（{current}）"]
    for mode in PERMISSION_MODES:
        marker = "●" if mode == current else "○"
        lines.append(f"  {marker} {MODE_LABELS[mode]}（{mode}）：{MODE_DESCRIPTIONS[mode]}")
    lines.append("切换：Shift+Tab 循环切换；/permission mode <名称> 直接切换；/permission reload 重新读取规则。")
    lines.append("项目规则：/permission policies 查看待确认配置和授权方式。")
    ui.println("\n".join(lines))


async def session(ui: UI, arguments: str = "") -> None:
    ui.println(f"Session: {ui.session_id()}\nPath: {ui.session_path()}")


async def teams(ui: UI, arguments: str = "") -> None:
    ui.extension("teams", arguments)


async def plan(ui: UI, arguments: str = "") -> None:
    ui.set_mode("plan")
    ui.println("已进入规划模式。接下来只会检查和规划，不会修改文件或执行命令；输入 /do 才开始实施。")


async def execute(ui: UI, arguments: str = "") -> None:
    if ui.mode() != "plan":
        ui.error("当前不在规划模式。先输入 /plan，再描述任务。")
        return
    if not ui.model_name():
        ui.error("模型尚未就绪，请稍后重试 /do。")
        return
    ui.set_mode("default")
    ui.inject_and_send("/do", EXECUTE_DIRECTIVE)


def action(method: str):
    async def handler(ui: UI, arguments: str = "") -> None:
        getattr(ui, method)()
    return handler


async def resume(ui: UI, arguments: str = "") -> None:
    if arguments:
        ui.extension("resume", arguments)
    else:
        ui.open_resume_menu()


def register_builtins(reg: Registry) -> None:
    async def help_command(ui: UI, arguments: str = "") -> None:
        ui.println(reg.help_text())

    for cmd in (
        Command("exit", "退出 CodePulse", Kind.UI, action("quit")),
        Command("plan", "进入规划模式", Kind.UI, plan),
        Command("do", "执行已确认的计划", Kind.PROMPT, execute),
        Command("compact", "压缩对话上下文", Kind.UI, action("force_compact")),
        Command("resume", "恢复历史会话 [id]", Kind.UI, resume, ("r", "history", "sessions"), accepts_arguments=True),
        Command("clear", "开始新会话", Kind.UI, action("clear_and_new_session")),
        Command("help", "查看可用命令", Kind.LOCAL, help_command, ("?",)),
        Command("status", "查看当前会话与系统状态", Kind.LOCAL, status),
        Command("memory", "管理记忆，使用 review、trust、revoke 查看、确认或撤销项目上下文", Kind.LOCAL, memory, accepts_arguments=True, argument_kind=Kind.UI),
        Command("permission", "查看或切换权限模式", Kind.LOCAL, permission, accepts_arguments=True, argument_kind=Kind.UI),
        Command("session", "查看会话标识与路径", Kind.LOCAL, session),
        Command("schedules", "查看与管理定时任务", Kind.LOCAL, handle_schedules, accepts_arguments=True, argument_kind=Kind.UI),
        Command('continue', '查看或续做中断任务', Kind.LOCAL, handle_continue,
                accepts_arguments=True, argument_kind=Kind.PROMPT),
        # /review 不是内置命令：由内置 review Skill（fork 模式）接管。
        # `allow <名称>` 确认项目级 Skill（skills/trust.py 的信任门）。
        Command("skill", "列出或确认 Skill", Kind.LOCAL, handle_skill, accepts_arguments=True),
        # Hook 规则列表，按事件分组显示，末尾标加载来源；`allow <名称>` 确认
        # 项目级 shell / http 动作（hook/trust.py 的信任门）。
        Command("hooks", "列出或确认生命周期 Hook", Kind.LOCAL, handle_hooks, accepts_arguments=True),
        # 子 Agent 角色与后台任务。
        Command("agents", "列出或确认子 Agent 角色", Kind.LOCAL, handle_agents, accepts_arguments=True),
        Command("teams", "打开团队窗口（Ctrl+T）", Kind.UI, teams, aliases=("team",)),
        Command("tasks", "列出后台任务", Kind.LOCAL, handle_tasks),
        Command("task", "查看或取消后台任务", Kind.LOCAL, handle_task, accepts_arguments=True),
        # Git Worktree 隔离副本的手动管理。
        Command("worktree", "管理 Git 隔离副本", Kind.LOCAL, handle_worktree, accepts_arguments=True),
    ):
        reg.register(cmd)
