"""Task ownership, team lifecycle and worktree rollback regression tests."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json

import pytest

from codepulse.team.manager import Member, TeamContext, TeamManager, current_team
from codepulse.team.tools import TaskCreateTool, TaskListTool, TaskUpdateTool
from codepulse.task import Status
from codepulse.worktree import Manager
from test_team import runtime, settled
from test_worktree import git, repo as repo


@pytest.fixture
def board(tmp_path):
    mgr = TeamManager(tmp_path)
    team = mgr.create("group", "in-process")
    for name in ("a", "b"):
        mgr.set_member(team, name, Member(name))
    team.save()
    return mgr, team


@pytest.mark.parametrize("action_type", ["shell", "subagent"])
def test_isolated_member_does_not_execute_or_consume_parent_hooks(tmp_path, action_type, monkeypatch):
    from codepulse.hook import Engine, Event, ExecutionResult
    from codepulse.hook.rule import Action, Rule, PromptAction, ShellAction, SubagentAction
    tree = tmp_path / "isolated"
    tree.mkdir()
    manager, rt, _ = runtime(tmp_path)
    team = manager.create("hooks")
    member = Member("alice", agent_type="general-purpose", worktree_path=str(tree))
    team.members[member.name] = member
    action = (Action("shell", shell=ShellAction("echo parent")) if action_type == "shell" else
              Action("subagent", subagent=SubagentAction("review", "check")))
    engine = Engine([Rule("guard", Event.PRE_TOOL_USE, action, only_once=True),
                     Rule("tip", Event.STOP, Action("prompt", prompt=PromptAction("ok")), only_once=True)])
    rt.agent_tool.host().hook_engine = engine
    child = rt._make_agent(team, member)
    calls = []

    async def invoke(rule, data, **kwargs):
        calls.append(rule.name)
        return ExecutionResult()

    monkeypatch.setattr(engine.executor, "run", invoke)
    assert child.hook_engine is not engine
    outcome = asyncio.run(child.hook_engine.dispatch("PreToolUse"))
    assert outcome.blocked and "Worktree" in outcome.reason
    assert asyncio.run(child.hook_engine.dispatch("Stop")).injected_prompts == ["ok"]
    assert calls == []
    asyncio.run(engine.dispatch("PreToolUse"))
    asyncio.run(engine.dispatch("Stop"))
    assert calls == ["guard", "tip"]


def test_worktree_allows_read_only_git_but_never_mutates_shared_metadata(tmp_path):
    from codepulse.permission import PermissionEngine
    from codepulse.tool import new_default_registry
    registry = new_default_registry(tmp_path)
    registry.sandbox.root_only = True
    engine = PermissionEngine(tmp_path, "bypassPermissions", sandbox=registry.sandbox)
    assert engine.check("git_status", {}).allowed
    visible = set(registry.names())
    assert "git_status" in visible and "write" in visible
    assert registry.count() == len(visible)
    assert {d["name"] for d in registry.definitions()} == visible
    filtered = {d["name"] for d in registry.definitions_filtered(["git_status", "git_commit"])}
    assert "git_status" in filtered and "git_commit" not in filtered
    for name, args in (("git_commit", {"message": "no"}), ("git_branch", {"action": "delete", "name": "test"}),
                       ("git_stage", {"paths": ["file"]}), ("git_push", {})):
        assert engine.check(name, args).code == "worktree_boundary"
        assert name not in visible
        assert asyncio.run(registry.execute(name, args)).code == "worktree_boundary"
        assert asyncio.run(registry.get(name).execute(args)).code == "worktree_boundary"
    for path in (".git", ".git/config", "nested/.Git/hooks/a"):
        assert engine.check("write", {"path": path, "content": "no"}).effect == "deny"
    assert engine.check("write", {"path": "src/file.py", "content": "ok"}).allowed


def invoke(tool, **args):
    return asyncio.run(tool.execute(args))


def create(mgr, **args):
    response = invoke(TaskCreateTool(mgr), title="work", **args)
    assert not response.is_error, response.content
    return json.loads(response.content)["id"]


@pytest.mark.parametrize("change", ["reset", "add_blocks", "add_blocked_by"])
@pytest.mark.parametrize("status", ["in_progress", "completed"])
def test_dependency_invariants_cover_both_ends_of_every_edge(board, change, status):
    mgr, team = board
    first, other = create(mgr), create(mgr)
    last = create(mgr, blocked_by=[first])
    update = TaskUpdateTool(mgr)
    assert not invoke(update, task_id=first, status="completed").is_error
    assert not invoke(update, task_id=last, status=status).is_error
    snapshot = mgr.tasks(team.name)
    attempt = {"reset": dict(task_id=first, status="pending"),
               "add_blocks": dict(task_id=other, add_blocks=[last]),
               "add_blocked_by": dict(task_id=last, add_blocked_by=[other])}[change]
    assert invoke(update, **attempt).is_error
    assert mgr.tasks(team.name) == snapshot


def test_assignee_checks_cover_indirect_changes_and_id_aliases(board):
    mgr, team = board
    own = create(mgr, assignee=team.resolve("a").agent_id)
    other = create(mgr, assignee="b")
    token = current_team.set(TeamContext(team.name, "a"))
    try:
        update = TaskUpdateTool(mgr)
        assert not invoke(update, task_id=own, status="in_progress").is_error
        assert invoke(update, task_id=other, assignee="a").is_error
        assert invoke(update, task_id=own, add_blocks=[other]).is_error
        assert invoke(update, task_id=own, assignee="b").is_error
        assert invoke(TaskCreateTool(mgr), title="other", assignee="b").is_error
    finally:
        current_team.reset(token)
    assert not invoke(update, task_id=other, assignee="a").is_error


def test_two_members_cannot_claim_the_same_task(board):
    mgr, team = board
    task_id = create(mgr)

    def claim(name):
        token = current_team.set(TeamContext(team.name, name))
        try:
            return invoke(TaskUpdateTool(mgr), task_id=task_id, status="in_progress", assignee="")
        finally:
            current_team.reset(token)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, ["a", "b"]))
    assert sum(not r.is_error for r in results) == 1
    assert mgr.tasks(team.name)[0]["assignee"] in {"a", "b"}


@pytest.mark.parametrize("raw", [b"{", b"null", b'[{}]', b'[false]', b"\xff"])
def test_corrupt_task_board_is_preserved(board, raw):
    mgr, team = board
    path = team.directory / "tasks.json"
    path.write_bytes(raw)
    for result in (invoke(TaskListTool(mgr), team=team.name), invoke(TaskCreateTool(mgr), title="next")):
        assert result.is_error and "任务板损坏" in result.content
    assert path.read_bytes() == raw


def test_deep_board_is_validated_without_recursive_walk(board):
    mgr, team = board
    rows = [{"id": str(i), "title": "work", "status": "pending", "blocked_by": [str(i + 1)] if i < 1500 else []}
            for i in range(1501)]
    mgr.update_tasks(team.name, lambda board: board.extend(rows))
    result = invoke(TaskUpdateTool(mgr), task_id="1500", add_blocked_by=["0"])
    assert result.is_error and "不能构成环" in result.content
    assert not mgr.tasks(team.name)[-1]["blocked_by"]


@pytest.mark.asyncio
async def test_failed_pane_shutdown_preserves_handle(tmp_path, monkeypatch):
    mgr, rt, _ = runtime(tmp_path)
    team = mgr.create("demo", "tmux")
    member = Member("worker", pane_id="%15", backend_type="tmux", status="running")
    mgr.set_member(team, member.name, member)
    team.save()

    async def unavailable(_):
        raise RuntimeError("tmux unavailable")

    monkeypatch.setattr("codepulse.team.pane.kill_pane", unavailable)
    await rt.close()
    restored = TeamManager(tmp_path).require(team.name).resolve(member.name)
    assert restored.pane_id == "%15" and restored.status != "stopped"


@pytest.mark.asyncio
async def test_old_watcher_cannot_overwrite_a_new_assignment(tmp_path):
    mgr, rt, provider = runtime(tmp_path)
    team = mgr.create("demo", "in-process")
    provider.gate = asyncio.Event()
    try:
        await rt.spawn(team.name, "worker", "first")
        member = team.resolve("worker")
        old_id = member.task_id
        async with rt._member_lock(member.agent_id):
            provider.gate.set()
            await asyncio.wait_for(rt.tasks.wait_all(), 10)
            await asyncio.sleep(0)
            assert member.status == "running"
            member.task_id = "replacement"
        await settled(rt)
        assert member.status == "running"
        assert not team.mailbox("lead").read()
        member.task_id = old_id
    finally:
        await rt.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("recreate", [False, True])
async def test_approval_does_not_lift_explore_role_restriction(tmp_path, recreate):
    mgr, rt, _ = runtime(tmp_path)
    team = mgr.create("demo", "in-process")
    try:
        await rt.spawn(team.name, "reader", "inspect", subagent_type="Explore", plan_mode_required=True)
        await settled(rt)
        member = team.resolve("reader")
        assert member.status == "awaiting_approval"
        if recreate:
            member.task_id = ""
        await mgr.send(team.name, "lead", member.name, "approved",
                       type="plan_approval_response", payload={"approve": True})
        await settled(rt)
        assert not member.plan_mode_required
        assert rt.tasks.get(member.task_id).sub_agent.permission_engine.mode == "plan"
    finally:
        await rt.close()


@pytest.mark.asyncio
async def test_new_assignment_restarts_failed_worker_without_reusing_failed_handle(tmp_path):
    mgr, rt, _ = runtime(tmp_path)
    team = mgr.create("demo", "in-process")
    try:
        await rt.spawn(team.name, "worker", "first")
        await settled(rt)
        member = team.resolve("worker")
        old_id, session = member.task_id, member.session_id
        rt.tasks.get(old_id).status = Status.FAILED
        member.status = "failed"
        await mgr.send(team.name, "lead", member.name, "retry")
        await settled(rt)
        assert member.status == "idle" and member.task_id != old_id
        assert member.session_id == session and rt.tasks.get(old_id).status is Status.FAILED
    finally:
        await rt.close()


@pytest.mark.asyncio
async def test_case_collision_rejected_before_recovering_or_creating_another_worktree(repo):
    manager = Manager(repo)
    first = await manager.create("Team/Foo")
    with pytest.raises(ValueError, match="大小写"):
        await manager.create("team/foo")
    assert manager.list() == [first]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["bad_count", "command_error", "lookup_error"])
async def test_unverified_existing_branch_is_never_reset_or_deleted(repo, monkeypatch, mode):
    import codepulse.worktree.manager as module

    manager = Manager(repo)
    branch = "worktree-safe"
    git(["branch", branch], repo)
    before = git(["rev-parse", branch], repo).stdout
    run_git = module.run_git
    calls = []

    async def fail(root, *args):
        calls.append(args)
        if args[0] == "rev-list" and mode == "bad_count":
            return "not a number"
        if (args[0] == "rev-list" and mode == "command_error") or (args[0] == "show-ref" and mode == "lookup_error"):
            raise RuntimeError("unavailable")
        return await run_git(root, *args)

    monkeypatch.setattr(module, "run_git", fail)
    with pytest.raises((RuntimeError, ValueError)):
        await manager.create("safe")
    assert git(["rev-parse", branch], repo).stdout == before
    assert not any("-B" in call or "-D" in call for call in calls)
    assert not manager.active


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["add", "setup"])
async def test_cancelled_creation_only_rolls_back_owned_worktree(repo, monkeypatch, stage):
    import codepulse.worktree.manager as module

    manager = Manager(repo)
    before = git(["rev-parse", "HEAD"], repo).stdout
    started, proceed = asyncio.Event(), asyncio.Event()
    original = module.run_git

    async def delayed(root, *args):
        result = await original(root, *args)
        if args[:2] == ("worktree", "add") and stage == "add":
            started.set()
            await proceed.wait()
        return result

    async def setup(*args):
        if stage == "setup":
            started.set()
            await proceed.wait()

    monkeypatch.setattr(module, "run_git", delayed)
    monkeypatch.setattr(module, "perform_post_creation_setup", setup)
    operation = asyncio.create_task(manager.create("temporary"))
    await asyncio.wait_for(started.wait(), 15)
    operation.cancel()
    await asyncio.sleep(0)
    assert manager.lock.locked()
    operation.cancel()
    proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await operation
    assert not manager.lock.locked() and not manager.active
    assert not (manager.worktree_dir / "temporary").exists()
    assert not git(["branch", "--list", "worktree-temporary"], repo).stdout.strip()
    assert git(["rev-parse", "HEAD"], repo).stdout == before


@pytest.mark.asyncio
async def test_cancellation_finishes_worktree_cleanup_before_releasing_lock(repo, monkeypatch):
    manager = Manager(repo)
    await manager.create("temporary")
    started, proceed = asyncio.Event(), asyncio.Event()
    original = manager._remove_path

    async def delayed(*args, **kwargs):
        started.set()
        await proceed.wait()
        await original(*args, **kwargs)

    monkeypatch.setattr(manager, "_remove_path", delayed)
    operation = asyncio.create_task(manager.remove("temporary"))
    await asyncio.wait_for(started.wait(), 5)
    operation.cancel()
    await asyncio.sleep(0)
    assert manager.lock.locked()
    proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await operation
    assert not manager.lock.locked() and not manager.active
    assert not (manager.worktree_dir / "temporary").exists()
