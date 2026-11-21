"""Search freshness, reusable subprocesses, cancellation and recovery."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import threading
import time
from unittest.mock import Mock

import pytest

from codepulse.tool import search
from codepulse.tool.search_cache import FileListCache
from codepulse.tool import search_worker


@pytest.fixture
def cached_search(monkeypatch):
    monkeypatch.setattr(search, 'file_lists', FileListCache(ttl=30))
    original = search._iter_files_uncached
    loader = Mock(wraps=original)
    monkeypatch.setattr(search, '_iter_files_uncached', loader)
    return loader


@pytest.fixture
def pool(monkeypatch):
    instance = search_worker.SearchPool()
    monkeypatch.setattr(search_worker, 'search_pool', lambda: instance)
    yield instance
    instance.close()


def git(root, *args):
    return subprocess.run(['git', '-C', str(root), *args], capture_output=True, check=True)


def test_find_streams_while_content_search_reuses_listing_and_reads_fresh_contents(tmp_path, cached_search):
    path = tmp_path / 'sample.txt'
    path.write_text('first', encoding='utf-8')
    assert 'sample.txt' in search.Glob(tmp_path)._search(tmp_path, '*.txt').content
    assert 'first' in search.grep_sync({'path': str(tmp_path), 'pattern': 'first'}).content
    path.write_text('second', encoding='utf-8')
    assert 'second' in search.grep_sync({'path': str(tmp_path), 'pattern': 'second'}).content
    # 清单只枚举一次：Glob 与两次 grep 共用同一份缓存清单（文件更新不改目录
    # 指纹，清单本就与内容无关）；grep 的子进程每次都按路径读当前内容，所以
    # "second" 仍然新鲜。新文件/删除的失效刷新由上一条测试覆盖。
    assert cached_search.call_count == 1


def test_new_file_in_existing_empty_directory_and_deletion_are_immediate(tmp_path, cached_search):
    nested = tmp_path / 'empty/deep'
    nested.mkdir(parents=True)
    assert list(search.iter_files(tmp_path)) == []
    path = nested / 'new.txt'
    path.write_text('new', encoding='utf-8')
    assert list(search.iter_files(tmp_path)) == [path]
    path.unlink()
    assert list(search.iter_files(tmp_path)) == []
    assert cached_search.call_count == 3


def test_nested_ignore_rules_index_and_info_exclude_invalidate(tmp_path, cached_search):
    git(tmp_path, 'init')
    nested = tmp_path / 'sub'
    nested.mkdir()
    path = nested / 'visible.txt'
    path.write_text('text', encoding='utf-8')
    ignore = nested / '.gitignore'
    ignore.write_text('*.none\n', encoding='utf-8')
    assert path in list(search.iter_files(tmp_path))
    ignore.write_text('*.txt\n', encoding='utf-8')
    assert path not in list(search.iter_files(tmp_path))
    git(tmp_path, 'add', '-f', 'sub/visible.txt')
    assert path in list(search.iter_files(tmp_path))
    other = tmp_path / 'other.txt'
    other.write_text('other', encoding='utf-8')
    assert other in list(search.iter_files(tmp_path))
    (tmp_path / '.git/info/exclude').write_text('other.txt\n', encoding='utf-8')
    assert other not in list(search.iter_files(tmp_path))
    assert cached_search.call_count == 5


def test_cache_expiry_and_root_isolation(tmp_path, monkeypatch):
    clock = [100.]
    monkeypatch.setattr('codepulse.tool.search_cache.time.monotonic', lambda: clock[0])
    cache = FileListCache(ttl=2, capacity=1)
    roots = [tmp_path / name for name in ('one', 'two')]
    for root in roots:
        root.mkdir()
    loader = Mock(return_value=[])
    def read(root):
        return cache.files(root, loader, ignored=search.IGNORED_DIRS, limit=100)
    read(roots[0]); read(roots[0])
    assert loader.call_count == 1
    clock[0] += 3
    read(roots[0])
    assert loader.call_count == 2
    read(roots[1]); read(roots[0])
    assert loader.call_count == 4 and len(cache.entries) == 1


def test_concurrent_listing_only_loads_once(tmp_path):
    cache = FileListCache(ttl=30)
    def load(_root):
        time.sleep(.03)
        return []
    loader = Mock(side_effect=load)
    with ThreadPoolExecutor(max_workers=6) as executor:
        futures = [executor.submit(cache.files, tmp_path, loader,
                                   ignored=search.IGNORED_DIRS, limit=100) for _ in range(6)]
        assert all(f.result(timeout=5) == () for f in futures)
    assert loader.call_count == 1


def test_large_tree_does_not_keep_unbounded_directory_fingerprints(tmp_path):
    (tmp_path / 'one/two').mkdir(parents=True)
    cache = FileListCache(max_directories=1)
    loader = Mock(return_value=[])
    for _ in range(2):
        cache.files(tmp_path, loader, ignored=search.IGNORED_DIRS, limit=100)
    assert loader.call_count == 2


def test_changed_symlink_never_uses_cached_authority(tmp_path, cached_search):
    project = tmp_path / 'project'
    project.mkdir()
    (project / 'inside.txt').write_text('safe', encoding='utf-8')
    outside = tmp_path / 'secret.txt'
    outside.write_text('secret', encoding='utf-8')
    assert len(list(search.iter_files(project))) == 1
    (project / 'inside.txt').unlink()
    try:
        (project / 'inside.txt').symlink_to(outside)
    except OSError:
        pytest.skip('symlink creation unavailable')
    assert list(search.iter_files(project)) == []


def test_worker_reused_across_asyncio_loops_and_results_match_python_regex(tmp_path, pool):
    path = tmp_path / '中文.txt'
    path.write_text('hello\n你好123\nhello again', encoding='utf-8')
    args = {'path': str(path), 'pattern': r'(?<=你好)\d+'}
    # 与 Grep 工具一致地带上 base，结果路径口径（相对 cwd）才能对齐比较
    expected = search.grep_sync({**args, 'base': str(tmp_path)})
    first = asyncio.run(search.Grep(tmp_path).execute(args))
    process = pool.workers[0].process
    second = asyncio.run(search.Grep(tmp_path).execute(args))
    assert first == second == expected
    path.write_text('你好456', encoding='utf-8')
    fresh = asyncio.run(search.Grep(tmp_path).execute(args))
    assert not fresh.is_error and '你好456' in fresh.content and '你好123' not in fresh.content
    assert len(pool.workers) == 1 and pool.workers[0].process is process


def test_dead_worker_is_replaced_for_next_call(tmp_path, pool):
    path = tmp_path / 'file.txt'
    path.write_text('needle', encoding='utf-8')
    args = {'path': str(path), 'pattern': 'needle'}
    assert not asyncio.run(search.Grep(tmp_path).execute(args)).is_error
    old = pool.workers[0].process
    old.kill(); old.wait(timeout=5)
    assert not asyncio.run(search.Grep(tmp_path).execute(args)).is_error
    assert pool.workers[0].process is not old


def test_parallel_searches_are_bounded_and_responses_do_not_mix(tmp_path, pool):
    paths = []
    for index in range(8):
        path = tmp_path / f'{index}.txt'
        path.write_text(f'unique-{index}', encoding='utf-8')
        paths.append(path)
    async def run():
        return await asyncio.gather(*(pool.execute({'path': str(path), 'pattern': 'unique'}, [str(path)])
                                      for path in paths))
    results = asyncio.run(run())
    assert len(pool.workers) <= pool.capacity
    assert all(not result.is_error and f'unique-{index}' in result.content
               for index, result in enumerate(results))


def test_cancel_running_regex_and_queued_job_then_recover(tmp_path):
    pool = search_worker.SearchPool(capacity=1)
    bad = tmp_path / 'bad.txt'
    good = tmp_path / 'good.txt'
    bad.write_text('a' * 120 + '!', encoding='utf-8')
    good.write_text('needle', encoding='utf-8')
    async def run():
        args = {'path': str(good), 'pattern': 'needle'}
        assert not (await pool.execute(args, [str(good)])).is_error
        process = pool.workers[0].process
        running = asyncio.create_task(pool.execute({'path': str(bad), 'pattern': '(a+)+$'}, [str(bad)]))
        await asyncio.sleep(.1)
        queued = asyncio.create_task(pool.execute(args, [str(good)]))
        await asyncio.sleep(.05)
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        deadline = time.monotonic() + 3
        while process.poll() is None and time.monotonic() < deadline:
            await asyncio.sleep(.01)
        assert process.poll() is not None
        assert not (await asyncio.wait_for(pool.execute(args, [str(good)]), 15)).is_error
        assert len(pool.workers) == 1 and pool.workers[0].process is not process
    try:
        asyncio.run(run())
    finally:
        pool.close()


def test_cancellation_during_process_creation_cannot_leak(tmp_path, monkeypatch, pool):
    created, release = threading.Event(), threading.Event()
    original = subprocess.Popen
    processes = []
    def spawn(*args, **kwargs):
        process = original(*args, **kwargs)
        processes.append(process)
        created.set()
        assert release.wait(timeout=5)
        return process
    monkeypatch.setattr(search_worker.subprocess, 'Popen', spawn)
    path = tmp_path / 'file.txt'
    path.write_text('needle', encoding='utf-8')
    async def run():
        task = asyncio.create_task(pool.execute({'path': str(path), 'pattern': 'needle'}, [str(path)]))
        assert await asyncio.to_thread(created.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
    try:
        asyncio.run(run())
        assert processes and all(p.poll() is not None for p in processes)
    finally:
        release.set()


def test_idle_workers_release_processes(tmp_path):
    pool = search_worker.SearchPool(idle_seconds=.2)
    path = tmp_path / 'file.txt'
    path.write_text('needle', encoding='utf-8')
    try:
        asyncio.run(pool.execute({'path': str(path), 'pattern': 'needle'}, [str(path)]))
        process = pool.workers[0].process
        deadline = time.monotonic() + 3
        while process.poll() is None and time.monotonic() < deadline:
            time.sleep(.01)
        assert process.poll() is not None and not pool.workers
    finally:
        pool.close()


def test_denied_path_never_starts_a_worker(tmp_path, pool):
    result = asyncio.run(search.Grep(tmp_path).execute({'path': str(tmp_path.parent / 'other'), 'pattern': 'x'}))
    assert result.code == 'path_outside_project' and not pool.workers


def test_missing_directory_returns_next_step_without_starting_a_worker(tmp_path, pool):
    result = asyncio.run(search.Grep(tmp_path).execute({'path': str(tmp_path / 'missing'), 'pattern': 'x'}))
    assert not result.is_error and '继续' in result.content and not pool.workers
