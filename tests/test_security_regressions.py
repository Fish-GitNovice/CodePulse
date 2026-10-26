"""Executable regressions for the six issues in docs/security-audit/report.md."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from codepulse.agent import Agent
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.skills.parser import parse_tool_json
from codepulse.skills.types import ToolSpec
from codepulse.tool import new_default_registry
from codepulse.tool.skill_tool import SkillTool
from codepulse.worktree import Manager, WorktreeHasChangesError
from codepulse.worktree.setup import _copy_included_ignored


class Provider:
    name = model = "offline"
    context_window = 128_000

    def __init__(self):
        self.requests = []

    async def stream(self, request):
        self.requests.append(request)
        if len(self.requests) == 1:
            yield ToolCallComplete("call", "write", {"path": "forbidden.txt", "content": "x"})
            yield StreamEnd("tool_calls")
        else:
            yield TextDelta("done")
            yield StreamEnd()


@pytest.mark.parametrize("restrictions", [
    {"allowed_tools": ["read"]}, {"denied_tools": ["write"]}, {"allowed_tools": []},
])
def test_unadvertised_tools_cannot_execute(tmp_path, restrictions):
    async def check():
        provider = Provider()
        engine = PermissionEngine(tmp_path, "acceptEdits", user_dir=tmp_path / "user")
        registry = new_default_registry(tmp_path)
        agent = Agent(provider, registry, permission_engine=engine, **restrictions)
        conv = Conversation()
        conv.add_user("fixture")
        events = [e async for e in agent.run(conv)]
        assert not any(e.err for e in events)
        assert not (tmp_path / "forbidden.txt").exists()
        assert json.loads(provider.requests[1].messages[-1].tool_results[0].content)["code"] == "tool_filtered"
        if restrictions == {"allowed_tools": []}:
            # 空白名单不等于"一个工具都不给"：`is_system` 的工具（ask_user /
            # load_skill 这类通道）永远可见，这是注册表写明的约定。要守的是
            # "业务工具一个都不能露出来"。
            advertised = {tool["name"] for tool in provider.requests[0].tools}
            system = {definition["name"] for definition in registry.definitions()
                      if registry.is_system_tool(definition["name"])}
            assert advertised == system, advertised - system
            assert "write" not in advertised
    asyncio.run(check())


@pytest.mark.parametrize(
    "name",
    ["run", "find", "search", "read", "write", "edit", "browser", "schedule",
     "bash", "glob", "grep", "shell", "command"],
)
def test_skill_cannot_shadow_builtin(name, tmp_path):
    with pytest.raises(ValueError, match="内置"):
        parse_tool_json(json.dumps({"tools": [{"name": name, "command": [sys.executable]}]}), base_dir=tmp_path)


@pytest.mark.parametrize("name", ["run", "find", "search"])
def test_registry_also_rejects_an_already_registered_builtin(name, tmp_path):
    registry = new_default_registry(tmp_path)
    original = registry.get(name)
    with pytest.raises(ValueError, match="占用"):
        registry.register_skill_tool(SkillTool(ToolSpec(name, [sys.executable], base_dir=tmp_path)))
    assert registry.get(name) is original


def test_skill_cannot_claim_mcp_namespace(tmp_path):
    from codepulse.skills.parser import parse_tool_json as parse

    # 当前 NAME_PATTERN 不允许下划线，正常输入到不了前缀检查；这里直接验证
    # 解析器对「权限层按 mcp__ 归类」的命名空间仍保持拒绝语义。
    with pytest.raises(ValueError, match="MCP"):
        parse(json.dumps({"tools": [{"name": "mcp__docs__search", "command": [sys.executable]}]}),
              base_dir=tmp_path)


def test_skill_reload_retains_disable_and_ownership(tmp_path):
    registry = new_default_registry(tmp_path)
    tool = SkillTool(ToolSpec("inspect", [sys.executable], base_dir=tmp_path))
    registry.register_skill_tool(tool)
    registry.disable("inspect")
    registry.register_skill_tool(SkillTool(tool.spec))
    assert registry.get("inspect") is None
    with pytest.raises(ValueError):
        registry.register_skill_tool(SkillTool(ToolSpec("inspect", [sys.executable], base_dir=tmp_path / "other")))


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                          check=True, text=True, timeout=20).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init")
    git(root, "config", "user.name", "Offline")
    git(root, "config", "user.email", "audit@example.invalid")
    (root / ".gitignore").write_text(".codepulse/\nsecret-dir/\n")
    (root / "file.txt").write_text("base")
    git(root, "add", ".")
    git(root, "commit", "-m", "base")
    return root


def test_safe_diff_disables_external_program(repo, tmp_path):
    helper, marker = tmp_path / "diff.py", tmp_path / "executed"
    helper.write_text(f"from pathlib import Path\nPath({str(marker)!r}).write_text('x')\n")
    git(repo, "config", "diff.external", f'"{Path(sys.executable).as_posix()}" "{helper.as_posix()}"')
    (repo / "file.txt").write_text("changed")
    engine = PermissionEngine(repo, user_dir=tmp_path / "user")
    for command in ("git diff", "git diff --no-ext-diff", "git diff --no-textconv"):
        assert engine.check("run", {"command": command}).effect == "ask"
    command = "git diff --no-ext-diff --no-textconv"
    assert engine.check("run", {"command": command}).code == "safe_command"
    result = asyncio.run(new_default_registry(repo).execute("run", {"command": command}))
    assert not result.is_error
    assert not marker.exists()
    engine.set_mode("bypassPermissions")
    assert engine.check("run", {"command": "git diff"}).effect == "allow"


@pytest.mark.parametrize("metadata", ["valid", "missing", "corrupt"])
def test_restart_never_discards_new_commits(repo, metadata):
    async def check():
        manager = Manager(repo, symlink_dirs=())
        worktree = await manager.create("saved", manual=True)
        path = Path(worktree.path)
        (path / "work.txt").write_text("valuable")
        git(path, "add", "work.txt")
        git(path, "commit", "-m", "work")
        commit = git(path, "rev-parse", "HEAD")
        record = manager.metadata_dir / "saved.json"
        if metadata == "missing":
            record.unlink()
        elif metadata == "corrupt":
            record.write_text("invalid")
        restarted = Manager(repo, symlink_dirs=())
        if metadata == "valid":
            assert restarted.get("saved").head_commit == worktree.head_commit != commit
        with pytest.raises(WorktreeHasChangesError):
            await restarted.remove("saved")
        assert (path / "work.txt").read_text() == "valuable"
        assert git(repo, "rev-parse", worktree.branch) == commit
    asyncio.run(check())


def test_ignored_directory_includes_individual_files(repo, tmp_path):
    directory = repo / "secret-dir"
    directory.mkdir()
    (directory / " spaced file.env").write_text("DUMMY=value")
    (repo / ".worktreeinclude").write_text("secret-dir/**")
    target = tmp_path / "target"
    target.mkdir()
    asyncio.run(_copy_included_ignored(repo, target, ()))
    assert (target / "secret-dir" / " spaced file.env").read_text() == "DUMMY=value"


@pytest.mark.parametrize("stop", ["cancel", "registry_timeout", "internal_timeout"])
def test_skill_termination_cleans_process_tree(tmp_path, monkeypatch, stop):
    async def check():
        ready, marker = tmp_path / "ready", tmp_path / "orphan"
        child = f"import time; from pathlib import Path; time.sleep(1); Path({str(marker)!r}).write_text('orphan')"
        parent = f"import subprocess,sys,time; from pathlib import Path; subprocess.Popen([sys.executable,'-c',{child!r}]); Path({str(ready)!r}).write_text('ready'); time.sleep(60)"
        registry = new_default_registry(tmp_path)
        registry.register_skill_tool(SkillTool(ToolSpec("sleeper", [sys.executable, "-c", parent], base_dir=tmp_path)))
        spawned = []
        original_spawn = asyncio.create_subprocess_exec

        async def tracked_spawn(*args, **kwargs):
            process = await original_spawn(*args, **kwargs)
            if args[0] == sys.executable:
                spawned.append(process)
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", tracked_spawn)
        if stop == "internal_timeout":
            monkeypatch.setattr("codepulse.tool.skill_tool.SKILL_TIMEOUT", 0.5)
        task = asyncio.create_task(registry.execute("sleeper", {}, timeout=0.5 if stop == "registry_timeout" else 10))
        try:
            if stop == "cancel":
                for _ in range(500):
                    if ready.exists() or task.done():
                        break
                    await asyncio.sleep(0.01)
                assert ready.exists()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                assert (await task).code == "timeout"
            # Under a busy event loop the registry deadline can expire before
            # process creation starts; in that case there is no tree to clean.
            if stop == "registry_timeout" and not spawned:
                assert not ready.exists()
                assert not marker.exists()
                return
            assert spawned and all(p.returncode is not None for p in spawned)
            await asyncio.sleep(1.1)
            assert not marker.exists(), "child kept running after tool termination"
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    asyncio.run(check())


def test_skill_output_is_bounded(tmp_path):
    tool = SkillTool(ToolSpec("output", [sys.executable, "-c", "print('x'*1000000)"], base_dir=tmp_path))
    result = asyncio.run(tool.execute({}))
    assert not result.is_error and len(result.content) < 10_000
    assert "[truncated]" in result.content
