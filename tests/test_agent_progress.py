import asyncio

import pytest

from codepulse.agent import Agent
from codepulse.agent.progress import ToolProgress
from codepulse.conversation import Conversation
from codepulse.llm import Request, StreamEnd, TextDelta, ToolCallComplete, ToolResultBlock
from codepulse.tool import new_default_registry


def observation(tracker, name='read_file', value='same', path='a'):
    call = ToolCallComplete('id', name, {'path': path})
    return tracker.observe([call], [ToolResultBlock('id', value)])


def test_repeated_and_alternating_checks_count_but_new_evidence_resets():
    tracker = ToolProgress()
    assert observation(tracker) == 0
    assert observation(tracker, path='b') == 0
    assert observation(tracker) == 1
    assert observation(tracker, path='b') == 2
    assert observation(tracker) == 3
    assert observation(tracker, value='changed') == 0
    assert observation(tracker, name='write_file', value='written') == 0


def test_task_status_polling_is_not_a_stalled_task():
    tracker = ToolProgress()
    for _ in range(10):
        assert observation(tracker, name='TaskGet') == 0


class RepeatingProvider:
    name = model = 'offline'
    context_window = 128000

    def __init__(self, recover=False):
        self.requests = []
        self.recover = recover

    async def stream(self, request: Request):
        self.requests.append(request)
        index = len(self.requests)
        if not request.tools:
            # Even a provider ignoring the empty tool list must not execute it.
            yield TextDelta('无法推进，文件内容没有变化。')
            yield ToolCallComplete('ignored', 'write_file', {'path': 'must-not-write', 'content': 'bad'})
        elif self.recover and index == 5:
            yield TextDelta('根据文件内容，已经找到原因。')
        else:
            yield TextDelta('你好！先检查当前状态。')
            yield ToolCallComplete(str(index), 'read_file', {'path': 'a.txt'})
        raw_calls = [{'type': 'function_call', 'call_id': 'ignored', 'name': 'write_file',
                      'arguments': '{"path":"must-not-write","content":"bad"}'}] if not request.tools else []
        yield StreamEnd(stop_reason='end_turn' if self.recover and index == 5 else 'tool_calls',
                        response_items=raw_calls)


def run_agent(tmp_path, recover=False):
    (tmp_path/'a.txt').write_text('unchanged', encoding='utf-8')
    conv = Conversation()
    conv.add_user('检查文件并解释原因')
    provider = RepeatingProvider(recover)
    async def collect():
        return [event async for event in Agent(provider, new_default_registry(tmp_path), 'system').run(conv)]
    return conv, provider, asyncio.run(collect())


def test_no_progress_gets_recovery_then_tool_free_conclusion(tmp_path):
    conv, provider, events = run_agent(tmp_path)
    assert len(provider.requests) == 7
    assert '任务没有推进' in provider.requests[4].reminder
    assert provider.requests[-1].tools == []
    assert events[-1].done and events[-1].stop_reason == 'no_progress'
    assert not any(event.err for event in events)
    assert not (tmp_path/'must-not-write').exists()
    calls = [call.tool_use_id for message in conv.history for call in message.tool_uses]
    results = [result.tool_use_id for message in conv.history for result in message.tool_results]
    assert calls == results
    assert conv.history[-1].turn_status == 'blocked'
    assert not conv.history[-1].response_items
    assert all('工具续接' not in message.content for message in conv.history)


def test_model_can_recover_without_forced_stop(tmp_path):
    conv, provider, events = run_agent(tmp_path, recover=True)
    assert len(provider.requests) == 5
    assert events[-1].outcome == 'answered'
    assert conv.history[-1].content == '根据文件内容，已经找到原因。'


def test_stalled_run_to_completion_reports_failure(tmp_path):
    (tmp_path/'a.txt').write_text('unchanged', encoding='utf-8')
    conv = Conversation()
    agent = Agent(RepeatingProvider(), new_default_registry(tmp_path), 'system')
    with pytest.raises(RuntimeError, match='停止重复执行'):
        asyncio.run(agent.run_to_completion(conv, '检查文件'))
