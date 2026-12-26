"""Phase 2.1 regression tests: 4-zero ProjectRuntimePool refcounting, unified SessionServiceBuilder, Worktree cross-process lock & owner_pid."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import os
from pathlib import Path
import subprocess
import time

import yaml

from codepulse.session.lease import SessionLease, active_project_lease_count
from codepulse.session.runtime_pool import ProjectRuntime, ProjectRuntimePool, SessionBuildSpec, build_session_service
from codepulse.worktree.manager import Manager as WorktreeManager


def _init_git(path: Path) -> None:
    bare = path.parent / f"{path.name}_origin.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    (path / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=path, check=True, capture_output=True)


def test_project_runtime_four_zero_refcount_and_idle_ttl(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))
    proj = tmp_path / "proj_a"
    proj.mkdir()

    pool = ProjectRuntimePool(max_projects=2, idle_ttl_seconds=10.0)
    rt, evicted = pool.acquire(proj, enable_worktree=False)
    assert not evicted
    assert rt.is_idle() is True

    # 1) Foreground turn blocks idle.
    rt.acquire_turn()
    assert rt.is_idle() is False
    assert asyncio.run(pool.sweep_idle(now=time.monotonic() + 1000.0)) == 0
    rt.release_turn()
    assert rt.is_idle() is True

    # 2) Active background subagent blocks idle.
    monkeypatch.setattr(rt.backend, "background_active", lambda: True)
    assert rt.is_idle() is False
    assert asyncio.run(pool.sweep_idle(now=time.monotonic() + 1000.0)) == 0
    monkeypatch.setattr(rt.backend, "background_active", lambda: False)
    assert rt.is_idle() is True

    # 3) Active SessionLease blocks idle.
    lease = SessionLease.acquire(proj, "sess-pool-1", client="desktop-web", run_id="r1")
    try:
        assert active_project_lease_count(proj) == 1
        assert rt.is_idle() is False
        assert asyncio.run(pool.sweep_idle(now=time.monotonic() + 1000.0)) == 0
    finally:
        lease.release()
    assert active_project_lease_count(proj) == 0
    assert rt.is_idle() is True

    # 4) Pinned reference blocks idle.
    rt.pin()
    assert rt.is_idle() is False
    rt.unpin()
    assert rt.is_idle() is True

    # All four are zero -> once TTL elapses, sweep_idle closes & removes it.
    assert asyncio.run(pool.sweep_idle(now=time.monotonic() + 20.0)) == 1
    assert rt.closed is True
    assert pool.size() == 0


def test_project_runtime_pool_dedups_and_evicts_only_idle_projects(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))
    p1 = tmp_path / "p1"
    p2 = tmp_path / "p2"
    p3 = tmp_path / "p3"
    for p in (p1, p2, p3):
        p.mkdir()

    pool = ProjectRuntimePool(max_projects=2, idle_ttl_seconds=300.0)
    rt1, _ = pool.acquire(p1, enable_worktree=False)
    rt1_again, _ = pool.acquire(str(p1), enable_worktree=False)
    assert rt1 is rt1_again

    rt1.acquire_turn()  # busy: must NOT be evicted!
    rt2, _ = pool.acquire(p2, enable_worktree=False)
    assert rt2.is_idle() is True

    rt3, evicted = pool.acquire(p3, enable_worktree=False)
    assert evicted == [rt2]
    assert pool.get(p1) is rt1
    assert pool.get(p2) is None
    assert pool.get(p3) is rt3

    rt1.release_turn()
    asyncio.run(rt2.close())
    asyncio.run(pool.close_all())
    assert pool.size() == 0


def test_build_session_service_uses_runtime_pool_and_exposes_subagent_tools(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("CODEPULSE_HOME", str(home))
    (home / "config.yaml").write_text(
        yaml.safe_dump({
            "providers": [
                {"name": "demo", "model": "gpt-demo", "protocol": "openai", "api_key": "sk-test-1234"},
            ]
        }),
        encoding="utf-8",
    )
    proj = tmp_path / "web_proj"
    proj.mkdir()

    pool = ProjectRuntimePool(max_projects=2)
    service, cleanup = build_session_service(
        SessionBuildSpec(cwd=proj, runtime_pool=pool, enable_subagents=True)
    )
    rt = pool.get(proj)
    assert isinstance(rt, ProjectRuntime)
    assert rt.active_turns == 1
    assert service.controller is not None
    assert service.agent.registry.get("Agent") is not None
    assert service.agent.registry.get("TeamCreate") is not None

    asyncio.run(cleanup())
    assert rt.active_turns == 0
    assert rt.is_idle() is True
    asyncio.run(pool.close_all())


def test_worktree_records_owner_pid_and_protects_live_foreign_owner_on_sweep(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git(repo)

    mgr = WorktreeManager(repo)
    wt = asyncio.run(mgr.create("agent-a1234567", "HEAD", manual=False))
    assert wt.owner_pid == os.getpid()

    # Simulate another live process owning the worktree and making it appear stale.
    foreign_pid = os.getpid() + 99999
    wt.owner_pid = foreign_pid
    mgr._save_metadata(wt)
    # Force mtime into the past.
    old_ts = (datetime.now() - timedelta(hours=48)).timestamp()
    os.utime(wt.path, (old_ts, old_ts))

    # Reload manager to verify owner_pid persistence + sweep protection when foreign PID is alive.
    mgr2 = WorktreeManager(repo)
    assert mgr2.get("agent-a1234567").owner_pid == foreign_pid

    monkeypatch.setattr("codepulse.worktree.manager._pid_alive", lambda pid: pid == foreign_pid)
    removed_live = asyncio.run(mgr2.sweep_stale(datetime.now() - timedelta(hours=1)))
    assert removed_live == []
    assert Path(wt.path).is_dir()

    # Once foreign PID is dead, sweep_stale cleanly reclaims the clean ephemeral worktree.
    monkeypatch.setattr("codepulse.worktree.manager._pid_alive", lambda _pid: False)
    removed_dead = asyncio.run(mgr2.sweep_stale(datetime.now() - timedelta(hours=1)))
    assert removed_dead == ["agent-a1234567"]
    assert not Path(wt.path).exists()
