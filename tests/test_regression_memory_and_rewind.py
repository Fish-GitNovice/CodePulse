import asyncio
import json
from types import SimpleNamespace as NS

import pytest


class LocalProvider:
    name = model = "offline"
    context_window = 200_000

    def __init__(self, *events, gate=None):
        self.events = events
        self.requests = []
        self.gate = gate

    async def stream(self, request):
        self.requests.append(request)
        if self.gate:
            started, release = self.gate
            started.set()
            await release.wait()
        for event in self.events[len(self.requests) - 1]:
            yield event

    async def close(self):
        pass


@pytest.mark.parametrize("case", ["stale_update", "clear", "ordinary"])
def test_memory_delay(tmp_path, case):
    from codepulse.llm import StreamEnd, TextDelta
    from codepulse.memory.extractor import MemoryExtractor
    from codepulse.memory.manager import MemoryManager

    m = MemoryManager(tmp_path, user_dir=tmp_path / "user")
    peer = MemoryManager(tmp_path, user_dir=tmp_path / "user")
    initial = dict(type="user", slug="color", title="颜色偏好", content="我喜欢蓝色")
    assert m.apply([initial]) == ["user_color.md"]
    prior = "我现在最喜欢红色"
    update = dict(
        action="update",
        level="user",
        filename="user_color.md",
        type="user",
        title="颜色偏好",
        content=prior,
        evidence=prior,
    )
    if case == "clear":
        prior = "这个项目以后使用黑色"
        update = dict(type="project", slug="dark", title="主题约定", content=prior, evidence=prior)
        assert m.apply([dict(type="project", slug="base", title="初始主题", content="目前使用灰色")])

    async def run():
        started, release = asyncio.Event(), asyncio.Event()
        p = LocalProvider([TextDelta(json.dumps([update], ensure_ascii=False)), StreamEnd()], gate=(started, release))
        ex = MemoryExtractor(p, m)
        pending = asyncio.create_task(ex.extract(json.dumps([dict(role="user", content=prior)]), raise_errors=True))
        await asyncio.wait_for(started.wait(), 5)
        if case == "stale_update":
            assert peer.apply([{**update, "content": "已改为绿色"}])
            assert "绿色" in peer.read_index("user")
        elif case == "clear":
            assert peer.clear_result("project")[0]
            assert not peer.read_index("project")
        release.set()
        return await pending

    saved = asyncio.run(run())
    assert bool(saved) == (case == "ordinary")
    final = m.read_index("project" if case == "clear" else "user")
    if case == "stale_update":
        assert "绿色" in final
    elif case == "clear":
        assert not final
    else:
        assert "红色" in final


@pytest.mark.parametrize("case", ["delete_busy", "clear_busy", "normal", "changed"])
def test_settings_memory(tmp_path, case):
    from codepulse.desktop.settings.desktop_settings_web import SettingsWebBridge
    from codepulse.memory.manager import MemoryManager

    m = MemoryManager(tmp_path, user_dir=tmp_path / "user")
    a = dict(type="project", slug="demo", title="编译说明", content="请先构建")
    assert m.apply([a])
    owner = NS(_memory_manager=lambda: m)
    owner._build_memory_notes = lambda: SettingsWebBridge._build_memory_notes(owner)
    note = owner._build_memory_notes()[0]
    p = m.project_dir / note["filename"]
    if case == "changed":
        assert m.apply(
            [
                dict(
                    action="update",
                    level="project",
                    filename=p.name,
                    title="重要的新说明",
                    content="已改为另一套构建流程",
                )
            ]
        )
    handle = p.open("rb") if case.endswith("_busy") else None
    try:
        if case == "clear_busy":
            reply = json.loads(SettingsWebBridge.clearProjectMemory(owner))
        else:
            reply = json.loads(SettingsWebBridge.deleteMemoryNote(owner, note["scope"], note["filename"]))
    finally:
        if handle:
            handle.close()
    if case == "changed":
        assert p.exists() and "新说明" in p.read_text(encoding="utf-8")
    else:
        assert reply["ok"] == (not p.exists())
        if case == "normal":
            assert reply["ok"]


@pytest.mark.parametrize("case", ["rewind", "intact"])
def test_plan_history(tmp_path, case):
    from codepulse import sessions
    from codepulse.agent import Agent
    from codepulse.agent.plan import PlanStore
    from codepulse.conversation import Conversation
    from codepulse.llm import StreamEnd, TextDelta
    from codepulse.session.controller import SessionController
    from codepulse.tool import new_default_registry

    sid = "planhistory"
    c = SessionController(tmp_path)
    conv = Conversation()
    conv.add_user("先看一下今天的安排")
    conv.add_assistant("好的")
    c.bind(tmp_path, conv, sid)
    c.save()
    c.file_history.make_snapshot(conv.messages(), "拟定蓝色按钮的方案")
    conv.add_user("拟定蓝色按钮的方案")
    marker = "蓝色按钮原型设计"
    plan = {"steps": [{"title": marker, "status": "in_progress"}]}
    PlanStore(tmp_path, sid).update(plan)
    conv.add_assistant("方案已经建立")
    c.save()
    if case == "rewind":
        _, restored = c.file_history.rewind(0, restore_files=True, commit_messages=c.commit_rewind)
        conv.replace_messages(restored, persisted=True)
    c.close()
    _, restored = sessions.load_session(str(tmp_path), sid)
    if case == "rewind":
        assert len(restored.messages()) == 2
    c.bind(tmp_path, restored, sid, synced=True)
    p = LocalProvider([TextDelta("已收到"), StreamEnd()])
    agent = Agent(p, new_default_registry(tmp_path), context_runtime=c.runtime)
    restored.add_user("接下来只做日期检查")

    async def run():
        return [ev async for ev in agent.run(restored)]

    events = asyncio.run(run())
    c.close()
    assert p.requests and not any(ev.err for ev in events)
    leaked = marker in p.requests[0].reminder
    assert leaked == (case == "intact")


def test_persisted_plan_rollback_and_retry(tmp_path):
    from codepulse.agent.plan import PlanStore
    from codepulse.filehistory import FileHistory

    plans = PlanStore(tmp_path, "rewindretry")
    before = plans.update({"steps": [{"title": "task", "status": "in_progress"}]})
    FileHistory(tmp_path, "rewindretry").make_snapshot([], "checkpoint")
    after = plans.update({"steps": [{"title": "task", "status": "completed"}]})

    def fail(messages):
        assert plans.load() == before
        raise OSError("simulated archive write failure")

    history = FileHistory(tmp_path, "rewindretry")
    with pytest.raises(OSError, match="archive write failure"):
        history.rewind(0, restore_files=False, commit_messages=fail)
    assert plans.load() == after
    retry = FileHistory(tmp_path, "rewindretry")
    retry.rewind(0, restore_files=False, commit_messages=lambda messages: None)
    assert plans.load() == before


@pytest.mark.parametrize("mode", ["conversation", "code"])
def test_terminal_rewind_plan_scope(tmp_path, mode):
    from codepulse.agent.plan import PlanStore
    from codepulse.conversation import Conversation
    from codepulse.session.controller import SessionController
    from codepulse.tui.app import CodePulseApp

    controller = SessionController(tmp_path)
    conversation = Conversation()
    controller.bind(tmp_path, conversation, "terminalplan")
    controller.file_history.make_snapshot([], "checkpoint")
    plans = PlanStore(tmp_path, "terminalplan")
    current = plans.update({"steps": [{"title": "task", "status": "in_progress"}]})
    conversation.add_user("added")
    controller.save()
    app = NS(
        session_controller=controller,
        file_history=controller.file_history,
        conversation=conversation,
        context_runtime=controller.runtime,
        _resume_session=lambda sid: None,
        query_one=lambda *args: NS(write=lambda block: None),
    )
    try:
        asyncio.run(CodePulseApp._apply_rewind(app, 0, mode))
        assert plans.load() == (current if mode == "code" else None)
        assert len(conversation.messages()) == (1 if mode == "code" else 0)
    finally:
        controller.close()
