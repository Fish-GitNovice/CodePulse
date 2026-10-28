"""Offline runtime audit probes; no model requests or user settings are read.

Print observations rather than success assertions: these probes intentionally
exercise degradation paths. All runtime files live in a temporary directory.
"""
from __future__ import annotations

import asyncio
import gc
import json
from pathlib import Path
import statistics
import tempfile
import time
from types import SimpleNamespace

from codepulse.compact.layer1 import deduplicate_results, offload_and_snip
from codepulse.compact.manager import ContextManager, keep_start
from codepulse.compact.recovery import build_recovery_attachment
from codepulse.compact.state import RecoveryState, SessionRuntime
from codepulse.compact.token import message_units, request_overhead
from codepulse.config import ProviderConfig
from codepulse.conversation import Conversation
from codepulse.execution import ExecutionJournal
from codepulse.llm import Message, Request, StreamEnd, System, TextDelta, ToolCallComplete, ToolResultBlock, ToolUseBlock
from codepulse.llm.errors import PromptTooLongError
from codepulse.memory.automatic import AutomaticMemory, snapshot
from codepulse.prompt import build_system_prompt
from codepulse.stream_contract import initialState, reduce
from codepulse.tool import new_default_registry


def measure(function, samples=7):
    durations = []
    for _ in range(samples):
        started = time.perf_counter()
        function()
        durations.append((time.perf_counter() - started) * 1000)
    return {'median_ms': round(statistics.median(durations), 3), 'max_ms': round(max(durations), 3)}


def active_tool_turn():
    messages = [Message('user', 'ORIGINAL_REQUIREMENT')]
    for index in range(60):
        key = f't{index}'
        messages.extend([
            Message('assistant', '', tool_uses=[ToolUseBlock(key, 'read', {'path': f'f{index}.txt'})]),
            Message('user', '', tool_results=[ToolResultBlock(key, 'evidence ' + str(index) + ' ' + 'x' * 11980)]),
        ])
    return messages


async def context_probes(root):
    runtime = SessionRuntime(root, 'audit')
    class OfflineProvider:
        context_window = 200000
        async def stream(self, request):
            yield TextDelta('目标、约束、证据和待办的离线模拟摘要。')
            yield StreamEnd()
    provider = OfflineProvider()
    manager = ContextManager(provider, runtime)
    messages = active_tool_turn()
    projected, spilled = manager.prepare_messages(Conversation.from_messages(messages))
    compacted = await manager.acompact(Conversation.from_messages(messages), [], reason='auto')
    result = {'single_active_turn': {
        'messages': len(messages), 'estimated_tokens': sum(map(message_units, messages)),
        'projected_tokens': sum(map(message_units, projected)), 'offloaded_results': spilled,
        'keep_start': keep_start(messages), 'compacted': compacted, 'reason': manager.last_error,
    }}
    attempts = []

    async def summary(text):
        attempts.append(text)
        if len(attempts) == 1:
            raise PromptTooLongError('offline simulated size rejection')
        return 'OFFLINE_SUMMARY_OF_THIS_PART'

    manager._summary_once = summary
    await manager.request_summary([
        Message('user', 'MUST_KEEP_ORIGINAL_REQUIREMENT'), Message('assistant', 'ack'),
        Message('user', 'LATER_DETAIL'), Message('assistant', 'done'),
    ])
    result['summary_retry'] = {
        'original_requirement_present_in_each_chunk': ['MUST_KEEP_ORIGINAL_REQUIREMENT' in text for text in attempts],
        'all_source_markers_covered_after_retry': all(
            any(marker in text for text in attempts[1:])
            for marker in ('MUST_KEEP_ORIGINAL_REQUIREMENT', 'LATER_DETAIL')),
    }
    separate = ContextManager(provider, runtime, summary_provider=SimpleNamespace(context_window=8000))
    result['separate_summary_window'] = {
        'main_window': 200000, 'summary_window': 8000, 'output_budget': separate.summary_output_budget,
    }
    journal = ExecutionJournal(root, directory=root / 'executions')
    run_id = journal.begin([], {})
    journal.intent(run_id, ToolCallComplete('call_0', 'read', {'path': 'a.txt'}), True)
    try:
        journal.intent(run_id, ToolCallComplete('call_0', 'read', {'path': 'b.txt'}), True)
    except Exception as exc:
        result['journal_rejects_deliberately_duplicate_id'] = {'error': type(exc).__name__, 'detail': str(exc)}
    prepared, _ = offload_and_snip(messages, runtime)
    result['history_preparation'] = {
        'characters': sum(len(m.content) + sum(len(r.content) for r in m.tool_results) for m in messages),
        'offload_cached': measure(lambda: offload_and_snip(messages, runtime)),
        'deduplicate': measure(lambda: deduplicate_results(prepared)),
        'estimate_tokens': measure(lambda: sum(map(message_units, prepared))),
    }
    return result


async def adapter_probe():
    from codepulse.llm.openai_compat_provider import OpenAICompatProvider

    class Stream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def __aiter__(self):
            return self.items()

        async def items(self):
            call = SimpleNamespace(index=0, id=None, function=SimpleNamespace(
                name='read', arguments='{"path":"README.md"}'))
            delta = SimpleNamespace(content=None, tool_calls=[call])
            yield SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason='tool_calls')], usage=None)

    async def create(**kwargs):
        return Stream()

    provider = OpenAICompatProvider(ProviderConfig('offline-audit', 'openai-compat', 'not-a-real-key', 'test-model'))
    await provider._client.close()
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    ids = []
    for _ in range(2):
        events = [event async for event in provider.stream(Request(messages=[Message('user', 'test')]))]
        ids.append(next(event.tool_id for event in events if isinstance(event, ToolCallComplete)))
    return ids


async def memory_probe():
    attempts = 0

    def failing_provider(config):
        nonlocal attempts
        attempts += 1
        raise ValueError('offline persistent initialization failure')

    service = AutomaticMemory(SimpleNamespace(), ProviderConfig(
        'offline-audit', 'openai-compat', 'not-a-real-key', 'test-model'), provider_factory=failing_provider)
    started = time.perf_counter()
    try:
        service.submit(SimpleNamespace(messages=lambda: [Message('user', 'remember my preference')]))
        await asyncio.sleep(1)
    finally:
        await service.close()
    text = '以后请始终保留我的原始格式。' + '资料' * 4000 + 'ENDING'
    retained = snapshot(SimpleNamespace(messages=lambda: [Message('user', text)]))
    return {'elapsed_ms': round((time.perf_counter() - started) * 1000, 2),
            'initialization_attempts': attempts, 'external_requests': 0,
            'preference_at_start_of_long_input_preserved': '以后请始终保留我的原始格式' in retained}


def reducer_probe():
    samples = []
    for count in (1000, 5000, 10000, 20000):
        state = reduce(initialState, {'t': 'turn.start', 'turnId': 'audit'})
        started = time.perf_counter()
        for _ in range(count):
            state = reduce(state, {'t': 'text.delta', 'itemId': 'a', 'text': 'abcd'})
        samples.append({'events': count, 'elapsed_ms': round((time.perf_counter() - started) * 1000, 2),
                        'retained_deliveries': len(state.deliveries)})
        del state
        gc.collect()
    return samples


async def main():
    with tempfile.TemporaryDirectory(prefix='codepulse-runtime-audit-') as directory:
        root = Path(directory)
        result = await context_probes(root)
        result['missing_id_adapter'] = await adapter_probe()
        result['automatic_memory'] = await memory_probe()
        result['stream_reducer'] = reducer_probe()
        core = build_system_prompt()
        definitions = new_default_registry(root).definitions()
        recovery = build_recovery_attachment(RecoveryState(), definitions)
        empty_recovery = build_recovery_attachment(RecoveryState(), [])
        result['fixed_prompt'] = {'characters': len(core), 'utf8_bytes': len(core.encode('utf-8')),
                                  'tools': len(definitions), 'estimated_overhead_tokens': request_overhead(
                                      Request(messages=[], tools=definitions, system=System(stable=core)))}
        result['compaction_recovery'] = {
            'tool_index_characters': len(recovery) - len(empty_recovery),
            'tool_index_estimated_tokens': message_units(Message('user', recovery))
                - message_units(Message('user', empty_recovery)),
        }
    print(json.dumps(result, ensure_ascii=True, indent=2))


if __name__ == '__main__':
    asyncio.run(main())
