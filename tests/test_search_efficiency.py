"""Search freshness, reusable subprocesses, cancellation and recovery."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
import subprocess
import threading
import time
from unittest.mock import Mock

import pytest

from codepulse.tool import search
from codepulse.tool.search_cache import FileListCache
from codepulse.tool import search_worker


def test_brace_segments_are_bounded_and_preserve_literal_names():
    assert search.matches('src/a.py', '{src,test}/*.{py,ts}')
    assert search.matches('{alpha,beta}.json', '**/{alpha,beta}.json')
    assert not search.matches('a.py', '{a,}.py')
    assert not search.matches('a.py', '{a,{b,c}}.py')
    assert not search.matches('a.py', '{a,' + 'b,' * 15 + 'c}.py')
    assert not search.matches('src/x/a.py', '{src,test}/*.{py,ts}')


@pytest.mark.parametrize('mode', ['symbols', 'references'])
def test_find_and_line_anchored_symbol_search_agree(tmp_path, mode):
    (tmp_path / 'src').mkdir()
    for path in ('src/alpha.py', 'beta.py', 'other.py'):
        (tmp_path / path).write_text('# header\ndef locate():\n    pass\n', encoding='utf8')
    pattern = '**/{alpha,beta}.py'
    found = search.Glob(tmp_path)._search(tmp_path, pattern)
    args = {'path': str(tmp_path), 'glob': pattern, 'pattern': '^def locate[(][)]:$', mode: True}
    for result in (found, search.grep_sync(args)):
        assert 'alpha.py' in result.content and 'beta.py' in result.content
        assert 'other.py' not in result.content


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


def test_plain_search_skips_git_but_nested_worktrees_still_use_it(tmp_path, monkeypatch):
    monkeypatch.delenv('GIT_DIR', raising=False)
    monkeypatch.delenv('GIT_WORK_TREE', raising=False)
    nested = tmp_path / 'sub'
    nested.mkdir()
    path = nested / 'plain.txt'
    path.write_text('text', encoding='utf-8')
    run = Mock(wraps=subprocess.run)
    monkeypatch.setattr(search.subprocess, 'run', run)
    assert list(search._iter_files_uncached(nested, budget=search.ScanBudget())) == [path]
    assert list(search._iter_files_uncached(nested)) == [path]
    run.assert_not_called()

    marker = tmp_path / '.git'
    marker.write_text('gitdir: ../metadata\n', encoding='utf-8')
    assert search._may_be_git_worktree(nested)
    marker.unlink()
    git(tmp_path, 'init')
    (tmp_path / '.gitignore').write_text('plain.txt\n', encoding='utf-8')
    run.reset_mock()
    assert list(search._iter_files_uncached(nested, budget=search.ScanBudget())) == []
    assert run.call_count == 1 and 'ls-files' in run.call_args.args[0]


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


@pytest.mark.skipif(os.name != 'posix', reason='Exercises the POSIX directory clock-tick guard')
def test_same_tick_membership_change_invalidates_listing(tmp_path, cached_search, monkeypatch):
    from codepulse.tool import search_cache

    (tmp_path / 'old.txt').write_text('old', encoding='utf-8')
    stamp = search_cache._stamp
    fixed = (time.time_ns(), 1, 4096, 1)
    monkeypatch.setattr(search_cache, '_stamp', lambda path: fixed if path == tmp_path else stamp(path))
    assert [p.name for p in search.iter_files(tmp_path)] == ['old.txt']
    assert [p.name for p in search.iter_files(tmp_path)] == ['old.txt']
    assert cached_search.call_count == 1
    (tmp_path / 'old.txt').rename(tmp_path / 'new.txt')
    assert [p.name for p in search.iter_files(tmp_path)] == ['new.txt']
    assert cached_search.call_count == 2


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
    assert result.is_error and result.code == 'file_not_found' and '继续' in result.content and not pool.workers


def test_subdirectory_search_reuses_fresh_ancestor_cache(tmp_path, cached_search):
    sub = tmp_path / 'pkg' / 'sub'
    sub.mkdir(parents=True)
    target = sub / 'mod.py'
    target.write_text('needle', encoding='utf-8')
    other = tmp_path / 'root.py'
    other.write_text('other', encoding='utf-8')
    assert set(search.iter_files(tmp_path, budget=search.ScanBudget())) == {target, other}
    assert cached_search.call_count == 1
    assert list(search.iter_files(sub, budget=search.ScanBudget())) == [target]
    assert cached_search.call_count == 1


def test_truncated_or_nested_git_subdirectory_does_not_reuse_ancestor_cache(tmp_path, monkeypatch):
    cache = FileListCache(ttl=30)
    monkeypatch.setattr(search, 'file_lists', cache)
    sub = tmp_path / 'sub'
    sub.mkdir()
    a = tmp_path / 'a.txt'
    b = sub / 'b.txt'
    a.write_text('1', encoding='utf-8')
    b.write_text('2', encoding='utf-8')
    # Truncated parent listing (limit=1) must not be sliced for subdirectories.
    listed = cache.files(tmp_path, lambda _r: [a, b], ignored=search.IGNORED_DIRS, limit=1)
    assert listed == (a,)
    sub_calls = Mock(return_value=[b])
    assert cache.files(sub, sub_calls, ignored=search.IGNORED_DIRS, limit=10) == (b,)
    assert sub_calls.call_count == 1

    # Nested .git boundary must also isolate subdirectory listing.
    nested = tmp_path / 'nested_repo'
    (nested / '.git').mkdir(parents=True)
    c = nested / 'c.txt'
    c.write_text('3', encoding='utf-8')
    cache.files(tmp_path, lambda _r: [a, b], ignored=search.IGNORED_DIRS, limit=10)
    nested_calls = Mock(return_value=[c])
    assert cache.files(nested, nested_calls, ignored=search.IGNORED_DIRS, limit=10) == (c,)
    assert nested_calls.call_count == 1


def test_grep_overlaps_worker_warm_with_collection(tmp_path, monkeypatch, pool):
    target = tmp_path / 'a.py'
    target.write_text('hit_token', encoding='utf-8')
    warm_started = threading.Event()
    collect_entered = threading.Event()
    overlapped = False

    orig_warm = pool.warm

    def tracked_warm():
        warm_started.set()
        collect_entered.wait(timeout=1.0)
        return orig_warm()

    orig_iter = search.iter_files

    def tracked_iter(*args, **kwargs):
        collect_entered.set()
        if warm_started.wait(timeout=1.0):
            nonlocal overlapped
            overlapped = True
        return orig_iter(*args, **kwargs)

    monkeypatch.setattr(pool, 'warm', tracked_warm)
    monkeypatch.setattr(search, 'iter_files', tracked_iter)
    result = asyncio.run(search.Grep(tmp_path).execute({'path': str(tmp_path), 'pattern': 'hit_token'}))
    assert not result.is_error and 'hit_token' in result.content
    assert overlapped


@pytest.mark.parametrize(("pattern", "expected"), [
    ("needle", "needle"), ("^needle.*", "needle"), ("nee.le", "nee"),
    ("a?needle", ""), ("ab{0,2}needle", "a"), ("x|needle", ""),
    ("(?i)NEEDLE", ""), (r"\bneedle", ""), ("needle*", "needl"),
])
def test_required_literal_does_not_exclude_optional_or_alternate_matches(pattern, expected):
    assert search._required_prefix(pattern) == expected


def test_mixed_search_prefilters_negative_files_but_keeps_order_and_warnings(tmp_path, monkeypatch, pool):
    paths = []
    for name, data in [
        ("folder/a.py", b"needle\n"),
        ("large.py", b"needle\n" + b"z" * search.MAX_CONTENT + b"\nneedle beyond limit"),
        ("folder/b.py", b"not present"),
        ("folder/bad.py", b"\xffmissing"),
        ("ignored.txt", b"needle"),
        ("other file.py", b"needle\n"),
    ]:
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(data)
        paths.append(path)
    monkeypatch.setattr(search, "iter_files", lambda *a, **kw: iter(paths))
    monkeypatch.setattr(search, "_RG_FILE_THRESHOLD", 2)
    args = dict(path=str(tmp_path), pattern="needle", glob="**/*.py")
    result = asyncio.run(search.Grep(tmp_path).execute(args))
    assert result.truncated and "beyond limit" not in result.content
    assert "ignored.txt" not in result.content
    assert "decode_error" in result.content and "bad.py" in result.content
    assert result.content.splitlines()[:3] == [
        "folder/a.py:1:needle", "large.py:1:needle", "other file.py:1:needle",
    ]


def test_misses_still_observe_scan_limit(tmp_path, monkeypatch):
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    first.write_text("no match")
    second.write_text("needle")
    monkeypatch.setattr(search, "MAX_SCAN_FILES", 1)
    result = search.grep_sync(dict(path=str(tmp_path), pattern="needle"), [str(first), str(second)])
    assert result.truncated and "second.txt" not in result.content


def test_inspection_environment_disables_optional_git_locks_and_preserves_cache(tmp_path, cached_search):
    import shutil
    from codepulse.git_safety import inspection_environment
    from codepulse.prompt.environment import gather_environment

    assert inspection_environment()['GIT_OPTIONAL_LOCKS'] == '0'
    if not shutil.which('git'):
        pytest.skip('requires Git')
    git(tmp_path, 'init')
    tracked = tmp_path / 'tracked.txt'
    tracked.write_text('hello', encoding='utf-8')
    git(tmp_path, 'add', 'tracked.txt')
    assert list(search.iter_files(tmp_path, budget=search.ScanBudget())) == [tracked]
    assert cached_search.call_count == 1
    assert gather_environment('v5', 'test', tmp_path).git_status == '1 个文件有改动'
    assert list(search.iter_files(tmp_path, budget=search.ScanBudget())) == [tracked]
    assert cached_search.call_count == 1
