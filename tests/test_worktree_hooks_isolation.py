"""Tests for Phase 7: worktree core.hooksPath isolation by default."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

from codepulse.worktree import Manager
from test_worktree import git, repo  # noqa: F401


def test_worktree_ignores_core_hooks_path_by_default_and_warns(repo, monkeypatch, capsys):  # noqa: F811
    monkeypatch.delenv("CODEPULSE_WORKTREE_HOOKS", raising=False)
    hooks = repo / "tools" / "hooks"
    hooks.mkdir(parents=True)
    git(["config", "core.hooksPath", "tools/hooks"], repo)

    manager = Manager(repo)
    worktree = asyncio.run(manager.create("isolated", "HEAD", manual=True))
    configured = git(["config", "--get", "core.hooksPath"], Path(worktree.path), check=False).stdout.strip()
    assert configured == os.devnull
    assert "CODEPULSE_WORKTREE_HOOKS=inherit" in capsys.readouterr().err


def test_worktree_inherits_core_hooks_path_when_opted_in(repo, monkeypatch):  # noqa: F811
    monkeypatch.setenv("CODEPULSE_WORKTREE_HOOKS", "inherit")
    hooks = repo / "tools" / "hooks"
    hooks.mkdir(parents=True)
    git(["config", "core.hooksPath", "tools/hooks"], repo)

    manager = Manager(repo)
    worktree = asyncio.run(manager.create("inherited", "HEAD", manual=True))
    configured = git(["config", "--get", "core.hooksPath"], Path(worktree.path), check=False).stdout.strip()
    assert Path(configured).resolve() == hooks.resolve()
