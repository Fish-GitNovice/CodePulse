"""后台任务生命周期管理。

一个后台任务就是「一个子 Agent 在独立上下文里跑到底」，Manager 负责它的状态、
结果、用量和完成通知。三条进入后台的路径最终都落到同一套生命周期上：

* 显式 ``run_in_background: true`` → ``launch``
* 前台跑超时（120 秒）→ ``adopt_running`` 接管那个还在跑的 Task，不重跑
* Fork 路径强制后台 → ``launch``

子 Agent 崩了不能带崩主程序：跑动协程的异常统一转成
``status=failed`` + 错误信息，再由 ``<task-notification>`` 回灌给主 Agent。
"""

from __future__ import annotations

import asyncio
import secrets
import sys
import time
from pathlib import Path
import json
from dataclasses import asdict, dataclass, field
from enum import IntEnum
from typing import TYPE_CHECKING, Any

from ..agent_events import ToolPhase
from ..conversation import Conversation
from ..memory.manager import atomic_write
from ..sessions import _message_from_dict, _message_to_dict

if TYPE_CHECKING:  # pragma: no cover
    # Agent 只作类型标注（本模块开了 from __future__ import annotations，注解懒求值）；
    # 不在此加载整个 agent 包，避免为了一个类型把 compact/llm/tool 全拉进来。
    from ..agent import Agent, Event

EVENT_QUEUE_SIZE = 64


class Status(IntEnum):
    RUNNING = 0
    COMPLETED = 1
    FAILED = 2
    CANCELLED = 3
    QUEUED = 4
    INTERRUPTED = 5

    def __str__(self) -> str:
        return ("running", "completed", "failed", "cancelled", "queued", "interrupted")[int(self)]


class TaskNotFound(LookupError):
    """按 id 或 name 找不到任务。"""


class TaskBusy(RuntimeError):
    """任务还在跑，不能接受新消息。"""


@dataclass
class Usage:
    input: int = 0
    output: int = 0
    cache_write: int = 0
    cache_read: int = 0

    def add(self, other: "Usage") -> None:
        self.input += other.input
        self.output += other.output
        self.cache_write += other.cache_write
        self.cache_read += other.cache_read


@dataclass
class PartialState:
    """前台跑动期间可能已经聚合到的中间状态。

    当前实现靠「前台与后台共用同一个事件队列」交接进度，所以 adopt 时不需要
    传递它；保留这个结构是为了给将来换成交接快照留位置。
    """

    tool_count: int = 0
    last_activity: str = ""
    usage: Usage = field(default_factory=Usage)


@dataclass
class BackgroundTask:
    """一个后台子 Agent 的完整状态快照。"""

    id: str
    name: str
    sub_agent: Agent
    conv: Conversation
    task: str
    status: Status = Status.RUNNING
    result: str = ""
    err: BaseException | None = None
    start_time: float = field(default_factory=time.monotonic)
    end_time: float = 0.0
    events: asyncio.Queue | None = None
    work: asyncio.Task | None = None       # run_to_completion 的 Task（stop 取消它）
    handle: asyncio.Task | None = None     # 观测协程：写终态 + 发完成通知
    usage: Usage = field(default_factory=Usage)
    tool_count: int = 0
    last_activity: str = ""
    finalized: bool = False

    @property
    def terminated(self) -> bool:
        return self.status not in (Status.RUNNING, Status.QUEUED)

    def duration(self) -> float:
        end = self.end_time or time.monotonic()
        return max(0.0, end - self.start_time)


class Manager:
    """后台任务管理器；单事件循环内使用，协程安全。"""

    def __init__(self, *, max_running=4, max_pending=64, max_retained=100,
                 task_timeout=1800, storage_dir=None) -> None:
        self._lock = asyncio.Lock()
        self._tasks: dict[str, BackgroundTask] = {}
        self._by_name: dict[str, str] = {}
        # 完成通知队列不设上限：有界队列在积压时 put_nowait 丢帧，主 Agent 会
        # 永远错过"任务已完成"这件事。消费循环只取 id、开销极低，无界安全。
        self._done: asyncio.Queue[str] = asyncio.Queue()
        self._slots = asyncio.Semaphore(max(1, max_running))
        self.max_pending = max(1, max_pending)
        self.max_retained = max(1, max_retained)
        self.task_timeout = task_timeout
        self.storage_dir = Path(storage_dir) if storage_dir is not None else None
        self._restore()

    # ── 查询 ──────────────────────────────────────────────────

    def get(self, task_id: str) -> BackgroundTask | None:
        return self._tasks.get(task_id)

    def by_name(self, name: str) -> BackgroundTask | None:
        task_id = self._by_name.get(name)
        return self._tasks.get(task_id) if task_id else None

    def list(self) -> list[BackgroundTask]:
        return sorted(self._tasks.values(), key=lambda item: item.start_time)

    def subscribe_done(self) -> asyncio.Queue[str]:
        """完成通知队列：任务进终态时推入 task id。"""
        return self._done

    # ── 启动 ──────────────────────────────────────────────────

    async def launch(self, agent: Agent, conv: Conversation, name: str, task_text: str, *, run_task: str | None = None) -> str:
        """起一个后台子 Agent，立刻返回 task id。

        `task_text` 是任务元信息（列表里显示用）；`run_task` 是真正注入对话的任务，
        默认与元信息相同。Fork 路径的任务已经在子对话里装好了，所以传空串。
        """
        events: asyncio.Queue = asyncio.Queue(maxsize=EVENT_QUEUE_SIZE)
        bt = BackgroundTask(
            id=self._next_id(), name=name, sub_agent=agent, conv=conv, task=task_text, events=events,
        )
        bt.status = Status.QUEUED
        await self._register(bt)
        bt.work = asyncio.create_task(self._run(bt, task_text if run_task is None else run_task))
        self._watch(bt)
        return bt.id

    async def adopt_running(
        self,
        agent: Agent,
        conv: Conversation,
        name: str,
        events: asyncio.Queue,
        work: asyncio.Task,
        partial: PartialState | None = None,
    ) -> str:
        """接管一个已经在前台跑动的子 Agent（超时切换），不重跑、不丢进度。

        前台与后台共用同一个事件队列：前台阶段没有消费者，事件都攒在队列里，
        接管后由聚合协程一次收走，所以进度不会因为切换而丢失。
        """
        bt = BackgroundTask(
            id=self._next_id(), name=name, sub_agent=agent, conv=conv, task="", events=events, work=work,
        )
        if partial is not None:
            bt.tool_count = partial.tool_count
            bt.last_activity = partial.last_activity
            bt.usage = Usage(partial.usage.input, partial.usage.output, partial.usage.cache_write, partial.usage.cache_read)
        try:
            await self._register(bt)
        except BaseException:
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            raise
        self._watch(bt)
        return bt.id

    async def send_message(self, name: str, message: str) -> str:
        """给一个已完成但仍存活的后台 Agent 续派任务（复用同一个 task id）。"""
        bt = self.by_name(name)
        if bt is None:
            raise TaskNotFound(f"没有名为 {name} 的后台任务")
        if bt.status is not Status.COMPLETED:
            raise TaskBusy(f"任务 {bt.id} 当前是 {bt.status}，无法接收新消息")
        if bt.sub_agent is None:
            raise TaskBusy("该任务来自上次运行；请依据保存的结果新建任务，不自动重放外部操作。")
        if not message.strip():
            raise ValueError("message 不能为空")
        if sum(not task.terminated for task in self._tasks.values()) >= self.max_pending:
            raise TaskBusy("后台任务队列已满，请等待或停止部分任务")
        bt.conv.add_user(message)
        bt.status = Status.QUEUED
        bt.end_time = 0.0
        bt.events = asyncio.Queue(maxsize=EVENT_QUEUE_SIZE)
        bt.work = asyncio.create_task(self._run(bt, ""))
        self._watch(bt)
        return bt.id

    # ── 控制 ──────────────────────────────────────────────────

    async def stop(self, task_id: str) -> bool:
        bt = self._tasks.get(task_id)
        if bt is None or bt.terminated or bt.work is None:
            return False
        bt.work.cancel()
        return True

    async def wait_all(self) -> None:
        """等所有观测协程收尾；测试与退出前用它保证状态与通知都写完。"""
        while True:
            handles = [bt.handle for bt in self._tasks.values() if bt.handle is not None and not bt.handle.done()]
            if not handles:
                return
            await asyncio.gather(*handles, return_exceptions=True)

    def cancel_all(self) -> None:
        """退出时取消所有还在跑的任务。"""
        for bt in self._tasks.values():
            if not bt.terminated and bt.work is not None:
                bt.work.cancel()

    # ── 内部 ──────────────────────────────────────────────────

    def _next_id(self) -> str:
        return f"task_{secrets.token_hex(4)}"

    async def _register(self, bt: BackgroundTask) -> None:
        async with self._lock:
            if sum(not task.terminated for task in self._tasks.values()) >= self.max_pending:
                raise TaskBusy("后台任务队列已满，请等待或停止部分任务")
            self._tasks[bt.id] = bt
            if bt.name:
                # 同名后启动的覆盖前面的弱引用。
                self._by_name[bt.name] = bt.id
            self._prune()
        try:
            await self._persist(bt)
        except BaseException:
            async with self._lock:
                self._tasks.pop(bt.id, None)
                if self._by_name.get(bt.name) == bt.id:
                    self._by_name.pop(bt.name, None)
            raise

    async def _run(self, bt, task):
        async with self._slots:
            bt.status = Status.RUNNING
            await self._persist(bt)
            work = bt.sub_agent.run_to_completion(bt.conv, task, bt.events)
            return await asyncio.wait_for(work, self.task_timeout) if self.task_timeout else await work

    async def run_inline(self, agent, conv, task, events):
        """Foreground children share the same execution budget as background ones."""
        async with self._slots:
            work = agent.run_to_completion(conv, task, events)
            return await asyncio.wait_for(work, self.task_timeout) if self.task_timeout else await work

    def _prune(self):
        old = sorted((t for t in self._tasks.values() if t.terminated and t.finalized), key=lambda t: t.end_time)
        while len(self._tasks) > self.max_retained and old:
            task = old.pop(0)
            self._tasks.pop(task.id, None)
            if self._by_name.get(task.name) == task.id:
                self._by_name.pop(task.name, None)
            if self.storage_dir is not None:
                (self.storage_dir / (task.id + ".json")).unlink(missing_ok=True)

    async def _persist(self, bt):
        if self.storage_dir is None:
            return
        value = {"version": 1, "id": bt.id, "name": bt.name, "task": bt.task,
                 "status": str(bt.status), "result": bt.result,
                 "error": str(bt.err) if bt.err is not None else "",
                 "duration": bt.duration(), "usage": asdict(bt.usage),
                 "tool_count": bt.tool_count, "last_activity": bt.last_activity,
                 "messages": [_message_to_dict(m) for m in bt.conv.messages()]}
        await asyncio.to_thread(atomic_write, self.storage_dir / (bt.id + ".json"),
                                json.dumps(value, ensure_ascii=False))

    def _restore(self):
        if self.storage_dir is None or not self.storage_dir.exists():
            return
        candidates: list[tuple[float, Path]] = []
        for path in self.storage_dir.glob("task_*.json"):
            try:
                candidates.append((path.stat().st_mtime, path))
            except OSError:
                continue
        for _, path in sorted(candidates, key=lambda item: item[0])[-self.max_retained:]:
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
                if value["id"] != path.stem or not path.stem.startswith("task_"):
                    continue
                status = next(s for s in Status if str(s) == value["status"])
                if status in (Status.RUNNING, Status.QUEUED):
                    status = Status.INTERRUPTED
                end = time.monotonic()
                bt = BackgroundTask(path.stem, value["name"], None,
                                    Conversation.from_messages([_message_from_dict(m) for m in value.get("messages", [])]),
                                    value["task"], status=status, result=value.get("result", ""),
                                    start_time=end-max(0, value.get("duration", 0)), end_time=end,
                                    usage=Usage(**value.get("usage", {})), tool_count=value.get("tool_count", 0),
                                    last_activity=value.get("last_activity", ""), finalized=True)
                if value.get("error"):
                    bt.err = RuntimeError(value["error"])
                self._tasks[bt.id] = bt
                if bt.name:
                    self._by_name[bt.name] = bt.id
            except (OSError, ValueError, KeyError, TypeError, StopIteration):
                continue

    def _watch(self, bt: BackgroundTask) -> None:
        bt.handle = asyncio.create_task(self._observe(bt))

    async def _observe(self, bt: BackgroundTask) -> None:
        """等跑动结束 → 写终态 → 收干净事件 → 发完成通知。"""
        aggregator = asyncio.create_task(self._aggregate(bt))
        try:
            bt.result = await bt.work
            bt.status = Status.COMPLETED
        except asyncio.CancelledError:
            # 两种来源都算取消：stop() 取消了跑动，或退出时取消了观测协程。
            # 这里不再向上抛，保证终态与完成通知一定被写下。
            bt.status = Status.CANCELLED
        except BaseException as exc:  # noqa: BLE001 - 子 Agent 的任何异常都不能带崩主程序
            bt.status = Status.FAILED
            bt.err = exc
        finally:
            bt.end_time = time.monotonic()
            if bt.events is not None:
                try:
                    await bt.events.put(None)  # Drain accounting before publishing.
                except asyncio.CancelledError:
                    aggregator.cancel()
            await asyncio.gather(aggregator, return_exceptions=True)
            try:
                async with self._lock:
                    await self._persist(bt)
                    bt.finalized = True
                    self._prune()
            except OSError as exc:
                print(f"[task] 无法保存后台任务状态：{exc}", file=sys.stderr)
            self._publish(bt.id)

    async def _aggregate(self, bt: BackgroundTask) -> None:
        if bt.events is None:
            return
        while True:
            event: "Event | None" = await bt.events.get()
            if event is None:
                pending = getattr(bt.events, "codepulse_overflow", {})
                bt.tool_count += pending.pop("tool_count", 0)
                pending.pop("last_activity", None)
                bt.last_activity = getattr(bt.events, "codepulse_last_activity", bt.last_activity)
                for name, value in pending.items():
                    setattr(bt.usage, name, getattr(bt.usage, name) + value)
                bt.events.codepulse_overflow = {}
                return
            if event.tool is not None and event.tool.phase is ToolPhase.END:
                bt.tool_count += 1
                bt.last_activity = event.tool.name
            bt.usage.input += event.input_tokens
            bt.usage.output += event.output_tokens
            bt.usage.cache_read += event.cache_read
            bt.usage.cache_write += event.cache_write

    def _publish(self, task_id: str) -> None:
        # 无界队列 put_nowait 不会失败；保留直调形式便于将来改回有界时统一收口。
        self._done.put_nowait(task_id)


def task_row(bt: BackgroundTask) -> dict[str, Any]:
    """列表视图：id / name / status / 进度，够看「现在有什么在跑」。"""
    return {
        "id": bt.id,
        "name": bt.name,
        "status": str(bt.status),
        "task": bt.task,
        "tool_count": bt.tool_count,
        "last_activity": bt.last_activity,
        "duration": round(bt.duration(), 1),
    }


def task_detail(bt: BackgroundTask) -> dict[str, Any]:
    """详情视图：在列表字段基础上补 result / err / 用量。"""
    detail = task_row(bt)
    detail.update(
        {
            "result": bt.result,
            "error": f"{type(bt.err).__name__}: {bt.err}" if bt.err is not None else "",
            "input_tokens": bt.usage.input,
            "output_tokens": bt.usage.output,
            "cache_read": bt.usage.cache_read,
            "cache_write": bt.usage.cache_write,
        }
    )
    return detail


__all__ = [
    "BackgroundTask",
    "EVENT_QUEUE_SIZE",
    "Manager",
    "PartialState",
    "Status",
    "TaskBusy",
    "TaskNotFound",
    "Usage",
    "task_detail",
    "task_row",
]
