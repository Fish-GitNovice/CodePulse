"""Tests for Phase 6 (P2-5): user-visible note when background subagent hits unavailable ask."""
from __future__ import annotations

import asyncio

from codepulse.conversation import Conversation
from codepulse.desktop.shell.desktop_runtime_setup import RuntimeSetupController
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.task import Manager
from test_backend_chain import Provider, agent_for


def test_background_subagent_permission_unavailable_records_note_and_stays_fail_closed(tmp_path):
    provider = Provider([
        [ToolCallComplete("w1", "write", {"path": "blocked.txt", "content": "nope"}), StreamEnd("tool_calls")],
        [TextDelta("无法写入"), StreamEnd()],
    ])
    agent = agent_for(tmp_path, provider, permission_prompt=None)
    agent.permission_engine.set_mode("default")
    conv = Conversation()
    conv.add_user("try write")

    async def run():
        manager = Manager(storage_dir=tmp_path / "tasks")
        task_id = await manager.launch(agent, conv, "worker", "try write")
        await manager.wait_all()
        task = manager.get(task_id)
        assert task is not None
        assert not (tmp_path / "blocked.txt").exists()
        assert "1 个操作因需要授权未执行：write" in task.note
        notification = RuntimeSetupController._task_notification(task)
        assert "因需要授权未执行" in notification

        # Second blocked ask increments count.
        await agent._ask(
            agent.permission_engine.request(
                "run",
                {"command": "echo hi"},
                agent.permission_engine.check("run", {"command": "echo hi"}),
            ),
            "run",
        )
        assert "2 个操作因需要授权未执行：write" in agent.permission_note()

    asyncio.run(asyncio.wait_for(run(), 5))


def test_subagent_without_permission_failures_has_empty_note(tmp_path):
    (tmp_path / "ok.txt").write_text("hi", encoding="utf-8")
    provider = Provider([
        [ToolCallComplete("r1", "read", {"path": "ok.txt"}), StreamEnd("tool_calls")],
        [TextDelta("all good"), StreamEnd()],
    ])
    agent = agent_for(tmp_path, provider, permission_prompt=None)
    agent.permission_engine.set_mode("default")
    conv = Conversation()
    conv.add_user("read ok")

    async def run():
        manager = Manager(storage_dir=tmp_path / "tasks")
        task_id = await manager.launch(agent, conv, "reader", "read ok")
        await manager.wait_all()
        task = manager.get(task_id)
        assert task is not None
        assert task.note == ""
        assert "Note:" not in RuntimeSetupController._task_notification(task)

    asyncio.run(asyncio.wait_for(run(), 5))
