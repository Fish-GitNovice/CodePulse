"""引导消息（Steer）：线程安全缓冲区与模型输入投影。

对齐 WorkBuddy「引导消息」设计的三个要点：
1. 结构化校验结果（steered / reason），而不是裸 bool；
2. 条目绑定 owner（当前执行 ID），便于日志与恢复归因；
3. 三产物分离——历史存原文、模型输入带 system-reminder 包装、UI 显示引导块。

只有拥有会话的 Agent 才改动对话；UI 线程只经由 submit() 投递受信任文本。
"""
import asyncio
from collections import deque
from dataclasses import dataclass, field
from threading import Lock
from time import time
from typing import Callable
from collections.abc import Sequence
from uuid import uuid4

from ..prompt.reminder import system_reminder
from ..llm import ImageBlock

# 模型侧包装使用的 data-role 标记；与渲染层识别引导消息的常量保持同一来源。
STEER_REMINDER_ROLE = "message-queue"

# 提交被拒绝的原因：内容不合格 / 本轮已结束（inbox 已关闭）。进程内单代理
# 随轮生灭，不存在跨轮复用，因此无需 WorkBuddy 的 expectedRequestId 陈旧闸。
REASON_INVALID = "invalid"
REASON_IDLE = "idle"

_STEER_OPENING = "用户在你工作时发来新消息："
# 包装语就是模型侧的「理解指令」：插入的消息默认被读成对当前工作的补充或修正，
# 而不是一条排队等下一轮的新任务——先校准理解，再动手，才能马上生效。
_STEER_CLOSING = ("先读懂这条消息再动手：它是对当前工作的补充或修正。"
                  "先确认它改变了哪些既有结论、文件或做法，再按新要求继续；"
                  "与它冲突的旧做法一律作废。")


def wrap_steering_content(text: str) -> str:
    """把插话原文包成模型输入用的引导提醒；原文不动，只用于请求投影。"""
    return system_reminder(f"{_STEER_OPENING}\n{text.strip()}\n{_STEER_CLOSING}",
                           role=STEER_REMINDER_ROLE)


@dataclass(frozen=True)
class SteerResult:
    """steer() 的结构化结果，对应协议层的 {steered, reason, ownerRequestId}。"""

    steered: bool
    reason: str = ""
    owner_execution_id: str = ""
    steering_id: str = ""

    def __bool__(self) -> bool:
        # 旧调用方（TUI、既有测试）把 steer() 当 bool 用；dataclass 默认恒真值
        # 会把「被拒绝」误判为成功，这里显式按 steered 取真值。
        return self.steered


@dataclass(frozen=True)
class SteeringEntry:
    """缓冲区里的一条插话；owner 仅供归因，不做拒绝闸。"""

    identity: str
    text: str
    owner_execution_id: str = ""
    accepted_at: float = field(default_factory=time)
    images: tuple[ImageBlock, ...] = ()
    attachment_context: str = ''


class SteeringInbox:
    def __init__(self, persist: Callable[..., str] | None = None,
                 owner: Callable[[], str] | None = None) -> None:
        self._lock = Lock()
        # Serialize producers and turn closure, but never hold the queue lock over disk I/O.
        self._submit_lock = Lock()
        self._items: deque[SteeringEntry] = deque()
        self._closed = False
        self._persist = persist
        self._owner = owner
        self._waiters: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()
        self._callbacks: dict[object, tuple[asyncio.AbstractEventLoop, Callable[[], object]]] = {}

    def subscribe_waiter(self, loop: asyncio.AbstractEventLoop, event: asyncio.Event) -> None:
        with self._lock:
            self._waiters.add((loop, event))
            if self._items:
                event.set()

    def unsubscribe_waiter(self, loop: asyncio.AbstractEventLoop, event: asyncio.Event) -> None:
        with self._lock:
            self._waiters.discard((loop, event))

    def subscribe_callback(self, loop: asyncio.AbstractEventLoop, key: object, callback: Callable[[], object]) -> None:
        with self._lock:
            self._callbacks[key] = (loop, callback)
            if self._items and not loop.is_closed():
                loop.call_soon_threadsafe(callback)

    def unsubscribe_callback(self, key: object) -> None:
        with self._lock:
            self._callbacks.pop(key, None)

    def _notify_waiters(self) -> None:
        for loop, event in list(self._waiters):
            try:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                self._waiters.discard((loop, event))
        for key, (loop, callback) in list(self._callbacks.items()):
            try:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(callback)
            except RuntimeError:
                self._callbacks.pop(key, None)

    def submit(self, text: str, *, images: Sequence[ImageBlock] = (), attachment_context: str = '') -> SteerResult:
        if not isinstance(text, str) or not text.strip() or len(text) > 32000:
            return SteerResult(False, REASON_INVALID)
        with self._submit_lock:
            with self._lock:
                if self._closed or len(self._items) >= 16:
                    return SteerResult(False, REASON_IDLE)
            text = text.strip()
            payload = {'images': images, 'attachment_context': attachment_context} if images or attachment_context else {}
            identity = self._persist(text, **payload) if self._persist is not None else uuid4().hex
            if not identity:
                # 持久化失败时保留输入草稿：没有身份的插话无法在崩溃后恢复。
                return SteerResult(False, REASON_INVALID)
            owner = self._owner() if self._owner is not None else ""
            with self._lock:
                self._items.append(SteeringEntry(identity, text, owner,
                                                 images=tuple(images), attachment_context=attachment_context))
                self._notify_waiters()
            return SteerResult(True, owner_execution_id=owner, steering_id=identity)

    def withdraw(self, identity: str, reject: Callable[[str], object] | None = None) -> bool:
        """Withdraw only while still queued; avoid holding queue lock during disk I/O."""
        with self._lock:
            entry = next((item for item in self._items if item.identity == identity), None)
            if entry is None:
                return False
            idx = self._items.index(entry)
            self._items.remove(entry)
        if reject is not None:
            try:
                reject(identity)
            except BaseException:
                with self._lock:
                    self._items.insert(min(idx, len(self._items)), entry)
                raise
        return True

    @property
    def pending(self) -> bool:
        with self._lock:
            return bool(self._items)

    def drain(self) -> list[str]:
        return [entry.text for entry in self.drain_entries()]

    def drain_entries(self) -> list[SteeringEntry]:
        with self._lock:
            items = list(self._items)
            self._items.clear()
            return items

    def finish_if_empty(self) -> bool:
        with self._submit_lock, self._lock:
            if self._items:
                return False
            self._closed = True
            return True

    def open(self) -> None:
        with self._submit_lock, self._lock:
            self._closed = False

    def close(self) -> None:
        with self._submit_lock, self._lock:
            self._closed = True
