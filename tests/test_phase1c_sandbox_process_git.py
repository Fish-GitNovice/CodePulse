"""Phase 1C regression tests: sandbox browser fix, Worktree notice alignment, SkillTool filter & active_skills inheritance, background ring buffer + read_process/kill_process, git archival."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from codepulse import background
from codepulse.agent.agent_tool import AgentArgs, AgentTool, SubAgentHost
from codepulse.agent.agent_worktree import build_worktree_notice
from codepulse.agent.progress import ToolProgress
from codepulse.background import BackgroundTasks, background_scope
from codepulse.compact.state import new_session_runtime
from codepulse.permission import PermissionEngine
from codepulse.permission.sandbox import PathSandbox
from codepulse.skills.active import ActiveSkills
from codepulse.skills.types import ToolSpec
from codepulse.subagent.definition import Definition, Source
from codepulse.team.runtime import _team_worktree_guidance
from codepulse.tool import new_default_registry, with_cwd
from codepulse.agent.context import active_agent
from codepulse.conversation import Conversation
from codepulse.tool.base import MAX_CONTENT
from codepulse.tool.filter import FilterParams, apply_agent_tool_filter, is_mcp_or_skill
from codepulse.tool.git import GitTool
from codepulse.tool.skill_tool import SkillTool


def test_worktree_sandbox_blocks_browser_and_kill_process(tmp_path):
    sandbox = PathSandbox(tmp_path)
    sandbox.root_only = True
    assert sandbox.worktree_execution_error("browser")
    assert sandbox.worktree_execution_error("browser_snapshot")
    assert sandbox.worktree_execution_error("kill_process")
    assert sandbox.worktree_execution_error("git_commit")
    assert not sandbox.worktree_execution_error("read")
    assert not sandbox.worktree_execution_error("git_status")


def test_worktree_notices_reflect_actual_sandbox_restrictions(tmp_path):
    sandbox = PathSandbox(tmp_path)
    sandbox.root_only = True
    notice = build_worktree_notice("/repo", str(tmp_path), sandbox=sandbox)
    assert "禁止写类 Git 操作" in notice
    if sandbox.worktree_execution_error("run"):
        assert "请勿尝试调用 run" in notice

    team_guide = _team_worktree_guidance(sandbox)
    assert "Write-mode Git tools" in team_guide
    if sandbox.worktree_execution_error("run"):
        assert "do not call `run`" in team_guide


def test_skill_tool_filter_and_active_skills_cloned_to_subagents(tmp_path):
    assert is_mcp_or_skill("mcp__srv__op")
    assert not is_mcp_or_skill("custom_skill_op")
    assert is_mcp_or_skill("custom_skill_op", skill_tool_names={"custom_skill_op"})

    filtered = apply_agent_tool_filter(
        FilterParams(
            all=["read", "write", "custom_skill_op", "browser"],
            background=True,
            skill_tools=frozenset({"custom_skill_op"}),
        )
    )
    assert "custom_skill_op" in filtered
    assert "browser" not in filtered

    # Registry reports SkillTool names and _build_child clones ActiveSkills without aliasing.
    registry = new_default_registry(tmp_path)
    spec = ToolSpec(
        name="custom_skill_op",
        description="demo",
        input_schema={"type": "object", "properties": {}},
        command=[sys.executable, "-c", "print('ok')"],
        base_dir=str(tmp_path),
    )
    registry.register(SkillTool(spec))
    assert "custom_skill_op" in registry.skill_tool_names()

    parent_skills = ActiveSkills()
    parent_skills.activate("sop-a", "Do step A", source="user", path="sop-a/SKILL.md")

    provider = SimpleNamespace(name="demo", model="demo", capabilities=frozenset({"tool_use"}), context_window=128_000)
    host = SubAgentHost(provider=provider, registry=registry, cwd=str(tmp_path), active_skills=parent_skills)
    agent_tool = AgentTool(catalog=SimpleNamespace(), task_manager=SimpleNamespace(), host=lambda: host)
    defn = Definition(name="worker", description="w", system_prompt="help", source=Source.BUILTIN)
    child = agent_tool._build_child(host, defn, AgentArgs(), ["read"], [], False, False, "worker")
    assert child.active_skills is not None
    assert child.active_skills is not parent_skills
    assert child.active_skills.names() == ["sop-a"]
    child.active_skills.activate("sop-b", "Child only", source="user", path="sop-b/SKILL.md")
    assert parent_skills.names() == ["sop-a"]


def test_deliver_honors_cwd_from_ctx(tmp_path):
    main_dir = tmp_path / "main"
    wt_dir = tmp_path / "wt"
    main_dir.mkdir()
    wt_dir.mkdir()
    (wt_dir / "report.txt").write_text("worktree artifact", encoding="utf-8")

    registry = new_default_registry(main_dir)
    with with_cwd(wt_dir):
        res = asyncio.run(registry.execute("deliver", {"path": "report.txt"}))
    assert not res.is_error
    payload = json.loads(res.content)
    assert Path(payload["path"]).resolve() == (wt_dir / "report.txt").resolve()


def test_background_ring_buffer_keeps_head_and_latest_tail_with_monotonic_offsets(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(background, "OUTPUT_LIMIT", 4096)
    hub = BackgroundTasks()
    script = tmp_path / "spam.py"
    script.write_text(
        "import sys\n"
        "sys.stdout.write('HEAD_BANNER_START\\n')\n"
        "sys.stdout.write('M' * 12000 + '\\n')\n"
        "sys.stdout.write('TAIL_MARKER_END\\n')\n"
        "sys.stdout.flush()\n",
        encoding="utf-8",
    )
    scope = ("proj", "ring-s1")
    view = hub.start(f'"{sys.executable}" "{script}"', cwd=str(tmp_path), scope=scope)
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline and hub.get(view.terminal_id).status == "running":
        time.sleep(0.02)
    final_view = hub.get(view.terminal_id)
    assert final_view is not None and final_view.status == "completed"
    assert final_view.truncated is True
    assert final_view.output_bytes > 12000

    # Read from offset 0 -> gets fixed head, reports skipped_bytes, jumps next_offset to tail_start.
    first = hub.read_window(view.terminal_id, 0, max_bytes=4096, scope=scope)
    assert first is not None
    assert "HEAD_BANNER_START" in first["output"]
    assert first["skipped_bytes"] > 0
    assert first["has_more"] is True

    # Continue reading from next_offset -> reaches rolling tail end with TAIL_MARKER_END!
    second = hub.read_window(view.terminal_id, first["next_offset"], max_bytes=8192, scope=scope)
    assert second is not None
    assert "TAIL_MARKER_END" in second["output"]
    assert second["next_offset"] == final_view.output_bytes
    assert second["has_more"] is False

    # Cross-scope access is strictly rejected.
    assert hub.read_window(view.terminal_id, 0, scope=("proj", "other-session")) is None


def test_read_process_and_kill_process_tools_and_permissions(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))
    assert "read_process" in ToolProgress.POLL_TOOLS

    engine = PermissionEngine(tmp_path, user_dir=tmp_path / "user", mode="default")
    assert engine.check("read_process", {"terminal_id": "term_1"}).effect == "allow"
    assert engine.check("kill_process", {"terminal_id": "term_1"}).effect == "ask"

    plan_engine = PermissionEngine(tmp_path, user_dir=tmp_path / "user", mode="plan")
    assert plan_engine.check("read_process", {"terminal_id": "term_1"}).effect == "allow"
    assert plan_engine.check("kill_process", {"terminal_id": "term_1"}).effect == "deny"

    registry = new_default_registry(tmp_path)
    script = tmp_path / "worker.py"
    script.write_text(
        "import sys, time\n"
        "print('ready-line', flush=True)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    with background_scope(tmp_path, "proc-session-1"):
        start_res = asyncio.run(
            registry.execute("run", {"command": f'"{sys.executable}" "{script}"', "run_in_background": True})
        )
        assert not start_res.is_error
        start_data = json.loads(start_res.content)
        tid = start_data["terminal_id"]
        assert "read_process" in start_data["message"] and "kill_process" in start_data["message"]

        read_res = asyncio.run(
            registry.execute("read_process", {"terminal_id": tid, "offset": 0, "wait_seconds": 5})
        )
        assert not read_res.is_error
        read_data = json.loads(read_res.content)
        assert "ready-line" in read_data["output"]
        assert read_data["running"] is True

        # Cross-session read & kill must fail closed.
        with background_scope(tmp_path, "proc-session-2"):
            cross_read = asyncio.run(registry.execute("read_process", {"terminal_id": tid}))
            assert cross_read.is_error and cross_read.code == "process_not_found"
            cross_kill = asyncio.run(registry.execute("kill_process", {"terminal_id": tid}))
            assert cross_kill.is_error and cross_kill.code == "process_not_found"

        kill_res = asyncio.run(registry.execute("kill_process", {"terminal_id": tid}))
        assert not kill_res.is_error
        kill_data = json.loads(kill_res.content)
        assert kill_data["outcome"] == "cancelled"


def test_git_tool_archives_oversized_output_instead_of_dropping_it(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))
    runtime = new_session_runtime(tmp_path)
    huge_patch = "HEAD_DIFF_MARKER\n" + ("+line of diff\n" * (MAX_CONTENT // 10)) + "TAIL_DIFF_MARKER\n"

    async def fake_execute_git(name, args, cwd, sandbox):
        return {"exit_code": 0, "patch": huge_patch, "stdout": "", "stderr": ""}

    monkeypatch.setattr("codepulse.git_runtime.execute_git", fake_execute_git)
    tool = GitTool(tmp_path, name="git_diff")
    fake_agent = SimpleNamespace(context_manager=SimpleNamespace(runtime=runtime))
    with active_agent(fake_agent, Conversation()):
        res = asyncio.run(tool.execute({}))

    assert not res.is_error
    assert res.truncated is True
    assert res.archive_path
    archive_file = Path(res.archive_path)
    assert archive_file.is_file()
    archived_text = archive_file.read_text(encoding="utf-8")
    assert "HEAD_DIFF_MARKER" in archived_text and "TAIL_DIFF_MARKER" in archived_text

    payload = json.loads(res.content)
    assert payload["archive_path"] == res.archive_path
    assert "HEAD_DIFF_MARKER" in payload["patch"]
    assert "TAIL_DIFF_MARKER" in payload["patch"]
    assert payload["output_truncated"] is True
