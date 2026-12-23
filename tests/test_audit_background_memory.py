"""Deterministic regression checks for concurrent tasks, scheduler recovery and note expiry."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from types import SimpleNamespace

from filelock import FileLock
import pytest

from codepulse.background import background_scope
from codepulse.conversation import Conversation
from codepulse.memory import MemoryManager
from codepulse.task.manager import Manager, Status
from codepulse.task.tools import SendMessageTool, TaskGetTool, TaskListTool, TaskStopTool


class Worker:
    def __init__(self):
        self.calls = 0

    async def run_to_completion(self, conv, task, events):
        self.calls += 1
        return "done"


@pytest.mark.parametrize("resume", [True, False])
@pytest.mark.parametrize("all_tasks", [True, False])
def test_cancel_while_task_registration_is_persisting(monkeypatch, resume, all_tasks):
    async def check():
        manager = Manager()
        ready, release = asyncio.Event(), asyncio.Event()
        worker = Worker()
        if resume:
            await manager.launch(worker, Conversation(), "job", "first")
            await manager.wait_all()

        async def delay(task):
            if task.status == Status.QUEUED:
                ready.set()
                await release.wait()

        monkeypatch.setattr(manager, "_persist", delay)
        pending = asyncio.create_task(manager.send_message("job", "again") if resume else
                                      manager.launch(worker, Conversation(), "job", "first"))
        await asyncio.wait_for(ready.wait(), timeout=3)
        job = manager.by_name("job")
        if all_tasks:
            manager.cancel_all()
        else:
            assert await manager.stop(job.id)
        release.set()
        assert await pending == job.id
        await manager.wait_all()
        assert worker.calls == int(resume)
        assert job.finalized and job.status == Status.CANCELLED

    asyncio.run(check())


def test_named_tasks_and_empty_scope_are_isolated(tmp_path):
    async def check():
        manager = Manager(storage_dir=tmp_path / "state")
        workers = {scope: Worker() for scope in ("session-a", "session-b", "")}
        ids = {}
        for scope, worker in workers.items():
            with background_scope(tmp_path, scope):
                ids[scope] = await manager.launch(worker, Conversation(), "shared", "task")
        await manager.wait_all()
        for scope in workers:
            with background_scope(tmp_path, scope):
                assert manager.by_name("shared").id == ids[scope]
                assert [item.id for item in manager.snapshots(session_id=scope)] == [ids[scope]]
                listed = await TaskListTool(manager).execute({})
                assert [item["id"] for item in json.loads(listed.content)] == [ids[scope]]
                for other in set(workers) - {scope}:
                    for tool in (TaskGetTool, TaskStopTool):
                        assert (await tool(manager).execute({"task_id": ids[other]})).code == "task_not_found"
        with background_scope(tmp_path, "session-a"):
            sent = await SendMessageTool(manager).execute({"name": "shared", "message": "more"})
            assert json.loads(sent.content)["task_id"] == ids["session-a"]
        await manager.wait_all()
        assert [worker.calls for worker in workers.values()] == [2, 1, 1]
        restored = Manager(storage_dir=tmp_path / "state")
        for scope in workers:
            with background_scope(tmp_path, scope):
                assert restored.by_name("shared").id == ids[scope]

    asyncio.run(check())


def test_memory_expiry_hides_stale_index_before_cleanup(tmp_path, monkeypatch):
    from codepulse.memory import manager as mod

    manager = MemoryManager(tmp_path, user_dir=tmp_path / "user")
    assert len(manager.apply([
        {"type": "user", "slug": "permanent", "title": "Durable", "content": "Persistent"},
        {"type": "user", "slug": "temporary", "title": "Temporary", "content": "One day", "ttl_days": 1},
    ])) == 2
    assert "Temporary" in manager.build_system_reminder()

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(days=2)

    monkeypatch.setattr(mod, "datetime", Later)
    assert "Temporary" not in manager.build_system_reminder()
    assert "Durable" in manager.build_system_reminder()
    assert [note.name for note in manager.load_all()] == ["Durable"]
    expired = manager.expired_notes()
    assert len(expired) == 1 and expired[0].path.exists()
    assert manager.prune_expired(expired) == 1
    assert not expired[0].path.exists()
    assert manager.prune_expired(expired) == 0


def test_expiry_does_not_delete_edited_or_invalid_notes(tmp_path):
    manager = MemoryManager(tmp_path, user_dir=tmp_path / "user")
    past = datetime.now(timezone.utc) - timedelta(days=1)
    assert manager.apply([{"type": "project", "slug": "note", "title": "old", "content": "original",
                           "expires_at": past.isoformat()}])
    seen = manager.expired_notes()
    path = seen[0].path
    path.write_text(path.read_text(encoding="utf-8") + "appended", encoding="utf-8")
    assert manager.prune_expired(seen) == 0
    path.write_text(path.read_text(encoding="utf-8").replace(past.isoformat(), "unknown"), encoding="utf-8")
    assert not manager.expired_notes() and path.exists()


def test_recovery_only_marks_abandoned_agent_runs(tmp_path):
    from codepulse.automation.store import Store

    store = Store(tmp_path)
    live, abandoned = "a" * 32, "b" * 32
    for task_id in (live, abandoned):
        store.put(task_id, "project", {"kind": "agent", "trigger": "interval", "name": "demo"})
        assert store.begin(store.get(task_id))
    locks = tmp_path / "running"
    locks.mkdir(exist_ok=True)
    with FileLock(str(locks / f"{live}.lock"), timeout=0):
        store.recover_interrupted()
        assert store.runs("project", live)[0]["status"] == "running"
        assert store.runs("project", abandoned)[0]["status"] == "interrupted"
    store.recover_interrupted()
    assert store.runs("project", live)[0]["status"] == "interrupted"


def test_scheduler_closes_active_workers_and_separates_reminders(tmp_path, monkeypatch):
    from codepulse.automation import runner
    from codepulse.automation.server import AutomationService

    service = AutomationService(tmp_path)
    service.start()
    workers = service.workers
    stopped = []
    process = SimpleNamespace(pid=100)
    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: process)
    monkeypatch.setattr(runner, "kill_process_tree_sync", lambda p, **kwargs: stopped.append(p) or True)
    try:
        for kind in ("reminder", "agent"):
            spec = {"name": "demo", "trigger": "interval", "seconds": 3600, "timezone": "UTC", "kind": kind,
                    "anchor": datetime.now(timezone.utc).isoformat()}
            job = service._add(kind, spec, paused=True)
            assert job.executor == ("reminders" if kind == "reminder" else "default")
        assert workers.start("run", ["test"], env={}) is process
    finally:
        service.close()
    assert stopped == [process]
    assert workers.start("late", ["test"], env={}) is None
    assert runner.ServiceWorkers.lookup(tmp_path.resolve()) is None


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL")
def test_permission_error_aborts_before_writing_service_token(tmp_path, monkeypatch):
    from codepulse.automation import paths, server

    monkeypatch.setattr(paths.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=1))
    with pytest.raises(PermissionError):
        paths.restrict_to_current_user(tmp_path / "endpoint.tmp")
    closed = []
    monkeypatch.setattr(server, "AutomationService", lambda home: SimpleNamespace(
        start=lambda: None, close=lambda: closed.append(True)))
    with pytest.raises(PermissionError):
        server._serve_locked(tmp_path)
    assert not (tmp_path / "endpoint.tmp").exists() and not (tmp_path / "endpoint.json").exists()
    assert closed
