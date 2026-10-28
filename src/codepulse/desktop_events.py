"""Typed messages across the worker/Qt boundary, with immutable ownership."""
from __future__ import annotations

import queue
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path


@dataclass(frozen=True)
class EventScope:
    project: Path
    session_id: str = ""
    generation: str = ""
    turn_id: str = ""

    @classmethod
    def session(cls, identity):
        return cls(identity.project, identity.session_id, identity.generation, identity.turn_id)

    def accepts(self, identity):
        return (self.project == identity.project
                and (not self.session_id or self.session_id == identity.session_id)
                and (not self.generation or self.generation == identity.generation)
                and (not self.turn_id or self.turn_id == identity.turn_id))


@dataclass(frozen=True, kw_only=True)
class UiEvent:
    scope: EventScope | None = None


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
            self.loop.call_soon_threadsafe(deny)


@dataclass(frozen=True)
class PreviewRequested(UiEvent):
    url: str
    future: object
    loop: object

    def respond(self, payload):
        def complete():
            if not self.future.done():
                self.future.set_result(payload)
        try:
            self.loop.call_soon_threadsafe(complete)
        except RuntimeError:
            pass  # The owning turn/worker has already closed.

    def reject(self, code='preview_unavailable', message='右侧预览当前不可用，请回到发起操作的会话后重试。'):
        self.respond({'status': 'error', 'target': 'panel', 'requested_url': self.url,
                      'code': code, 'message': message})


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


@dataclass(frozen=True)
class TeamReport(UiEvent):
    text: str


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
    def __init__(self, identity):
        super().__init__()
        self.identity = identity

    def put(self, item, block=True, timeout=None):
        if not isinstance(item, UiEvent):
            item = from_legacy(item)
        if item.scope is None:
            item = replace(item, scope=EventScope.session(self.identity()))
        super().put(item, block, timeout)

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
