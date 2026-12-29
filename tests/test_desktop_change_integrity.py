"""Integration regressions for Git, checkpoint and turn change snapshots."""
import os
import subprocess
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import Qt

from codepulse.desktop.workspace.desktop_diff import turn_diff_rows
from codepulse.desktop.workspace.desktop_workspace_changes import WorkspaceChangesController
from codepulse.desktop.workspace.desktop_workspace_data import (
    git_uncommitted_changes, restore_change_file, session_changes,
)
from codepulse.filehistory import FileHistory
from codepulse.git_runtime import GitError
from test_desktop_workspace import window, qapp  # noqa: F401


@pytest.fixture
def git(tmp_path):
    def run(*args, stdin=None):
        return subprocess.run(
            ['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
             '-c', 'commit.gpgsign=false', *args], cwd=tmp_path,
            input=stdin, capture_output=True, check=True,
        ).stdout

    run('init', '-q')
    run('config', 'core.autocrlf', 'false')
    return run


def changes(root):
    rows, skipped = git_uncommitted_changes(root, Event())
    assert not skipped
    return {row.name: row for row in rows}


def export(tmp_path, monkeypatch, rows, scope='git'):
    target = tmp_path / 'changes.patch'
    ws = SimpleNamespace(_root=tmp_path, _change_scope=scope, change_rows=list(rows), host=Mock())
    monkeypatch.setattr('codepulse.desktop.workspace.desktop_workspace_changes.QFileDialog.getSaveFileName',
                        lambda *args: (str(target), ''))
    WorkspaceChangesController(ws).export_patch()
    return target.read_bytes()


def test_unborn_git_failure_retains_index_and_disk(git, tmp_path):
    path = tmp_path / 'first.txt'
    path.write_bytes(b'first\n')
    git('add', '.')
    path.write_bytes(b'second\n')
    row = changes(tmp_path)[path.name]
    lock = tmp_path / '.git' / 'index.lock'
    lock.touch()
    try:
        with pytest.raises(GitError):
            restore_change_file(tmp_path, None, row.name, scope='git', expected=row)
        assert path.read_bytes() == b'second\n'
        assert git('show', ':first.txt') == b'first\n'
    finally:
        lock.unlink()
    restore_change_file(tmp_path, None, row.name, scope='git', expected=row)
    assert not path.exists() and not git('ls-files')


def test_unborn_uses_worktree_and_rejects_stale_confirmation(git, tmp_path):
    path = tmp_path / 'a.txt'
    path.write_bytes(b'old')
    git('add', '.')
    path.write_bytes(b'new')
    row = changes(tmp_path)[path.name]
    assert row.status == 'A' and '+new' in row.preview and '+old' not in row.preview
    path.write_bytes(b'later')
    with pytest.raises(ValueError, match='刷新'):
        restore_change_file(tmp_path, None, row.name, scope='git', expected=row)
    assert path.read_bytes() == b'later'
    assert git('show', ':a.txt') == b'old'


def test_spaces_and_non_ascii_paths_are_literal(git, tmp_path, monkeypatch):
    sub = tmp_path / '子目录'
    sub.mkdir()
    path = sub / 'two words [1].txt'
    path.write_bytes(b'a\n')
    git('add', '.')
    git('commit', '-qm', 'base')
    path.write_bytes(b'b\n')
    row = changes(sub)[path.name]
    assert row.name == path.name and row.status == 'M'
    from codepulse.git_runtime import GitRepository
    calls = []
    original = GitRepository.call

    async def record(service, repo, *args, **kwargs):
        calls.append(args)
        return await original(service, repo, *args, **kwargs)

    monkeypatch.setattr(GitRepository, 'call', record)
    restore_change_file(sub, None, row.name, scope='git', expected=row)
    assert path.read_bytes() == b'a\n'
    assert [args[0] for args in calls] == ['rev-parse', 'status', 'diff', 'restore']
    assert calls[2][-1] == '子目录/two words [1].txt'


def test_rename_and_empty_deletion_are_reversible(git, tmp_path, monkeypatch):
    (tmp_path / 'old name').write_bytes(b'unchanged')
    (tmp_path / 'empty').touch()
    git('add', '.')
    git('commit', '-qm', 'base')
    git('mv', 'old name', 'new name')
    (tmp_path / 'empty').unlink()
    rows = changes(tmp_path)
    assert {k: v.status for k, v in rows.items()} == {'new name': 'R', 'empty': 'D'}
    assert all(row[1:3] == (0, 0) for row in rows.values())
    git('apply', '--reverse', '--check', '-', stdin=export(tmp_path, monkeypatch, rows.values()))
    for row in rows.values():
        restore_change_file(tmp_path, None, row.name, scope='git', expected=row)
    assert not (tmp_path / 'new name').exists()
    assert (tmp_path / 'old name').read_bytes() == b'unchanged'
    assert (tmp_path / 'empty').read_bytes() == b''


def test_sidebar_uses_file_status_not_line_counts(git, tmp_path, window):
    for name in ('append', 'remove'):
        (tmp_path / name).write_bytes(b'a\nb\n')
    git('add', 'append', 'remove')
    git('commit', '-qm', 'base')
    (tmp_path / 'append').write_bytes(b'a\nb\nc\n')
    (tmp_path / 'remove').write_bytes(b'a\n')
    rows = changes(tmp_path)
    workspace = window.file_workspace
    controller = workspace._changes
    workspace.set_open(True)
    controller._apply_change_rows('git', [rows['append'], rows['remove']], 0)
    for i in (0, 1):
        assert workspace.change_list.item(i).data(Qt.ItemDataRole.UserRole)[0] == 'M'


@pytest.mark.parametrize('n', [1, 4500])
def test_actual_patch_export_roundtrips_all_bytes(git, tmp_path, monkeypatch, n):
    path = tmp_path / 'edited.txt'
    path.write_bytes(b'old\n')
    git('add', '.')
    git('commit', '-qm', 'base')
    new = b'new\n' * n
    path.write_bytes(new)
    if n > 1:
        (tmp_path / 'fresh file').write_bytes(b'no final newline')
        (tmp_path / 'empty').touch()
    rows = changes(tmp_path)
    if n > 1:
        assert '截断' in rows[path.name].preview
    patch = export(tmp_path, monkeypatch, rows.values())
    assert patch.endswith(b'\n') and patch.count(b'+new\n') == n
    git('apply', '--reverse', '--check', '-', stdin=patch)
    git('apply', '--reverse', '-', stdin=patch)
    assert path.read_bytes() == b'old\n'
    git('apply', '-', stdin=patch)
    assert path.read_bytes() == new
    if n > 1:
        assert (tmp_path / 'fresh file').read_bytes() == b'no final newline'
        assert (tmp_path / 'empty').read_bytes() == b''


def test_incomplete_scope_cannot_overwrite_export(tmp_path, monkeypatch):
    target = tmp_path / 'changes.patch'
    target.write_bytes(b'previous')
    ws = SimpleNamespace(_root=tmp_path, _change_scope='git', _change_omitted=1,
                         change_rows=[('file', 1, 0, '+partial')], host=Mock())
    monkeypatch.setattr('codepulse.desktop.workspace.desktop_workspace_changes.QFileDialog.getSaveFileName',
                        lambda *_: (str(target), ''))
    WorkspaceChangesController(ws).export_patch()
    assert target.read_bytes() == b'previous'
    assert '部分' in ws.host._set_status.call_args.args[0]


def test_session_and_turn_preserve_presence_and_newlines(git, tmp_path, monkeypatch):
    history = FileHistory(tmp_path, 'versions')
    history.make_snapshot([], 'start')
    versions = [('new', None, b''), ('removed', b'', None), ('was empty', b'', b'x'),
                ('crlf', b'a\r\n', b'a\n'), ('lf', b'b', b'b\n'), ('tail', b'c\n', b'c')]
    for name, before, after in versions:
        path = tmp_path / name
        if before is not None:
            path.write_bytes(before)
        history.track_edit(name)
        if after is None:
            path.unlink()
        else:
            path.write_bytes(after)
    rows, skipped = session_changes(tmp_path, 'versions', Event())
    assert not skipped and len(rows) == len(versions)
    turns = turn_diff_rows([(n, b.decode() if b is not None else None, a.decode() if a is not None else None)
                            for n, b, a in versions], explicit_presence=True)
    assert {r.name: r.patch for r in rows} == {r.name: r.patch for r in turns}
    assert {r.name: r.status for r in rows} == dict(zip([n for n, _, _ in versions], 'ADMMMM'))
    assert all('换行' in r.preview for r in rows if r.name in ('crlf', 'lf', 'tail'))
    patch = export(tmp_path, monkeypatch, rows, 'session')
    git('apply', '--reverse', '-', stdin=patch)
    for name, before, _ in versions:
        path = tmp_path / name
        assert (path.read_bytes() if path.exists() else None) == before
    git('apply', '-', stdin=patch)
    for name, _, after in versions:
        path = tmp_path / name
        assert (path.read_bytes() if path.exists() else None) == after


def test_checkpoint_rollover_labels_and_pins_actual_baseline(tmp_path):
    history = FileHistory(tmp_path, 'long')
    path = tmp_path / 'history.txt'
    path.write_bytes(b'original')
    history.make_snapshot([], 'first')
    history.track_edit(path.name)
    path.write_bytes(b'after one')
    old = session_changes(tmp_path, 'long', Event())[0][0]
    for number in range(2, 102):
        history.make_snapshot([], f'turn {number}')
    with pytest.raises(ValueError, match='刷新'):
        restore_change_file(tmp_path, 'long', path.name, expected=old)
    path.write_bytes(b'latest')
    row = session_changes(tmp_path, 'long', Event())[0][0]
    assert 'turn 2' in row.baseline
    result = restore_change_file(tmp_path, 'long', path.name, expected=row)
    assert row.baseline in result and '初始' not in result
    assert path.read_bytes() == b'after one'


def test_session_rechecks_even_same_size_and_timestamp(tmp_path):
    history = FileHistory(tmp_path, 'guard')
    path = tmp_path / 'draft'
    history.make_snapshot([], 'first')
    history.track_edit(path.name)
    path.write_bytes(b'111')
    row = session_changes(tmp_path, 'guard', Event())[0][0]
    path.write_bytes(b'222')
    os.utime(path, ns=(row.stamp[0], row.stamp[0]))
    with pytest.raises(ValueError, match='刷新'):
        restore_change_file(tmp_path, 'guard', path.name, expected=row)
    assert path.read_bytes() == b'222'


def test_real_turn_panel_distinguishes_empty_from_missing_and_corrupt(window):
    path = window.project / 'empty'
    path.touch()
    history = window.file_history
    history.make_snapshot([], 'first')
    history.track_edit(path.name)
    path.write_bytes(b'new\r\n')
    window._show_turn_diff([(path.name, 1, 0)])
    row, = window.file_workspace.change_rows
    assert row.status == 'M' and '+new\r\n' in row.patch
    path.unlink()
    window._show_turn_diff([(path.name, 0, 0)])
    deleted, = window.file_workspace.change_rows
    assert deleted.status == 'D' and 'deleted file mode' in deleted.patch
    from codepulse.mutations import win_long_path

    # A missing backup cannot be interpreted as an empty file.
    backup = history.directory / history.snapshots[0].backups[path.name]
    win_long_path(backup).unlink()
    window._show_turn_diff([(path.name, 0, 0)])
    unavailable, = window.file_workspace.change_rows
    assert unavailable.status == '?' and not unavailable.patch
    assert not window.file_workspace.save_changes.isEnabled()
    assert not window.file_workspace._patch_text()


def test_restore_completion_only_retires_matching_snapshot():
    from codepulse.desktop.workspace.desktop_workspace_data import text_change
    selected = text_change('app.py', 'before', 'after')
    later = text_change('app.py', 'before', 'later')
    other = text_change('other.py', 'old', 'new')
    ws = SimpleNamespace(host=Mock(), _change_scope='git', _rendered_scope='git',
                         change_rows=[selected, other], _change_omitted=1)
    controller = WorkspaceChangesController(ws)
    controller._apply_change_rows = Mock()
    controller.restored(('done', 'git', selected))
    controller._apply_change_rows.assert_called_once_with('git', [other], 1)
    controller._apply_change_rows.reset_mock()
    ws.change_rows = [later, other]
    controller.restored(('done', 'git', selected))
    ws.change_rows = [selected, other]
    ws._change_scope = 'session'
    controller.restored(('done', 'git', selected))
    controller._apply_change_rows.assert_not_called()
