"""Typed messages across the worker/Qt boundary, with immutable ownership."""
from __future__ import annotations

import queue
from dataclasses import dataclass, replace
from enum import Enum

# 边界底座下沉到中立的 events 模块，再在此导出，历史 import 不变；
# 核心工具因此不必依赖 desktop_ 前缀的模块。
from codepulse.events import EventScope, PreviewRequested, UiEvent


@dataclass(frozen=True)
class ModelEvent(UiEvent):
    event: object


@dataclass(frozen=True)
class Stage(UiEvent):
    text: str


@dataclass(frozen=True)
class PermissionNeeded(UiEvent):
    request: object
    future: object
    loop: object

    def reject(self):
        def deny():
            if not self.future.done():
                self.future.set_result("deny")
        if not self.loop.is_closed():
            try:
                self.loop.call_soon_threadsafe(deny)
            except RuntimeError:
                pass


@dataclass(frozen=True)
class ArchiveWaitStopped:
    """A local archive wait ended without permission to submit the draft."""
    cancelled: bool = False

    def blocked_result(self) -> str:
        return "已取消发送。" if self.cancelled else "未能等到会话写入完成，消息尚未发送。"


@dataclass(frozen=True)
class PromptGateDone(UiEvent):
    decision: object


@dataclass(frozen=True)
class Finished(UiEvent):
    pass


@dataclass(frozen=True)
class Failure(UiEvent):
    text: str


@dataclass(frozen=True)
class Cancelled(UiEvent):
    pass


@dataclass(frozen=True)
class CommandOutput(UiEvent):
    text: str
    is_error: bool = False


class Action(Enum):
    MODE = "command_mode"
    CLEAR = "command_clear"
    QUIT = "command_quit"
    RESUME = "command_resume"
    SEND = "command_send"
    EXTENSION = "command_extension"
    COMPACT = "command_compact"


@dataclass(frozen=True)
class CommandIntent(UiEvent):
    action: Action
    value: str = ""
    extra: str = ""


@dataclass(frozen=True)
class Usage(UiEvent):
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class InputLock(UiEvent):
    locked: bool


@dataclass(frozen=True)
class AssistantMessage(UiEvent):
    text: str


@dataclass(frozen=True)
class TaskNotice(UiEvent):
    task_id: str
    name: str = ""
    note: str = ""


@dataclass(frozen=True)
class TeamReport(UiEvent):
    text: str


@dataclass(frozen=True)
class TurnStateSync(UiEvent):
    tool_count: int
    mcp_summary: tuple[tuple[str, str], ...]
    context_window: int
    live_provider: object = None
    live_registry: object = None
    live_permission: object = None


def from_legacy(item):
    """Compatibility for old embedders; production producers use dataclasses."""
    kind, *payload = item
    constructors = {"event": ModelEvent, "status": Stage, "permission": PermissionNeeded,
                    "open_preview": PreviewRequested,
                    "prompt_gate": PromptGateDone, "finished": Finished, "error": Failure,
                    "cancelled": Cancelled, "command": CommandOutput, "command_usage": Usage,
                    "command_lock": InputLock, "command_assistant": AssistantMessage,
                    "task_notice": TaskNotice, "team_message": TeamReport}
    if kind in {action.value for action in Action}:
        return CommandIntent(Action(kind), *payload)
    if kind not in constructors:
        raise ValueError(f"Unknown desktop event: {kind}")
    return constructors[kind](*payload)


class EventQueue(queue.Queue):
    def __init__(self, identity, on_put=None):
        super().__init__()
        self.identity = identity
        self.on_put = on_put

    def put(self, item, block=True, timeout=None):
        if not isinstance(item, UiEvent):
            item = from_legacy(item)
        if item.scope is None:
            item = replace(item, scope=EventScope.session(self.identity()))
        super().put(item, block, timeout)
        if self.on_put is not None:
            self.on_put()

    def bind(self, scope=None):
        return EventSink(self, scope or EventScope.session(self.identity()))


@dataclass(frozen=True)
class EventSink:
    queue: EventQueue
    scope: EventScope

    def put(self, event):
        if not isinstance(event, UiEvent):
            event = from_legacy(event)
        self.queue.put(replace(event, scope=self.scope))


def bind_events(channel, identity=None):
    if isinstance(channel, EventQueue):
        return channel.bind(EventScope.session(identity) if identity is not None else None)
    # Preserve the pre-existing queue protocol for non-GUI embedders only.
    class LegacySink:
        def put(self, event):
            names = {ModelEvent: "event", Stage: "status", PermissionNeeded: "permission",
                     PreviewRequested: "open_preview",
                     PromptGateDone: "prompt_gate", Finished: "finished", Failure: "error",
                     Cancelled: "cancelled", CommandOutput: "command", Usage: "command_usage",
                     InputLock: "command_lock", AssistantMessage: "command_assistant",
                     TaskNotice: "task_notice", TeamReport: "team_message"}
            if isinstance(event, CommandIntent):
                args = (event.value, event.extra) if event.action in {Action.SEND, Action.EXTENSION} else (event.value,)
                if event.action in {Action.QUIT, Action.CLEAR, Action.COMPACT}:
                    args = ()
                channel.put((event.action.value, *args))
            else:
                from dataclasses import fields
                channel.put((names[type(event)], *(getattr(event, field.name) for field in fields(event) if field.name != "scope")))
    return LegacySink()
