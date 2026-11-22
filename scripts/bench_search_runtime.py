"""Offline comparison: one-shot search worker versus the reusable tool path."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
from unittest.mock import Mock, patch

from codepulse.tool import search, search_worker
from codepulse.tool.search_cache import FileListCache


async def measure(root, args):
    options = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}
    once = []
    expected = None
    for _ in range(3):
        started = time.perf_counter()
        completed = await asyncio.to_thread(subprocess.run,
            [sys.executable, '-m', 'codepulse.tool._grep_worker'],
            input=json.dumps({**args, 'base': str(root)}).encode('utf-8'), capture_output=True, timeout=20, check=True, **options)
        expected = json.loads(completed.stdout)
        assert not expected['is_error']
        once.append((time.perf_counter() - started) * 1000)
    pool = search_worker.SearchPool()
    load = Mock(wraps=search._iter_files_uncached)
    spawn = Mock(wraps=subprocess.Popen)
    try:
        with patch.object(search, 'file_lists', FileListCache()), \
                patch.object(search, '_iter_files_uncached', load), \
                patch.object(search_worker, 'search_pool', lambda: pool), \
                patch.object(search_worker.subprocess, 'Popen', spawn):
            tool = search.Grep(root)
            started = time.perf_counter()
            result = await asyncio.wait_for(tool.execute(args), timeout=20)
            cold_ms = (time.perf_counter() - started) * 1000
            assert not result.is_error and result.content == expected['content']
            warm = []
            for _ in range(8):
                started = time.perf_counter()
                result = await asyncio.wait_for(tool.execute(args), timeout=20)
                assert not result.is_error and result.content == expected['content']
                warm.append((time.perf_counter() - started) * 1000)
            return {'one_shot_p50_ms': round(statistics.median(once), 3),
                    'reusable_first_ms': round(cold_ms, 3),
                    'reusable_warm_p50_ms': round(statistics.median(warm), 3),
                    'reusable_warm_samples_ms': [round(value, 3) for value in warm],
                    'processes_for_9_tool_calls': spawn.call_count,
                    'search_workers_for_9_tool_calls': sum(
                        'codepulse.tool._grep_worker' in call.args[0] for call in spawn.call_args_list),
                    'directory_enumerations_for_9_tool_calls': load.call_count}
    finally:
        pool.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    scratch = Path(__file__).resolve().parents[1] / '.codepulse'
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='search-runtime-bench-', dir=scratch) as name:
        root = Path(name).resolve()
        options = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}
        # A nested fixture repository keeps the parent project's ignore rules
        # from excluding our temporary files under .codepulse.
        subprocess.run(['git', '-C', str(root), 'init'], capture_output=True, check=True, **options)
        for index in range(300):
            path = root / f'sub-{index % 12}' / f'file-{index:03d}.txt'
            path.parent.mkdir(exist_ok=True)
            path.write_text(f'fixture {index}\nneedle-{index}\n', encoding='utf-8')
        result = {}
        for kind, path in (('single_file', root / 'sub-7/file-199.txt'), ('directory_300_files', root)):
            result[kind] = asyncio.run(measure(root, {'path': str(path), 'pattern': 'needle-199'}))
            print(json.dumps({kind: result[kind]}), flush=True)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
