"""Offline synthetic probes for request preparation, search and document paging.

No model/network requests or user configuration reads. Temporary files and
session caches stay under the repository's ignored .codepulse directory.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch


def median_ms(function, samples=5):
    durations = []
    for _ in range(samples):
        started = time.perf_counter()
        function()
        durations.append((time.perf_counter() - started) * 1000)
    return round(statistics.median(durations), 3)


def search_probe(root):
    from codepulse.tool.search import grep_sync

    path = root / 'search.txt'
    path.write_text('needle\n' * 100, encoding='utf-8')
    args = {'path': str(path), 'pattern': 'needle'}
    result = {'direct_scan_p50_ms': median_ms(lambda: grep_sync(args))}
    options = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}
    result['python_startup_p50_ms'] = median_ms(lambda: subprocess.run(
        [sys.executable, '-c', 'pass'], capture_output=True, timeout=10, check=True, **options), samples=3)
    times = []
    try:
        for _ in range(3):
            started = time.perf_counter()
            completed = subprocess.run(
                [sys.executable, '-m', 'codepulse.tool._grep_worker'],
                input=json.dumps(args).encode('utf-8'), capture_output=True,
                timeout=10, check=True,
                **options,
            )
            assert not json.loads(completed.stdout)['is_error']
            times.append((time.perf_counter() - started) * 1000)
        result['worker_scan_p50_ms'] = round(statistics.median(times), 3)
        result['worker_samples_ms'] = [round(value, 3) for value in times]
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
        result['worker_status'] = 'unavailable_in_this_environment'
    return result


def document_probe(root):
    from docx import Document
    from codepulse.document_text import read_document
    from codepulse.tool.files import ReadFile

    document = Document()
    for index in range(1000):
        document.add_paragraph(f'paragraph {index}: document pagination benchmark')
    path = root / 'paging.docx'
    document.save(path)
    times = []
    with patch('codepulse.tool.files.read_document', wraps=read_document) as parser:
        for offset in (1, 201, 401, 601, 801):
            started = time.perf_counter()
            # Measure the same extraction/paging function directly. Starting
            # an asyncio Windows loop can require loopback sockets, which are
            # unavailable in some restricted audit environments.
            result = ReadFile._read_document(path, offset, 200)
            assert not result.is_error, result.code
            times.append((time.perf_counter() - started) * 1000)
    return {'pages': 5, 'parser_calls': parser.call_count,
            'total_ms': round(sum(times), 3), 'page_p50_ms': round(statistics.median(times), 3)}


def request_probe(root):
    from codepulse.compact.layer1 import deduplicate_results, offload_and_snip
    from codepulse.compact.state import SessionRuntime
    from codepulse.compact.token import estimate_request
    from codepulse.conversation import Conversation
    from codepulse.llm import Request, System, ToolUseBlock
    from codepulse.tool import new_default_registry

    conversation = Conversation()
    for index in range(25):
        conversation.add_user('请检查这一处实现。')
        conversation.add_assistant('正在检查', tool_uses=[
            ToolUseBlock(f'read-{index}', 'read', {'path': f'file-{index}.py'})])
        conversation.add_tool_result(f'read-{index}', f'file {index}:\n' + '代码与分析 abc def 123.\n' * 500)
        conversation.add_assistant('检查结果与改进建议。' * 25)
    runtime = SessionRuntime(root, 'synthetic')
    registry = new_default_registry(root)
    messages, _ = offload_and_snip(conversation.messages(), runtime)
    request = Request(messages=deduplicate_results(messages), tools=registry.definitions(),
                      system=System(stable='fixed instructions', environment='snapshot'))
    return {'messages': len(messages), 'estimated_input_tokens': estimate_request(request, conversation),
            'offload_copy_p50_ms': median_ms(lambda: offload_and_snip(conversation.messages(), runtime)),
            'dedup_once_p50_ms': median_ms(lambda: deduplicate_results(messages)),
            'estimate_once_p50_ms': median_ms(lambda: estimate_request(request, conversation)),
            'tool_definitions_once_p50_ms': median_ms(registry.definitions)}


def listing_probe(root):
    from codepulse.sessions import list_sessions, sessions_dir

    rows = []
    archive = '\n'.join(json.dumps({'role': role, 'content': 'synthetic benchmark',
                                    'ts': 1.0, 'created_at': 1.0})
                        for role in ('user', 'assistant')) + '\n'
    previous = 0
    for count in (10, 100, 500):
        for index in range(previous, count):
            folder = sessions_dir(root) / f'sample-{index:04d}'
            folder.mkdir(parents=True)
            (folder / 'conversation.jsonl').write_text(archive, encoding='utf-8')
        previous = count
        assert len(list_sessions(str(root))) == count
        rows.append({'sessions': count, 'warm_list_p50_ms': median_ms(lambda: list_sessions(str(root)))})
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--probe', choices=('all', 'request_prepare', 'document_paging',
                                          'sidebar_listing', 'single_file_search'), default='all')
    args = parser.parse_args()
    scratch = Path(__file__).resolve().parents[1] / '.codepulse'
    scratch.mkdir(exist_ok=True)
    old_cache = os.environ.get('CODEPULSE_CACHE_DIR')
    try:
        with tempfile.TemporaryDirectory(prefix='efficiency-audit-', dir=scratch) as temporary:
            root = Path(temporary).resolve()
            os.environ['CODEPULSE_CACHE_DIR'] = str(root / 'cache')
            result = {}
            for key, function in (
                ('request_prepare', lambda: request_probe(root)),
                ('document_paging', lambda: document_probe(root)),
                ('sidebar_listing', lambda: listing_probe(root)),
                ('single_file_search', lambda: search_probe(root)),
            ):
                if args.probe not in ('all', key):
                    continue
                result[key] = function()
                print(json.dumps({key: result[key]}, ensure_ascii=False), flush=True)
            if args.output:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    finally:
        if old_cache is None:
            os.environ.pop('CODEPULSE_CACHE_DIR', None)
        else:
            os.environ['CODEPULSE_CACHE_DIR'] = old_cache


if __name__ == '__main__':
    main()
