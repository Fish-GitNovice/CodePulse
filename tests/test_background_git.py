"""Background Git probes must not open consoles when launched by pythonw."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from codepulse import git_safety
from codepulse.prompt import environment
from codepulse.worktree import git


def test_git_lookup_excludes_relative_directories_and_batch_wrappers(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    local = tmp_path / "local"
    installed = tmp_path / "installed"
    local.mkdir()
    installed.mkdir()
    name = "git.exe" if os.name == "nt" else "git"
    for folder in (tmp_path, local, installed):
        (folder / name).touch(mode=0o755)
    (installed / "git.cmd").touch()
    monkeypatch.setenv("PATHEXT", ".CMD;.EXE")
    path = os.pathsep.join([".", "local", "", str(installed)])
    assert git_safety.git_executable(path) == str(installed / name)
    with pytest.raises(FileNotFoundError):
        git_safety.git_executable(os.pathsep.join([".", "local"]))


def test_missing_git_skips_both_probes_without_claiming_clean(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(git_safety, "which_without_cwd", Mock(return_value=None))
    run = Mock(side_effect=AssertionError("no trusted executable"))
    monkeypatch.setattr(subprocess, "run", run)
    assert environment.gather_environment("v", "test", tmp_path).git_status == ""
    run.assert_not_called()


def test_unterminated_git_status_record_does_not_claim_clean(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    run = Mock(side_effect=[subprocess.CompletedProcess([], 1, b"", b""),
                            subprocess.CompletedProcess([], 0, b"?? unfinished", b"")])
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(environment, "git_executable", lambda: str(tmp_path / "git"))
    assert environment.gather_environment("v", "test", tmp_path).git_status == ""
    assert run.call_count == 2


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_per_turn_environment_keeps_git_hidden(monkeypatch, tmp_path, platform):
    (tmp_path / '.git').mkdir()
    monkeypatch.setattr(environment, "git_executable", lambda: str(tmp_path / "git"))
    calls = []
    no_window = 0x08000000
    # environment 还会读 sys.executable（应用 Python 字段）与 sys.platform（隐藏探针窗口）。
    monkeypatch.setattr(environment, "sys", SimpleNamespace(platform=platform, executable=sys.executable))
    # Each simulated filter discovery takes 250 ms of the two-second budget.
    ticks = iter((1., 1.25, 5., 5.25))
    monkeypatch.setattr(environment, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", no_window, raising=False)

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv[1] == "config":
            return subprocess.CompletedProcess(argv, 1, b"", b"")
        return subprocess.CompletedProcess(argv, 0, b" M note.txt\n?? new-\xff.txt\n", b"")

    monkeypatch.setattr(subprocess, "run", run)
    for _ in range(2):
        context = environment.gather_environment("v5", "test-model", tmp_path)
        assert context.git_status == "2 个文件有改动"

    assert len(calls) == 4
    for argv, options in calls[::2]:
        assert argv[1:4] == ["config", "--null", "--name-only"]
        assert options["creationflags"] == no_window
        assert options["cwd"] == str(tmp_path.resolve())
    for (config, _), (argv, options) in zip(calls[::2], calls[1::2]):
        assert os.path.isabs(config[0])
        assert argv == [config[0], "status", "--porcelain"]
        assert options["stdin"] == subprocess.DEVNULL and not options.get("text")
        assert options["cwd"] == str(tmp_path.resolve())
        assert options["capture_output"] and options["timeout"] == 1.75
        if platform == "win32":
            assert options["creationflags"] == no_window
        else:
            assert "creationflags" not in options


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_worktree_git_keeps_background_commands_hidden(monkeypatch, tmp_path, platform):
    monkeypatch.setattr(git, "git_executable", lambda: str(tmp_path / "git"))
    no_window = 0x08000000
    monkeypatch.setattr(git, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", no_window, raising=False)
    process = SimpleNamespace(
        communicate=AsyncMock(return_value=(b"main\r\n", b"")), returncode=0,
    )
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    assert asyncio.run(git.run_git(tmp_path, "branch", "--show-current")) == "main"
    assert os.path.isabs(spawn.call_args.args[0])
    assert spawn.call_args.args[1:] == ("branch", "--show-current")
    options = spawn.call_args.kwargs
    assert options["stdin"] == asyncio.subprocess.DEVNULL
    assert options["stdout"] == options["stderr"] == asyncio.subprocess.PIPE
    assert options["env"]["GIT_TERMINAL_PROMPT"] == "0"
    if platform == "win32":
        assert options["creationflags"] == no_window
    else:
        assert "creationflags" not in options
