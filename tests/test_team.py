"""离线验证：邮箱竞争、协作生命周期、恢复与权限边界。"""
import asyncio
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from codepulse.agent import Agent
from codepulse.agent.agent_tool import AgentTool, SubAgentHost
from codepulse.config import ProviderConfig
from codepulse.conversation import Conversation
from codepulse.llm import TextDelta, StreamEnd, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.subagent import load_catalog
from codepulse.task import Manager as TaskManager
from codepulse.team import TeamManager, FileMailbox, Member, detect_backend
from codepulse.team.coordinator import is_enabled, COORDINATOR_TOOLS
from codepulse.team.manager import TeamContext, current_team, sanitize_team_name
from codepulse.team.runtime import TeamRuntime
from codepulse.team import tools
from codepulse.tool import new_default_registry
from codepulse.tool.filter import FilterParams, apply_agent_tool_filter


class Provider:
    name = model = "offline"
    context_window = 100_000

    def __init__(self, script=None):
        self.requests = []
        self.script = script or [[TextDelta("done"), StreamEnd()]]
        self.gate = None

    async def stream(self, request):
        index = min(len(self.requests), len(self.script) - 1)
        self.requests.append(request)
        if self.gate:
            await self.gate.wait()
        for event in self.script[index]:
            yield event


def runtime(root, provider=None, worktree=None):
    provider = provider or Provider()
    registry = new_default_registry(root)
    engine = PermissionEngine(root, user_dir=root / "no-user", mode="bypassPermissions")
    host = SubAgentHost(provider, registry, permission_engine=engine, cwd=str(root))
    manager = TeamManager(root)
    tasks = TaskManager()
    agent_tool = AgentTool(load_catalog(root, user_dir=root / "no-user"), tasks, lambda: host, worktree_mgr=worktree, team_mgr=manager)
    return manager, TeamRuntime(manager, agent_tool), provider


@pytest.mark.parametrize('explicit_base', [True, False])
def test_teammate_keeps_common_project_and_role_rules(tmp_path, explicit_base, monkeypatch):
    from codepulse.memory import MemoryManager, context_trust
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))
    manager, rt, _ = runtime(tmp_path)
    from codepulse.prompt import build_system_prompt
    host = rt.agent_tool.host()
    if explicit_base:
        host.system_prompt = build_system_prompt(instructions='TEAM_PROJECT_POLICY_SENTINEL')
    else:
        (tmp_path / 'AGENTS.md').write_text('TEAM_PROJECT_POLICY_SENTINEL')
    group = manager.create('policy-test')
    member = Member('alice', agent_type='general-purpose')
    group.members[member.name] = member
    if not explicit_base:
        assert 'TEAM_PROJECT_POLICY_SENTINEL' not in rt._make_agent(group, member).system
        memory = MemoryManager(tmp_path)
        context_trust.accept(memory, context_trust.review(memory))
    agent = rt._make_agent(group, member)
    assert agent.system.startswith(host.system_prompt or build_system_prompt())
    assert agent.system.count('【身份与能力】') == 1
    assert 'TEAM_PROJECT_POLICY_SENTINEL' in agent.system
    assert '【当前角色职责】' in agent.system
    assert 'Your team is policy-test' in agent.system


async def settled(rt):
    await rt.tasks.wait_all()
    while rt.watchers:
        await asyncio.gather(*tuple(rt.watchers))
        await asyncio.sleep(0)


async def wait_for(ready, timeout=5.0):
    """轮询条件直到成立，超时即失败。

    不能用固定的短 sleep 代替：`Agent` 每轮开头把 `gather_environment` 的
    `git status` 子进程丢进线程池（避免卡住共享事件循环），「请求已发出」和
    「sleep 结束」之间因此没有稳定的时序关系。
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not ready():
        if loop.time() >= deadline:
            raise AssertionError("等待条件超时")
        await asyncio.sleep(0.01)


def test_mailbox_concurrent_send_and_consume(tmp_path):
    mailbox = FileMailbox(tmp_path, "alice")
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda i: mailbox.send("lead", str(i)), range(80)))
    assert len(mailbox.read()) == 80
    with ThreadPoolExecutor(max_workers=4) as pool:
        batches = list(pool.map(lambda _: mailbox.receive(), range(4)))
    assert sum(map(len, batches)) == 80
    assert {m.text for batch in batches for m in batch} == {str(i) for i in range(80)}
    assert not mailbox.receive()
    assert all(m["read"] for m in json.loads(mailbox.path.read_text(encoding="utf-8")))


@pytest.mark.parametrize("name", ["../alice", "a/b", "a\\b", "", "."])
def test_mailbox_rejects_traversal(tmp_path, name):
    with pytest.raises(ValueError):
        FileMailbox(tmp_path, name)


def test_manager_persistence_names_and_backend(tmp_path):
    mgr = TeamManager(tmp_path)
    team = mgr.create("../Demo Team", "in-process")
    assert team.name == "Demo-Team"
    assert team.directory.parent == mgr.root
    team.members["alice"] = Member("alice", status="running")
    team.save()
    assert mgr.create("Demo Team", "in-process").name == "Demo-Team-2"
    restored = TeamManager(tmp_path)
    assert restored.require(team.name).resolve("alice").status == "idle"
    assert sanitize_team_name("CON") == "team-CON"
    assert detect_backend({"TMUX": "yes"}, lambda _: None) == "tmux"
    assert detect_backend({"TERM_PROGRAM": "iTerm.app"}, lambda cmd: cmd == "it2") == "iterm2"
    assert detect_backend({}, lambda _: None) == "in-process"


def test_task_dependencies_atomic_and_cycle_rejection(tmp_path):
    async def check():
        mgr = TeamManager(tmp_path)
        mgr.create("demo", "in-process")
        create, update = tools.TaskCreateTool(mgr), tools.TaskUpdateTool(mgr)
        first = json.loads((await create.execute({"title": "Research"})).content)
        second = json.loads((await create.execute({"title": "Implementation", "blocked_by": [first["id"]]})).content)
        blocked = await update.execute({"task_id": second["id"], "status": "in_progress"})
        assert blocked.is_error
        cycle = await update.execute({"task_id": first["id"], "add_blocked_by": [second["id"]]})
        assert cycle.is_error
        assert mgr.tasks("demo")[0]["blocked_by"] == []
        assert not (await update.execute({"task_id": first["id"], "status": "completed"})).is_error
        assert not (await update.execute({"task_id": second["id"], "status": "in_progress"})).is_error
        bad = await create.execute({"title": "Invalid", "blocked_by": ["missing"]})
        assert bad.is_error and len(mgr.tasks("demo")) == 2
    asyncio.run(check())


def test_tool_argument_validation_and_context(tmp_path):
    async def check():
        mgr = TeamManager(tmp_path)
        team = mgr.create("demo", "in-process")
        team.members["alice"] = Member("alice")
        token = current_team.set(TeamContext("demo", "alice"))
        try:
            assert (await tools.TeamCreateTool(mgr).execute({"name": "other"})).is_error
            assert (await tools.SendMessageTool(mgr).execute({"team": "other", "to": "lead", "message": "hi"})).is_error
            assert (await tools.SendMessageTool(mgr).execute({"to": "lead", "message": "hi", "type": "plan_approval_response", "payload": {"approve": True}})).is_error
            assert not (await tools.SendMessageTool(mgr).execute({"to": "lead", "message": "hello"})).is_error
            assert team.mailbox("lead").receive()[0].sender == "alice"
        finally:
            current_team.reset(token)
        assert (await tools.TaskCreateTool(mgr).execute({"title": "x", "blocked_by": "x"})).is_error
        assert (await tools.TeamDeleteTool(mgr).execute({"name": "demo", "force": "true"})).is_error
    asyncio.run(check())


def test_team_spawn_idle_resume_and_transcript_restart(tmp_path):
    async def check():
        mgr, rt, provider = runtime(tmp_path)
        team = mgr.create("demo", "in-process")
        result = await rt.spawn("demo", "alice", "Initial task")
        await settled(rt)
        member = team.resolve("alice")
        assert member.status == "idle" and result["task_id"] == member.task_id
        assert "done" in mgr.drain_leads()[0]
        await mgr.send("demo", "lead", "alice", "Second task")
        await settled(rt)
        assert len(provider.requests) == 2
        assert len(provider.requests[-1].messages) > len(provider.requests[0].messages)
        assert "Second task" in str(provider.requests[-1].messages)
        await rt.close()
        mgr2, rt2, provider2 = runtime(tmp_path)
        await mgr2.send("demo", "lead", "alice", "After restart")
        await settled(rt2)
        assert len(provider2.requests[0].messages) >= 5
        assert "After restart" in str(provider2.requests[0].messages)
        assert "Second task" in str(provider2.requests[0].messages)
        await rt2.close()
    asyncio.run(check())


def test_team_namespaces_and_broadcast(tmp_path):
    async def check():
        mgr, rt, provider = runtime(tmp_path)
        for name in ("one", "two"):
            mgr.create(name, "in-process")
            await rt.spawn(name, "alice", name)
        await settled(rt)
        assert len(rt.tasks.list()) == 2
        assert len({t.name for t in rt.tasks.list()}) == 2
        await mgr.send("one", "lead", "*", "one only")
        await settled(rt)
        assert len(provider.requests) == 3
        assert not mgr.require("two").mailbox("alice").read()
        await rt.close()
    asyncio.run(check())


def test_messages_while_running_and_delete_guard(tmp_path):
    async def check():
        provider = Provider()
        provider.gate = asyncio.Event()
        mgr, rt, _ = runtime(tmp_path, provider)
        mgr.create("demo", "in-process")
        await rt.spawn("demo", "alice", "task")
        # 等成员真正开始流式（第一轮请求已经发出），不能靠一个固定的短 sleep：
        # 每轮开头还有一个丢进线程池的 `git status`，0.01s 可能赶不上。
        await wait_for(lambda: len(provider.requests) >= 1)
        with pytest.raises(ValueError, match="活跃"):
            await mgr.delete("demo")
        await mgr.send("demo", "lead", "alice", "message during stream")
        provider.gate.set()
        await settled(rt)
        assert len(provider.requests) == 2
        assert "message during stream" in str(provider.requests[-1].messages)
        await mgr.send("demo", "lead", "alice", "bye", type="shutdown_request")
        assert mgr.require("demo").resolve("alice").status == "stopped"
        await mgr.delete("demo")
        assert not mgr.list()
        await rt.close()
    asyncio.run(check())


def test_plan_approval_gates_file_tools(tmp_path):
    async def check():
        provider = Provider([[TextDelta("My plan"), StreamEnd()], [TextDelta("Implemented"), StreamEnd()]])
        mgr, rt, _ = runtime(tmp_path, provider)
        team = mgr.create("demo", "in-process")
        await rt.spawn("demo", "alice", "Implement", plan_mode_required=True)
        await settled(rt)
        member = team.resolve("alice")
        assert member.status == "awaiting_approval"
        assert "write" not in {t["name"] for t in provider.requests[0].tools}
        await mgr.send("demo", "lead", "alice", "Approved", type="plan_approval_response", payload={"approve": True})
        await settled(rt)
        assert member.status == "idle"
        assert "write" in {t["name"] for t in provider.requests[1].tools}
        await rt.close()
    asyncio.run(check())


def test_agent_tool_team_parameter_and_legacy_message(tmp_path):
    async def check():
        mgr, rt, _ = runtime(tmp_path)
        mgr.create("demo", "in-process")
        result = await rt.agent_tool.execute({"prompt": "Task", "description": "Test", "team_name": "demo", "name": "alice"})
        assert not result.is_error
        await settled(rt)
        from codepulse.task import Manager
        from codepulse.task.tools import SendMessageTool
        legacy = Manager()
        agent = Agent(Provider(), new_default_registry(tmp_path))
        await legacy.launch(agent, Conversation(), "old", "task")
        await legacy.wait_all()
        routed = tools.SendMessageTool(mgr, SendMessageTool(legacy))
        assert not (await routed.execute({"name": "old", "message": "More"})).is_error
        await legacy.wait_all()
        await rt.close()
    asyncio.run(check())


def test_coordinator_and_regular_subagent_filters(tmp_path):
    assert not is_enabled(False, {"CODEPULSE_COORDINATOR_MODE": "true"})
    assert not is_enabled(True, {})
    assert is_enabled(True, {"CODEPULSE_COORDINATOR_MODE": "YeS"})
    assert "write" not in COORDINATOR_TOOLS and "SpawnTeammate" in COORDINATOR_TOOLS
    names = apply_agent_tool_filter(FilterParams(all=["Agent", "TeamCreate", "SpawnTeammate", "TaskCreate", "read"]))
    assert names == ["read"]


def test_coordinator_filter_is_enforced_at_execution(tmp_path):
    async def check():
        provider = Provider([[ToolCallComplete("x", "write", {"path": "bad.txt", "content": "bad"}), StreamEnd(stop_reason="tool_calls")], [TextDelta("stopped"), StreamEnd()]])
        agent = Agent(provider, new_default_registry(tmp_path), permission_mode="bypassPermissions", tool_filter=lambda n: n in COORDINATOR_TOOLS)
        conv = Conversation()
        with pytest.raises(RuntimeError, match="blocked"):
            await agent.run_to_completion(conv, "Task")
        assert agent.completion_report["status"] == "needs_attention"
        assert not (tmp_path / "bad.txt").exists()
        assert "tool_filtered" in str(conv.messages())
    asyncio.run(check())


def test_mailbox_cross_process_writers(tmp_path):
    code = """import sys
from codepulse.team import FileMailbox
m = FileMailbox(sys.argv[1], 'alice')
for i in range(20): m.send(sys.argv[2], str(i))
"""
    workers = [subprocess.Popen([sys.executable, "-c", code, str(tmp_path), str(i)], stdout=subprocess.PIPE, stderr=subprocess.PIPE) for i in range(4)]
    try:
        for worker in workers:
            out, err = worker.communicate(timeout=20)
            assert worker.returncode == 0, err.decode(errors="replace")
    finally:
        for worker in workers:
            if worker.poll() is None:
                worker.kill()
                worker.wait()
    messages = FileMailbox(tmp_path, "alice").receive()
    assert len(messages) == 80
    assert len({(m.sender, m.text) for m in messages}) == 80


def test_invalid_approval_does_not_enter_mailbox_and_rejection_keeps_plan(tmp_path):
    async def check():
        provider = Provider()
        provider.gate = asyncio.Event()
        mgr, rt, _ = runtime(tmp_path, provider)
        team = mgr.create("demo", "in-process")
        await rt.spawn("demo", "alice", "plan", plan_mode_required=True)
        with pytest.raises(ValueError, match="待审批"):
            await mgr.send("demo", "lead", "alice", "too early", type="plan_approval_response", payload={"approve": True})
        assert not team.mailbox("alice").read()
        provider.gate.set()
        await settled(rt)
        await mgr.send("demo", "lead", "alice", "revise plan", type="plan_approval_response", payload={"approve": False})
        await settled(rt)
        assert team.resolve("alice").status == "awaiting_approval"
        assert "write" not in {t["name"] for t in provider.requests[-1].tools}
        await rt.close()
    asyncio.run(check())


def test_regular_subagent_cannot_impersonate_team_lead(tmp_path):
    from codepulse.agent.context import active_agent
    async def check():
        mgr = TeamManager(tmp_path)
        team = mgr.create("demo", "in-process")
        child = Agent(Provider(), new_default_registry(tmp_path), origin="definition")
        with active_agent(child, Conversation()):
            result = await tools.SendMessageTool(mgr).execute({"team": "demo", "to": "lead", "message": "pretend lead"})
            assert (await tools.TeamCreateTool(mgr).execute({"name": "forbidden"})).is_error
        assert result.is_error and not team.mailbox("lead").read()
    asyncio.run(check())


def test_two_teammates_worktree_edit_commit_merge(tmp_path):
    from codepulse.worktree import Manager as WorktreeManager
    def git(*args, cwd=tmp_path):
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout
    git("init", "-q")
    git("config", "user.email", "offline@example.com")
    git("config", "user.name", "offline")
    original = "Section A: old\n\nseparate\n\nSection B: old\n"
    (tmp_path / "DEMO.md").write_text(original, encoding="utf-8")
    git("add", "DEMO.md")
    git("commit", "-qm", "base")
    class EditingProvider(Provider):
        async def stream(self, request):
            self.requests.append(request)
            calls = [use for msg in request.messages for use in msg.tool_uses]
            section = "A" if request.messages[0].content == "alice" else "B"
            if not calls:
                yield ToolCallComplete("read", "read", {"path": "DEMO.md"})
                yield StreamEnd(stop_reason="tool_calls")
            elif len(calls) == 1:
                yield ToolCallComplete("edit", "edit", {"path": "DEMO.md", "old_string": f"Section {section}: old", "new_string": f"Section {section}: new"})
                yield StreamEnd(stop_reason="tool_calls")
            else:
                yield TextDelta("edited")
                yield StreamEnd()
    async def check():
        mgr, rt, _ = runtime(tmp_path, EditingProvider(), WorktreeManager(tmp_path, symlink_dirs=[]))
        team = mgr.create("demo", "in-process")
        await asyncio.gather(*(rt.spawn("demo", name, name, isolation="worktree") for name in ("alice", "bob")))
        await settled(rt)
        alice, bob = team.resolve("alice"), team.resolve("bob")
        assert alice.worktree_path != bob.worktree_path
        assert (tmp_path / "DEMO.md").read_text(encoding="utf-8") == original
        assert "Section A: new" in (Path(alice.worktree_path) / "DEMO.md").read_text(encoding="utf-8")
        assert "Section B: new" in (Path(bob.worktree_path) / "DEMO.md").read_text(encoding="utf-8")
        for member in (alice, bob):
            git("add", "DEMO.md", cwd=member.worktree_path)
            git("commit", "-qm", member.name, cwd=member.worktree_path)
            git("merge", "--no-edit", member.branch)
        merged = (tmp_path / "DEMO.md").read_text(encoding="utf-8")
        assert "Section A: new" in merged and "Section B: new" in merged
        await mgr.delete("demo")
        assert Path(alice.worktree_path).exists()  # preserve work for review
        await rt.close()
    asyncio.run(check())


def test_tmux_backend_spawn_uses_argv_and_does_not_fallback(tmp_path, monkeypatch):
    from codepulse.team import pane
    calls = []
    async def command(*argv):
        calls.append(argv)
        return "%42"
    monkeypatch.setattr(pane, "command", command)
    monkeypatch.setenv("TMUX", "existing-session")
    async def check():
        mgr, rt, _ = runtime(tmp_path)
        team = mgr.create("demo", "tmux")
        await rt.spawn("demo", "alice", "task with $(no_shell)")
        assert team.resolve("alice").pane_id == "%42"
        assert calls[0][:2] == ("tmux", "split-window")
        assert "--teammate" in calls[0] and "task with $(no_shell)" not in calls[0]
        assert team.mailbox("alice").read()[0].text == "task with $(no_shell)"
        async def fail(*args):
            raise RuntimeError("tmux unavailable")
        monkeypatch.setattr(pane, "command", fail)
        with pytest.raises(RuntimeError, match="unavailable"):
            await rt.spawn("demo", "bob", "task")
        assert "bob" not in team.members and not rt.tasks.list()
        monkeypatch.setattr(pane, "command", command)
        await rt.close()
    asyncio.run(check())


def test_teams_ui_and_auto_resume_preserve_draft(tmp_path, monkeypatch):
    from codepulse.tui.app import CodePulseApp, InputArea
    from codepulse.tui.teams import TeamsScreen
    from codepulse.memory import MemoryManager
    provider = Provider()
    monkeypatch.setattr("codepulse.tui.app.new_provider", lambda cfg: provider)
    async def check():
        manager = TeamManager(tmp_path)
        app = CodePulseApp([ProviderConfig("offline", "openai", "unused", "offline")], new_default_registry(tmp_path),
                         team_mgr=manager, task_mgr=TaskManager(), subagent_catalog=load_catalog(tmp_path))
        app.memory_manager = MemoryManager(tmp_path, tmp_path / "isolated-memory")
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.press("ctrl+t")
            assert isinstance(app.screen, TeamsScreen)
            await pilot.press("escape")
            await pilot.pause()
            area = app.query_one("#input", InputArea)
            area.load_text("draft must survive")
            team = manager.create("demo", "in-process")
            team.members["alice"] = Member("alice", last_message="Finished")
            team.mailbox("lead").send("alice", "Finished", type="idle_notification")
            await asyncio.sleep(0.8)
            await pilot.pause()
            assert area.text == "draft must survive"
            # 自动恢复走 0.5s 轮询 + 一次完整请求装配，固定 sleep 容易卡在边界上。
            for _ in range(40):
                if provider.requests:
                    break
                await asyncio.sleep(0.1)
            assert len(provider.requests) == 1
            assert "Finished" in str(provider.requests[0].messages)
            assert "team-notification" in str(app.conversation.messages())
            await pilot.press("ctrl+t")
            await pilot.pause()
            assert "alice" in app.export_screenshot()
            await pilot.press("escape")
    asyncio.run(check())


def test_independent_member_cli_uses_selected_provider_and_reports_progress(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from codepulse.team import member_cli
    mgr = TeamManager(tmp_path)
    team = mgr.create("demo", "tmux")
    member = Member("alice", backend_type="tmux", provider_name="second", model="custom", permission_mode="acceptEdits")
    team.members["alice"] = member
    team.save()
    config = tmp_path / ".codepulse" / "config.yaml"
    config.write_text("providers:\n  - {name: first, protocol: openai, api_key: unused, model: first-model}\n  - {name: second, protocol: openai, api_key: unused, model: second-model}\n", encoding="utf-8")
    team.mailbox("alice").send("lead", "read README")
    seen = []
    class PaneProvider(Provider):
        async def stream(self, request):
            self.requests.append(request)
            yield TextDelta("pane done")
            team.mailbox("alice").send("lead", "stop", type="shutdown_request")
            yield StreamEnd(input_tokens=12, output_tokens=3)
    provider = PaneProvider()
    def new_provider(cfg):
        seen.append((cfg.name, cfg.model))
        return provider
    from unittest.mock import AsyncMock
    from codepulse.hook import Engine, Event
    hooks = Engine()
    dispatch = AsyncMock(wraps=hooks.dispatch)
    drain = AsyncMock(wraps=hooks.wait_for_pending)
    monkeypatch.setattr(hooks, "dispatch", dispatch)
    monkeypatch.setattr(hooks, "wait_for_pending", drain)
    monkeypatch.setattr("codepulse.team.member_cli.load_hooks_with_pending", lambda root: (hooks, []))
    monkeypatch.setattr(member_cli, "new_provider", new_provider)
    asyncio.run(member_cli.run(SimpleNamespace(project=str(tmp_path), team="demo", member="alice")))
    assert seen == [("second", "second-model"), ("second", "custom")]
    assert Event.STOP in [call.args[0] for call in dispatch.await_args_list]
    drain.assert_awaited_once()
    assert "read README" in str(provider.requests[0].messages)
    progress = json.loads((team.directory / "progress" / f"{member.agent_id}.json").read_text(encoding="utf-8"))
    assert progress["status"] == "stopped" and progress["tokens"] == 15
    assert len(team.mailbox("lead").receive()) == 2


def test_pane_normal_close_relaunch_and_explicit_stop_persists(tmp_path, monkeypatch):
    from codepulse.team import pane
    calls = []
    async def command(*argv):
        calls.append(argv)
        return "%42"
    monkeypatch.setattr(pane, "command", command)
    async def check():
        mgr, rt, _ = runtime(tmp_path)
        team = mgr.create("demo", "tmux")
        await rt.spawn("demo", "alice", "first")
        await rt.close()
        assert team.resolve("alice").status == "idle" and not team.resolve("alice").pane_id
        mgr2, rt2, _ = runtime(tmp_path)
        await mgr2.send("demo", "lead", "alice", "resume")
        assert mgr2.require("demo").resolve("alice").pane_id == "%42"
        await rt2.stop_member(mgr2.require("demo"), mgr2.require("demo").resolve("alice"))
        await rt2.close()
        assert TeamManager(tmp_path).require("demo").resolve("alice").status == "stopped"
        assert sum(argv[1] in {"new-session", "split-window"} for argv in calls) == 2
    asyncio.run(check())


def test_iterm_pane_creation_and_failed_start_closes_pane(tmp_path, monkeypatch):
    from codepulse.team import pane
    calls = []
    async def command(*argv):
        calls.append(argv)
        if argv[2] == "split":
            return "Created new pane: pane-uuid"
        if argv[2] == "run":
            raise RuntimeError("unable to start")
        return ""
    monkeypatch.setattr(pane, "command", command)
    async def check():
        mgr = TeamManager(tmp_path)
        team = mgr.create("demo", "iterm2")
        member = Member("alice", backend_type="iterm2")
        with pytest.raises(RuntimeError, match="unable to start"):
            await pane.spawn_pane(team, member, tmp_path)
        assert calls[-1] == ("it2", "session", "close", "-f", "-s", "pane-uuid")
        assert "--teammate" in calls[1][-1]
    asyncio.run(check())


def test_separate_manager_refreshes_new_peer_roster(tmp_path):
    lead = TeamManager(tmp_path)
    team = lead.create("demo", "in-process")
    peer = TeamManager(tmp_path)
    team.members["bob"] = Member("bob")
    team.save()
    assert peer.require("demo").resolve("bob").agent_id == team.resolve("bob").agent_id


def test_lead_prompt_adapts_to_worktree_availability():
    from codepulse.team.coordinator import LEAD_PROMPT, lead_prompt

    with_wt = lead_prompt(worktree_enabled=True)
    without_wt = lead_prompt(worktree_enabled=False)
    assert with_wt == LEAD_PROMPT
    assert "isolation=worktree" in with_wt
    assert 'do NOT pass isolation="worktree"' in without_wt
    assert "git merge" not in without_wt


def test_spawn_teammate_tool_defaults_to_active_team_and_explains_missing_worktree(tmp_path):
    async def check():
        mgr, rt, _ = runtime(tmp_path, worktree=None)
        create = tools.TeamCreateTool(mgr)
        spawn = tools.SpawnTeammateTool(mgr)
        task_create = tools.TaskCreateTool(mgr)
        task_update = tools.TaskUpdateTool(mgr)
        assert not (await create.execute({"name": "demo", "backend": ""})).is_error
        res = await spawn.execute({"name": "alice", "task": "Implement", "team": "", "isolation": "", "subagent_type": "", "model": ""})
        assert not res.is_error
        assert json.loads(res.content)["team"] == "demo"
        created_task = await task_create.execute({"title": "Build UI", "description": "", "assignee": ""})
        assert not created_task.is_error
        missing_update = await task_update.execute({"task_id": "missing"})
        assert missing_update.is_error and "任务不存在" in missing_update.content
        await settled(rt)
        bad_wt = await spawn.execute({"name": "bob", "task": "Implement", "isolation": "worktree"})
        assert bad_wt.is_error
        assert "当前目录不支持 Worktree 隔离" in bad_wt.content
        assert "省略 isolation 参数" in bad_wt.content
        await rt.close()
    asyncio.run(check())


def test_teammate_defers_large_mcp_catalog_instead_of_overflowing_budget(tmp_path):
    """Teammates must keep adaptive tool_loading enabled so large MCP catalogs don't blow context_window."""
    from codepulse.tool import BaseTool, Result

    class HeavyMCPTool(BaseTool):
        def __init__(self, idx: int):
            self.name = f"mcp__rea__op_{idx:03d}"
            self.description = f"Heavy reverse-engineering tool #{idx}"
            self.parameters = {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "x" * 2400},
                    "options": {"type": "string", "description": "y" * 2400},
                },
            }

        async def execute(self, args):
            return Result("ok")

    async def check():
        provider = Provider()
        provider.context_window = 300_000
        provider._max_output_tokens = 65_536
        mgr, rt, _ = runtime(tmp_path, provider=provider)
        host = rt.agent_tool.host()
        for i in range(180):
            host.registry.register(HeavyMCPTool(i))
        team = mgr.create("pvz", "in-process")
        await rt.spawn("pvz", "art-lawn", "Draw the lawn")
        await settled(rt)
        member = team.resolve("art-lawn")
        assert member.status == "idle", member.last_message
        assert len(provider.requests) == 1
        exposed = {t["name"] for t in provider.requests[0].tools}
        assert "discover_tools" in exposed
        assert {"SendMessage", "TaskCreate", "TaskUpdate"} <= exposed
        assert "mcp__rea__op_000" not in exposed
        await rt.close()

    asyncio.run(check())


def test_teammate_inherits_media_tool_configs_summary_provider_and_provider_model(tmp_path):
    async def check():
        provider = Provider()
        provider.name = "dashscope"
        provider.model = "deepseek-v4.1-flash-1017"
        summary = Provider()
        summary.name = "dashscope-summary"
        summary.model = "deepseek-v4.1-flash-1017"
        mgr, rt, _ = runtime(tmp_path, provider=provider)
        host = rt.agent_tool.host()
        host.summary_provider = summary
        user_cfg = tmp_path / "user" / "config.yaml"
        fallback_cfg = tmp_path / "fallback" / "config.yaml"
        trust_cfg = tmp_path / "trust.json"
        for tool_name in ("generate_image", "generate_video"):
            tool = host.registry.get(tool_name)
            tool.user_config = user_cfg
            tool.fallback_config = fallback_cfg
            if hasattr(tool, "trust_path"):
                tool.trust_path = trust_cfg
        team = mgr.create("media", "in-process")
        await rt.spawn("media", "artist", "Generate art")
        await settled(rt)
        member = team.resolve("artist")
        assert member.provider_name == "dashscope"
        assert member.provider_model == "deepseek-v4.1-flash-1017"
        agent = rt._make_agent(team, member)
        assert agent.context_manager is not None
        assert agent.context_manager.summary_provider is summary
        for tool_name in ("generate_image", "generate_video"):
            child_tool = agent.registry.get(tool_name)
            assert child_tool.user_config == user_cfg
            assert child_tool.fallback_config == fallback_cfg
        assert agent.registry.get("generate_video").trust_path == trust_cfg
        await rt.close()

    asyncio.run(check())


def test_mailbox_ack_consumes_only_peeked_ids_preserving_new_arrivals(tmp_path):
    mailbox = FileMailbox(tmp_path, "alice")
    first = mailbox.send("lead", "task 1")
    second = mailbox.send("lead", "task 2")

    peeked = mailbox.read()
    assert [m.id for m in peeked] == [first.id, second.id]

    # A third message arrives between read() and ack()
    third = mailbox.send("lead", "task 3")
    acked = mailbox.ack([m.id for m in peeked])
    assert [m.id for m in acked] == [first.id, second.id]

    remaining = mailbox.read()
    assert [m.id for m in remaining] == [third.id]
    assert [m.id for m in mailbox.receive()] == [third.id]
    assert mailbox.read() == []
