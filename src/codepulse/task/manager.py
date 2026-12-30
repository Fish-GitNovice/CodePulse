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
import logging
import secrets
import sys
import threading
import time
import traceback
from pathlib import Path
import json
from dataclasses import asdict, dataclass, field, replace
from enum import IntEnum
from typing import TYPE_CHECKING, Any, Callable

from ..agent_events import ToolPhase
from ..background import current_scope
from ..conversation import Conversation
from ..mutations import atomic_write
from ..secret_guard import redact, redact_json_value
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


@dataclass(frozen=True)
class SubagentSnapshot:
    """跨线程只读快照：供桌面端概览面板与详情页安全读取，不接触活体 Agent/Conversation。"""

    id: str
    name: str
    subagent_type: str
    description: str
    task: str
    status: str
    model_name: str
    context_used: int
    context_window: int
    input_tokens: int
    output_tokens: int
    cache_read: int
    cache_write: int
    tool_count: int
    last_activity: str
    start_time: float
    end_time: float
    session_id: str
    is_inline: bool
    result: str
    error: str
    cancellable: bool
    note: str = ""

    @property
    def running(self) -> bool:
        return self.status in ("running", "queued")

    @property
    def context_pct(self) -> float | None:
        if self.context_window <= 0:
            return None
        if self.context_used <= 0:
            return 0.0
        return min(100.0, max(0.0, (self.context_used / self.context_window) * 100.0))

    @property
    def display_title(self) -> str:
        for candidate in (self.description, self.name, self.subagent_type, self.task):
            text = " ".join((candidate or "").split())
            if text:
                return text
        return "子智能体"

    def duration(self, now: float | None = None) -> float:
        end = self.end_time or (time.monotonic() if now is None else now)
        return max(0.0, end - self.start_time)


def _extract_agent_meta(agent: Any) -> tuple[str, int]:
    provider = getattr(agent, "provider", None)
    if provider is None:
        return "", 0
    model = str(getattr(provider, "model", "") or "")
    try:
        window = int(getattr(provider, "context_window", 0) or 0)
    except (TypeError, ValueError):
        window = 0
    return model, max(0, window)


def _snapshot_of(bt: "BackgroundTask") -> SubagentSnapshot:
    return SubagentSnapshot(
        id=bt.id,
        name=bt.name,
        subagent_type=bt.subagent_type,
        description=bt.description,
        task=bt.task,
        status=str(bt.status),
        model_name=bt.model_name,
        context_used=bt.context_used,
        context_window=bt.context_window,
        input_tokens=bt.usage.input,
        output_tokens=bt.usage.output,
        cache_read=bt.usage.cache_read,
        cache_write=bt.usage.cache_write,
        tool_count=bt.tool_count,
        last_activity=bt.last_activity,
        start_time=bt.start_time,
        end_time=bt.end_time,
        session_id=bt.session_id,
        is_inline=bt.is_inline,
        result=bt.result,
        error=f"{type(bt.err).__name__}: {bt.err}" if bt.err is not None else "",
        cancellable=bool(not bt.terminated and bt.work is not None),
        note=bt.note,
    )


@dataclass
class BackgroundTask:
    """一个后台子 Agent 的完整状态快照。"""

    id: str
    name: str
    sub_agent: Agent | None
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
    subagent_type: str = ""
    description: str = ""
    model_name: str = ""
    context_window: int = 0
    context_used: int = 0
    session_id: str = ""
    is_inline: bool = False
    cancel_requested: bool = False
    note: str = ""
    previous_runs: list[dict] = field(default_factory=list, repr=False)
    _inline_aggregator: asyncio.Task | None = field(default=None, repr=False)
    _inline_slot_held: bool = field(default=False, repr=False)
    _provider_closed: bool = field(default=False, repr=False)
    _registering: bool = field(default=False, repr=False)

    @property
    def terminated(self) -> bool:
        return self.status not in (Status.RUNNING, Status.QUEUED)

    def duration(self) -> float:
        end = self.end_time or time.monotonic()
        return max(0.0, end - self.start_time)


class Manager:
    """后台任务管理器；单事件循环内使用，协程安全；快照与订阅接口跨线程安全。"""

    def __init__(self, *, max_running=4, max_pending=64, max_retained=100,
                 task_timeout=1800, storage_dir=None) -> None:
        self._lock = asyncio.Lock()
        self._tasks: dict[str, BackgroundTask] = {}
        self._inline_tasks: dict[str, BackgroundTask] = {}
        self._snapshot_lock = threading.RLock()
        self._snapshots: dict[str, SubagentSnapshot] = {}
        self._change_listeners: list[Callable[[], None]] = []
        self._max_inline_retained = 24
        # 完成通知队列不设上限：有界队列在积压时 put_nowait 丢帧，主 Agent 会
        # 永远错过"任务已完成"这件事。消费循环只取 id、开销极低，无界安全。
        self._done: asyncio.Queue[str] = asyncio.Queue()
        # A task keeps its execution permit even when its UI switches to background.
        self._execution_slots = asyncio.Semaphore(max(1, max_running))
        self._bg_slots = asyncio.Semaphore(max(1, max_running - 1))
        self._inline_slots = asyncio.Semaphore(2)
        self.max_pending = max(1, max_pending)
        self.max_retained = max(1, max_retained)
        self.task_timeout = task_timeout
        self.storage_dir = Path(storage_dir) if storage_dir is not None else None
        self._restore()

    # ── 跨线程快照与变更订阅 ──────────────────────────────────

    def subscribe_change(self, callback: Callable[[], None]) -> Callable[[], None]:
        """注册快照变更通知回调（跨线程安全，返回退订函数）。"""
        with self._snapshot_lock:
            if callback not in self._change_listeners:
                self._change_listeners.append(callback)

        def unsubscribe() -> None:
            with self._snapshot_lock:
                if callback in self._change_listeners:
                    self._change_listeners.remove(callback)

        return unsubscribe

    def snapshots(
        self,
        session_id: str | None = None,
        *,
        include_unscoped: bool = False,
    ) -> tuple[SubagentSnapshot, ...]:
        """跨线程安全读取全部或指定会话的子智能体只读快照。"""
        with self._snapshot_lock:
            items = list(self._snapshots.values())
        if session_id is not None:
            items = [
                item for item in items
                if item.session_id == session_id or (include_unscoped and not item.session_id)
            ]
        items.sort(key=lambda item: item.start_time)
        return tuple(items)

    def snapshot(self, task_id: str) -> SubagentSnapshot | None:
        with self._snapshot_lock:
            return self._snapshots.get(task_id)

    def _sync_snapshot(self, bt: BackgroundTask, *, notify: bool = True) -> None:
        snap = _snapshot_of(bt)
        with self._snapshot_lock:
            self._snapshots[bt.id] = snap
        if notify:
            self._notify_change()

    def _remove_snapshot(self, task_id: str, *, notify: bool = False) -> None:
        with self._snapshot_lock:
            self._snapshots.pop(task_id, None)
        if notify:
            self._notify_change()

    def _notify_change(self) -> None:
        with self._snapshot_lock:
            listeners = list(self._change_listeners)
        for listener in listeners:
            try:
                listener()
            except Exception:
                logging.getLogger(__name__).debug("task manager change listener failed", exc_info=True)

    # ── 查询 ──────────────────────────────────────────────────

    def get(self, task_id: str) -> BackgroundTask | None:
        return self._tasks.get(task_id)

    def by_name(self, name: str) -> BackgroundTask | None:
        # The retained queue is bounded. Looking up the newest matching task
        # here also restores the previous binding on a failed registration.
        session_id = current_scope()[1]
        return next((task for task in reversed(self._tasks.values())
                     if name and task.name == name and task.session_id == session_id), None)

    def list(self) -> list[BackgroundTask]:
        return sorted(self._tasks.values(), key=lambda item: item.start_time)

    def metrics_snapshot(self) -> dict[str, int]:
        """Return bounded queue/concurrency counts without touching live agent objects."""
        bg_tasks = list(self._tasks.values())
        inline_tasks = list(self._inline_tasks.values())
        return {
            "active_background": sum(task.status is Status.RUNNING for task in bg_tasks),
            "queued_background": sum(task.status is Status.QUEUED for task in bg_tasks),
            "active_inline": sum(not task.terminated for task in inline_tasks),
            "done_queue_depth": self._done.qsize(),
            "max_pending": self.max_pending,
            "retained_tasks": len(bg_tasks),
            "retained_inline": len(inline_tasks),
        }

    def subscribe_done(self) -> asyncio.Queue[str]:
        """完成通知队列：任务进终态时推入 task id。"""
        return self._done

    # ── 启动 ──────────────────────────────────────────────────

    async def launch(
        self,
        agent: Agent,
        conv: Conversation,
        name: str,
        task_text: str,
        *,
        run_task: str | None = None,
        subagent_type: str = "",
        description: str = "",
        model_name: str = "",
        session_id: str = "",
    ) -> str:
        """起一个后台子 Agent，立刻返回 task id。

        `task_text` 是任务元信息（列表里显示用）；`run_task` 是真正注入对话的任务，
        默认与元信息相同。Fork 路径的任务已经在子对话里装好了，所以传空串。
        """
        events: asyncio.Queue = asyncio.Queue(maxsize=EVENT_QUEUE_SIZE)
        resolved_model, ctx_window = _extract_agent_meta(agent)
        bt = BackgroundTask(
            id=self._next_id(),
            name=name,
            sub_agent=agent,
            conv=conv,
            task=task_text,
            events=events,
            subagent_type=subagent_type,
            description=description,
            model_name=model_name or resolved_model,
            context_window=ctx_window,
            session_id=session_id or current_scope()[1],
        )
        bt.status = Status.QUEUED
        await self._register(bt)
        bt.work = asyncio.create_task(self._run(bt, task_text if run_task is None else run_task))
        self._sync_snapshot(bt)
        self._watch(bt)
        return bt.id

    def begin_inline(
        self,
        agent: Agent,
        conv: Conversation,
        name: str,
        task_text: str,
        events: asyncio.Queue,
        *,
        subagent_type: str = "",
        description: str = "",
        model_name: str = "",
        session_id: str = "",
    ) -> BackgroundTask:
        """登记一个正在前台内联运行的子 Agent（不计入后台 max_pending，也不落盘）。"""
        resolved_model, ctx_window = _extract_agent_meta(agent)
        bt = BackgroundTask(
            id=self._next_id(),
            name=name,
            sub_agent=agent,
            conv=conv,
            task=task_text,
            status=Status.QUEUED,
            events=events,
            subagent_type=subagent_type,
            description=description,
            model_name=model_name or resolved_model,
            context_window=ctx_window,
            session_id=session_id or current_scope()[1],
            is_inline=True,
        )
        self._inline_tasks[bt.id] = bt
        bt._inline_aggregator = asyncio.create_task(self._aggregate(bt))
        self._sync_snapshot(bt)
        return bt

    async def finish_inline(
        self,
        task_id: str,
        *,
        status: Status,
        result: str = "",
        err: BaseException | None = None,
        note: str = "",
    ) -> None:
        """结束一个前台内联子 Agent 的观测，保留只读快照供本会话概览回看。"""
        bt = self._inline_tasks.get(task_id)
        if bt is None:
            return
        bt.status = status
        bt.result = result
        bt.err = err
        bt.note = note or bt.note
        bt.end_time = time.monotonic()
        bt.finalized = True
        agg = bt._inline_aggregator
        bt._inline_aggregator = None
        if bt.events is not None and agg is not None:
            try:
                bt.events.put_nowait(None)
            except asyncio.QueueFull:
                agg.cancel()
        if agg is not None:
            await asyncio.gather(agg, return_exceptions=True)
        self._sync_snapshot(bt)
        self._prune_inline()

    def _prune_inline(self) -> None:
        old = sorted(
            (t for t in self._inline_tasks.values() if t.terminated and t.finalized),
            key=lambda t: t.end_time,
        )
        while len(self._inline_tasks) > self._max_inline_retained and old:
            task = old.pop(0)
            self._inline_tasks.pop(task.id, None)
            self._remove_snapshot(task.id)

    async def adopt_running(
        self,
        agent: Agent,
        conv: Conversation,
        name: str,
        events: asyncio.Queue,
        work: asyncio.Task,
        partial: PartialState | None = None,
        *,
        inline_id: str = "",
        subagent_type: str = "",
        description: str = "",
        model_name: str = "",
        session_id: str = "",
        task_text: str = "",
    ) -> str:
        """接管一个已经在前台跑动的子 Agent（超时切换），不重跑、不丢进度。

        若传入 `inline_id`，无缝复用同一个任务 ID 与已聚合的中间进度并停止旧的前台聚合协程。
        """
        inline_bt = self._inline_tasks.pop(inline_id, None) if inline_id else None
        if inline_bt is not None and inline_bt._inline_aggregator is not None:
            agg = inline_bt._inline_aggregator
            inline_bt._inline_aggregator = None
            agg.cancel()
            await asyncio.gather(agg, return_exceptions=True)
        resolved_model, ctx_window = _extract_agent_meta(agent)
        if inline_bt is not None and inline_bt.id not in self._tasks:
            # 原地晋升 inline_bt，避免 run_inline 持有旧对象而 self._tasks 持有副本造成状态分裂。
            bt = inline_bt
            bt.name = name or bt.name
            bt.sub_agent = agent
            bt.conv = conv
            bt.task = task_text or bt.task
            bt.events = events
            bt.work = work
            bt.subagent_type = subagent_type or bt.subagent_type
            bt.description = description or bt.description
            bt.model_name = model_name or bt.model_name or resolved_model
            bt.context_window = bt.context_window or ctx_window
            bt.session_id = session_id or bt.session_id or current_scope()[1]
            bt.is_inline = False
        else:
            task_id = self._next_id()
            bt = BackgroundTask(
                id=task_id,
                name=name or (inline_bt.name if inline_bt is not None else ""),
                sub_agent=agent,
                conv=conv,
                task=task_text or (inline_bt.task if inline_bt is not None else ""),
                events=events,
                work=work,
                subagent_type=subagent_type or (inline_bt.subagent_type if inline_bt is not None else ""),
                description=description or (inline_bt.description if inline_bt is not None else ""),
                model_name=model_name or (inline_bt.model_name if inline_bt is not None else "") or resolved_model,
                context_window=(inline_bt.context_window if inline_bt is not None and inline_bt.context_window else ctx_window),
                context_used=inline_bt.context_used if inline_bt is not None else 0,
                session_id=session_id or (inline_bt.session_id if inline_bt is not None else "") or current_scope()[1],
                status=inline_bt.status if inline_bt is not None else Status.RUNNING,
                is_inline=False,
            )
            if inline_bt is not None:
                bt.start_time = inline_bt.start_time
                bt.tool_count = inline_bt.tool_count
                bt.last_activity = inline_bt.last_activity
                bt.usage = Usage(inline_bt.usage.input, inline_bt.usage.output, inline_bt.usage.cache_write, inline_bt.usage.cache_read)
            elif partial is not None:
                bt.tool_count = partial.tool_count
                bt.last_activity = partial.last_activity
                bt.usage = Usage(partial.usage.input, partial.usage.output, partial.usage.cache_write, partial.usage.cache_read)
        try:
            await self._register(bt)
        except BaseException:
            if inline_bt is not None:
                self._remove_snapshot(inline_bt.id, notify=True)
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            raise
        if inline_bt is not None and inline_bt._inline_slot_held:
            inline_bt._inline_slot_held = False
            self._inline_slots.release()
        self._sync_snapshot(bt)
        self._watch(bt)
        return bt.id

    async def send_message(self, name: str, message: str) -> str:
        """给一个已完成但仍存活的后台 Agent 续派任务（复用同一个 task id）。"""
        if not message.strip():
            raise ValueError("message 不能为空")
        async with self._lock:
            target = self.by_name(name)
            handle = target.handle if (target is not None and target.terminated and not target.finalized) else None
        if handle is not None and not handle.done():
            await asyncio.gather(asyncio.shield(handle), return_exceptions=True)
        async with self._lock:
            bt = self.by_name(name)
            if bt is None or bt is not target:
                raise TaskNotFound(f"没有名为 {name} 的后台任务")
            if bt.status is not Status.COMPLETED or not bt.finalized:
                raise TaskBusy(f"任务 {bt.id} 当前是 {bt.status}，无法接收新消息")
            if bt.sub_agent is None:
                raise TaskBusy("该任务来自上次运行；请依据保存的结果新建任务，不自动重放外部操作。")
            if sum(not task.terminated for task in self._tasks.values()) >= self.max_pending:
                raise TaskBusy("后台任务队列已满，请等待或停止部分任务")
            # Keep the lifetime counters consumed by team and usage views.
            # Only the current request owns its result, activity and error.
            prior = bt
            bt = replace(prior, task=message, result="", err=None, note="",
                         last_activity="", usage=replace(prior.usage),
                         status=Status.QUEUED, finalized=False, cancel_requested=False,
                         work=None, handle=None, events=asyncio.Queue(maxsize=EVENT_QUEUE_SIZE),
                         start_time=time.monotonic(), end_time=0.0,
                         previous_runs=[*prior.previous_runs, task_detail(prior)])
            prev_messages = prior.conv.messages()
            bt.conv.add_user(message)
            self._tasks[bt.id] = bt
            self._sync_snapshot(bt)
        try:
            await self._persist(bt)
        except BaseException:
            async with self._lock:
                bt.conv.replace_messages(prev_messages)
                self._tasks[bt.id] = prior
                self._sync_snapshot(prior)
            raise
        bt.work = asyncio.create_task(self._run(bt, ""))
        self._sync_snapshot(bt)
        self._watch(bt)
        return bt.id

    # ── 控制 ──────────────────────────────────────────────────

    async def stop(self, task_id: str) -> bool:
        bt = self._tasks.get(task_id) or self._inline_tasks.get(task_id)
        return self._request_cancel(bt)

    @staticmethod
    def _request_cancel(bt: BackgroundTask | None) -> bool:
        if bt is None or bt.terminated:
            return False
        if bt.work is not None:
            return bt.work.cancel()
        if bt.status is not Status.QUEUED or bt.is_inline:
            return False
        # Registration/resume is awaiting persistence before attaching its
        # worker. Remember the stop so _run never starts the agent.
        bt.cancel_requested = True
        return True

    async def wait_all(self) -> None:
        """等所有观测协程收尾；测试与退出前用它保证状态与通知都写完。"""
        while True:
            handles = [bt.handle for bt in self._tasks.values() if bt.handle is not None and not bt.handle.done()]
            if not handles:
                return
            await asyncio.gather(*handles, return_exceptions=True)

    def cancel_session(self, session_id: str) -> int:
        """仅取消属于指定会话的活跃后台/内联子 Agent，绝不误伤其他并发会话。"""
        sid = str(session_id or "").strip()
        if not sid:
            return 0
        cancelled = 0
        for bt in list(self._tasks.values()) + list(self._inline_tasks.values()):
            if bt.session_id == sid and not bt.terminated:
                if self._request_cancel(bt):
                    cancelled += 1
        return cancelled

    def cancel_all(self) -> None:
        """退出时取消所有还在跑的任务。"""
        for bt in list(self._tasks.values()) + list(self._inline_tasks.values()):
            self._request_cancel(bt)

    # ── 内部 ──────────────────────────────────────────────────

    def _next_id(self) -> str:
        return f"task_{secrets.token_hex(4)}"

    async def _register(self, bt: BackgroundTask) -> None:
        async with self._lock:
            if sum(not task.terminated for task in self._tasks.values()) >= self.max_pending:
                raise TaskBusy("后台任务队列已满，请等待或停止部分任务")
            # A registering task must accept cancellation even while disk I/O
            # is pending. It cannot evict anything until the write succeeds.
            bt._registering = True
            self._tasks[bt.id] = bt
        try:
            await self._persist(bt)
        except BaseException:
            async with self._lock:
                self._tasks.pop(bt.id, None)
            raise
        async with self._lock:
            bt._registering = False
            self._prune()

    async def _run(self, bt, task):
        if bt.cancel_requested:
            raise asyncio.CancelledError
        async with self._bg_slots, self._execution_slots:
            bt.status = Status.RUNNING
            self._sync_snapshot(bt)
            await self._persist(bt)
            work = bt.sub_agent.run_to_completion(bt.conv, task, bt.events)
            return await asyncio.wait_for(work, self.task_timeout) if self.task_timeout else await work

    async def run_inline(
        self,
        agent,
        conv,
        task,
        events,
        *,
        inline_bt: BackgroundTask | None = None,
    ):
        """Foreground children use reserved slots so slow background tasks cannot starve them."""
        await self._inline_slots.acquire()
        held_inline_slot = True
        if inline_bt is not None:
            if not inline_bt.is_inline:
                # Already promoted to background while waiting for an inline slot.
                self._inline_slots.release()
                held_inline_slot = False
            else:
                inline_bt._inline_slot_held = True
        try:
            async with self._execution_slots:
                if inline_bt is not None and inline_bt.status is Status.QUEUED:
                    inline_bt.status = Status.RUNNING
                    self._sync_snapshot(inline_bt)
                work = agent.run_to_completion(conv, task, events)
                return await asyncio.wait_for(work, self.task_timeout) if self.task_timeout else await work
        finally:
            if inline_bt is not None:
                if inline_bt._inline_slot_held:
                    inline_bt._inline_slot_held = False
                    self._inline_slots.release()
            elif held_inline_slot:
                self._inline_slots.release()

    def _claim_provider_close(self, task: BackgroundTask) -> Any | None:
        if task._provider_closed or not getattr(task.sub_agent, "_owns_provider", False):
            return None
        task._provider_closed = True
        return getattr(task.sub_agent, "provider", None)

    def _prune(self):
        old = sorted((t for t in self._tasks.values() if t.terminated and t.finalized), key=lambda t: t.end_time)
        excess = sum(not t._registering for t in self._tasks.values()) - self.max_retained
        for task in old[:max(0, excess)]:
            self._tasks.pop(task.id, None)
            provider = self._claim_provider_close(task)
            if provider is not None:
                from ..runtime_services import close_provider
                try:
                    cleanup = asyncio.get_running_loop().create_task(close_provider(provider))
                    if not hasattr(self, "_cleanup_tasks"):
                        self._cleanup_tasks: set[asyncio.Task[Any]] = set()
                    self._cleanup_tasks.add(cleanup)
                    cleanup.add_done_callback(self._cleanup_tasks.discard)
                except RuntimeError:
                    pass
            self._remove_snapshot(task.id)
            if self.storage_dir is not None:
                try:
                    (self.storage_dir / (task.id + ".json")).unlink(missing_ok=True)
                except OSError:
                    logging.getLogger(__name__).warning("无法清理过期后台任务 %s", task.id, exc_info=True)

    async def _persist(self, bt):
        if self.storage_dir is None:
            return
        value = {
            "version": 1,
            "id": bt.id,
            "name": bt.name,
            "task": redact(str(bt.task or ""))[0],
            "status": str(bt.status),
            "result": redact(str(bt.result or ""))[0],
            "error": redact(str(bt.err) if bt.err is not None else "")[0],
            "duration": bt.duration(),
            "usage": asdict(bt.usage),
            "tool_count": bt.tool_count,
            "last_activity": redact(str(bt.last_activity or ""))[0],
            "subagent_type": bt.subagent_type,
            "description": redact(str(bt.description or ""))[0],
            "model_name": bt.model_name,
            "context_window": bt.context_window,
            "context_used": bt.context_used,
            "session_id": bt.session_id,
            "note": redact(str(bt.note or ""))[0],
            "previous_runs": redact_json_value(bt.previous_runs),
            "messages": [redact_json_value(_message_to_dict(m)) for m in bt.conv.messages()],
        }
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
                                    value["task"], status=status,
                                    result=value.get("result", "") if status == Status.COMPLETED else "",
                                    previous_runs=list(value.get("previous_runs") or []),
                                    start_time=end-max(0, value.get("duration", 0)), end_time=end,
                                    usage=Usage(**value.get("usage", {})), tool_count=value.get("tool_count", 0),
                                    last_activity=value.get("last_activity", ""), finalized=True,
                                    subagent_type=str(value.get("subagent_type", "") or ""),
                                    description=str(value.get("description", "") or ""),
                                    model_name=str(value.get("model_name", "") or ""),
                                    context_window=int(value.get("context_window", 0) or 0),
                                    context_used=int(value.get("context_used", 0) or 0),
                                    session_id=str(value.get("session_id", "") or ""),
                                    note=str(value.get("note", "") or ""))
                if value.get("error"):
                    bt.err = RuntimeError(value["error"])
                self._tasks[bt.id] = bt
                self._sync_snapshot(bt, notify=False)
            except (OSError, ValueError, KeyError, TypeError, StopIteration):
                continue

    def _watch(self, bt: BackgroundTask) -> None:
        bt.handle = asyncio.create_task(self._observe(bt))

    async def _observe(self, bt: BackgroundTask) -> None:
        """等跑动结束 → 写终态 → 收干净事件 → 发完成通知。"""
        current_handle = asyncio.current_task()
        aggregator = asyncio.create_task(self._aggregate(bt))
        try:
            try:
                bt.result = await bt.work
                bt.status = Status.COMPLETED
            except asyncio.CancelledError:
                # 两种来源都算取消：stop() 取消了跑动，或退出时取消了观测协程。
                # 若是观测协程自身被取消，必须同时取消并回收 bt.work，避免后台裸跑与使用已关闭 provider。
                bt.status = Status.CANCELLED
                if bt.work is not None and not bt.work.done():
                    bt.work.cancel()
                    await asyncio.gather(bt.work, return_exceptions=True)
            except BaseException as exc:  # noqa: BLE001 - 子 Agent 的任何异常都不能带崩主程序
                bt.status = Status.FAILED
                bt.err = exc
        finally:
            await self._finalize_observed(bt, current_handle, aggregator)

    async def _finalize_observed(
        self, bt: BackgroundTask, current_handle: asyncio.Task | None, aggregator: asyncio.Task,
    ) -> None:
        if bt.handle is not current_handle:
            aggregator.cancel()
            await asyncio.gather(aggregator, return_exceptions=True)
            return
        bt.end_time = time.monotonic()
        if bt.events is not None:
            try:
                await bt.events.put(None)  # Drain accounting before publishing.
            except asyncio.CancelledError:
                aggregator.cancel()
        await asyncio.gather(aggregator, return_exceptions=True)
        if bt.handle is not current_handle:
            return
        if not bt.note:
            note_fn = getattr(bt.sub_agent, "permission_note", None)
            if callable(note_fn):
                bt.note = str(note_fn() or "")
        if bt.status in (Status.FAILED, Status.CANCELLED, Status.INTERRUPTED):
            provider = self._claim_provider_close(bt)
            if provider is not None:
                from ..runtime_services import close_provider
                await asyncio.gather(close_provider(provider), return_exceptions=True)
            bt.sub_agent = None
            if bt.err is not None:
                if bt.err.__traceback__ is not None:
                    traceback.clear_frames(bt.err.__traceback__)
                bt.err = bt.err.with_traceback(None)
        # Release finished asyncio tasks/queues so retained terminal records do not
        # keep coroutine frames, event queues, and loop callbacks alive in memory.
        bt.events = None
        bt.work = None
        bt._inline_aggregator = None
        # Keep the handle visible to wait_all and send_message until the final
        # persistence and completion notification are both committed.
        async with self._lock:
            try:
                await self._persist(bt)
            except OSError as exc:
                print(f"[task] 无法保存后台任务状态：{exc}", file=sys.stderr)
            bt.finalized = True
            self._prune()
        self._sync_snapshot(bt)
        self._publish(bt.id)
        bt.handle = None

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
                ctx_used = getattr(bt.events, "codepulse_context_used", 0)
                if ctx_used:
                    bt.context_used = int(ctx_used)
                ctx_size = getattr(bt.events, "codepulse_context_size", 0)
                if ctx_size:
                    bt.context_window = int(ctx_size)
                for name, value in pending.items():
                    setattr(bt.usage, name, getattr(bt.usage, name) + value)
                bt.events.codepulse_overflow = {}
                self._sync_snapshot(bt)
                return
            changed = False
            if event.tool is not None:
                if event.tool.phase is ToolPhase.END:
                    bt.tool_count += 1
                    bt.last_activity = event.tool.name
                    changed = True
                elif event.tool.phase is ToolPhase.START:
                    bt.last_activity = event.tool.name
                    changed = True
            if event.context_used:
                bt.context_used = int(event.context_used)
                changed = True
            if event.context_size:
                bt.context_window = int(event.context_size)
                changed = True
            if event.input_tokens or event.output_tokens or event.cache_read or event.cache_write:
                bt.usage.input += event.input_tokens
                bt.usage.output += event.output_tokens
                bt.usage.cache_read += event.cache_read
                bt.usage.cache_write += event.cache_write
                changed = True
            if changed:
                self._sync_snapshot(bt)

    def _publish(self, task_id: str) -> None:
        # 保留足够大的有界缓冲，防止无消费者场景下 _done 队列无限膨胀（BUG-13）。
        cap = max(64, self.max_retained * 4)
        while self._done.qsize() >= cap:
            try:
                self._done.get_nowait()
            except asyncio.QueueEmpty:
                break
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
            "note": bt.note,
        }
    )
    return detail


__all__ = [
    "BackgroundTask",
    "EVENT_QUEUE_SIZE",
    "Manager",
    "PartialState",
    "Status",
    "SubagentSnapshot",
    "TaskBusy",
    "TaskNotFound",
    "Usage",
    "task_detail",
    "task_row",
]
