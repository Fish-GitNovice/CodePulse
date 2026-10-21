import asyncio
import json

import pytest

from codepulse.agent import Agent
from codepulse.agent.decision import Clarification
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.tool import new_default_registry


def ask(*values, **updates):
    return dict(question='需要确认哪个对象？', missing_information='对象名称', reason='无法确定具体对象',
                options=[{'label': value, 'value': value} for value in values], **updates)


class Provider:
    name = model = 'offline-decision-test'
    context_window = 200_000

    def __init__(self, scripts):
        self.scripts, self.requests = scripts, []

    async def stream(self, request):
        self.requests.append(request)
        for event in self.scripts[len(self.requests)-1]:
            yield event


def run(tmp_path, user, scripts, **kwargs):
    provider = Provider(scripts)
    conversation = Conversation()
    conversation.add_user(user)
    registry = new_default_registry(tmp_path)
    agent = Agent(provider, registry, cwd=str(tmp_path),
                  permission_engine=PermissionEngine(tmp_path, user_dir=tmp_path/'user'), **kwargs)

    async def collect():
        return [event async for event in agent.run(conversation)]
    events = asyncio.run(collect())
    assert not [event.err for event in events if event.err]
    return conversation, provider, events, agent


@pytest.mark.parametrize('name,other', [('玉林', '榆林'), ('绵阳', '绵竹'), ('README.md', 'README.mdx'),
                                       ('config.yaml', 'config.yml'), ('GPT-5.6', 'GPT-5.6-mini')])
def test_redundant_structured_clarification_returns_to_model(tmp_path, name, other):
    conv, provider, events, _ = run(tmp_path, f'请查询 {name} 的信息', [
        [ToolCallComplete('q', 'ask_user', ask(name, other)), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('按用户原文继续处理。'), StreamEnd()],
    ])
    result = json.loads(provider.requests[1].messages[-1].tool_results[0].content)
    assert result['code'] == 'redundant_clarification'
    assert '需要确认哪个对象' not in ''.join(event.text for event in events)
    assert len(provider.requests) == 2 and events[-1].outcome == 'answered'
    assert conv.history[-1].turn_status == 'answered'


def test_genuinely_missing_information_suspends_without_extra_model_request(tmp_path):
    question = ask('甲地区', '乙地区')
    conv, provider, events, agent = run(tmp_path, '查明天天气', [
        [ToolCallComplete('q', 'ask_user', question), StreamEnd(stop_reason='tool_calls')],
    ])
    assert len(provider.requests) == 1 and events[-1].outcome == 'needs_input'
    assert conv.history[-1].turn_status == 'needs_input'
    assert '1. 甲地区' in conv.history[-1].content
    assert agent.pending_clarification.missing_information == '对象名称'
    assert conv.history[-2].tool_results[0].tool_use_id == 'q'


def test_same_name_distinct_objects_still_require_clarification(tmp_path):
    data = ask('长安', '长安')
    data['options'][0]['label'], data['options'][1]['label'] = '甲省长安', '乙省长安'
    _, _, events, _ = run(tmp_path, '查询长安', [
        [ToolCallComplete('q', 'ask_user', data), StreamEnd(stop_reason='tool_calls')],
    ])
    assert events[-1].outcome == 'needs_input'


def test_repeated_redundant_clarification_is_bounded(tmp_path):
    _, provider, events, _ = run(tmp_path, '查询玉林', [
        [ToolCallComplete('q1', 'ask_user', ask('玉林', '榆林')), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('q2', 'ask_user', ask('玉林', '榆林')), StreamEnd(stop_reason='tool_calls')],
    ])
    assert len(provider.requests) == 2 and events[-1].outcome == 'blocked'


def test_question_punctuation_does_not_trigger_a_retry(tmp_path):
    _, provider, events, _ = run(tmp_path, '问号是什么？', [[TextDelta('问号表示疑问，例如“好吗？”'), StreamEnd()]])
    assert len(provider.requests) == 1 and events[-1].outcome == 'answered'


def test_clarification_cannot_be_batched_with_file_writes(tmp_path):
    _, provider, _, _ = run(tmp_path, '需要修改文件', [
        [ToolCallComplete('q', 'ask_user', ask('a', 'b')),
         ToolCallComplete('w', 'write_file', {'path': 'unsafe.txt', 'content': 'no'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('本批操作未执行。'), StreamEnd()],
    ])
    assert not (tmp_path/'unsafe.txt').exists()
    assert all(json.loads(r.content)['code'] == 'clarification_isolation'
               for r in provider.requests[1].messages[-1].tool_results)


def test_mentions_are_not_automatic_consent_or_fuzzy_selection():
    assert Clarification.parse(ask('README.md', 'README.mdx')).redundant_value('不要修改 README.md') == 'README.md'
    assert Clarification.parse(ask('README.md', 'README.mdx')).redundant_value('比较 README.md 和 README.mdx') is None


def test_invalid_clarification_schema_is_rejected():
    with pytest.raises(ValueError):
        Clarification.parse({'question': '？'})
    with pytest.raises(ValueError):
        Clarification.parse(ask('a', 'b') | {'options': [{'label': 'a', 'value': ''}]})
    with pytest.raises(ValueError):
        Clarification.parse(ask('a', 'a'))


def test_user_can_resume_a_suspended_turn_with_balanced_history(tmp_path):
    conv, _, events, agent = run(tmp_path, '查明天天气', [
        [ToolCallComplete('q', 'ask_user', ask('甲地区', '乙地区')), StreamEnd(stop_reason='tool_calls')],
    ])
    assert events[-1].outcome == 'needs_input'
    conv.add_user('甲地区')
    resumed = Provider([[TextDelta('收到，继续处理甲地区。'), StreamEnd()]])
    agent.provider = resumed

    async def collect():
        return [e async for e in agent.run(conv)]
    assert asyncio.run(collect())[-1].outcome == 'answered'
    assert agent.pending_clarification is None
    from codepulse.llm.serialization import build_openai_input
    wire = build_openai_input(resumed.requests[0].messages)
    assert any(item.get('type') == 'function_call_output' and item['call_id'] == 'q' for item in wire)
    assert wire[-1]['content'] == '甲地区'


@pytest.mark.parametrize('policy,code', [({'origin': 'definition'}, 'subagent_clarification'),
                                        ({'denied_tools': ['ask_user']}, 'tool_filtered')])
def test_clarification_respects_agent_boundaries(tmp_path, policy, code):
    _, provider, events, agent = run(tmp_path, '查天气', [
        [ToolCallComplete('q', 'ask_user', ask('甲地区', '乙地区')), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('向主对话报告缺失信息。'), StreamEnd()],
    ], **policy)
    assert 'ask_user' not in {tool['name'] for tool in provider.requests[0].tools}
    feedback = provider.requests[1].messages[-1].tool_results[0]
    assert json.loads(feedback.content)['code'] == code
    assert agent.pending_clarification is None and events[-1].outcome == 'answered'


def test_explicit_permission_deny_still_blocks_clarification(tmp_path):
    settings = tmp_path/'.codepulse'
    settings.mkdir()
    (settings/'permissions.yaml').write_text(json.dumps({
        'rules': [{'rule': 'ask_user', 'effect': 'deny'}],
    }), encoding='utf-8')
    _, provider, _, agent = run(tmp_path, '查天气', [
        [ToolCallComplete('q', 'ask_user', ask('甲地区', '乙地区')), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('追问工具被权限规则拒绝。'), StreamEnd()],
    ])
    assert provider.requests[1].messages[-1].tool_results[0].is_error
    assert agent.pending_clarification is None
