"""11 个生命周期事件，以及「哪些事件能拦截」的唯一定义。"""

from __future__ import annotations

from enum import Enum


class Event(str, Enum):
    """事件名同时是 YAML 里的字面量，所以用 str 枚举而不是整数。"""

    SESSION_START = "SessionStart"
    SESSION_END = "SessionEnd"
    SESSION_RESUME = "SessionResume"
    USER_PROMPT_SUBMIT = "UserPromptSubmit"
    STOP = "Stop"
    PRE_USER_MESSAGE = "PreUserMessage"
    PRE_TOOL_USE = "PreToolUse"
    POST_TOOL_USE = "PostToolUse"
    PRE_COMPACT = "PreCompact"
    POST_COMPACT = "PostCompact"
    NOTIFICATION = "Notification"

    def __str__(self) -> str:  # f-string 与日志里显示 "PreToolUse" 而不是 "Event.PRE_TOOL_USE"
        return self.value


# 只有发生在「动作之前」的事件才能说不。post_tool_use 时工具已经执行完了，
# 再说拒绝没有意义，所以 reject 能力只属于这两个事件。
BLOCKING_EVENTS: frozenset[Event] = frozenset({Event.PRE_TOOL_USE, Event.USER_PROMPT_SUBMIT})

# 拦截类事件必须同步返回判定结果，异步执行会让拦截信号失去意义。
ASYNC_FORBIDDEN_EVENTS = BLOCKING_EVENTS


def is_blocking(event: Event) -> bool:
    return event in BLOCKING_EVENTS


def _normalize(name: str) -> str:
    return name.strip().lower().replace("_", "").replace("-", "")


# 事件名用 PascalCase（PreToolUse），也接受 pre_tool_use 这类写法；
# 两种写法都接受，避免用户因为大小写或下划线白白丢一条规则。
_ALIASES = {_normalize(event.value): event for event in Event}


def parse_event(name: object) -> Event | None:
    if not isinstance(name, str):
        return None
    return _ALIASES.get(_normalize(name))


ALL_EVENTS: tuple[Event, ...] = tuple(Event)
