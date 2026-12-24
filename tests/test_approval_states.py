"""Approval is visible before consent and cancellation never executes a write."""
import asyncio
import json

import pytest

from codepulse.agent import ToolPhase
from codepulse.agent.budget import TurnLimits
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from test_backend_chain import Provider, agent_for


@pytest.mark.parametrize('answer, status', [('allow_once', 'allow_once'), ('deny', 'denied')])
def test_approval_states_arrive_while_a_mutating_tool_is_waiting(tmp_path, answer, status):
    gate = asyncio.Event()
    async def prompt(request):
        await gate.wait()
        return answer
    provider = Provider([
        [ToolCallComplete('w', 'write', {'path': 'file.txt', 'content': 'result'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('结果已说明。'), StreamEnd()]])
    agent = agent_for(tmp_path, provider, permission_prompt=prompt)
    agent.permission_engine.set_mode('default')
    conv = Conversation(); conv.add_user('写入文件')
    async def run():
        events = []
        async for event in agent.run(conv):
            events.append(event)
            if event.tool and event.tool.approval_status == 'awaiting_approval':
                assert not (tmp_path / 'file.txt').exists()
                gate.set()
        return events
    events = asyncio.run(asyncio.wait_for(run(), 3))
    assert [e.tool.approval_status for e in events if e.tool and e.tool.approval_status] == ['awaiting_approval', status]
    assert (tmp_path / 'file.txt').exists() == (status == 'allow_once')
    result = next(e.tool.result for e in events if e.tool and e.tool.phase is ToolPhase.END)
    assert result.is_error == (status == 'denied')
    records = [json.loads(line) for line in agent._trace.path.read_text(encoding='utf-8').splitlines()]
    assert [r['status'] for r in records if r['event'] == 'tool_approval'] == ['awaiting_approval', status]


def test_deadline_cancels_pending_approval_without_a_write(tmp_path):
    """P1-2: approval wait pauses turn_deadline; external cancel stops it cleanly without writing."""
    cancelled = []
    awaiting = asyncio.Event()

    async def prompt(request):
        awaiting.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)

    provider = Provider([[ToolCallComplete('w', 'write', {'path': 'file.txt', 'content': 'result'}), StreamEnd(stop_reason='tool_calls')]])
    agent = agent_for(tmp_path, provider, permission_prompt=prompt, turn_limits=TurnLimits(.1, .5, 0))
    agent.permission_engine.set_mode('default')
    conv = Conversation(); conv.add_user('写入文件')

    async def run():
        events = []

        async def collect():
            async for event in agent.run(conv):
                events.append(event)

        task = asyncio.create_task(collect())
        await asyncio.wait_for(awaiting.wait(), 2)
        # Wait past the 0.5s hard deadline: approval pre-pause must keep waiting.
        await asyncio.sleep(0.65)
        assert not task.done()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return events

    events = asyncio.run(asyncio.wait_for(run(), 3))
    assert cancelled == [True] and not (tmp_path / 'file.txt').exists()
    assert events[-1].stop_reason == 'cancelled'
    assert [e.tool.approval_status for e in events if e.tool and e.tool.approval_status] == ['awaiting_approval']
    assert any(r.is_error and ('cancel' in r.content.lower() or '取消' in r.content) for m in conv.history for r in m.tool_results)
