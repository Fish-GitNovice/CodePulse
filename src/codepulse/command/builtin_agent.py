"""`/agents`、`/tasks`、`/task` 三个命令。

主 Agent 自己有 TaskList / TaskGet / TaskStop / SendMessage 四个工具，日常查询
交给自然语言就够了；这几个命令是给用户直接看一眼用的——尤其是「现在有哪些
后台任务在跑」这种不想为它发一轮对话的场景。
"""
from __future__ import annotations

from .ui import TaskSummary, UI

NAME_WIDTH = 18
MODEL_WIDTH = 8
STATUS_WIDTH = 10


async def handle_agents(ui: UI, arguments: str = "") -> None:
    agents = ui.list_agents()
    if not agents:
        ui.println("No subagents loaded.")
        return
    ui.println(f"Available subagents ({len(agents)}):")
    for agent in agents:
        line = f"  {agent.name:<{NAME_WIDTH}} [{agent.source:<7}] {agent.model:<{MODEL_WIDTH}} {agent.description}"
        ui.println(line.rstrip())
        if agent.disallowed:
            ui.println(f"  {'':<{NAME_WIDTH}} 不可用工具：{', '.join(agent.disallowed)}")
    ui.println("用 Agent 工具指定 subagent_type 调用；留空则 Fork 当前上下文。")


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
