"""Pure Codex notification -> canonical event mapping.

Field names verified against the locally generated schema/ServerNotification.json
(84 variants) and ClientRequest.json (104 variants), not the older MAPPING.md.
The caller owns timers, byte decoders, delivery identity and thread routing.
"""
import json

from .canonical import CanonicalEvent

TOOL_KINDS = {
    'commandExecution': 'execute', 'fileChange': 'edit', 'imageView': 'read',
    'webSearch': 'fetch', 'mcpToolCall': 'other', 'dynamicToolCall': 'other',
    'reasoning': 'think', 'plan': 'other',
    'functionCallOutput': 'other', 'collabAgentToolCall': 'other',
    'subAgentActivity': 'other', 'imageGeneration': 'other', 'sleep': 'other',
    'enteredReviewMode': 'switch_mode', 'exitedReviewMode': 'switch_mode',
}


def _status(item, completed):
    if item.get('error') or item.get('failure') or item.get('success') is False:
        return 'failed'
    if item.get('status') in {'failed', 'interrupted', 'declined'} or item.get('exitCode', 0) not in (0, None):
        return 'failed'
    return 'completed' if completed or item.get('status') == 'completed' else 'in_progress'


def _title(item):
    return str(item.get('command') or item.get('tool') or item.get('query')
               or item.get('path') or item.get('review') or item.get('name') or item['type'])


def _output(item):
    if item['type'] == 'commandExecution':
        return item.get('aggregatedOutput') or ''
    if item['type'] == 'plan':
        return item['text']
    result = item.get('result') or item.get('output') or item.get('contentItems') or item.get('error')
    if isinstance(result, str):
        return result
    return json.dumps(result, ensure_ascii=False) if result is not None else ''


def adapt(notification: dict, state=None, *, decoded_output: str = '') -> list[CanonicalEvent]:
    """No mutation or I/O. State is only read to trim terminal snapshots.

    Base64 process output is decoded incrementally by the transport/receiver,
    then passed as decoded_output; decoding each fragment here loses Unicode.
    """
    method, p = notification['method'], notification.get('params', {})
    if method == 'item/agentMessage/delta':
        return [{'t': 'text.delta', 'text': p['delta'], 'itemId': p['itemId']}]
    if method in {'item/reasoning/summaryTextDelta', 'item/reasoning/textDelta'}:
        # Raw reasoning gets a distinct item; summaries cannot interleave with
        # or overwrite it. Both remain inside the collapsible thought block.
        suffix = ':raw' if method.endswith('/textDelta') else ':summary'
        return [{'t': 'thought.delta', 'text': p['delta'], 'itemId': p['itemId']+suffix}]
    if method in {'item/started', 'item/completed'}:
        item, completed = p['item'], method == 'item/completed'
        kind = item['type']
        if kind not in TOOL_KINDS:
            return []
        previous = next((b for b in state.blocks if b.id == item['id']), None) if state else None
        status, title = _status(item, completed), _title(item)
        events = []
        if previous is None:
            events.append({'t': 'tool.start', 'id': item['id'], 'title': title,
                           'kind': TOOL_KINDS[kind], 'status': status})
        patch = {'t': 'tool.update', 'id': item['id'], 'title': title, 'status': status}
        if completed:
            output = _output(item)
            prior = previous.buf if previous else ''
            # item/completed is a full snapshot; outputDelta already appended
            # its prefix. A status-only completion must retain all prior text.
            if output:
                patch['output'] = output[len(prior):] if output.startswith(prior) else ('\n'+output if prior else output)
            changes = item.get('changes', [])
            diffs = [{'path': c['path'], 'diff': c['diff']} for c in changes]
            if previous:
                diffs = [d for d in diffs if (d['path'], d['diff']) not in previous.diff]
            if diffs:
                patch['diff'] = diffs
        events.append(patch)
        return events
    if method in {'item/commandExecution/outputDelta', 'item/fileChange/outputDelta'}:
        return [{'t': 'tool.update', 'id': p['itemId'], 'output': p['delta']}]
    if method in {'process/outputDelta', 'command/exec/outputDelta'}:
        key = p['processHandle'] if method.startswith('process/') else p['processId']
        events = []
        if state is None or not any(b.id == key for b in state.blocks):
            events.append({'t': 'tool.start', 'id': key, 'title': key, 'kind': 'execute', 'status': 'in_progress'})
        return events+[{'t': 'tool.update', 'id': key, 'output': decoded_output}]
    if method == 'process/exited':
        return [{'t': 'tool.update', 'id': p['processHandle'],
                 'status': 'completed' if p['exitCode'] == 0 else 'failed',
                 'output': p['stdout']+p['stderr']}]
    if method == 'item/mcpToolCall/progress':
        return [{'t': 'tool.update', 'id': p['itemId'], 'title': p['message']}]
    if method == 'item/fileChange/patchUpdated':
        return [{'t': 'tool.update', 'id': p['itemId'],
                 'diff': [{'path': c['path'], 'diff': c['diff']} for c in p['changes']]}]
    if method == 'turn/plan/updated':
        return [{'t': 'plan.set', 'steps': [{'title': step['step'], 'status':
                {'pending': 'pending', 'inProgress': 'in_progress', 'completed': 'completed'}[step['status']]}
                for step in p['plan']]}]
    if method == 'turn/started':
        return [{'t': 'phase', 'phase': 'preparing'}]
    if method == 'thread/status/changed':
        status = p['status']['type']
        if status == 'active':
            # Do not regress streaming to preparing on approval flag updates.
            phase = state.agent_phase if state and state.agent_phase != 'idle' else 'preparing'
            return [{'t': 'phase', 'phase': phase}]
        if status == 'systemError':
            return [{'t': 'error', 'message': 'Codex 会话发生系统错误'}, {'t': 'turn.end', 'reason': 'error'}]
        return [{'t': 'phase', 'phase': 'idle'}]
    if method == 'thread/tokenUsage/updated':
        usage = p['tokenUsage']
        last = usage['last']
        return [{'t': 'usage', 'used': last['totalTokens'], 'size': usage.get('modelContextWindow') or 0,
                 'byCat': {k: last[k] for k in ('inputTokens', 'cachedInputTokens', 'outputTokens', 'reasoningOutputTokens')}}]
    if method == 'thread/name/updated':
        return [{'t': 'title', 'title': p['threadName']}] if p.get('threadName') is not None else []
    if method == 'turn/completed':
        turn = p['turn']
        events = [{'t': 'error', 'message': turn['error']['message']}] if turn.get('error') else []
        # 上游新增状态字符串时按异常收尾降级，而不是让 KeyError 炸掉适配线程。
        reason = {'completed': 'end_turn', 'interrupted': 'interrupted', 'failed': 'error'}.get(turn['status'], 'error')
        return events+[{'t': 'turn.end', 'reason': reason}]
    if method == 'error':
        events = [{'t': 'error', 'message': p['error']['message']}]
        return events if p['willRetry'] else events+[{'t': 'turn.end', 'reason': 'error'}]
    return []
