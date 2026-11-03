"""The ten display events in CODEX-HANDOFF.md. No transport fields here."""
from typing import Literal, NotRequired, TypedDict

ToolKind = Literal['read', 'edit', 'delete', 'move', 'search', 'execute', 'think', 'fetch', 'switch_mode', 'other']
ToolStatus = Literal['pending', 'in_progress', 'completed', 'failed']
DisplayPhase = Literal['preparing', 'model_requesting', 'model_streaming', 'model_done', 'idle']
# Compatibility for external adapters; new code uses DisplayPhase.
Phase = DisplayPhase


class Diff(TypedDict):
    path: str
    diff: str


class Step(TypedDict):
    title: str
    status: Literal['pending', 'in_progress', 'completed']


class TextDelta(TypedDict):
    t: Literal['text.delta']
    text: str
    itemId: NotRequired[str]


class ThoughtDelta(TypedDict):
    t: Literal['thought.delta']
    text: str
    itemId: NotRequired[str]


class ToolStart(TypedDict):
    t: Literal['tool.start']
    id: str
    title: str
    kind: ToolKind
    status: ToolStatus


class ToolUpdate(TypedDict):
    t: Literal['tool.update']
    id: str
    status: NotRequired[ToolStatus]
    title: NotRequired[str]
    output: NotRequired[str]
    diff: NotRequired[list[Diff]]


class PlanSet(TypedDict):
    t: Literal['plan.set']
    steps: list[Step]


class PhaseEvent(TypedDict):
    t: Literal['phase']
    phase: DisplayPhase


class Usage(TypedDict):
    t: Literal['usage']
    used: int
    size: int
    byCat: NotRequired[dict[str, int]]


class Title(TypedDict):
    t: Literal['title']
    title: str


class Error(TypedDict):
    t: Literal['error']
    message: str


class TurnEnd(TypedDict):
    t: Literal['turn.end']
    reason: Literal['end_turn', 'error', 'interrupted']


CanonicalEvent = TextDelta | ThoughtDelta | ToolStart | ToolUpdate | PlanSet | PhaseEvent | Usage | Title | Error | TurnEnd
