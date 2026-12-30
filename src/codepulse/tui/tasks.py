"""后台任务与界面之间的桥。

子 Agent 在后台跑完，结果不能直接塞进对话——用户可能正在打字、主 Agent 可能
正在流式输出。做法是把它包成一条 `<task-notification>` 放进 reminder 队列：
主 Agent 下一次装配请求时自然读到（reminder 机制），用户视窗不受打扰。想知道进度就直接问主 Agent，它会用 TaskList / TaskGet 去查。
"""

from __future__ import annotations

from ..task import BackgroundTask, Status


def build_task_notification(task: BackgroundTask) -> str:
    """后台任务终态通知；失败要带上错误描述。"""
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


async def consume_task_done(app) -> None:
    """把完成的后台任务转成 reminder；由 app 在 on_mount 里起一个常驻协程。"""
    manager = getattr(app, "task_mgr", None)
    if manager is None:
        return
    queue = manager.subscribe_done()
    while True:
        task_id = await queue.get()
        task = manager.get(task_id)
        if task is None:
            continue
        if task.name.startswith("team:"):
            continue  # team mailbox delivers this result and wakes the lead
        notification = build_task_notification(task)
        sid = getattr(task, "session_id", "")
        if sid and sid != getattr(app.context_runtime, "session_id", ""):
            app._task_inbox.setdefault(sid, []).append(notification)
            continue
        app.context_runtime.append_reminders([notification])


__all__ = ["build_task_notification", "consume_task_done"]
