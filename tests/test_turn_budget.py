"""Deadlines interrupt waiting I/O, preserve results, and remain distinct from stop."""
import asyncio
from dataclasses import replace
import json

import pytest

from codepulse.agent import ToolPhase
from codepulse.agent.budget import TurnBudget, TurnLimits
from codepulse.agent.progress import StallPolicy, ToolProgress
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete, ToolResultBlock
from codepulse.llm.errors import RateLimitError
from codepulse.tool import Result
from test_backend_chain import Provider, agent_for


def conversation():
    conv = Conversation()
    conv.add_user('检查文件并给出实际结果')
    return conv


def limits():
    return TurnLimits(soft_seconds=.05, hard_seconds=.2, closing_seconds=0)


def test_deadline_cancels_a_hung_model_and_records_blocked(tmp_path):
    stopped = []

    class Hung(Provider):
        async def stream(self, request):
            try:
                await asyncio.Event().wait()
                yield TextDelta('never')
            finally:
                stopped.append(True)

    agent = agent_for(tmp_path, Hung([]))
    agent.turn_limits = TurnLimits(.1, .8, 0)
    conv = conversation()

    async def run():
        return [event async for event in agent.run(conv)]

    events = asyncio.run(asyncio.wait_for(run(), 2))
    assert stopped == [True]
    assert events[-1].outcome == 'blocked' and events[-1].stop_reason == 'turn_deadline'
    assert conv.history[-1].turn_status == 'blocked'
    assert not any(event.err for event in events)
    records = [json.loads(line) for line in agent._trace.path.read_text(encoding='utf-8').splitlines()]
    assert records[-1]['event'] == 'outcome' and records[-1]['stop_reason'] == 'turn_deadline'
    assert records[-1]['duration_ms'] < 1500


def test_deadline_preserves_completed_parallel_tool_receipts(tmp_path, monkeypatch):
    provider = Provider([[ToolCallComplete('done', 'read', {'path': 'done.txt'}),
                          ToolCallComplete('hung', 'read', {'path': 'hung.txt'}),
                          StreamEnd(stop_reason='tool_calls')]])
    agent = agent_for(tmp_path, provider)
    agent.turn_limits = limits()
    stopped = []

    async def read(args):
        if args['path'] == 'done.txt':
            return Result('actual completed evidence')
        try:
            await asyncio.Event().wait()
        finally:
            stopped.append(True)

    monkeypatch.setattr(agent.registry.get('read'), 'execute', read)
    conv = conversation()

    async def run():
        return [event async for event in agent.run(conv)]

    events = asyncio.run(asyncio.wait_for(run(), 2))
    results = {r.tool_use_id: r for message in conv.history for r in message.tool_results}
    assert results['done'].content == 'actual completed evidence' and not results['done'].is_error
    assert 'turn_deadline' in results['hung'].content and results['hung'].is_error
    assert stopped == [True] and events[-1].outcome == 'blocked'
    assert any(e.tool and e.tool.phase == ToolPhase.END and e.tool.tool_id == 'done' for e in events)


def test_deadline_interrupts_retry_backoff(tmp_path):
    class Limited(Provider):
        async def stream(self, request):
            self.requests.append(request)
            raise RateLimitError('limited')
            yield

    provider = Limited([])
    agent = agent_for(tmp_path, provider)
    agent.turn_limits = limits()

    async def run():
        return [event async for event in agent.run(conversation())]

    events = asyncio.run(asyncio.wait_for(run(), 2))
    assert len(provider.requests) == 1
    assert any(event.retry for event in events)
    assert events[-1].stop_reason == 'turn_deadline'


def test_user_stop_still_has_cancelled_outcome(tmp_path):
    ready = asyncio.Event()

    class Hung(Provider):
        async def stream(self, request):
            ready.set()
            await asyncio.Event().wait()
            yield

    agent = agent_for(tmp_path, Hung([]))
    agent.turn_limits = TurnLimits(1, 2, 0)

    async def run():
        async def collect():
            return [event async for event in agent.run(conversation())]
        task = asyncio.create_task(collect())
        await ready.wait()
        task.cancel()
        return await task

    events = asyncio.run(run())
    assert events[-1].outcome == 'interrupted' and events[-1].stop_reason == 'cancelled'


def test_stall_policy_is_immutable_injectable_and_keeps_default_behavior():
    policy = replace(StallPolicy(), stale_rounds=2, stale_warning=1)
    progress = ToolProgress(policy)
    default = ToolProgress()
    call = ToolCallComplete('r', 'read', {'path': 'a.txt'})
    for _ in range(3):
        result = ToolResultBlock('r', 'same evidence')
        progress.observe([call], [result])
        default.observe([call], [result])
    assert progress.stalled and not default.stalled
    with pytest.raises(ValueError):
        StallPolicy(stale_rounds=2)
    custom = StallPolicy.with_limits(stale_rounds=1)
    assert custom.stale_rounds == 1 and custom.stale_warning == 1
    p = ToolProgress(custom)
    c = ToolCallComplete('r', 'read', {'path': 'a.txt'})
    p.observe([c], [ToolResultBlock('r', 'same')])
    assert not p.stalled
    p.observe([c], [ToolResultBlock('r', 'same')])
    assert p.stalled


@pytest.mark.parametrize('values', [(2, 1, 0), (0, 0, 0), (1, float('inf'), 0), (1, 2, -1), (1, '2', 0), (False, 2, 0)])
def test_invalid_deadlines_are_rejected(values):
    with pytest.raises(ValueError):
        TurnLimits(*values)


def test_deadline_is_not_active_during_consumer_work(tmp_path):
    provider = Provider([[TextDelta('完成'), StreamEnd()]])
    agent = agent_for(tmp_path, provider, turn_limits=TurnLimits(.05, .2, 0))
    async def run():
        events = []
        async for event in agent.run(conversation()):
            events.append(event)
            if event.done:
                # UI may flush animations or persist a completed reply after
                # the terminal event. It must not receive the agent's timeout.
                await asyncio.sleep(.3)
        return events
    events = asyncio.run(asyncio.wait_for(run(), 3))
    assert events[-1].outcome == 'answered'


def test_soft_limit_warns_once_and_still_allows_success(tmp_path, monkeypatch):
    elapsed = [0]
    monkeypatch.setattr(TurnBudget, 'elapsed', property(lambda self: elapsed[0]))
    provider = Provider([
        [ToolCallComplete('r1', 'read', {'path': 'first'}), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('r2', 'read', {'path': 'second'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('结果已核对。'), StreamEnd()]])
    agent = agent_for(tmp_path, provider, turn_limits=TurnLimits(20, 45, 3))
    # First continuation crosses soft only; second stays outside closing reserve.
    async def bounded_read(args):
        elapsed[0] = 21
        return Result(args['path'])
    monkeypatch.setattr(agent.registry.get('read'), 'execute', bounded_read)
    async def run():
        return [event async for event in agent.run(conversation())]
    events = asyncio.run(run())
    notices = [event for event in events if event.notice_kind == 'execution_limit']
    assert len(notices) == 1 and events[-1].outcome == 'answered'
    assert '优先完成已有方向' in provider.requests[1].reminder
    assert '优先完成已有方向' in provider.requests[2].reminder


def test_closing_reserve_has_no_tools_and_rejects_endpoint_tool_calls(tmp_path, monkeypatch):
    elapsed = [0]
    monkeypatch.setattr(TurnBudget, 'elapsed', property(lambda self: elapsed[0]))
    provider = Provider([
        [ToolCallComplete('r', 'read', {'path': 'first'}), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('never', 'write', {'path': 'never', 'content': 'must not write'}),
         TextDelta('尚有步骤未核实。'), StreamEnd(stop_reason='tool_calls')]])
    agent = agent_for(tmp_path, provider, turn_limits=TurnLimits(20, 45, 3))
    async def read(args):
        elapsed[0] = 43
        return Result('completed evidence')
    monkeypatch.setattr(agent.registry.get('read'), 'execute', read)
    async def run():
        return [event async for event in agent.run(conversation())]
    events = asyncio.run(run())
    assert provider.requests[-1].tools == []
    assert not (tmp_path / 'never').exists()
    assert events[-1].outcome == 'blocked' and events[-1].stop_reason == 'turn_deadline'
