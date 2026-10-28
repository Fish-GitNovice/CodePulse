"""Background Git probes must not open consoles when launched by pythonw."""
from __future__ import annotations

import asyncio
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from codepulse.prompt import environment
from codepulse.worktree import git


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_per_turn_environment_keeps_git_hidden(monkeypatch, tmp_path, platform):
    (tmp_path / '.git').mkdir()
    calls = []
    no_window = 0x08000000
    # environment 还会读 sys.executable（应用 Python 字段）与 sys.platform（隐藏探针窗口）。
    monkeypatch.setattr(environment, "sys", SimpleNamespace(platform=platform, executable=sys.executable))
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", no_window, raising=False)

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, " M note.txt\n?? new.txt\n", "")

    monkeypatch.setattr(subprocess, "run", run)
    for _ in range(2):
        context = environment.gather_environment("v5", "test-model", tmp_path)
        assert context.git_status == "2 个文件有改动"

    assert len(calls) == 2
    for argv, options in calls:
        assert argv == ["git", "status", "--porcelain"]
        assert options["cwd"] == str(tmp_path.resolve())
        assert options["capture_output"] and options["timeout"] == 2.0
        if platform == "win32":
            assert options["creationflags"] == no_window
        else:
            assert "creationflags" not in options


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_worktree_git_keeps_background_commands_hidden(monkeypatch, tmp_path, platform):
    no_window = 0x08000000
    monkeypatch.setattr(git, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", no_window, raising=False)
    process = SimpleNamespace(
        communicate=AsyncMock(return_value=(b"main\r\n", b"")), returncode=0,
    )
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    assert asyncio.run(git.run_git(tmp_path, "branch", "--show-current")) == "main"
    assert spawn.call_args.args == ("git", "branch", "--show-current")
    options = spawn.call_args.kwargs
    assert options["stdin"] == asyncio.subprocess.DEVNULL
    assert options["stdout"] == options["stderr"] == asyncio.subprocess.PIPE
    assert options["env"]["GIT_TERMINAL_PROMPT"] == "0"
    if platform == "win32":
        assert options["creationflags"] == no_window
    else:
        assert "creationflags" not in options
