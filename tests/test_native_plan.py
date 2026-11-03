"""Native plan events, persisted revisions, plan mode, and honest acceptance."""
import asyncio
import json

import pytest

from codepulse.agent import Agent, PlanMode
from codepulse.agent.plan import PlanDoc, PlanStore
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.stream_contract import initialState, reduce
from codepulse.tool import new_default_registry
from test_backend_chain import Provider, agent_for


def test_phase_compatibility_aliases_remain_available():
    from codepulse.agent import Phase, ToolPhase
    from codepulse.stream.canonical import Phase as LegacyDisplayPhase, DisplayPhase
    assert Phase is ToolPhase
    assert LegacyDisplayPhase is DisplayPhase


def steps(status='pending'):
    return [{'title': '读取当前文件', 'status': status},
            {'title': '实施相关修改', 'status': 'pending'},
            {'title': '核对最终结果', 'status': 'pending'}]


def collect(agent, conv, mode=PlanMode.NORMAL):
    async def run():
        return [event async for event in agent.run(conv, mode)]
    events = asyncio.run(run())
    assert not any(event.err for event in events)
    return events


def test_plan_mode_produces_canonical_card_and_persists_revisions(tmp_path):
    provider = Provider([
        [ToolCallComplete('p1', 'update_plan', {'steps': steps('in_progress')}), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('p2', 'update_plan', {'steps': steps('completed')}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('已整理计划，实施尚未开始。'), StreamEnd()]])
    agent = agent_for(tmp_path, provider)
    conv = Conversation(); conv.add_user('规划三个步骤')
    events = collect(agent, conv, PlanMode.PLAN)
    plans = [event.plan for event in events if event.plan]
    assert [plan.revision for plan in plans] == [1, 2]
    state = reduce(initialState, plans[-1].to_event())
    assert state.plan[0] == ('读取当前文件', 'completed')
    assert agent.plan_store.load() == plans[-1]
    assert '当前会话的计划进度数据' in provider.requests[1].reminder
    assert all('update_plan' in {tool['name'] for tool in request.tools} for request in provider.requests)
    assert 'write' not in {tool['name'] for tool in provider.requests[0].tools}


def test_new_agent_restores_same_session_plan(tmp_path):
    old = agent_for(tmp_path, Provider([[TextDelta('first'), StreamEnd()]]))
    old.plan_store.save(PlanDoc.parse({'steps': steps(), 'revision': 4}))
    provider = Provider([[TextDelta('继续当前计划。'), StreamEnd()]])
    fresh = Agent(provider, new_default_registry(tmp_path), context_runtime=old.context_manager.runtime)
    conv = Conversation(); conv.add_user('继续')
    events = collect(fresh, conv)
    assert events[0].plan.revision == 4
    assert '读取当前文件' in provider.requests[0].reminder


def test_plan_change_requires_explanation_and_does_not_overwrite_good_file(tmp_path):
    provider = Provider([
        [ToolCallComplete('p1', 'update_plan', {'steps': steps()}), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('p2', 'update_plan', {'steps': list(reversed(steps()))}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('计划没有改动。'), StreamEnd()]])
    agent = agent_for(tmp_path, provider)
    conv = Conversation(); conv.add_user('制定并更新计划')
    events = collect(agent, conv)
    failed = next(event.tool.result for event in events if event.tool and event.tool.tool_id == 'p2' and event.tool.result)
    assert failed.code == 'plan_explanation_required'
    assert agent.plan_store.load().revision == 1


def test_plan_completed_status_cannot_verify_a_written_file(tmp_path):
    provider = Provider([
        [ToolCallComplete('w', 'write', {'path': 'answer.txt', 'content': '42'}), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('p', 'update_plan', {'steps': [{'title': '保存并验证结果', 'status': 'completed'}]}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('文件已保存。'), StreamEnd()]])
    agent = agent_for(tmp_path, provider)
    conv = Conversation(); conv.add_user('保存并验证答案')
    collect(agent, conv)
    assert agent.completion_report['status'] == 'partial'


def test_corrupt_plan_is_preserved_and_reported(tmp_path):
    agent = agent_for(tmp_path, Provider([[TextDelta('只能依据当前对话继续。'), StreamEnd()]]))
    path = agent.plan_store._path(); path.parent.mkdir(parents=True); path.write_text('{bad', encoding='utf-8')
    conv = Conversation(); conv.add_user('继续')
    events = collect(agent, conv)
    assert any(event.notice_kind == 'plan' for event in events)
    assert path.read_text(encoding='utf-8') == '{bad'


@pytest.mark.parametrize('payload', [
    {'steps': []}, {'steps': [{'title': ' ', 'status': 'pending'}]},
    {'steps': [{'title': 'a', 'status': 'in_progress'}, {'title': 'b', 'status': 'in_progress'}]},
    {'steps': steps(), 'revision': True}, {'steps': steps(), 'extra': 'unexpected'},
])
def test_invalid_plan_data_is_rejected(payload):
    with pytest.raises(ValueError):
        PlanDoc.parse(payload)


def test_plan_store_does_not_accept_path_traversal(tmp_path):
    with pytest.raises(ValueError):
        PlanStore(tmp_path, '../escape')
