"""Avoid repeated package reads and Git launches for ordinary folder clicks."""
from unittest.mock import Mock

import pytest

from codepulse import worktree_adapter
from codepulse.subagent import embed


def test_plain_folder_skips_git_probe_without_caching_negative_result(tmp_path, monkeypatch):
    monkeypatch.delenv('GIT_DIR', raising=False)
    monkeypatch.delenv('GIT_WORK_TREE', raising=False)
    manager = Mock(return_value=object())
    monkeypatch.setattr(worktree_adapter, 'Manager', manager)
    assert worktree_adapter.open_manager(tmp_path) is None
    manager.assert_not_called()
    (tmp_path/'.git').mkdir()
    assert worktree_adapter.open_manager(tmp_path) is manager.return_value
    manager.assert_called_once_with(tmp_path)


@pytest.mark.parametrize('git_pointer', ['directory', 'file'])
def test_repository_roots_still_use_git_validation(tmp_path, monkeypatch, git_pointer):
    pointer = tmp_path/'.git'
    if git_pointer == 'directory':
        pointer.mkdir()
    else:
        pointer.write_text('gitdir: ../main/.git/worktrees/copy', encoding='utf-8')
    manager = Mock(side_effect=ValueError('invalid repository'))
    monkeypatch.setattr(worktree_adapter, 'Manager', manager)
    assert worktree_adapter.open_manager(tmp_path) is None
    manager.assert_called_once_with(tmp_path)


@pytest.mark.parametrize('variable', ['GIT_DIR', 'GIT_WORK_TREE'])
def test_explicit_git_environment_keeps_git_resolution(tmp_path, monkeypatch, variable):
    monkeypatch.setenv(variable, str(tmp_path/'external'))
    manager = Mock(return_value=object())
    monkeypatch.setattr(worktree_adapter, 'Manager', manager)
    assert worktree_adapter.open_manager(tmp_path) is manager.return_value
    manager.assert_called_once_with(tmp_path)


def test_packaged_roles_read_once_but_each_catalogue_owns_definitions(monkeypatch):
    embed._builtin_definitions.cache_clear()
    files = Mock(wraps=embed.files)
    monkeypatch.setattr(embed, 'files', files)
    try:
        first = embed.builtin_definitions()
        original = first[0].description
        first[0].description = 'modified'
        first[0].tools.append('custom-tool')
        second = embed.builtin_definitions()
        assert second[0].description == original
        assert 'custom-tool' not in second[0].tools
        files.assert_called_once_with(embed.BUILTIN_PACKAGE)
    finally:
        embed._builtin_definitions.cache_clear()
