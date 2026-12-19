"""四个后台任务工具：TaskList / TaskGet / TaskStop / SendMessage。

主 Agent 想知道某个后台任务跑得怎么样，不需要用户去学 slash 命令——它自己调这
几个工具查，再用自然语言告诉用户。这是有意做的一个设计选择：与其给用户造
一堆命令，不如让自然语言加 Agent 自己的工具调用去覆盖。

四个工具都标 `is_system`（默认豁免子 Agent 的白名单），但后台子 Agent 会通过
`tool.filter.background_denied_tools` 显式剔除它们——后台任务不该再管别的后台任务。
"""

from __future__ import annotations

import json
from typing import Any

from ..background import current_scope
from ..tool.base import BaseTool, Result
from .manager import Manager, Status, TaskBusy, TaskNotFound, task_detail, task_row


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=False)


class _TaskTool(BaseTool):
    """任务管理工具的公共部分：不碰文件系统，只操作 Manager。"""

    is_system = True
    requires_permission = True

    def __init__(self, manager: Manager) -> None:  # noqa: D107 - 无需 cwd/sandbox
        self.manager = manager


class TaskListTool(_TaskTool):
    name = "TaskList"
    description = "列出当前会话的后台子 Agent 任务（id、name、状态、工具调用次数、最近活动）。"
    parameters: dict[str, Any] = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
    read_only = True

    async def _execute(self, args: dict[str, Any]) -> Result:
        session_id = current_scope()[1]
        tasks = self.manager.list()
        if session_id:
            tasks = [task for task in tasks if task.session_id == session_id]
        rows = [task_row(task) for task in tasks]
        return Result(_dump(rows))


class TaskGetTool(_TaskTool):
    name = "TaskGet"
    description = "查看某个后台子 Agent 任务的完整状态，包含结果文本、错误和 token 用量。"
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {"task_id": {"type": "string", "description": "TaskList 返回的任务 id"}},
        "required": ["task_id"],
        "additionalProperties": False,
    }
    read_only = True

    async def _execute(self, args: dict[str, Any]) -> Result:
        session_id = current_scope()[1]
        task = self.manager.get(args["task_id"])
        if task is None or (session_id and task.session_id and task.session_id != session_id):
            return Result(f"找不到任务：{args['task_id']}", True, "task_not_found")
        return Result(_dump(task_detail(task)))


class TaskStopTool(_TaskTool):
    name = "TaskStop"
    description = "取消一个还在跑的后台子 Agent 任务。"
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {"task_id": {"type": "string", "description": "要取消的任务 id"}},
        "required": ["task_id"],
        "additionalProperties": False,
    }
    read_only = False

    async def _execute(self, args: dict[str, Any]) -> Result:
        session_id = current_scope()[1]
        task_id = args["task_id"]
        task = self.manager.get(task_id)
        if task is None or (session_id and task.session_id and task.session_id != session_id):
            return Result(f"找不到任务：{task_id}", True, "task_not_found")
        if not await self.manager.stop(task_id):
            return Result(f"任务 {task_id} 当前是 {task.status}，无需取消", True, "task_not_running")
        return Result(_dump({"task_id": task_id, "status": "cancellation_requested"}))


class SendMessageTool(_TaskTool):
    name = "SendMessage"
    description = "给一个已完成但仍存活的后台子 Agent 续派任务，它会带着原有上下文继续跑。"
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "启动该任务时给的 name"},
            "message": {"type": "string", "description": "追加给这个子 Agent 的新指令"},
        },
        "required": ["name", "message"],
        "additionalProperties": False,
    }
    read_only = False

    async def _execute(self, args: dict[str, Any]) -> Result:
        session_id = current_scope()[1]
        if session_id:
            target_id = self.manager._by_name.get(args["name"]) if hasattr(self.manager, "_by_name") else None
            target = self.manager.get(target_id) if target_id else None
            if target is not None and target.session_id and target.session_id != session_id:
                return Result(f"找不到任务：{args['name']}", True, "task_not_found")
        try:
            task_id = await self.manager.send_message(args["name"], args["message"])
        except TaskNotFound as exc:
            return Result(str(exc), True, "task_not_found")
        except TaskBusy as exc:
            return Result(str(exc), True, "task_busy")
        except ValueError as exc:
            return Result(str(exc), True, "invalid_arguments")
        return Result(_dump({"task_id": task_id, "status": "resumed", "task_status": str(Status.RUNNING)}))


__all__ = ["SendMessageTool", "TaskGetTool", "TaskListTool", "TaskStopTool"]
