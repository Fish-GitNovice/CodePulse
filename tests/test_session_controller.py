import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from codepulse.conversation import Conversation
from codepulse.desktop.desktop_events import EventQueue, EventScope, Finished, ModelEvent, PermissionNeeded
from codepulse.filehistory import FileHistory
from codepulse.hook import DispatchResult, Event as HookEvent
from codepulse.llm import Message, TextDelta
from codepulse.session.controller import SessionController
from codepulse.session.hooks import HookBinding
from codepulse.session.backends import ProjectBackend
from codepulse.sessions import Writer, get_session_file_path, list_sessions, load_session, save_session
from codepulse.tool import new_default_registry


def test_controller_loads_checkpoints_only_when_needed(tmp_path, monkeypatch):
    import codepulse.session.controller as controller_module

    original = controller_module.FileHistory
    opened = []

    def counted_history(project, session_id):
        opened.append(session_id)
        return original(project, session_id)

    monkeypatch.setattr(controller_module, "FileHistory", counted_history)
    controller = SessionController(tmp_path)
    assert opened == []
    controller.bind(tmp_path, session_id="existing")
    assert opened == []
    first = controller.file_history
    assert first is controller.file_history
    assert opened == ["existing"]
    controller.bind(tmp_path, session_id="another")
    assert opened == ["existing"]
    assert controller.file_history.directory.parent.name == "another"
    assert opened == ["existing", "another"]


@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("post_insert", [False, True])
def test_adjacent_identical_users_do_not_share_a_checkpoint(tmp_path, deferred, post_insert):
    controller = SessionController(tmp_path)
    try:
        controller.auto_checkpoints_enabled = False
        controller.submit_user("same")
        controller.auto_checkpoints_enabled = True
        if post_insert:
            assert asyncio.run(controller.checkpoint("same")) is None
        controller.auto_checkpoints_enabled = not post_insert
        controller.submit_user("same", defer_checkpoint=deferred)
        asyncio.run(controller.flush_checkpoints())
        history = FileHistory(tmp_path, controller.session_id)
        expected = 0 if post_insert else 1
        assert history.snapshot_for_history_index(1 - expected) is None
        preview = history.preview_rewind(expected, for_message=True)
        committed = []
        history.rewind(preview, restore_files=False, commit_messages=committed.append)
        assert [[m.content for m in row] for row in committed] == [["same"] * expected]
    finally:
        controller.close()


def test_restoring_runtime_preserves_context_but_not_old_event_generation(tmp_path):
    controller = SessionController(tmp_path)
    controller.bind(tmp_path, session_id="alpha")
    runtime = controller.runtime
    runtime.append_reminders(["alpha context"])
    generation = controller.generation
    controller.bind(tmp_path, session_id="beta")
    with pytest.raises(ValueError):
        controller.restore_runtime(runtime)
    controller.bind(tmp_path, session_id="alpha")
    rebound = controller.generation
    controller.restore_runtime(runtime)
    assert controller.runtime.pending_reminders == ["alpha context"]
    assert controller.generation == rebound != generation
    controller.running = True
    with pytest.raises(RuntimeError):
        controller.restore_runtime(runtime)
    controller.running = False
    controller.bind(tmp_path / "another-project", session_id="alpha")
    with pytest.raises(ValueError):
        controller.restore_runtime(runtime)


def test_controller_opens_one_file_history_for_concurrent_first_access(tmp_path, monkeypatch):
    import codepulse.session.controller as controller_module

    original = controller_module.FileHistory
    opened = []

    def slow_history(project, session_id):
        time.sleep(0.02)
        opened.append(session_id)
        return original(project, session_id)

    monkeypatch.setattr(controller_module, "FileHistory", slow_history)
    controller = SessionController(tmp_path)
    with ThreadPoolExecutor(max_workers=8) as pool:
        histories = list(pool.map(lambda _index: controller.file_history, range(8)))
    assert len(opened) == 1
    assert all(history is histories[0] for history in histories)


def test_explicit_empty_chats_are_distinct_durable_and_title_from_first_question(tmp_path):
    controller = SessionController(tmp_path)
    try:
        first = controller.create_empty()
        assert load_session(str(tmp_path), first)[1].history == []
        assert list_sessions(str(tmp_path))[0].session_id == first
        controller.bind(tmp_path)
        second = controller.create_empty()
        assert second != first
        controller.submit_user("给第二个聊天的独立问题")
        controller.save()
        metadata, restored = load_session(str(tmp_path), second)
        assert metadata.title == "给第二个聊天的独立问题"
        assert len(restored.history) == 1
        assert load_session(str(tmp_path), first)[1].history == []
        assert {s.session_id for s in list_sessions(str(tmp_path))} == {first, second}
    finally:
        controller.close()


def test_creating_empty_chat_never_reuses_an_existing_archive(tmp_path):
    previous = Conversation()
    previous.add_user("不能覆盖的旧记录")
    save_session(str(tmp_path), "reserved-id", previous)
    archive = get_session_file_path(tmp_path, "reserved-id")
    before = archive.read_bytes()
    controller = SessionController(tmp_path)
    controller.runtime.session_id = "reserved-id"
    try:
        identity = controller.create_empty()
        assert identity != "reserved-id"
        assert archive.read_bytes() == before
        assert load_session(str(tmp_path), "reserved-id")[1].history[0].content == "不能覆盖的旧记录"
        assert load_session(str(tmp_path), identity)[1].history == []
    finally:
        controller.close()


def test_jsonl_desktop_save_and_terminal_append_share_one_history(tmp_path):
    conversation = Conversation()
    conversation.add_user("terminal question")
    conversation.add_assistant("terminal answer")
    with Writer(tmp_path, "shared") as writer:
        for message in conversation.history:
            writer.append(message)
    _, desktop = load_session(str(tmp_path), "shared")
    desktop.add_user("desktop question")
    desktop.add_assistant("desktop answer")
    save_session(str(tmp_path), "shared", desktop, model="new-model", provider="new-provider")
    with Writer(tmp_path, "shared") as writer:
        writer.append(Message("user", "back in terminal"))
    metadata, restored = load_session(str(tmp_path), "shared")
    assert [m.content for m in restored.history] == [m.content for m in desktop.history] + ["back in terminal"]
    assert metadata.model == "new-model"
    assert list_sessions(str(tmp_path))[0].message_count == 5
    assert not (tmp_path / ".codepulse/sessions/shared.json").exists()


def test_newer_legacy_history_migrates_without_destroying_the_backup(tmp_path):
    with Writer(tmp_path, "mixed") as writer:
        writer.append(Message("user", "stale log"))
    path = tmp_path / ".codepulse/sessions/mixed.json"
    old_log = get_session_file_path(tmp_path, "mixed").read_bytes()
    path.write_text(json.dumps({"id": "mixed", "title": "custom", "custom_title": True,
                               "updated_at": load_session(str(tmp_path), "mixed")[0].updated_at + 10,
                               "messages": [{"role": "user", "content": "new legacy"},
                                            {"role": "assistant", "content": "kept answer"}]}), encoding="utf-8")
    backup = path.read_bytes()
    metadata, conversation = load_session(str(tmp_path), "mixed")
    assert conversation.history[0].content == "new legacy"
    with Writer(tmp_path, "mixed") as writer:
        writer.append(Message("user", "continued"))
    metadata, conversation = load_session(str(tmp_path), "mixed")
    assert [m.content for m in conversation.history] == ["new legacy", "kept answer", "continued"]
    assert metadata.title == "custom"
    assert path.read_bytes() == backup
    assert get_session_file_path(tmp_path, "mixed").read_bytes().startswith(old_log)


def test_corrupt_legacy_backup_cannot_block_the_current_log(tmp_path):
    conversation = Conversation()
    conversation.add_user("valid")
    save_session(str(tmp_path), "safe", conversation)
    (tmp_path / ".codepulse/sessions/safe.json").write_text("{broken", encoding="utf-8")
    conversation.add_assistant("saved")
    save_session(str(tmp_path), "safe", conversation)
    assert load_session(str(tmp_path), "safe")[1].history[-1].content == "saved"


def test_controller_persists_before_reply_and_finalizes_cancellation(tmp_path):
    async def check():
        controller = SessionController(tmp_path)
        controller.submit_user("question")
        identity = controller.identity
        assert load_session(str(tmp_path), identity.session_id)[1].history[0].content == "question"
        entered = asyncio.Event()

        class Provider:
            name = model = "offline"
            context_window = 100000

            async def stream(self, request):
                entered.set()
                await asyncio.Event().wait()
                yield TextDelta("unreachable")

        agent = controller.create_agent(Provider(), new_default_registry(tmp_path), "test")
        async def consume():
            return [event async for event in controller.run(agent)]
        task = asyncio.create_task(consume())
        await entered.wait()
        with pytest.raises(RuntimeError):
            controller.bind(tmp_path / "other")
        task.cancel()
        await task
        assert not controller.running
        _, restored = load_session(str(tmp_path), identity.session_id)
        assert restored.history[0].content == "question"
        assert restored.history[-1].turn_status == "cancelled"
        controller.close()
    asyncio.run(check())


def test_controller_repairs_a_failed_append_at_save(tmp_path, monkeypatch):
    controller = SessionController(tmp_path)
    writer = controller.ensure_writer()
    with monkeypatch.context() as patch:
        patch.setattr(writer, "append", lambda message: (_ for _ in ()).throw(PermissionError("disk")))
        controller.submit_user("keep in memory")
    assert isinstance(controller.persistence_error, PermissionError)
    controller.save()
    assert load_session(str(tmp_path), controller.session_id)[1].history[0].content == "keep in memory"
    assert controller.persistence_error is None
    controller.close()


def test_failed_agent_start_does_not_leave_the_session_locked(tmp_path):
    async def check():
        controller = SessionController(tmp_path)
        controller.submit_user("saved question")
        class BrokenAgent:
            def run(self, conversation):
                raise RuntimeError("startup failed")
        with pytest.raises(RuntimeError, match="startup failed"):
            async for _ in controller.run(BrokenAgent()):
                pass
        assert not controller.running
        assert load_session(str(tmp_path), controller.session_id)[1].history[0].content == "saved question"
        controller.close()
    asyncio.run(check())


def test_controller_saves_model_changes_without_adding_a_fake_message(tmp_path):
    controller = SessionController(tmp_path)
    controller.ensure_writer(model="first", provider="one")
    assert list_sessions(str(tmp_path)) == []
    controller.submit_user("question")
    controller.save(model="second", provider="two")
    metadata, conversation = load_session(str(tmp_path), controller.session_id)
    assert metadata.model == "second" and metadata.provider == "two"
    assert [message.content for message in conversation.history] == ["question"]
    controller.close()


def test_hook_binding_keeps_the_original_engine_and_reminder_owner(tmp_path):
    async def check():
        controller = SessionController(tmp_path)
        old_runtime = controller.runtime
        calls = []
        class Engine:
            async def dispatch(self, event, payload):
                await asyncio.sleep(0)
                calls.append(payload["session_id"])
                return DispatchResult(injected_prompts=["old reminder"])
        binding = HookBinding(Engine(), old_runtime)
        task = asyncio.create_task(binding.chain([(HookEvent.SESSION_END, {"session_id": old_runtime.session_id})]))
        controller.bind(tmp_path / "other")
        await task
        assert calls == [old_runtime.session_id]
        assert old_runtime.take_reminders() == ["old reminder"]
        assert controller.runtime.take_reminders() == []
        controller.close()
    asyncio.run(check())


def test_event_scopes_reject_previous_turn_and_previous_binding(tmp_path):
    controller = SessionController(tmp_path)
    events = EventQueue(lambda: controller.identity)
    controller.prepare_turn()
    previous = events.bind()
    controller.prepare_turn()
    previous.put(Finished())
    assert not events.get_nowait().scope.accepts(controller.identity)
    current = events.bind()
    current.put(ModelEvent(SimpleNamespace(text="current")))
    assert events.get_nowait().scope.accepts(controller.identity)
    controller.bind(tmp_path, session_id=controller.runtime.session_id)
    current.put(Finished())
    assert not events.get_nowait().scope.accepts(controller.identity)
    with pytest.raises(ValueError):
        events.put(("unknown",))
    controller.close()


def test_rejected_permission_unblocks_its_worker(tmp_path):
    async def check():
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        event = PermissionNeeded(object(), future, loop, scope=EventScope(tmp_path))
        event.reject()
        assert await future == "deny"
        event.reject()  # already-set futures are harmless
        await asyncio.sleep(0)
    asyncio.run(check())


def test_background_work_keeps_its_connections_until_project_shutdown(tmp_path):
    async def check():
        backend = ProjectBackend(tmp_path)
        entered = asyncio.Event()
        finish = asyncio.Event()
        async def work():
            entered.set()
            await finish.wait()
            return "result"
        task = asyncio.create_task(work())
        await backend.tasks.adopt_running(SimpleNamespace(), Conversation(), "owned", asyncio.Queue(), task)
        await entered.wait()
        closed = []
        class Connection:
            async def close(self):
                closed.append(True)
        await backend.release_resources(Connection(), Connection())
        assert not closed
        await backend.close()
        assert task.cancelled()
        assert closed == [True, True]
    asyncio.run(check())


def test_nonfinite_record_timestamp_does_not_poison_future_saves(tmp_path):
    path = get_session_file_path(tmp_path, "timestamps")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"role": "user", "content": "old", "ts": float("inf")}) + "\n", encoding="utf-8")
    with Writer(tmp_path, "timestamps") as writer:
        writer.append(Message("assistant", "new"))
    metadata, restored = load_session(str(tmp_path), "timestamps")
    assert metadata.updated_at < float("inf")
    assert [message.content for message in restored.history] == ["old", "new"]


@pytest.mark.parametrize("compact", [False, True])
def test_failed_checkpoint_is_reported_before_work_starts(tmp_path, monkeypatch, compact):
    controller = SessionController(tmp_path)

    def full(*args):
        raise OSError("disk full")

    monkeypatch.setattr(controller.file_history, "make_snapshot", full)
    controller.conversation.add_user("prior")
    controller.conversation.add_assistant("old reply")
    controller.submit_user("hello", defer_checkpoint=True)
    seen = []

    async def run_turn(**kwargs):
        assert seen == ["checkpoint"]
        if compact:
            controller.conversation.replace_messages(controller.conversation.history[-1:])
        controller.conversation.add_assistant("answer")
        yield SimpleNamespace(notice_kind="answer")

    async def consume():
        async for event in controller.run(SimpleNamespace(), service=SimpleNamespace(run_turn=run_turn)):
            seen.append(event.notice_kind)

    asyncio.run(consume())
    assert seen == ["checkpoint", "answer"]
    assert controller.checkpoint_error is None
    from codepulse.verification import completion_notice
    assert "检查点保存失败" in completion_notice(controller.conversation.history[-1].completion_report)
    _, restored = load_session(str(tmp_path), controller.session_id)
    assert "检查点保存失败" in completion_notice(restored.history[-1].completion_report)


def test_discard_prevents_resurrecting_deleted_session_during_cancelled_run(tmp_path):
    from codepulse.sessions import delete_session

    controller = SessionController(tmp_path)
    controller.submit_user("准备删除的运行中会话")
    controller.save()
    session_id = controller.session_id
    archive = get_session_file_path(tmp_path, session_id)
    assert archive.exists()

    entered = asyncio.Event()

    async def slow_run_turn(**kwargs):
        entered.set()
        await asyncio.sleep(30)
        yield SimpleNamespace(notice_kind="never")

    async def scenario():
        async def consume():
            async for _event in controller.run(SimpleNamespace(), service=SimpleNamespace(run_turn=slow_run_turn)):
                pass

        task = asyncio.create_task(consume())
        await entered.wait()
        controller.discard()
        assert controller.discarded is True
        assert controller.writer is None
        assert delete_session(str(tmp_path), session_id) is True
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # 废弃后各种写操作均不得重建目录或抛出持久化错误。
        controller.conversation.add_assistant("取消后的迟到回复")
        controller.save(model="demo", provider="demo")
        controller.save_stats(usage=(1, 2, 0, 0), compactions=1, last_input=1)

    asyncio.run(scenario())
    assert controller.running is False
    assert not archive.exists() and not archive.parent.exists()

    # 重新 bind 复用 controller 时应清除 discarded 标志。
    controller.bind(tmp_path)
    assert controller.discarded is False
    controller.submit_user("新会话")
    controller.save()
    assert get_session_file_path(tmp_path, controller.session_id).exists()
    controller.close()
