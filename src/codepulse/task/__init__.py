"""后台子 Agent 的任务管理。

* `Manager` —— 后台任务生命周期：启动、接管、停止、续派、完成通知
* 四个内置工具 —— TaskList / TaskGet / TaskStop / SendMessage

任务只活在当前进程内存里：主程序退出即全部丢失（不做跨会话持久化）。
"""

from .manager import (
    BackgroundTask,
    Manager,
    PartialState,
    Status,
    SubagentSnapshot,
    TaskBusy,
    TaskNotFound,
    Usage,
    task_detail,
    task_row,
)
from .tools import SendMessageTool, TaskGetTool, TaskListTool, TaskStopTool

__all__ = [
    "BackgroundTask",
    "Manager",
    "PartialState",
    "SendMessageTool",
    "Status",
    "SubagentSnapshot",
    "TaskBusy",
    "TaskGetTool",
    "TaskListTool",
    "TaskNotFound",
    "TaskStopTool",
    "Usage",
    "task_detail",
    "task_row",
]
