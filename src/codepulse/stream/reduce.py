"""Canonical rendering events and a clock/Qt/I/O-free immutable reducer."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Literal, TypedDict

from .canonical import CanonicalEvent
from .identity import Deliveries

BlockKind = Literal['text', 'thinking', 'tool', 'tool_use', 'tool_result']


class StreamError(TypedDict):
    code: str
    message: str


@dataclass(frozen=True)
class Block:
    id: str
    kind: BlockKind
    name: str | None = None
    buf: str = ''
    done: bool = False
    title: str = ''
    tool_kind: str = 'other'
    status: str = 'pending'
    diff: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class State:
    turnId: str | None = None
    blocks: tuple[Block, ...] = ()
    phase: Literal['idle', 'streaming', 'done', 'cancelled', 'error'] = 'idle'
    error: StreamError | None = None
    agent_phase: str = 'idle'
    plan: tuple[tuple[str, str], ...] = ()
    usage: tuple[int, int, tuple[tuple[str, int], ...]] = (0, 0, ())
    title: str = ''
    # Delivery identity is distinct from payload equality: two independent
    # identical deltas (e.g. 哈 + 哈) must both survive. Retain references so
    # Python cannot recycle their identities during a turn. No protocol keys
    # are added to CanonicalEvent. Each replay must reuse its delivery object.
    deliveries: Deliveries = field(default_factory=Deliveries, repr=False, compare=False)


initialState = State()


def _reduce_legacy(s: State, e: Any) -> State:
    t = e['t']
    if t == 'turn.start':
        return State(turnId=e['turnId'], phase='streaming')
    if t == 'turn.stop':
        if e['turnId'] != s.turnId:
            return s
        # 与未知事件类型同语义：认不出的 reason 原样忽略，不抛 KeyError。
        phase: Literal['done', 'cancelled', 'error'] | None = {
            'end': 'done',
            'cancel': 'cancelled',
            'error': 'error',
        }.get(e['reason'])  # type: ignore[assignment]
        if phase is None:
            return s
        return replace(s, phase=phase, error=e.get('error'))
    index = next((i for i, b in enumerate(s.blocks) if b.id == e.get('blockId')), -1)
    if t == 'block.start':
        if index >= 0 or s.phase != 'streaming':
            return s
        return replace(s, blocks=s.blocks + (Block(e['blockId'], e['kind'], e.get('name')),))
    if index < 0 or s.blocks[index].done or s.phase != 'streaming':
        return s
    b = s.blocks[index]
    if t == 'delta':
        b = replace(b, buf=b.buf + e['text'])
    elif t == 'block.stop':
        b = replace(b, done=True)
    else:
        return s
    return replace(s, blocks=s.blocks[:index] + (b,) + s.blocks[index + 1:])


def reduce(s: State, e: CanonicalEvent, *, track_delivery: bool = True) -> State:
    """Pure, immutable, delivery-idempotent reducer, including legacy replay.

    Identity deduplication never deduplicates by text/content. The receiver
    owns delivery identity; JSON-RPC deltas have no replay/sequence identifier.
    """
    if track_delivery and id(e) in s.deliveries:
        return s
    result = _reduce(s, e)
    if result is s:
        return s
    if not track_delivery:
        return result
    base = Deliveries() if str(e.get('t')) == 'turn.start' else s.deliveries
    return replace(result, deliveries=base.add(e))


def _reduce(s: State, e: Any) -> State:
    t = e['t']
    if t in {'turn.start', 'block.start', 'delta', 'block.stop', 'turn.stop'}:
        if t == 'delta' and s.turnId is None:
            return s
        return _reduce_legacy(s, e)
    if t == 'phase':
        phase = e['phase']
        # Late thread idle notifications must not erase errors or end a live
        # turn before its authoritative turn/completed notification arrives.
        lifecycle = 'streaming' if phase in {'preparing', 'model_requesting', 'model_streaming'} else s.phase
        return replace(s, agent_phase=phase, phase=lifecycle)
    if t == 'title':
        return replace(s, title=e['title'])
    if t == 'usage':
        if e['size'] == 0 and s.usage[1] > 0:
            return s
        raw_cats = e.get('byCat')
        cats = tuple(sorted((raw_cats if isinstance(raw_cats, dict) else dict(s.usage[2])).items()))
        return replace(s, usage=(e['used'], e['size'], cats))
    if t == 'plan.set':
        return replace(s, plan=tuple((step['title'], step['status']) for step in e['steps']))
    if t == 'error':
        return replace(s, error={'code': 'request_error', 'message': e['message']})
    if t == 'turn.end':
        end_phase: Literal['done', 'cancelled', 'error'] | None = {
            'end_turn': 'done',
            'error': 'error',
            'interrupted': 'cancelled',
        }.get(e['reason'])  # type: ignore[assignment]
        if end_phase is None:
            return s
        blocks = tuple(
            replace(b, done=True, status='failed')
            if b.kind == 'tool' and not b.done and b.status not in {'completed', 'failed'}
            else replace(b, done=True)
            for b in s.blocks
        )
        return replace(
            s,
            phase=end_phase,
            agent_phase='model_done',
            error=None if e['reason'] == 'end_turn' else s.error,
            blocks=blocks,
        )
    if t in {'text.delta', 'thought.delta'}:
        if s.phase in {'done', 'cancelled', 'error'}:
            return s
        kind: BlockKind = 'text' if t == 'text.delta' else 'thinking'
        key = e.get('itemId')
        if key is None:
            last = s.blocks[-1] if s.blocks else None
            key = last.id if last and last.kind == kind and not last.done else f'{kind}:{len(s.blocks)}'
        if s.blocks and s.blocks[-1].id == key:
            index = len(s.blocks) - 1
        else:
            index = next((i for i, b in enumerate(s.blocks) if b.id == key), -1)
        delta_text = e.get('text') or ''
        if index >= 0:
            block = s.blocks[index]
            if block.done:
                return s
            blocks = s.blocks[:index] + (replace(block, buf=block.buf + delta_text),) + s.blocks[index + 1:]
        else:
            blocks = s.blocks + (Block(key, kind, buf=delta_text),)
        return replace(s, blocks=blocks, phase='streaming', agent_phase='model_streaming', error=None)
    if t == 'tool.start':
        if s.phase in {'done', 'cancelled', 'error'}:
            return s
        if any(b.id == e['id'] for b in s.blocks):
            return s
        blocks = tuple(replace(b, done=True) if b.kind in {'text', 'thinking'} and not b.done else b for b in s.blocks)
        block = Block(
            e['id'],
            'tool',
            title=e['title'],
            name=e['title'],
            tool_kind=e['kind'],
            status=e['status'],
            done=e['status'] in {'completed', 'failed'},
        )
        return replace(s, blocks=blocks + (block,))
    if t == 'tool.update':
        index = next((i for i, b in enumerate(s.blocks) if b.id == e['id'] and b.kind == 'tool'), -1)
        if index < 0 or s.blocks[index].done:
            return s
        b = s.blocks[index]
        status = e.get('status', b.status)
        output = e.get('output') or ''
        diffs = e.get('diff') or []
        b = replace(
            b,
            buf=b.buf + output,
            status=status,
            title=e.get('title', b.title),
            done=status in {'completed', 'failed'},
            diff=b.diff + tuple((d['path'], d['diff']) for d in diffs),
        )
        return replace(s, blocks=s.blocks[:index] + (b,) + s.blocks[index + 1:])
    return s


__all__ = ['Block', 'BlockKind', 'State', 'StreamError', 'initialState', 'reduce']
