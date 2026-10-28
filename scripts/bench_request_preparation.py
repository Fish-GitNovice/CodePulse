"""Compare read-only request projection with whole-history copy isolation, offline.

The baseline uses the same spill and deduplication decisions but deep-copies
all messages before spilling and deduplicating. It is a controlled preparation
comparison, not a complete application latency or model billing benchmark.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import json
from pathlib import Path
import statistics
import tempfile
import time
import tracemalloc

from codepulse.compact import new_session_runtime
from codepulse.compact.layer1 import _repeat_references, deduplicate_results, offload_and_snip
from codepulse.llm import Message, ToolResultBlock, ToolUseBlock


def history_sample(reads, repeated):
    messages = [Message('user', '核对文件证据，不改写原文件。')]
    payload = 'Synthetic source: reference material. Preserve exact amounts and dates.\n' * 130
    for index in range(reads):
        ident = f'read-{index}'
        arguments = {'path': 'evidence.txt', 'offset': 0, 'limit': 200}
        messages.append(Message('assistant', '', tool_uses=[ToolUseBlock(ident, 'read', arguments)],
                                response_items=[{'type': 'function_call', 'call_id': ident,
                                                 'name': 'read', 'arguments': json.dumps(arguments)}]))
        messages.append(Message('user', '', tool_results=[ToolResultBlock(
            ident, payload if repeated else payload + f'\nUnique revision: {index}')]))
    return messages


def full_copy_deduplicate(messages):
    references = _repeat_references(messages)
    if not references:
        return messages
    projected = deepcopy(messages)
    for message in projected:
        for block in message.tool_results:
            if block.tool_use_id in references:
                block.content = references[block.tool_use_id]
    return projected


def measure(prepare, iterations):
    times = []
    for _ in range(iterations):
        started = time.perf_counter()
        prepare()
        times.append((time.perf_counter() - started) * 1000)
    tracemalloc.start()
    prepare()
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return {'median_ms': round(statistics.median(times), 3), 'peak_bytes': peak}


def run_benchmark(reads=60, iterations=40):
    rows = []
    with tempfile.TemporaryDirectory(prefix='codepulse-prepare-bench-') as folder:
        for repeated in (False, True):
            history = history_sample(reads, repeated)
            unchanged = deepcopy(history)
            old_runtime = new_session_runtime(Path(folder) / f'full-copy-{repeated}')
            new_runtime = new_session_runtime(Path(folder) / f'projection-{repeated}')
            def baseline():
                prepared, _ = offload_and_snip(deepcopy(history), old_runtime)
                return full_copy_deduplicate(prepared)
            def projected():
                prepared, _ = offload_and_snip(history, new_runtime)
                return deduplicate_results(prepared)
            assert baseline() == projected(), 'Preparation changed the model-visible evidence'
            rows.append({'scenario': 'repeated_reads' if repeated else 'distinct_reads',
                         'messages': len(history), 'tool_result_bytes': sum(
                             len(block.content.encode()) for m in history for block in m.tool_results),
                         'full_copy_baseline': measure(baseline, iterations),
                         'read_only_projection': measure(projected, iterations)})
            assert history == unchanged, 'Preparation modified persistent history'
    return {'scope': 'Synthetic warm local preparation only; same evidence, no model requests',
            'iterations': iterations, 'rows': rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--reads', type=int, default=60)
    parser.add_argument('--iterations', type=int, default=40)
    args = parser.parse_args()
    if not 1 <= args.reads <= 1000 or not 1 <= args.iterations <= 500:
        parser.error('reads must be 1..1000; iterations must be 1..500')
    result = run_benchmark(args.reads, args.iterations)
    text = json.dumps(result, ensure_ascii=False, indent=2) + '\n'
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding='utf-8')
    print(text)


if __name__ == '__main__':
    main()
