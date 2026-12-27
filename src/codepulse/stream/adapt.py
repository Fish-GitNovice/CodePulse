"""Pure Codex notification -> canonical event mapping.

Field names verified against the locally generated schema/ServerNotification.json
(84 variants) and ClientRequest.json (104 variants), not the older MAPPING.md.
The caller owns timers, byte decoders, delivery identity and thread routing.
"""
import json

from typing import Any, Literal

from .canonical import (
    CanonicalEvent,
    Diff,
    DisplayPhase,
    Error as ErrorEvent,
    PhaseEvent,
    PlanSet,
    Step,
    TextDelta,
    ThoughtDelta,
    ToolKind,
    ToolStart,
    ToolStatus,
    ToolUpdate,
    TurnEnd,
)

TOOL_KINDS: dict[str, ToolKind] = {
    'commandExecution': 'execute', 'fileChange': 'edit', 'imageView': 'read',
    'webSearch': 'fetch', 'mcpToolCall': 'other', 'dynamicToolCall': 'other',
    'reasoning': 'think', 'plan': 'other',
    'functionCallOutput': 'other', 'collabAgentToolCall': 'other',
    'subAgentActivity': 'other', 'imageGeneration': 'other', 'sleep': 'other',
    'enteredReviewMode': 'switch_mode', 'exitedReviewMode': 'switch_mode',
}


def _status(item: dict[str, Any], completed: bool) -> ToolStatus:
    if item.get('error') or item.get('failure') or item.get('success') is False:
        return 'failed'
    if item.get('status') in {'failed', 'interrupted', 'declined'} or item.get('exitCode', 0) not in (0, None):
        return 'failed'
    return 'completed' if completed or item.get('status') == 'completed' else 'in_progress'


def _title(item: dict[str, Any]) -> str:
    return str(item.get('command') or item.get('tool') or item.get('query')
               or item.get('path') or item.get('review') or item.get('name') or item['type'])


def _output(item: dict[str, Any]) -> str:
    if item['type'] == 'commandExecution':
        return str(item.get('aggregatedOutput') or '')
    if item['type'] == 'plan':
        return str(item.get('text') or '')
    result = item.get('result') or item.get('output') or item.get('contentItems') or item.get('error')
    if isinstance(result, str):
        return result
    return json.dumps(result, ensure_ascii=False) if result is not None else ''


def adapt(notification: dict[str, Any], state: Any = None, *, decoded_output: str = '') -> list[CanonicalEvent]:
    """No mutation or I/O. State is only read to trim terminal snapshots.

    Base64 process output is decoded incrementally by the transport/receiver,
    then passed as decoded_output; decoding each fragment here loses Unicode.
    """
    method = notification.get('method', '')
    raw_params = notification.get('params')
    p = raw_params if isinstance(raw_params, dict) else {}
    if method == 'item/agentMessage/delta':
        ev: TextDelta = {'t': 'text.delta', 'text': str(p.get('delta') or '')}
        item_id = p.get('itemId')
        if item_id is not None:
            ev['itemId'] = str(item_id)
        return [ev]
    if method in {'item/reasoning/summaryTextDelta', 'item/reasoning/textDelta'}:
        # Raw reasoning gets a distinct item; summaries cannot interleave with
        # or overwrite it. Both remain inside the collapsible thought block.
        suffix = ':raw' if method.endswith('/textDelta') else ':summary'
        item_id = p.get('itemId')
        thought_ev: ThoughtDelta = {'t': 'thought.delta', 'text': str(p.get('delta') or '')}
        if item_id is not None:
            thought_ev['itemId'] = f'{item_id}{suffix}'
        return [thought_ev]
    if method in {'item/started', 'item/completed'}:
        item = p.get('item')
        if not isinstance(item, dict):
            return []
        completed = method == 'item/completed'
        kind = item.get('type')
        if not isinstance(kind, str) or kind not in TOOL_KINDS:
            return []
        raw_id = item.get('id')
        if raw_id is None:
            return []
        item_id_str = str(raw_id)
        previous = next((b for b in state.blocks if b.id == item_id_str), None) if state else None
        status, title = _status(item, completed), _title(item)
        events: list[CanonicalEvent] = []
        if previous is None:
            start_status = 'in_progress' if status in {'completed', 'failed'} else status
            events.append(ToolStart(t='tool.start', id=item_id_str, title=title,
                                    kind=TOOL_KINDS[kind], status=start_status))
        patch: ToolUpdate = {'t': 'tool.update', 'id': item_id_str, 'title': title, 'status': status}
        if completed:
            output = _output(item)
            prior = previous.buf if previous else ''
            # item/completed is a full snapshot; outputDelta already appended
            # its prefix. A status-only completion must retain all prior text.
            if output:
                patch['output'] = output[len(prior):] if output.startswith(prior) else ('\n'+output if prior else output)
            changes = item.get('changes') or []
            diffs: list[Diff] = [{'path': str(c.get('path') or ''), 'diff': str(c.get('diff') or '')} for c in changes if isinstance(c, dict)]
            if previous:
                diffs = [d for d in diffs if (d['path'], d['diff']) not in previous.diff]
            if diffs:
                patch['diff'] = diffs
        events.append(patch)
        return events
    if method in {'item/commandExecution/outputDelta', 'item/fileChange/outputDelta'}:
        item_id = p.get('itemId')
        return [ToolUpdate(t='tool.update', id=str(item_id), output=str(p.get('delta') or ''))] if item_id is not None else []
    if method in {'process/outputDelta', 'command/exec/outputDelta'}:
        key = p.get('processHandle') if method.startswith('process/') else p.get('processId')
        if key is None:
            return []
        key_str = str(key)
        events_proc: list[CanonicalEvent] = []
        if state is None or not any(b.id == key_str for b in state.blocks):
            events_proc.append(ToolStart(t='tool.start', id=key_str, title=key_str, kind='execute', status='in_progress'))
        events_proc.append(ToolUpdate(t='tool.update', id=key_str, output=decoded_output))
        return events_proc
    if method == 'process/exited':
        handle = p.get('processHandle')
        if handle is None:
            return []
        exit_status: ToolStatus = 'completed' if p.get('exitCode') == 0 else 'failed'
        key_str = str(handle)
        events_exit: list[CanonicalEvent] = []
        previous = next((b for b in state.blocks if b.id == key_str), None) if state else None
        output = str(p.get('stdout') or '') + str(p.get('stderr') or '')
        if previous is None:
            events_exit.append(ToolStart(t='tool.start', id=key_str, title=key_str,
                                         kind='execute', status='in_progress' if output else exit_status))
            if not output:
                return events_exit
        if previous and output.startswith(previous.buf):
            output = output[len(previous.buf):]
        events_exit.append(ToolUpdate(t='tool.update', id=key_str, status=exit_status, output=output))
        return events_exit
    if method == 'item/mcpToolCall/progress':
        item_id = p.get('itemId')
        return [ToolUpdate(t='tool.update', id=str(item_id), title=str(p.get('message') or ''))] if item_id is not None else []
    if method == 'item/fileChange/patchUpdated':
        item_id = p.get('itemId')
        if item_id is None:
            return []
        return [ToolUpdate(t='tool.update', id=str(item_id),
                           diff=[{'path': str(c.get('path') or ''), 'diff': str(c.get('diff') or '')}
                                 for c in (p.get('changes') or []) if isinstance(c, dict)])]
    if method == 'turn/plan/updated':
        status_map: dict[str, Literal['pending', 'in_progress', 'completed']] = {
            'pending': 'pending', 'inProgress': 'in_progress', 'completed': 'completed',
        }
        steps: list[Step] = [
            {'title': str(step.get('step') or ''), 'status': status_map.get(str(step.get('status') or ''), 'pending')}
            for step in (p.get('plan') or []) if isinstance(step, dict)
        ]
        return [PlanSet(t='plan.set', steps=steps)]
    if method == 'turn/started':
        return [PhaseEvent(t='phase', phase='preparing')]
    if method == 'thread/status/changed':
        thread_status = p.get('status', {}).get('type') if isinstance(p.get('status'), dict) else None
        if thread_status == 'active':
            # Do not regress streaming to preparing on approval flag updates.
            phase_map: dict[str, DisplayPhase] = {
                'preparing': 'preparing', 'model_requesting': 'model_requesting',
                'model_streaming': 'model_streaming', 'model_done': 'model_done', 'idle': 'idle',
            }
            raw_phase = str(state.agent_phase) if state and state.agent_phase != 'idle' else 'preparing'
            phase_val: DisplayPhase = phase_map.get(raw_phase, 'preparing')
            return [PhaseEvent(t='phase', phase=phase_val)]
        if thread_status == 'systemError':
            return [ErrorEvent(t='error', message='会话发生系统错误'), TurnEnd(t='turn.end', reason='error')]
        return [PhaseEvent(t='phase', phase='idle')]
    if method == 'thread/tokenUsage/updated':
        raw_usage = p.get('tokenUsage')
        usage = raw_usage if isinstance(raw_usage, dict) else {}
        raw_last = usage.get('last')
        last = raw_last if isinstance(raw_last, dict) else {}
        return [{'t': 'usage', 'used': last.get('totalTokens') or 0, 'size': usage.get('modelContextWindow') or 0,
                 'byCat': {k: last.get(k) or 0 for k in ('inputTokens', 'cachedInputTokens', 'outputTokens', 'reasoningOutputTokens')}}]
    if method == 'thread/name/updated':
        return [{'t': 'title', 'title': p['threadName']}] if p.get('threadName') is not None else []
    if method == 'turn/completed':
        raw_turn = p.get('turn')
        turn = raw_turn if isinstance(raw_turn, dict) else {}
        err = turn.get('error')
        err_msg = (err.get('message', '') if isinstance(err, dict) else str(err)) if err else ''
        events_done: list[CanonicalEvent] = [ErrorEvent(t='error', message=str(err_msg))] if err else []
        # 上游新增状态字符串时按异常收尾降级，而不是让 KeyError 炸掉适配线程。
        reason_map: dict[str, Literal['end_turn', 'error', 'interrupted']] = {
            'completed': 'end_turn', 'interrupted': 'interrupted', 'failed': 'error',
        }
        reason = reason_map.get(str(turn.get('status') or ''), 'error')
        events_done.append(TurnEnd(t='turn.end', reason=reason))
        return events_done
    if method == 'error':
        err = p.get('error')
        err_msg = (err.get('message', '') if isinstance(err, dict) else str(err or ''))
        events_err: list[CanonicalEvent] = [ErrorEvent(t='error', message=str(err_msg))]
        if not p.get('willRetry'):
            events_err.append(TurnEnd(t='turn.end', reason='error'))
        return events_err
    return []
