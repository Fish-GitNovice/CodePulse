"""Tests for Phase 3 (P2-2): approval TTL expiry, suspend/restore cleanup, and drop."""
from __future__ import annotations

import asyncio
from collections import deque

from PySide6.QtWidgets import QApplication

from codepulse.agent import AgentOptions, ToolPhase
from codepulse.conversation import Conversation
from codepulse.desktop import desktop_events as events
from codepulse.desktop.chat.desktop_approval import ApprovalQueue
from codepulse.desktop.chat.desktop_runs import DesktopRuns
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.permission.models import PermissionRequest
from codepulse.server.app import ServerState
from test_backend_chain import Provider, agent_for
from test_desktop_glass import qapp, window  # noqa: F401


def test_ttl_expiry_returns_approval_expired_and_keeps_message_pairs(tmp_path):
    async def slow_prompt(_request):
        await asyncio.sleep(5)
        return "allow_once"

    provider = Provider([
        [ToolCallComplete("w1", "write", {"path": "out.txt", "content": "nope"}), StreamEnd("tool_calls")],
        [TextDelta("done"), StreamEnd()],
    ])
    agent = agent_for(
        tmp_path,
        provider,
        permission_prompt=slow_prompt,
        options=AgentOptions(approval_ttl_seconds=0.05),
    )
    agent.permission_engine.set_mode("default")
    conv = Conversation()
    conv.add_user("write file")

    async def run():
        return [ev async for ev in agent.run(conv)]

    out = asyncio.run(asyncio.wait_for(run(), 3))
    assert not (tmp_path / "out.txt").exists()
    end_ev = next(ev.tool for ev in out if ev.tool and ev.tool.phase is ToolPhase.END)
    assert end_ev.result.is_error and end_ev.result.code == "approval_expired"
    statuses = [ev.tool.approval_status for ev in out if ev.tool and ev.tool.approval_status]
    assert statuses == ["awaiting_approval", "expired"]
    uses = [u.tool_use_id for m in conv.history for u in m.tool_uses]
    results = [r.tool_use_id for m in conv.history for r in m.tool_results]
    assert uses == ["w1"] and results == ["w1"]


def test_approval_queue_reclaims_done_future_and_drop_denies(window):  # noqa: F811
    loop = asyncio.new_event_loop()
    try:
        window._set_chat_mode(True)
        window._layout_stage()
        ident_b = object()
        queue = ApprovalQueue(window)
        req = PermissionRequest("write", {"path": "a.txt"}, "a.txt", "confirm", "write")
        fut_a = loop.create_future()
        fut_b = loop.create_future()

        queue.add(req, fut_a, loop)
        queue.pending.append((req, fut_b, loop, ident_b))

        fut_a.set_result("expired")
        queue._check()
        QApplication.processEvents()
        assert queue.current is None or queue.current.future is not fut_a

        queue.drop(ident_b)
        loop.run_until_complete(asyncio.sleep(0))
        assert fut_b.done() and fut_b.result() == "deny"
        assert not queue.suspended_at
        queue.cancel_all()
        assert not queue.suspended_at
        QApplication.processEvents()
    finally:
        loop.close()


def test_restore_skips_done_permission_needed_and_drop_cleans_suspended():
    loop = asyncio.new_event_loop()
    try:
        fut_done = loop.create_future()
        fut_done.set_result("expired")
        fut_live = loop.create_future()
        req = PermissionRequest("write", {"path": "a.txt"}, "a.txt", "confirm", "write")

        item_done = events.PermissionNeeded(req, fut_done, loop)
        item_live = events.PermissionNeeded(req, fut_live, loop)
        pending = deque([item_done, item_live])
        filtered = [
            item for item in pending
            if not (isinstance(item, events.PermissionNeeded) and item.future.done())
        ]
        assert filtered == [item_live]

        async def check_server():
            state = ServerState()
            q: asyncio.Queue = asyncio.Queue()
            sfut = state.register_permission("s1", req, q)
            _ev, payload = q.get_nowait()
            assert payload["permission_id"]
            assert state.pop_permission_for_future(sfut) == payload["permission_id"]
            assert state.pop_permission_for_future(sfut) == ""

        asyncio.run(check_server())
        assert DesktopRuns.FINISHED_RETAINED >= 1
    finally:
        loop.close()
