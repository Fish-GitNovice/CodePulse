"""`/agents`、`/tasks`、`/task` 三个命令。

主 Agent 自己有 TaskList / TaskGet / TaskStop / SendMessage 四个工具，日常查询
交给自然语言就够了；这几个命令是给用户直接看一眼用的——尤其是「现在有哪些
后台任务在跑」这种不想为它发一轮对话的场景。

`/agents allow <名称>` 是项目级角色定义的信任门入口（见 `subagent/trust.py`）：
`.codepulse/agents/*.md` 随仓库分发、正文就是子 Agent 的 system prompt，
确认前不进目录，只在这里列出来等用户点名。
"""
from __future__ import annotations

from .ui import TaskSummary, UI

NAME_WIDTH = 18
MODEL_WIDTH = 8
STATUS_WIDTH = 10


def _catalog(ui: UI):
    """取 subagent Catalog；宿主没实现这个可选方法时返回 None。"""
    getter = getattr(ui, "agent_catalog", None)
    return getter() if callable(getter) else None


async def handle_agents(ui: UI, arguments: str = "") -> None:
    arguments = (arguments or "").strip()
    if arguments:
        if not arguments.startswith("allow"):
            ui.error("用法：/agents [allow <名称>]")
            return
        name = arguments[len("allow"):].strip()
        catalog = _catalog(ui)
        if catalog is None:
            ui.error("当前界面不支持确认项目级 Agent 定义。")
            return
        from ..subagent.catalog import confirm_pending

        confirmed = confirm_pending(catalog, name)
        if confirmed is None:
            ui.error(f"没有待确认的 Agent「{name}」。")
            return
        ui.println(f"已确认 Agent「{confirmed.name}」（{confirmed.file_path}）。"
                   "正文与工具配置的任何改动都会再次要求确认。")
        return

    agents = ui.list_agents()
    pending = list(getattr(_catalog(ui), "pending", []) or [])
    if not agents and not pending:
        ui.println("No subagents loaded.")
        return
    if agents:
        ui.println(f"Available subagents ({len(agents)}):")
        for agent in agents:
            line = f"  {agent.name:<{NAME_WIDTH}} [{agent.source:<7}] {agent.model:<{MODEL_WIDTH}} {agent.description}"
            ui.println(line.rstrip())
            if agent.disallowed:
                ui.println(f"  {'':<{NAME_WIDTH}} 不可用工具：{', '.join(agent.disallowed)}")
        ui.println("用 Agent 工具指定 subagent_type 调用；留空则 Fork 当前上下文。")
    if pending:
        from ..secret_guard import redact
        from ..terminal_text import strip_terminal_escapes

        ui.println(f"\n未确认（来自 .codepulse/agents，已停用）：{len(pending)} 个")
        for definition in pending:
            safe_name = strip_terminal_escapes(redact(definition.name)[0])
            safe_desc = strip_terminal_escapes(redact(definition.description)[0])
            ui.println(f"  {safe_name:<{NAME_WIDTH}} {safe_desc}")
            rules = []
            if definition.permission_mode != "default":
                rules.append(f"permissionMode={strip_terminal_escapes(str(definition.permission_mode))}")
            if definition.tools:
                rules.append(f"tools={strip_terminal_escapes(','.join(definition.tools))}")
            ui.println(f"  {'':<{NAME_WIDTH}} 将注入的 system prompt：{len(definition.system_prompt)} 字符"
                       + (f"；{'；'.join(rules)}" if rules else ""))
        ui.println("确认执行：/agents allow <名称>")


async def handle_tasks(ui: UI, arguments: str = "") -> None:
    tasks = ui.task_summaries()
    if not tasks:
        ui.println("No background tasks.")
        return
    ui.println(f"Background tasks ({len(tasks)}):")
    for task in tasks:
        name = task.name or "-"
        activity = task.last_activity or "-"
        ui.println(f"  {task.id}  {task.status:<{STATUS_WIDTH}} {name:<12} tools={task.tool_count:<3} last={activity:<10} {task.duration:.1f}s")
    ui.println("用 /task info <id> 看结果，/task cancel <id> 取消。")


async def handle_task(ui: UI, arguments: str = "") -> None:
    parts = arguments.split(maxsplit=1)
    if not parts:
        ui.error("用法：/task info <id> | /task cancel <id>")
        return
    verb = parts[0].strip().lower()
    task_id = parts[1].strip() if len(parts) > 1 else ""
    if not task_id:
        ui.error("用法：/task info <id> | /task cancel <id>")
        return
    task = next((item for item in ui.task_summaries() if item.id == task_id), None)
    if task is None:
        ui.error(f"找不到任务：{task_id}")
        return
    if verb == "info":
        _print_detail(ui, task)
    elif verb == "cancel":
        if await ui.cancel_task(task_id):
            ui.println(f"已请求取消 {task_id}。")
        else:
            ui.error(f"任务 {task_id} 当前是 {task.status}，无法取消。")
    else:
        ui.error("用法：/task info <id> | /task cancel <id>")


def _print_detail(ui: UI, task: TaskSummary) -> None:
    fields = [
        ("Task", task.id),
        ("Name", task.name or "-"),
        ("Status", task.status),
        ("Task", task.task or "-"),
        ("Tools", str(task.tool_count)),
        ("Last", task.last_activity or "-"),
        ("Elapsed", f"{task.duration:.1f}s"),
    ]
    ui.println("\n".join(f"{key:<8}: {value}" for key, value in fields))
    if task.error:
        ui.println(f"Error   : {task.error}")
    if task.result:
        ui.println(f"Result  : {task.result}")


__all__ = ["handle_agents", "handle_task", "handle_tasks"]
