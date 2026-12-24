"""Tests for Phase 3 (N-5): TurnBudget pause accounting and cap exhaustion."""
from __future__ import annotations

import asyncio

from codepulse.agent.budget import TurnBudget, TurnLimits
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from test_backend_chain import Provider, agent_for


def test_turn_budget_pause_shifts_started_and_reschedules_timeout():
    async def check():
        limits = TurnLimits(soft_seconds=100, hard_seconds=200, closing_seconds=10)
        async with asyncio.timeout_at(asyncio.get_running_loop().time() + 200) as scope:
            budget = TurnBudget(limits, scope=scope, pause_cap=2500)
            before_started = budget.started
            before_when = scope.when()
            budget.pause(1800)
            assert budget.started == before_started + 1800
            assert budget.paused == 1800
            assert scope.when() >= before_when + 1799
            assert not budget.exhausted

            budget.pause(800)
            assert budget.exhausted
            assert budget.reason == "approval_budget_exhausted"

    asyncio.run(check())


def test_agent_stops_with_approval_budget_exhausted_when_cap_exceeded(tmp_path, monkeypatch):
    from codepulse.agent import budget as budget_mod

    monkeypatch.setattr(budget_mod, "APPROVAL_BUDGET_PAUSE_CAP", 0.02)

    async def slow_approve(_req):
        await asyncio.sleep(0.05)
        return "allow_once"

    provider = Provider([
        [ToolCallComplete("w1", "write", {"path": "ok.txt", "content": "x"}), StreamEnd("tool_calls")],
        [TextDelta("should not run"), StreamEnd()],
    ])
    agent = agent_for(tmp_path, provider, permission_prompt=slow_approve)
    agent.permission_engine.set_mode("default")
    conv = Conversation()
    conv.add_user("write")

    async def run():
        return [ev async for ev in agent.run(conv)]

    events = asyncio.run(asyncio.wait_for(run(), 3))
    assert events[-1].done
    assert events[-1].stop_reason == "approval_budget_exhausted"
    assert not (tmp_path / "ok.txt").exists()
    assert not any("should not run" in (ev.text or "") for ev in events)


def test_no_approval_tool_does_not_call_pause(tmp_path, monkeypatch):
    calls: list[float] = []
    orig_pause = TurnBudget.pause

    def spy_pause(self, seconds):
        calls.append(seconds)
        return orig_pause(self, seconds)

    monkeypatch.setattr(TurnBudget, "pause", spy_pause)
    (tmp_path / "hi.txt").write_text("hello", encoding="utf-8")
    provider = Provider([
        [ToolCallComplete("r1", "read", {"path": "hi.txt"}), StreamEnd("tool_calls")],
        [TextDelta("done"), StreamEnd()],
    ])
    agent = agent_for(tmp_path, provider)
    agent.permission_engine.set_mode("default")
    conv = Conversation()
    conv.add_user("read")

    async def run():
        return [ev async for ev in agent.run(conv)]

    asyncio.run(asyncio.wait_for(run(), 3))
    assert calls == []
