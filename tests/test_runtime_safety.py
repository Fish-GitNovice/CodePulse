"""Offline regression tests for the 2026-10-22 audit findings."""
import asyncio
import json
import os
import subprocess
import sys
import threading

import pytest

from codepulse import mutations
from codepulse.agent import Agent, Event
from codepulse.agent.agent_tool import AgentArgs, AgentTool, SubAgentHost
from codepulse.agent.context import active_agent
from codepulse.agent.launch import ForkLaunchOpts, launch_fork
from codepulse.conversation import Conversation
from codepulse.filehistory import FileHistory
from codepulse.hook import Engine, Event as HookEvent
from codepulse.hook.rule import Action, Rule, SubagentAction
from codepulse.llm import Message, StreamEnd, TextDelta, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.session.controller import SessionController
from codepulse.subagent import Catalog
from codepulse.subagent.definition import Definition
from codepulse.skills import ActiveSkills, Catalog as SkillCatalog
from codepulse.skills.executor import Executor as SkillExecutor
from codepulse.skills.types import Skill, SkillMeta, SkillSource
from codepulse.task import Manager, Status, TaskBusy
from codepulse.tool import new_default_registry


async def entered(event):
    assert await asyncio.to_thread(event.wait, 5), "worker did not reach test barrier"


def test_concurrent_edits_across_registries_keep_both_changes(tmp_path, monkeypatch):
    path = tmp_path / "a.txt"
    path.write_text("alpha beta", encoding="utf-8")
    ready, release = threading.Event(), threading.Event()
    original = mutations.Operation.publish

    def held(self, target, data, expected, **kwargs):
        if b"ALPHA" in data and b"BETA" not in data:
            ready.set()
            assert release.wait(5)
        return original(self, target, data, expected, **kwargs)

    monkeypatch.setattr(mutations.Operation, "publish", held)

    async def check():
        a, b = new_default_registry(tmp_path), new_default_registry(tmp_path)
        first = asyncio.create_task(a.execute("edit", {"path": "a.txt", "old_string": "alpha", "new_string": "ALPHA"}))
        try:
            await entered(ready)
            second = asyncio.create_task(b.execute("edit", {"path": "a.txt", "old_string": "beta", "new_string": "BETA"}))
            await asyncio.sleep(.03)
        finally:
            release.set()
        results = await asyncio.gather(first, second)
        assert all(not result.is_error for result in results)

    asyncio.run(check())
    assert path.read_text(encoding="utf-8") == "ALPHA BETA"


@pytest.mark.parametrize("cancel", [False, True])
def test_timeout_or_cancel_waits_for_worker_and_prevents_late_write(tmp_path, monkeypatch, cancel):
    path = tmp_path / "a.txt"
    path.write_text("before", encoding="utf-8")
    ready, release = threading.Event(), threading.Event()
    original = mutations.Operation.publish

    def held(self, *args, **kwargs):
        ready.set()
        assert release.wait(5)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(mutations.Operation, "publish", held)

    async def check():
        work = asyncio.create_task(new_default_registry(tmp_path).execute(
            "write", {"path": "a.txt", "content": "after"}, 30 if cancel else .5))
        try:
            await entered(ready)
            if cancel:
                work.cancel()
            await asyncio.sleep(.05 if cancel else .55)
            assert not work.done(), "must not report termination before worker settles"
        finally:
            release.set()
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await work
        else:
            assert (await work).code == "timeout"
        assert path.read_text(encoding="utf-8") == "before"

    asyncio.run(check())


def test_cancel_during_atomic_replace_reports_actual_committed_result(tmp_path, monkeypatch):
    ready, release = threading.Event(), threading.Event()
    original = mutations.os.replace

    def held(source, target):
        original(source, target)
        ready.set()
        assert release.wait(5)

    monkeypatch.setattr(mutations.os, "replace", held)

    async def check():
        work = asyncio.create_task(new_default_registry(tmp_path).execute(
            "write", {"path": "a.txt", "content": "committed"}))
        try:
            await entered(ready)
            work.cancel()
            await asyncio.sleep(.02)
            assert not work.done()
        finally:
            release.set()
        result = await work
        assert not result.is_error

    asyncio.run(check())
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "committed"


def test_agent_stop_preserves_committed_result_and_skips_remaining_writes(tmp_path, monkeypatch):
    ready, release = threading.Event(), threading.Event()
    original = mutations.os.replace
    def held(source, target):
        original(source, target)
        if str(target).endswith("first.txt"):
            ready.set()
            assert release.wait(5)
    monkeypatch.setattr(mutations.os, "replace", held)
    class Provider:
        name = model = "offline"
        context_window = 100000
        calls = 0
        async def stream(self, request):
            self.calls += 1
            yield ToolCallComplete("first", "write", {"path": "first.txt", "content": "committed"})
            yield ToolCallComplete("second", "write", {"path": "second.txt", "content": "must not run"})
            yield StreamEnd(stop_reason="tool_calls")
    provider = Provider()
    conv = Conversation()
    conv.add_user("write")
    agent = Agent(provider, new_default_registry(tmp_path), permission_mode="bypassPermissions")
    async def check():
        async def consume():
            return [event async for event in agent.run(conv)]
        work = asyncio.create_task(consume())
        try:
            await entered(ready)
            work.cancel()
            await asyncio.sleep(.02)
        finally:
            release.set()
        assert (await work)[-1].stop_reason == "cancelled"
    asyncio.run(check())
    assert provider.calls == 1 and not (tmp_path / "second.txt").exists()
    assert (tmp_path / "first.txt").read_text(encoding="utf-8") == "committed"
    results = [r for message in conv.history for r in message.tool_results]
    # 成功结果直接是正文；取消结果保留 JSON 包装携带 code
    assert [r.is_error for r in results] == [False, True]
    assert results[0].content.startswith("已写入")
    assert json.loads(results[1].content)["code"] == "cancelled"


def test_external_editor_change_is_not_overwritten(tmp_path, monkeypatch):
    path = tmp_path / "a.txt"
    path.write_text("before", encoding="utf-8")
    original = mutations.Operation.publish

    def changed(self, *args, **kwargs):
        path.write_text("external", encoding="utf-8")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(mutations.Operation, "publish", changed)
    result = asyncio.run(new_default_registry(tmp_path).execute("write", {"path": "a.txt", "content": "after"}))
    assert result.code == "file_conflict"
    assert path.read_text(encoding="utf-8") == "external"


def test_file_lock_serializes_another_codepulse_process(tmp_path):
    path = tmp_path / "a"
    path.write_text("before", encoding="utf-8")
    script = "from codepulse.mutations import file_lock\nfrom pathlib import Path\nimport sys\nwith file_lock(Path(sys.argv[1])):\n print('ready', flush=True)\n sys.stdin.readline()\n"
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    process = subprocess.Popen([sys.executable, "-u", "-c", script, str(path)],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
    async def check():
        assert (await asyncio.wait_for(asyncio.to_thread(process.stdout.readline), 5)).strip() == b"ready"
        work = asyncio.create_task(new_default_registry(tmp_path).execute("write", {"path": "a", "content": "after"}))
        try:
            await asyncio.sleep(.05)
            assert not work.done()
        finally:
            process.stdin.write(b"release\n")
            process.stdin.flush()
        assert not (await work).is_error
    try:
        asyncio.run(check())
    finally:
        if process.poll() is None:
            process.stdin.close()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        process.stdout.close()
        process.stderr.close()
        if not process.stdin.closed:
            process.stdin.close()
    assert path.read_text(encoding="utf-8") == "after"


class WriterProvider:
    name = model = "offline"
    context_window = 100000

    def __init__(self):
        self.calls = 0

    async def stream(self, request):
        self.calls += 1
        if self.calls == 1:
            yield ToolCallComplete("write", "write", {"path": "a.txt", "content": "child"})
            yield StreamEnd(stop_reason="tool_calls")
        elif self.calls == 2:
            yield ToolCallComplete("proof", "verify_task", {"checks": [
                {"kind": "file_contains", "path": "a.txt", "contains": "child"}]})
            yield StreamEnd(stop_reason="tool_calls")
        else:
            yield TextDelta("done")
            yield StreamEnd()


def test_checkpoint_survives_one_unreadable_tracked_file(tmp_path, monkeypatch):
    """单文件读不动（被占用/超限）只跳过它自己，不能废掉整轮检查点。

    旧实现一个文件失败整轮 raise：被锁（Windows AV 扫描）或超限的文件之后
    每一轮都在同一处失败，检查点从此静默消失——撤销网没了用户也看不到。
    跳过的文件同时摘出 tracked，之后被编辑时经 track_edit 重新纳入。
    """
    ok_file = tmp_path / "ok.txt"
    ok_file.write_text("keep me", encoding="utf-8")
    locked = tmp_path / "locked.log"
    locked.write_text("busy", encoding="utf-8")
    history = FileHistory(tmp_path, "tolerant")
    history.track_edit(str(ok_file))
    history.track_edit(str(locked))

    real_backup = history._backup

    def flaky(path):
        if path.name == "locked.log":
            raise PermissionError(32, "另一个程序正在使用此文件")
        return real_backup(path)

    monkeypatch.setattr(history, "_backup", flaky)

    history.make_snapshot([], "turn one")   # 旧实现这里整轮 OSError，之后永远失败
    assert len(history.snapshots) == 1
    assert "ok.txt" in history.snapshots[-1].backups
    assert "locked.log" not in history.tracked

    ok_file.write_text("changed", encoding="utf-8")
    history.make_snapshot([], "turn two")
    assert len(history.snapshots) == 2
    history.rewind(0)
    assert ok_file.read_text(encoding="utf-8") == "keep me"


def test_child_inherits_parent_checkpoint_and_iteration_budget(tmp_path):
    path = tmp_path / "a.txt"
    path.write_text("parent", encoding="utf-8")
    history = FileHistory(tmp_path, "audit-child")
    history.make_snapshot([], "before child")
    host = SubAgentHost(WriterProvider(), new_default_registry(tmp_path), cwd=str(tmp_path),
                        permission_engine=PermissionEngine(tmp_path, mode="acceptEdits"),
                        file_history=history, max_iterations=3)
    tool = AgentTool(Catalog(), Manager(), lambda: host)
    child = tool._build_child(host, Definition("writer", "write", max_turns=100, permission_mode="acceptEdits"),
                              AgentArgs(), ["write", "read", "verify_task"], [], False, False, "writer")
    assert child.max_iterations == 3
    assert child.file_history is history
    assert asyncio.run(child.run_to_completion(Conversation(), "write")) == "done"
    assert child.completion_report["status"] == "completed"
    assert path.read_text(encoding="utf-8") == "child"
    history = FileHistory(tmp_path, "audit-child")
    history.rewind(0)
    assert path.read_text(encoding="utf-8") == "parent"


def test_fork_launcher_inherits_checkpoint_from_active_parent(tmp_path):
    path = tmp_path / "a.txt"
    path.write_text("parent", encoding="utf-8")
    history = FileHistory(tmp_path, "audit-fork")
    history.make_snapshot([], "before fork")
    registry = new_default_registry(tmp_path)
    permission = PermissionEngine(tmp_path, mode="bypassPermissions")
    parent = Agent(WriterProvider(), registry, cwd=str(tmp_path), file_history=history, max_iterations=3)
    async def check():
        with active_agent(parent, Conversation()):
            result = await launch_fork(ForkLaunchOpts(WriterProvider(), registry, Conversation(), cwd=str(tmp_path),
                                                      permission_engine=permission))
            assert result == "done"
    asyncio.run(check())
    assert path.read_text(encoding="utf-8") == "child"
    history.rewind(0)
    assert path.read_text(encoding="utf-8") == "parent"


def test_rebound_worktree_host_does_not_inherit_parent_file_history(tmp_path):
    history = FileHistory(tmp_path, "audit-worktree")
    target = tmp_path / ".codepulse" / "worktrees" / "isolated"
    target.mkdir(parents=True)
    host = SubAgentHost(WriterProvider(), new_default_registry(target), cwd=str(target), file_history=history)
    tool = AgentTool(Catalog(), Manager(), lambda: host)
    child = tool._build_child(host, Definition("writer", "write"), AgentArgs(), ["write"], [], False, False, "writer", cwd=str(target))
    assert child.file_history is None


def test_command_fork_skill_creates_parent_checkpoint_and_restores_changes(tmp_path):
    path = tmp_path / "a.txt"
    path.write_text("before skill", encoding="utf-8")
    controller = SessionController(tmp_path)
    controller.conversation.add_user("parent context")
    registry = new_default_registry(tmp_path)
    executor = SkillExecutor(SkillCatalog(), ActiveSkills(), registry, None, lambda: "system",
        permission_engine=PermissionEngine(tmp_path, mode="bypassPermissions"),
        provider_factory=lambda config: WriterProvider(), file_history=lambda: controller.file_history,
        make_checkpoint=controller.checkpoint)
    class UI:
        locked = False
        def lock_input(self):
            self.locked = True
        def unlock_input(self):
            self.locked = False
        def cwd(self):
            return str(tmp_path)
        def recent_messages(self, count):
            return controller.conversation.messages()[-count:]
        async def append_assistant_message(self, text):
            controller.conversation.add_assistant(text)
    ui = UI()
    skill = Skill(SkillMeta("writer", "write", mode="fork", allowed_tools=["write", "read", "verify_task"]),
                  "write", str(tmp_path), SkillSource.PROJECT)
    try:
        asyncio.run(executor._run_fork(ui, skill, "write"))
        assert not ui.locked
        assert path.read_text(encoding="utf-8") == "child"
        history = controller.file_history
        assert history.snapshots[0].label == "/skill writer"
        history.rewind(0)
        assert path.read_text(encoding="utf-8") == "before skill"
    finally:
        controller.close()


def test_backup_failure_blocks_write(tmp_path, monkeypatch):
    history = FileHistory(tmp_path, "audit-backup")
    history.make_snapshot([], "before")
    def fail(*args):
        raise OSError("disk full")
    monkeypatch.setattr(history, "track_edit", fail)
    async def check():
        with mutations.mutation_history(history):
            result = await new_default_registry(tmp_path).execute("write", {"path": "a", "content": "lost"})
        assert result.code == "backup_error"
    asyncio.run(check())
    assert not (tmp_path / "a").exists()


def test_checkpoint_message_storage_is_linear_and_reloadable(tmp_path):
    history = FileHistory(tmp_path, "audit-store")
    messages = []
    for turn in range(30):
        messages.extend([Message("user", f"{turn}:" + "x" * 8000), Message("assistant", "y" * 8000)])
        history.make_snapshot(messages, f"turn {turn}")
    total = sum(path.stat().st_size for path in history.directory.rglob("*") if path.is_file())
    assert total < 700000  # inline snapshots previously consumed >7 MB here
    index = json.loads((history.directory / "checkpoints.json").read_text(encoding="utf-8"))
    assert index["version"] == 2 and all("messages" not in item for item in index["snapshots"])
    loaded = FileHistory(tmp_path, "audit-store")
    _, restored = loaded.rewind(12, restore_files=False)
    assert len(restored) == 26 and restored[-2].content.startswith("12:")


def test_legacy_checkpoint_migrates_without_losing_messages(tmp_path):
    history = FileHistory(tmp_path, "audit-legacy")
    history.directory.mkdir(parents=True)
    path = history.directory / "checkpoints.json"
    path.write_text(json.dumps({"tracked": {}, "snapshots": [{"label": "old", "messages":
        [{"role": "user", "content": "legacy"}], "backups": {}}]}), encoding="utf-8")
    history = FileHistory(tmp_path, "audit-legacy")
    history.save()
    assert "message_ref" in json.loads(path.read_text(encoding="utf-8"))["snapshots"][0]
    assert FileHistory(tmp_path, "audit-legacy").rewind(0)[1][0].content == "legacy"


@pytest.mark.parametrize("cancel", [False, True])
def test_deferred_checkpoint_leaves_ui_responsive_and_settles_before_cancel(tmp_path, monkeypatch, cancel):
    controller = SessionController(tmp_path)
    history = controller.file_history
    ready, release = threading.Event(), threading.Event()
    calls = []
    original = history.make_snapshot
    def held(*args):
        calls.append(threading.get_ident())
        ready.set()
        assert release.wait(5)
        original(*args)
    monkeypatch.setattr(history, "make_snapshot", held)
    controller.submit_user("turn", defer_checkpoint=True)
    assert calls == []

    class Model:
        async def run(self, conv):
            assert len(history.snapshots) == 1
            yield Event(text="done", done=True)

    async def check():
        async def consume():
            return [event async for event in controller.run(Model())]
        work = asyncio.create_task(consume())
        try:
            await entered(ready)
            assert calls == [calls[0]] and calls[0] != threading.get_ident()
            assert controller.running
            if cancel:
                work.cancel()
            await asyncio.sleep(.02)  # event loop remains available while disk work is blocked
            assert not work.done()
        finally:
            release.set()
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await work
        else:
            assert (await work)[-1].done
        assert not controller.running
        assert len(history.snapshots) == 1 and history.snapshots[0].messages == []
    try:
        asyncio.run(check())
    finally:
        controller.close()


def test_corrupt_checkpoint_backup_is_rejected_before_any_restore(tmp_path):
    path = tmp_path / "a"
    path.write_text("original", encoding="utf-8")
    history = FileHistory(tmp_path, "audit-integrity")
    history.make_snapshot([], "before")
    history.track_edit(str(path))
    path.write_text("edited", encoding="utf-8")
    next(history.directory.glob("*.bak")).write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="校验失败"):
        history.rewind(0)
    assert path.read_text(encoding="utf-8") == "edited"


def test_interrupted_backup_is_rebuilt_before_a_later_write(tmp_path):
    path = tmp_path / "a"
    path.write_text("original", encoding="utf-8")
    history = FileHistory(tmp_path, "audit-repair")
    history.make_snapshot([], "before")
    history.track_edit(str(path))
    next(history.directory.glob("*.bak")).write_bytes(b"interrupted backup")
    async def check():
        with mutations.mutation_history(history):
            result = await new_default_registry(tmp_path).execute("write", {"path": "a", "content": "edited"})
            assert not result.is_error
    asyncio.run(check())
    history.rewind(0)
    assert path.read_text(encoding="utf-8") == "original"


def test_unimplemented_rejecting_hook_cannot_approve_operation():
    rule = Rule("review", HookEvent.PRE_TOOL_USE, Action("subagent", subagent=SubagentAction("reviewer", "review")), reject=True)
    result = asyncio.run(Engine([rule]).dispatch(HookEvent.PRE_TOOL_USE, {}))
    # 未绑定审查运行时的 subagent 动作必须按拒绝处理（fail closed）；文案见 executor.py。
    assert result.blocked and "尚未绑定审查运行时" in result.reason


@pytest.mark.parametrize("timeout", [2, 2.5, "3"])
def test_numeric_bash_timeout_passes_permission_validation(tmp_path, timeout):
    assert PermissionEngine(tmp_path).check("run", {"command": "echo ok", "timeout": timeout}).code != "invalid_arguments"


@pytest.mark.parametrize("timeout", [True, 0, -1, float("inf"), "nan"])
def test_invalid_bash_timeout_is_rejected(tmp_path, timeout):
    assert PermissionEngine(tmp_path).check("run", {"command": "echo ok", "timeout": timeout}).code == "invalid_arguments"


def test_read_file_can_reach_lines_beyond_default_page(tmp_path):
    (tmp_path / "a").write_text("".join(f"line{i}\n" for i in range(1, 4007)), encoding="utf-8")
    args = {"path": "a", "offset": 4001, "limit": 5}
    assert PermissionEngine(tmp_path).check("read", args).effect == "allow"
    result = asyncio.run(new_default_registry(tmp_path).execute("read", args))
    assert not result.is_error and "4001\tline4001" in result.content and "4005\tline4005" in result.content
    assert "line4006" not in result.content and "offset=4006" in result.content
    assert result.file_snapshot is None  # partial pages cannot stand in for full-file recovery


def test_git_search_honors_nested_ignores_negation_and_tracked_files(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("*.log\n!keep.log\n", encoding="utf-8")
    for name in ("drop.log", "keep.log", "tracked.log"):
        (tmp_path / name).write_text("needle", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "-f", "tracked.log"], check=True)
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / ".gitignore").write_text("*.txt\n", encoding="utf-8")
    (nested / "hidden.txt").write_text("needle", encoding="utf-8")
    (nested / "visible.py").write_text("needle", encoding="utf-8")
    runtime = tmp_path / ".codepulse"
    runtime.mkdir()
    (runtime / "private.py").write_text("needle", encoding="utf-8")
    async def check():
        registry = new_default_registry(tmp_path)
        for name, args in (("find", {"pattern": "**/*"}), ("search", {"pattern": "needle"})):
            result = await registry.execute(name, args)
            assert not result.is_error
            assert "keep.log" in result.content and "tracked.log" in result.content and "visible.py" in result.content
            assert "drop.log" not in result.content and "hidden.txt" not in result.content and "private.py" not in result.content
    asyncio.run(check())


class HeldAgent:
    def __init__(self, release, counters):
        self.release, self.counters = release, counters

    async def run_to_completion(self, conv, task, events):
        self.counters[0] += 1
        self.counters[1] = max(self.counters)
        try:
            await self.release.wait()
            return "done"
        finally:
            self.counters[0] -= 1


def test_task_concurrency_backpressure_queued_cancel_and_retention(tmp_path):
    async def check():
        release, counters = asyncio.Event(), [0, 0]
        # max_running=3 reserves 1 foreground inline slot and gives 2 background slots.
        manager = Manager(max_running=3, max_pending=4, max_retained=2, storage_dir=tmp_path)
        agent = HeldAgent(release, counters)
        ids = [await manager.launch(agent, Conversation(), f"n{i}", "work") for i in range(4)]
        for _ in range(50):
            if counters[0] == 2:
                break
            await asyncio.sleep(.01)
        assert counters[0] == counters[1] == 2
        assert manager.get(ids[-1]).status is Status.QUEUED
        with pytest.raises(TaskBusy):
            await manager.launch(agent, Conversation(), "overflow", "work")
        assert await manager.stop(ids[-1])
        release.set()
        await manager.wait_all()
        assert counters[1] == 2 and len(manager.list()) == 2
        assert len(list(tmp_path.glob("task_*.json"))) == 2
        restored = Manager(storage_dir=tmp_path)
        assert len(restored.list()) == 2 and all(task.terminated for task in restored.list())
    asyncio.run(check())


def test_task_deadline_and_crash_recovery_never_replay(tmp_path):
    async def check():
        manager = Manager(task_timeout=.02, storage_dir=tmp_path)
        task = await manager.launch(HeldAgent(asyncio.Event(), [0, 0]), Conversation(), "slow", "external operation")
        await manager.wait_all()
        assert manager.get(task).status is Status.FAILED
        path = tmp_path / f"{task}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["status"] = "running"
        path.write_text(json.dumps(data), encoding="utf-8")
        recovered = Manager(storage_dir=tmp_path).get(task)
        assert recovered.status is Status.INTERRUPTED and recovered.work is None
        assert recovered.task == "external operation"
    asyncio.run(check())


def test_inline_children_share_background_concurrency_limit():
    async def check():
        release, counters = asyncio.Event(), [0, 0]
        manager = Manager(max_running=1)
        agent = HeldAgent(release, counters)
        await manager.launch(agent, Conversation(), "background", "work")
        foreground = asyncio.create_task(manager.run_inline(agent, Conversation(), "work", asyncio.Queue()))
        await asyncio.sleep(.02)
        # Round 4 reserves dedicated inline slots so slow background tasks cannot starve foreground children.
        assert counters[0] == counters[1] == 2
        release.set()
        await foreground
        await manager.wait_all()
        assert counters[1] == 2
    asyncio.run(check())


def test_task_registration_rolls_back_if_storage_fails(tmp_path, monkeypatch):
    async def check():
        manager = Manager(storage_dir=tmp_path)
        async def fail(task):
            raise OSError("disk full")
        monkeypatch.setattr(manager, "_persist", fail)
        with pytest.raises(OSError):
            await manager.launch(HeldAgent(asyncio.Event(), [0, 0]), Conversation(), "work", "work")
        assert manager.list() == [] and manager.by_name("work") is None
    asyncio.run(check())


def test_inline_deadline_is_not_misreported_as_background_handoff():
    async def check():
        manager = Manager(task_timeout=.01)
        tool = AgentTool(Catalog(), manager, lambda: None)
        result = await tool._run_inline(HeldAgent(asyncio.Event(), [0, 0]), Conversation(), "work", AgentArgs())
        assert result.code == "subagent_timeout" and manager.list() == []
    asyncio.run(check())


def test_adopted_full_event_queue_preserves_token_accounting(tmp_path):
    async def check():
        manager = Manager()
        events = asyncio.Queue(maxsize=1)
        for _ in range(20):
            Agent._forward_event(Event(input_tokens=10, output_tokens=2), events)
        work = asyncio.create_task(asyncio.sleep(0, result="done"))
        task = await manager.adopt_running(None, Conversation(), "adopted", events, work)
        await manager.wait_all()
        assert manager.get(task).usage.input == 200
        assert manager.get(task).usage.output == 40
    asyncio.run(check())
