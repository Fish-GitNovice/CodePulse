"""检查点锚点与改动摘要：编辑消息确认框的数据来源。

回归口径（2026-11 引入 message_count 后）：

- `snapshot_for_history_index` 按"检查点创建时的消息条数"定位锚点，不再
  沿消息链读盘数数；
- 旧索引（无 message_count）第一次访问时沿链补数并回写，下一次 save()
  落盘后即完成迁移；
- `summarize_changes` 只读比对备份与磁盘，行数口径与确认框展示一致；
  内容相同（含文件已被还原）的不列。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import time

import pytest

from codepulse.agent.plan import PlanStore
from codepulse.filehistory import FileHistory
from codepulse.llm import Message, ToolResultBlock


def make_history(root: Path) -> FileHistory:
    (root / 'a.txt').write_text('hello', encoding='utf-8')
    history = FileHistory(root, 'anchor-test')
    history.track_edit('a.txt')
    history.make_snapshot([Message(role='user', content='hi')], 'hi')
    return history


def test_snapshot_for_history_index_uses_persisted_count(tmp_path):
    history = make_history(tmp_path)
    assert history.snapshots[0].message_count == 1
    assert history.snapshot_for_history_index(0) == 0  # 已入列补建的兜底
    assert history.snapshot_for_history_index(1) == 0
    assert history.snapshot_for_history_index(9) is None
    # 新实例从 checkpoints.json 读回，无需补数
    assert FileHistory(tmp_path, 'anchor-test').snapshot_for_history_index(0) == 0


def test_legacy_snapshot_resolves_count_via_chain_and_writes_back(tmp_path):
    history = make_history(tmp_path)
    for snapshot in history.snapshots:
        snapshot.message_count = None  # 模拟旧索引
    assert history.snapshot_for_history_index(0) == 0
    assert history.snapshots[0].message_count == 1  # 解析结果回写内存
    history.save()
    assert FileHistory(tmp_path, 'anchor-test').snapshots[0].message_count == 1  # 已落盘


@pytest.mark.parametrize('initial', ['A', None], ids=['modified', 'created'])
@pytest.mark.parametrize('legacy', [False, True], ids=['current', 'legacy'])
def test_repeated_recall_restores_the_new_turn_start_after_reload(tmp_path, initial, legacy):
    target = tmp_path / 'budget.txt'
    if initial is not None:
        target.write_text(initial, encoding='utf-8')
    history = FileHistory(tmp_path, 'anchor-test')
    history.make_snapshot([], 'first')
    history.track_edit('budget.txt')
    target.write_text('B', encoding='utf-8')
    first = history.preview_rewind(0, for_message=True)
    history.rewind(first, restore_files=False, commit_messages=lambda messages: None)
    assert target.read_text(encoding='utf-8') == 'B'

    # The same message position now has a new file baseline and a new plan.
    plans = PlanStore(tmp_path, 'anchor-test')
    before = plans.update({'steps': [{'title': 'Check budget', 'status': 'pending'}]})
    history.make_snapshot([], 'second')
    history.track_edit('budget.txt')
    target.write_text('C', encoding='utf-8')
    plans.update({'steps': [{'title': 'Check budget', 'status': 'completed'}]})
    if legacy:
        # Sessions already saved before the fix have two active exact matches.
        index = history.directory / 'checkpoints.json'
        data = json.loads(index.read_text(encoding='utf-8'))
        data.pop('detached_anchors', None)
        index.write_text(json.dumps(data), encoding='utf-8')
    history = FileHistory(tmp_path, 'anchor-test')
    preview = history.preview_rewind(0, for_message=True)
    history.rewind(preview, restore_files=True, commit_messages=lambda messages: None)
    assert target.read_text(encoding='utf-8') == 'B'
    assert plans.load() == before
    assert preview.snapshot.label == 'second'
    assert history.preview_rewind(0).snapshot.label == 'first'


def test_newest_eligible_anchor_prefers_exact_count_over_post_insert_fallback(tmp_path):
    history = FileHistory(tmp_path, 'anchor-test')
    messages = [Message(role='user', content='hi')]
    history.make_snapshot(messages, 'older fallback')
    history.make_snapshot(messages, 'newer fallback')
    assert history.snapshot_for_history_index(0) == 1
    history.make_snapshot([], 'exact')
    history.make_snapshot(messages, 'latest fallback')
    assert history.snapshot_for_history_index(0) == 2
    history.mark_compacted()
    assert history.snapshot_for_history_index(0) is None


@pytest.mark.parametrize('restore', [False, True])
@pytest.mark.parametrize('legacy', ['inline', 'uncounted', 'counted'])
def test_recall_excludes_first_user_but_manual_rewind_keeps_full_snapshot(tmp_path, restore, legacy):
    history = make_history(tmp_path)
    index = history.directory / 'checkpoints.json'
    data = json.loads(index.read_text(encoding='utf-8'))
    record = data['snapshots'][0]
    if legacy == 'inline':
        record['messages'] = history.snapshots[0].messages
        del record['message_ref']
    if legacy != 'counted':
        del record['message_count']
    index.write_text(json.dumps(data), encoding='utf-8')
    target = tmp_path / 'a.txt'
    target.write_bytes(b'changed')
    history = FileHistory(tmp_path, 'anchor-test')
    committed = []
    preview = history.preview_rewind(0, for_message=True)
    _, messages = history.rewind(preview, restore_files=restore, commit_messages=committed.append)
    assert messages == []
    assert committed == [[]]
    assert target.read_bytes() == (b'hello' if restore else b'changed')
    reopened = FileHistory(tmp_path, 'anchor-test')
    assert reopened.preview_rewind(0, for_message=True) is None
    _, full = reopened.rewind(reopened.preview_rewind(0), restore_files=False, commit_messages=committed.append)
    assert [m.content for m in full] == ['hi']
    assert committed[-1] == full


def test_failed_post_insert_recall_rolls_back_files_plan_and_anchor(tmp_path):
    history = make_history(tmp_path)
    target = tmp_path / 'a.txt'
    target.write_bytes(b'changed')
    plans = PlanStore(tmp_path, 'anchor-test')
    current = plans.update({'steps': [{'title': 'Keep task', 'status': 'pending'}]})

    def fail(messages):
        assert messages == []
        raise OSError('archive write failed')

    with pytest.raises(OSError, match='archive write failed'):
        history.rewind(history.preview_rewind(0, for_message=True), commit_messages=fail)
    assert target.read_bytes() == b'changed'
    assert plans.load() == current
    reopened = FileHistory(tmp_path, 'anchor-test')
    assert reopened.snapshot_for_history_index(0) == 0
    assert reopened.snapshots[0].messages[0]['content'] == 'hi'


@pytest.mark.parametrize('tail', [
    Message('assistant', 'hi'),
    Message('user', 'hi', tool_results=[ToolResultBlock('call', 'result')]),
    Message('user', 'other turn'),
    Message('user', 'hi', attachment_context='different attachment'),
], ids=['assistant', 'tool', 'different-user', 'different-attachment'])
def test_mismatched_fallback_never_restores_files_or_commits(tmp_path, tail):
    target = tmp_path / 'a.txt'
    target.write_bytes(b'before')
    history = FileHistory(tmp_path, 'anchor-test')
    history.make_snapshot([tail], 'hi')
    history.track_edit(target.name)
    target.write_bytes(b'after')
    preview = history.preview_rewind(0, for_message=True, target=Message('user', 'hi'))
    committed = []
    with pytest.raises(ValueError, match='消息不一致'):
        history.rewind(preview, commit_messages=committed.append)
    assert not committed
    assert target.read_bytes() == b'after'
    assert not history.snapshots[0].detached


@pytest.mark.parametrize('invalid', [[], [False], [-1], [2], '0'])
def test_invalid_message_anchors_leave_original_index_untouched(tmp_path, invalid):
    history = make_history(tmp_path)
    index = history.directory / 'checkpoints.json'
    data = json.loads(index.read_text(encoding='utf-8'))
    data['message_anchors'] = invalid
    index.write_text(json.dumps(data), encoding='utf-8')
    original = index.read_bytes()
    reopened = FileHistory(tmp_path, 'anchor-test')
    with pytest.raises(ValueError, match='检查点索引'):
        reopened.make_snapshot([], 'new')
    assert index.read_bytes() == original


def test_recalling_next_user_retains_previous_post_insert_anchor_after_eviction(tmp_path, monkeypatch):
    monkeypatch.setattr('codepulse.filehistory.MAX_SNAPSHOTS', 2)
    history = FileHistory(tmp_path, 'anchor-test')
    history.make_snapshot([], 'evicted')
    first = [Message('user', 'same')]
    history.make_snapshot(first, 'first', anchor_index=0)
    history.make_snapshot(first, 'second', anchor_index=1)
    history = FileHistory(tmp_path, 'anchor-test')
    assert history.snapshot_for_history_index(0) == 0
    assert history.snapshot_for_history_index(1) == 1
    preview = history.preview_rewind(1, for_message=True)
    history.rewind(preview, restore_files=False, commit_messages=lambda messages: None)
    reopened = FileHistory(tmp_path, 'anchor-test')
    assert reopened.snapshot_for_history_index(1) is None
    assert reopened.snapshot_for_history_index(0) == 0


def test_reused_position_without_new_checkpoint_does_not_reactivate_old_turn(tmp_path):
    history = FileHistory(tmp_path, 'anchor-test')
    history.make_snapshot([], 'earlier turn')
    prefix = [Message(role='user', content='hi'), Message(role='assistant', content='hello')]
    history.make_snapshot(prefix, 'old branch')
    history.make_snapshot(prefix, 'last turn')
    history.rewind(2, restore_files=False, commit_messages=lambda messages: None)
    reopened = FileHistory(tmp_path, 'anchor-test')
    # No replacement checkpoint, e.g. automatic checkpoints were switched off.
    assert reopened.preview_rewind(2, for_message=True) is None
    assert reopened.preview_rewind(0, for_message=True).snapshot.label == 'earlier turn'
    assert reopened.preview_rewind(2).snapshot.label == 'last turn'
    reopened.make_snapshot(prefix, 'new branch')
    assert reopened.preview_rewind(2, for_message=True).snapshot.label == 'new branch'


def test_file_only_rewind_and_failed_commit_keep_the_current_anchor(tmp_path):
    history = make_history(tmp_path)
    history.rewind(0, restore_files=True)
    assert history.snapshot_for_history_index(1) == 0

    def fail(messages):
        raise OSError('archive write failed')

    with pytest.raises(OSError, match='archive write failed'):
        history.rewind(0, restore_files=False, commit_messages=fail)
    assert history.snapshot_for_history_index(1) == 0
    assert FileHistory(tmp_path, 'anchor-test').snapshot_for_history_index(1) == 0


def test_eviction_moves_detached_anchor_without_disabling_newer_turn(tmp_path, monkeypatch):
    monkeypatch.setattr('codepulse.filehistory.MAX_SNAPSHOTS', 2)
    history = FileHistory(tmp_path, 'anchor-test')
    history.make_snapshot([], 'evicted')
    history.make_snapshot([Message(role='user', content='hi')], 'recalled')
    history.rewind(1, restore_files=False, commit_messages=lambda messages: None)
    history.make_snapshot([], 'current')
    reopened = FileHistory(tmp_path, 'anchor-test')
    assert reopened.snapshot_for_history_index(1) is None
    assert reopened.snapshot_for_history_index(0) == 1
    assert reopened.preview_rewind(0).snapshot.label == 'recalled'


def _record_collections(history, monkeypatch):
    scans = []
    collect = history.store.collect

    def record_scan(tails):
        scans.append(collect(tails))
        return scans[-1]

    monkeypatch.setattr(history.store, 'collect', record_scan)
    return scans


def test_compacted_evictions_collect_only_when_the_last_reference_expires(tmp_path, monkeypatch):
    monkeypatch.setattr('codepulse.filehistory.MAX_SNAPSHOTS', 3)
    history = FileHistory(tmp_path, 'anchor-test')
    old = [Message(role='user', content=text) for text in ('one', 'two', 'three')]
    for i in range(1, 4):
        history.make_snapshot(old[:i], 'before')
    history.mark_compacted()
    history = FileHistory(tmp_path, 'anchor-test')
    paths = [history.store._path(s.message_ref) for s in history.snapshots]
    expired = time.time() - 2 * 86_400
    for path in paths:
        os.utime(path, (expired, expired))
    scans = _record_collections(history, monkeypatch)
    new = [Message(role='user', content=text) for text in ('summary', 'four', 'five')]
    for i in (1, 2):
        history.make_snapshot(new[:i], 'after')
        assert [m['content'] for m in history.snapshots[0].messages] == [m.content for m in old[:i + 1]]
        assert all(path.exists() for path in paths)
        assert not scans

    history.make_snapshot(new, 'after')
    assert scans == [True]
    assert not any(path.exists() for path in paths)
    reopened = FileHistory(tmp_path, 'anchor-test')
    for i, snapshot in enumerate(reopened.snapshots, 1):
        assert [m['content'] for m in snapshot.messages] == [m.content for m in new[:i]]


@pytest.mark.parametrize('case', ['unrelated', 'long_gap', 'damaged'])
def test_eviction_falls_back_to_verified_collection_when_prefix_is_uncertain(tmp_path, monkeypatch, case):
    monkeypatch.setattr('codepulse.filehistory.MAX_SNAPSHOTS', 2)
    history = FileHistory(tmp_path, 'anchor-test')
    first = Message(role='user', content='first')
    history.make_snapshot([first], 'old')
    old_path = history.store._path(history.snapshots[0].message_ref)
    expired = time.time() - 2 * 86_400
    os.utime(old_path, (expired, expired))
    later = [Message(role='user', content=str(i)) for i in range(10)]
    if case == 'unrelated':
        history.make_snapshot(later[:1], 'another branch')
    elif case == 'long_gap':
        history.make_snapshot([first, *later], 'many messages')
    else:
        history.make_snapshot([first, later[0]], 'damaged')
        path = history.store._path(history.snapshots[-1].message_ref)
        path.write_bytes(b'broken')

    scans = _record_collections(history, monkeypatch)
    history.make_snapshot([Message(role='user', content='new')], 'current')
    assert scans == [case != 'damaged']
    assert old_path.exists() == (case != 'unrelated')
    assert history.snapshots[-1].messages[0]['content'] == 'new'


def test_rewind_legacy_checkpoint_preserves_existing_plan_after_resave(tmp_path):
    plans = PlanStore(tmp_path, 'anchor-test')
    before = plans.update({'steps': [{'title': 'Draft budget', 'status': 'in_progress'}]})
    history = make_history(tmp_path)
    index = history.directory / 'checkpoints.json'
    legacy = json.loads(index.read_text(encoding='utf-8'))
    # Earlier clients saved the same index version without any plan metadata.
    del legacy['snapshots'][0]['plan']
    index.write_text(json.dumps(legacy), encoding='utf-8')
    FileHistory(tmp_path, 'anchor-test').save()

    committed = []
    history = FileHistory(tmp_path, 'anchor-test')
    history.rewind(0, restore_files=False, commit_messages=committed.extend)
    assert [m.content for m in committed] == ['hi']
    assert plans.load() == before
    assert 'plan' not in json.loads(index.read_text(encoding='utf-8'))['snapshots'][0]


def test_rewind_explicitly_empty_plan_removes_later_plan_after_reload(tmp_path):
    make_history(tmp_path)
    plans = PlanStore(tmp_path, 'anchor-test')
    plans.update({'steps': [{'title': 'New task', 'status': 'pending'}]})
    history = FileHistory(tmp_path, 'anchor-test')
    history.rewind(0, restore_files=False, commit_messages=lambda messages: None)
    assert plans.load() is None


def test_unreadable_plan_during_snapshot_does_not_authorize_deletion(tmp_path, monkeypatch):
    plans = PlanStore(tmp_path, 'anchor-test')
    before = plans.update({'steps': [{'title': 'Keep this task', 'status': 'pending'}]})

    def unavailable(self):
        raise OSError('temporary read error')

    with monkeypatch.context() as patch:
        patch.setattr(PlanStore, 'load', unavailable)
        make_history(tmp_path)
    history = FileHistory(tmp_path, 'anchor-test')
    history.rewind(0, restore_files=True, commit_messages=lambda messages: None)
    assert plans.load() == before


def test_summarize_changes_reports_line_counts(tmp_path):
    history = make_history(tmp_path)
    (tmp_path / 'a.txt').write_text('hello\nworld\nmore\n', encoding='utf-8')
    # 新建文件：track_edit 在写入前登记，基线是“不存在”，整文件算新增。
    history.track_edit('b.txt')
    (tmp_path / 'b.txt').write_text('new file\n', encoding='utf-8')
    rows = {name: (added, removed) for name, added, removed in history.summarize_changes(0)}
    assert rows['a.txt'] == (2, 0)
    assert rows['b.txt'] == (1, 0)
    # 与磁盘一致（文件被还原）后不再列出
    (tmp_path / 'a.txt').write_text('hello', encoding='utf-8')
    rows = {name for name, _added, _removed in history.summarize_changes(0)}
    assert 'a.txt' not in rows and 'b.txt' in rows


def test_summarize_changes_survives_bad_index(tmp_path):
    history = make_history(tmp_path)
    assert history.summarize_changes(99) == []
