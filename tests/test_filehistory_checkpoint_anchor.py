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

from pathlib import Path

from codepulse.filehistory import FileHistory
from codepulse.llm import Message


def make_history(root: Path) -> FileHistory:
    (root / 'a.txt').write_text('hello', encoding='utf-8')
    history = FileHistory(root, 'anchor-test')
    history.track_edit('a.txt')
    history.make_snapshot([Message(role='user', content='hi')], 'hi')
    return history


def test_snapshot_for_history_index_uses_persisted_count(tmp_path):
    history = make_history(tmp_path)
    assert history.snapshots[0].message_count == 1
    assert history.snapshot_for_history_index(0) == 0
    assert history.snapshot_for_history_index(1) == 0  # 已入列补建的兜底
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
