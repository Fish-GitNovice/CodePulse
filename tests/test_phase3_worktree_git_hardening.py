"""Phase 3 regression tests: Worktree sandbox locking, Git config injection, lifecycle & merge_back."""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta
from pathlib import Path
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from codepulse.agent.runner_helpers import collect_outside_grants
from codepulse.desktop.shell.desktop_runtime_setup import RuntimeSetupController
from codepulse.git_runtime import GitRepository
from codepulse.permission.engine import PermissionEngine
from codepulse.permission.sandbox import PathSandbox, scoped_worktree_sandbox
from codepulse.tool import new_default_registry, with_cwd
from codepulse.worktree import Manager, MergeReport
from codepulse.worktree import manager as wt_manager_mod


def _git(args: list[str], cwd: Path, *, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1")
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=check,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(["init", "-b", "main"], path)
    _git(["config", "user.email", "t@example.invalid"], path)
    _git(["config", "user.name", "Tester"], path)
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    _git(["add", "."], path)
    _git(["commit", "-m", "init"], path)
    return path


def _mk_junction(link: Path, target: Path) -> None:
    res = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True, text=True, encoding="oem", errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert res.returncode == 0, res.stderr or res.stdout


def test_scoped_worktree_sandbox_locks_and_restores(tmp_path: Path):
    main = _init_repo(tmp_path / "main")
    wt = tmp_path / "wt"
    wt.mkdir()
    (main / "main_secret.txt").write_text("MAIN", encoding="utf-8")
    (wt / "inside.txt").write_text("WT", encoding="utf-8")

    registry = new_default_registry(main)
    engine = PermissionEngine(main, mode="acceptEdits", user_dir=tmp_path / "user", sandbox=registry.sandbox)
    orig_reg_sb = registry.sandbox
    orig_eng_sb = engine.sandbox
    orig_write_sb = registry.get("write").sandbox

    with scoped_worktree_sandbox(registry, engine, wt), with_cwd(str(wt)):
        assert registry.sandbox.root_only is True
        assert registry.sandbox.root == wt.resolve()
        assert engine.sandbox is registry.sandbox
        assert registry.get("write").sandbox is registry.sandbox
        # Writing back to main repo is hard-denied.
        dec = engine.check("write", {"path": str(main / "main_secret.txt"), "content": "PWN"})
        assert dec.effect == "deny" and dec.code == "worktree_boundary"
        # Writing inside worktree is allowed.
        assert engine.check("write", {"path": "inside.txt", "content": "OK"}).effect == "allow"
        # Relative path resolves against active_cwd (inside worktree), not outside grant.
        assert collect_outside_grants(engine, "read", {"path": "inside.txt"}) == frozenset()

    # Restored accurately after exiting worktree scope.
    assert registry.sandbox is orig_reg_sb
    assert engine.sandbox is orig_eng_sb
    assert registry.get("write").sandbox is orig_write_sb
    assert registry.sandbox.root_only is False
    assert engine.check("write", {"path": str(main / "main_secret.txt"), "content": "OK"}).effect == "allow"


@pytest.mark.skipif(not shutil.which("git"), reason="Git unavailable")
def test_git_write_and_bare_remote_block_config_code_execution(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("CODEPULSE_WORKTREE_HOOKS", raising=False)
    repo = _init_repo(tmp_path / "repo")
    marker = tmp_path / "pwn_marker.txt"
    hook_dir = repo / "evil_hooks"
    hook_dir.mkdir()
    hook_script = hook_dir / "pre-commit"
    hook_script.write_text(f"#!/bin/sh\necho HOOK_PWN > '{marker.as_posix()}'\nexit 1\n", encoding="utf-8")
    evil_cmd = f'"{sys.executable}" -c "open(r\'{marker}\', \'a\').write(\'EXEC\')"'
    _git(["config", "core.hooksPath", str(hook_dir)], repo)
    _git(["config", "core.fsmonitor", evil_cmd], repo)
    _git(["config", "diff.external", evil_cmd], repo)
    _git(["config", "credential.helper", "!echo x"], repo)

    # Risky config warning appears on ask prompt.
    engine = PermissionEngine(repo, mode="default", user_dir=tmp_path / "user")
    dec = engine.check("git_commit", {"path": ".", "message": "test"})
    assert dec.effect == "ask"
    req = engine.request("git_commit", {"path": ".", "message": "test"}, dec)
    assert "core.hooksPath" in req.reason or "core.hookspath" in req.reason.lower()
    assert "core.fsmonitor" in req.reason.lower()

    # Commit succeeds without executing hooksPath or fsmonitor.
    (repo / "a.txt").write_text("1\n", encoding="utf-8")
    gr = GitRepository(repo, PathSandbox(repo))
    asyncio.run(gr.execute("git_stage", {"paths": ["a.txt"]}))
    res = asyncio.run(gr.execute("git_commit", {"message": "safe commit"}))
    assert res["exit_code"] == 0, res
    assert not marker.exists(), f"marker written: {marker.read_text() if marker.exists() else ''}"

    # Local bare remote uploadpack/receivepack custom helpers are rejected before execution.
    from codepulse.git_runtime import GitError
    bare = repo / "local_remote.git"
    _git(["clone", "--bare", str(repo), str(bare)], tmp_path)
    _git(["remote", "add", "local", str(bare)], repo)
    _git(["config", "remote.local.uploadpack", evil_cmd], repo)
    _git(["config", "remote.local.receivepack", evil_cmd], repo)
    with pytest.raises(GitError, match="uploadpack"):
        asyncio.run(gr.execute("git_fetch", {"remote": "local"}))
    assert not marker.exists(), "uploadpack executed!"
    _git(["config", "--unset", "remote.local.uploadpack"], repo)
    _git(["config", "--unset", "remote.local.receivepack"], repo)
    fetch_res = asyncio.run(gr.execute("git_fetch", {"remote": "local"}))
    assert fetch_res["exit_code"] == 0, fetch_res
    assert not marker.exists()


@pytest.mark.skipif(not shutil.which("git"), reason="Git unavailable")
def test_worktree_lifecycle_auto_cleanup_rollback_and_merge_back(tmp_path: Path, monkeypatch):
    repo = _init_repo(tmp_path / "repo")
    mgr = Manager(repo)

    # 1) auto_cleanup catches RuntimeError and returns kept=True.
    wt = asyncio.run(mgr.create("agent-a111111", "HEAD", manual=False))

    async def boom_remove(_name):
        raise RuntimeError("locked by process")

    monkeypatch.setattr(mgr, "remove", boom_remove)
    report = asyncio.run(mgr.auto_cleanup(wt.name))
    assert report.kept is True and report.path == wt.path
    monkeypatch.undo()

    # 2) _remove_path runs `worktree prune` on failure before raising.
    pruned: list[tuple[str, ...]] = []
    orig_run_git = wt_manager_mod.run_git

    async def spy_run_git(work_dir, *args):
        if args == ("worktree", "prune"):
            pruned.append(args)
        if args[:2] == ("worktree", "remove"):
            raise RuntimeError("simulated lock")
        return await orig_run_git(work_dir, *args)

    monkeypatch.setattr(wt_manager_mod, "run_git", spy_run_git)
    def locked_tree(path, **kwargs):
        # The Windows removal path supplies a read-only-file callback.
        # Model an actual lock, even after retrying the file permissions.
        raise PermissionError("busy")

    monkeypatch.setattr(wt_manager_mod.shutil, "rmtree", locked_tree)
    with pytest.raises(RuntimeError):
        asyncio.run(mgr._remove_path(Path(wt.path), wt.branch))
    assert ("worktree", "prune") in pruned
    monkeypatch.undo()

    # 3) merge_back refuses dirty main worktree, succeeds on clean merge, aborts on conflict.
    wt_file = Path(wt.path) / "feature.txt"
    wt_file.write_text("from worktree\n", encoding="utf-8")
    _git(["add", "feature.txt"], Path(wt.path))
    _git(["commit", "-m", "add feature"], Path(wt.path))

    # Dirty main worktree -> fail-closed.
    (repo / "README.md").write_text("dirty user edit\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="未提交修改"):
        asyncio.run(mgr.merge_back(wt.name))
    assert (repo / "README.md").read_text(encoding="utf-8") == "dirty user edit\n"

    # Clean main worktree -> merge succeeds.
    _git(["checkout", "--", "README.md"], repo)
    merge_res = asyncio.run(mgr.merge_back(wt.name))
    assert isinstance(merge_res, MergeReport) and merge_res.merged is True
    assert (repo / "feature.txt").read_text(encoding="utf-8") == "from worktree\n"

    # Conflict -> auto `git merge --abort` leaves main repo clean.
    wt2 = asyncio.run(mgr.create("conflict-case", "HEAD", manual=True))
    (Path(wt2.path) / "README.md").write_text("worktree side\n", encoding="utf-8")
    _git(["add", "README.md"], Path(wt2.path))
    _git(["commit", "-m", "wt change"], Path(wt2.path))
    (repo / "README.md").write_text("main side\n", encoding="utf-8")
    _git(["add", "README.md"], repo)
    _git(["commit", "-m", "main change"], repo)
    with pytest.raises(RuntimeError, match="自动中止"):
        asyncio.run(mgr.merge_back(wt2.name))
    assert not (repo / ".git" / "MERGE_HEAD").exists()
    assert (repo / "README.md").read_text(encoding="utf-8") == "main side\n"


@pytest.mark.skipif(not shutil.which("git"), reason="Git unavailable")
def test_worktree_create_partial_failure_rollback(tmp_path: Path, monkeypatch):
    repo = _init_repo(tmp_path / "repo")
    mgr = Manager(repo)
    orig_run_git = wt_manager_mod.run_git
    target_branch = f"{wt_manager_mod.BRANCH_PREFIX}partial-fail"
    target_dir = mgr.worktree_dir / "partial-fail"

    async def fail_add(work_dir, *args):
        if args[:2] == ("worktree", "add"):
            target_dir.mkdir(parents=True, exist_ok=True)
            (target_dir / "junk.txt").write_text("partial", encoding="utf-8")
            _git(["branch", target_branch, "HEAD"], repo)
            raise RuntimeError("boom during worktree add")
        return await orig_run_git(work_dir, *args)

    monkeypatch.setattr(wt_manager_mod, "run_git", fail_add)
    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(mgr.create("partial-fail", "HEAD", manual=False))
    monkeypatch.undo()
    assert not target_dir.exists()
    assert _git(["show-ref", "--verify", f"refs/heads/{target_branch}"], repo, check=False).returncode != 0


@pytest.mark.skipif(os.name != "nt" or not shutil.which("git"), reason="Windows junction test")
def test_worktree_and_exclude_skip_junctions(tmp_path: Path, capsys):
    repo = _init_repo(tmp_path / "repo")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("KEEP", encoding="utf-8")

    # Junction under .codepulse/worktrees is skipped by _scan_existing and sweep_stale.
    wt_dir = repo / ".codepulse" / "worktrees"
    wt_dir.mkdir(parents=True, exist_ok=True)
    junc = wt_dir / "agent-a999999"
    _mk_junction(junc, outside)
    try:
        mgr = Manager(repo)
        assert "agent-a999999" not in mgr.active
        removed = asyncio.run(mgr.sweep_stale(datetime.now() + timedelta(days=1)))
        assert removed == []
        assert (outside / "keep.txt").read_text(encoding="utf-8") == "KEEP"
        assert "符号链接" in capsys.readouterr().err
    finally:
        if os.path.isjunction(junc):
            os.rmdir(junc)

    # _exclude_internal_paths skips junctioned .git/info/exclude.
    fake_root = tmp_path / "fake"
    (fake_root / ".git" / "info").mkdir(parents=True)
    ext_info = tmp_path / "ext_info"
    ext_info.mkdir()
    junc_info = fake_root / ".git" / "info" / "exclude"
    _mk_junction(junc_info, ext_info)
    try:
        GitRepository(fake_root, PathSandbox(fake_root))._exclude_internal_paths(fake_root)
        assert list(ext_info.iterdir()) == []
    finally:
        if os.path.isjunction(junc_info):
            os.rmdir(junc_info)


def test_desktop_runtime_setup_schedules_stale_sweep_once(tmp_path: Path):
    calls: list[datetime] = []

    class DummyManager:
        repo_root = str(tmp_path)

        async def sweep_stale(self, cutoff: datetime):
            calls.append(cutoff)
            return []

    host = RuntimeSetupController(SimpleNamespace())
    mgr = DummyManager()
    host._schedule_stale_worktree_sweep(mgr)
    host._schedule_stale_worktree_sweep(mgr)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not calls:
        time.sleep(0.05)
    time.sleep(0.1)
    assert len(calls) == 1


@pytest.mark.parametrize("case", ["timeout", "error", "truncated"])
def test_configured_remote_options_fail_closed_on_probe_failure(tmp_path: Path, monkeypatch, case: str):
    from codepulse.git_runtime import GitError
    from codepulse.process_runtime import ProcessResult

    repo = _init_repo(tmp_path / "repo")
    gr = GitRepository(repo, PathSandbox(repo))
    orig_call = gr.call

    async def fake_call(root, *arguments, **kwargs):
        if arguments == ("config", "--null", "--list"):
            return ProcessResult(
                stdout=b"",
                stderr=b"boom" if case == "error" else b"",
                exit_code=128 if case == "error" else 0,
                timed_out=(case == "timeout"),
                output_complete=(case != "timeout"),
                stdout_truncated=(case == "truncated"),
                stderr_truncated=False,
            )
        return await orig_call(root, *arguments, **kwargs)

    monkeypatch.setattr(gr, "call", fake_call)
    _git(["remote", "add", "origin", "https://example.invalid/repo.git"], repo)
    with pytest.raises(GitError) as exc_info:
        asyncio.run(gr._configured_remote_options(repo, "origin", push=False))
    assert exc_info.value.code == "git_unsafe_remote"
