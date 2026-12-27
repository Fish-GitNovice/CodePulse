"""Local lookup recovers without discarding evidence or widening permissions."""
import asyncio
import json
from pathlib import Path

from codepulse.agent.tool_loading import ToolLoading
from codepulse.tool import search


def test_find_streams_matches_without_materializing_whole_tree(tmp_path, monkeypatch):
    visited = []
    def walk(root, **kwargs):
        for i in range(1000):
            visited.append(i)
            yield root / f'{i}.txt'
    monkeypatch.setattr(search, '_iter_files_uncached', walk)
    result = search.Glob(tmp_path)._search(tmp_path, '*.txt')
    assert not result.is_error and len(visited) == search.MAX_RESULTS + 1
    assert 'truncated' in result.content
    assert '更小的 path' in result.content


def test_scan_budget_returns_partial_evidence_and_continuation(tmp_path, monkeypatch):
    (tmp_path / 'found.txt').write_text('data')
    def walk(root, *, budget):
        yield root / 'found.txt'
        budget.reasons.add('扫描时间预算')
    monkeypatch.setattr(search, '_iter_files_uncached', walk)
    result = search.Glob(tmp_path)._search(tmp_path, '*.txt')
    assert not result.is_error and 'found.txt' in result.content
    assert '已扫描部分' in result.content and '继续' in result.content


def test_inaccessible_subdirectory_does_not_abort_other_folders(tmp_path, monkeypatch):
    blocked = tmp_path / 'blocked'
    blocked.mkdir()
    good = tmp_path / 'good'
    good.mkdir()
    (good / 'target.txt').write_text('needle')
    original = search.os.scandir
    def scandir(path):
        if Path(path) == blocked:
            raise PermissionError('not readable')
        return original(path)
    monkeypatch.setattr(search.os, 'scandir', scandir)
    result = search.Glob(tmp_path)._search(tmp_path, '**/*.txt')
    assert not result.is_error and 'good/target.txt' in result.content
    assert '无法访问' in result.content and '已扫描部分' in result.content


def test_expired_budget_stops_traversal(tmp_path, monkeypatch):
    budget = search.ScanBudget(deadline=0)
    assert list(search.iter_files(tmp_path, budget=budget)) == []
    assert '扫描时间预算' in budget.reasons


def test_missing_and_empty_lookup_are_observations_with_next_steps(tmp_path):
    for tool in [search.Glob(tmp_path), search.Grep(tmp_path)]:
        for path in ['.', 'missing']:
            result = asyncio.run(tool.execute({'pattern': '*.txt' if tool.name == 'find' else 'needle', 'path': path}))
            assert '继续' in result.content
            if path == 'missing':
                assert result.is_error and result.code == 'file_not_found'
            else:
                assert not result.is_error and '未找到匹配' in result.content


def test_unavailable_tool_name_falls_back_only_to_authorized_catalog():
    loading = ToolLoading()
    allowed = [{'name': 'read', 'description': 'read files'}, {'name': 'find', 'description': 'find files'}]
    partial = loading.discover({'names': ['read', 'invented_or_filtered']}, allowed)
    partial_data = json.loads(partial.content)
    assert not partial.is_error and partial_data['full_fallback'] is False
    assert partial_data['loaded'] == ['read']
    assert 'invented_or_filtered' not in partial.content

    result = loading.discover({'names': ['invented_or_filtered']}, allowed)
    data = json.loads(result.content)
    assert not result.is_error and data['full_fallback']
    assert data['loaded'] == ['find', 'read']
    assert 'invented_or_filtered' not in result.content
    assert loading.loaded.issuperset({'find', 'read'})


def test_locked_file_does_not_discard_other_text_matches(tmp_path, monkeypatch):
    blocked, good = tmp_path / 'a.txt', tmp_path / 'b.txt'
    blocked.write_text('locked')
    good.write_text('needle')
    attempted = []

    def open_file(path, *args, **kwargs):
        attempted.append(Path(path))
        if Path(path) == blocked:
            raise PermissionError('file locked')
        return open(path, *args, **kwargs)

    monkeypatch.setattr(search, 'open', open_file, raising=False)
    result = search.grep_sync({'path': str(tmp_path), 'base': str(tmp_path), 'pattern': 'needle'},
                              [str(blocked), str(good)])
    assert attempted == [blocked, good]
    assert not result.is_error and 'b.txt:1:needle' in result.content
    assert result.truncated
    assert '可读部分' in result.content and 'truncated' in result.content


def test_grep_sync_skips_corrupt_utf8_with_explicit_notice_and_keeps_valid_matches(tmp_path):
    bad = tmp_path / 'bad_bytes.csv'
    good = tmp_path / 'good.csv'
    bad.write_bytes(b'id,note\n1,needle\n2,\xff\n')
    good.write_text('id,note\n1,needle\n', encoding='utf-8')
    result = search.grep_sync({'path': str(tmp_path), 'base': str(tmp_path), 'pattern': 'needle'})
    assert not result.is_error
    assert 'good.csv:2:1,needle' in result.content
    assert 'bad_bytes.csv' in result.content and '[decode_error:' in result.content
    assert '\ufffd' not in result.content
