"""同一响应内重复 tool_id 的去重、历史清洗与 journal 防重入。

覆盖审计 P1-1：
* 流式层 `_unique_tool_id` 只对"新的工具调用槽位"铸造新 id，同一调用的分片沿用；
* `sanitize_request_messages` 面对历史里重复的 tool_use id 仍保证配对合法；
* `journal.intent` 不再因唯一键冲突抛 IntegrityError，且不覆盖终态步骤。
"""
import asyncio
from contextlib import aclosing
from copy import deepcopy


from codepulse.agent import Agent
from codepulse.compact.manager import _validate_tool_pairs
from codepulse.conversation import Conversation
from codepulse.execution import ExecutionJournal
from codepulse.llm import (
    Message, StreamEnd, TextDelta, ToolCallComplete, ToolCallDelta, ToolCallStart, ToolResultBlock, ToolUseBlock,
)
from codepulse.llm.serialization import sanitize_request_messages
from codepulse.permission import PermissionEngine
from codepulse.tool import Result, new_default_registry


class Provider:
    name = model = 'offline'
    context_window = 200_000

    def __init__(self, scripts):
        self.scripts, self.requests = scripts, []

    async def stream(self, request):
        index = len(self.requests)
        self.requests.append(deepcopy(request))
        for event in self.scripts[index]:
            if isinstance(event, Exception):
                raise event
            yield event

    async def close(self):
        return None


def run(agent, conversation):
    async def collect():
        async with aclosing(agent.run(conversation)) as events:
            return [event async for event in events]
    return asyncio.run(collect())


def make_agent(root, provider, **kwargs):
    registry = new_default_registry(root)
    engine = PermissionEngine(root, mode='bypassPermissions', sandbox=registry.sandbox, user_dir=root / 'rules')
    agent = Agent(provider, registry, 'test system', permission_engine=engine, **kwargs)
    agent.execution_journal = ExecutionJournal(root)
    return agent


def test_duplicate_tool_id_in_one_response_is_renamed_and_both_calls_run(tmp_path):
    provider = Provider([
        [
            ToolCallComplete('dup', 'write', {'path': 'a.txt', 'content': 'A'}),
            ToolCallComplete('dup', 'write', {'path': 'b.txt', 'content': 'B'}),
            StreamEnd(stop_reason='tool_calls'),
        ],
        [TextDelta('完成写入。'), StreamEnd(stop_reason='end_turn')],
    ])
    agent = make_agent(tmp_path, provider)
    conv = Conversation()
    conv.add_user('写两个文件')
    events = run(agent, conv)

    assert not [event for event in events if event.err], [e.err for e in events if e.err]
    assert (tmp_path / 'a.txt').read_text(encoding='utf-8') == 'A'
    assert (tmp_path / 'b.txt').read_text(encoding='utf-8') == 'B'
    assistant = next(m for m in conv.history if m.role == 'assistant' and m.tool_uses)
    ids = [call.tool_use_id for call in assistant.tool_uses]
    assert len(ids) == 2 and len(set(ids)) == 2, ids
    assert ids[0] == 'dup' and ids[1].startswith('dup__d')
    assert _validate_tool_pairs(sanitize_request_messages(conv.messages()))


def test_streamed_chunks_of_one_call_are_not_split_by_the_rename(tmp_path):
    provider = Provider([
        [
            ToolCallStart('one', 'write'),
            ToolCallDelta('{"path": "a.txt", ', tool_id='one'),
            ToolCallDelta('"content": "A"}', tool_id='one'),
            ToolCallComplete('one', 'write', {'path': 'a.txt', 'content': 'A'}),
            StreamEnd(stop_reason='tool_calls'),
        ],
        [TextDelta('完成写入。'), StreamEnd(stop_reason='end_turn')],
    ])
    agent = make_agent(tmp_path, provider)
    conv = Conversation()
    conv.add_user('写一个文件')
    events = run(agent, conv)

    assert not [event for event in events if event.err]
    assert (tmp_path / 'a.txt').read_text(encoding='utf-8') == 'A'
    assistant = next(m for m in conv.history if m.role == 'assistant' and m.tool_uses)
    assert [call.tool_use_id for call in assistant.tool_uses] == ['one']
    results = [r for m in conv.history for r in m.tool_results]
    assert [r.tool_use_id for r in results] == ['one']


def test_history_with_duplicate_tool_use_ids_is_projected_to_a_valid_sequence():
    history = [
        Message('user', 'q'),
        Message('assistant', '', tool_uses=[ToolUseBlock('a', 'read', {}), ToolUseBlock('a', 'write', {})]),
        Message('user', '', tool_results=[ToolResultBlock('a', 'ok')]),
    ]
    projected = sanitize_request_messages(history)
    assert _validate_tool_pairs(projected)
    uses = [u.tool_use_id for m in projected for u in m.tool_uses]
    results = [r.tool_use_id for m in projected for r in m.tool_results]
    assert len(uses) == len(set(uses)) == 2
    assert set(uses) == set(results)


def test_journal_intent_is_idempotent_without_clobbering_terminal_steps(tmp_path):
    journal = ExecutionJournal(tmp_path)
    try:
        rid = journal.begin([Message('user', 'q')], {})
        call = ToolCallComplete('step', 'write', {'path': 'a.txt', 'content': 'A'})
        assert journal.intent(rid, call, False) is True
        journal.complete(rid, call, Result('done'))
        with journal.connect() as db:
            assert db.execute('SELECT status FROM steps WHERE run_id=? AND tool_id=?', (rid, 'step')).fetchone()[0] == 'completed'
        # 同一 (run, tool) 再次 intent：不得回退成 running，也不得抛 IntegrityError
        assert journal.intent(rid, call, False) is False
        with journal.connect() as db:
            assert db.execute('SELECT status FROM steps WHERE run_id=? AND tool_id=?', (rid, 'step')).fetchone()[0] == 'completed'
        # 新的 tool_id 正常取得所有权
        other = ToolCallComplete('step-2', 'write', {'path': 'b.txt', 'content': 'B'})
        assert journal.intent(rid, other, False) is True
    finally:
        journal.close()


def test_journal_intent_rejects_a_step_that_is_still_running(tmp_path):
    journal = ExecutionJournal(tmp_path)
    try:
        rid = journal.begin([Message('user', 'q')], {})
        call = ToolCallComplete('step', 'write', {'path': 'a.txt', 'content': 'A'})
        assert journal.intent(rid, call, False) is True
        assert journal.intent(rid, call, False) is False
        assert journal.get(rid)['steps'][0]['status'] == 'running'
    finally:
        journal.close()
