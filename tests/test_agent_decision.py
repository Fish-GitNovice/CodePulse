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
    data = dict(question='需要确认哪个对象？', missing_information='对象名称', reason='无法确定具体对象',
                options=[{'label': value, 'value': value} for value in values])
    data.update(updates)
    return data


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
    assert conv.history[-1].content == ''
    assert '1. 甲地区' not in ''.join(event.text for event in events)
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


# 模型没走 ask_user，直接在正文里把候选摆给用户（2026-11-18 用户截图的原话）。
# 这一轮必须停在等待态：记成 answered 的话界面收尾成「已完成」，用户还没答，
# 对话就已经结束了。
PROSE_CHOICE = ('先确认你想要的方向，再动手：\n\n'
                'v7 的声音具体哪里不对？\n\n'
                '1. 台词内容不对：说的不是那三句（推荐先确认）\n'
                '2. 内容和语速基本对，但声音太小/含糊听不清\n'
                '3. 声音听着不像画里的人，像外面配的旁白')


def test_prose_choice_question_suspends_the_turn(tmp_path):
    conv, provider, events, agent = run(tmp_path, 'v7 的声音不太对，帮我调一版', [
        [TextDelta(PROSE_CHOICE), StreamEnd()],
    ])
    assert len(provider.requests) == 1
    assert events[-1].outcome == 'needs_input' and events[-1].stop_reason == 'needs_input'
    assert conv.history[-1].turn_status == 'needs_input'
    # 正文照原样存：不再把渲染出来的选项追加成第二条回答。
    assert conv.history[-1].content == PROSE_CHOICE
    assert [option['label'] for option in agent.pending_clarification.options][0].startswith('台词内容不对')
    assert agent.pending_clarification.reason == '先确认你想要的方向，再动手'


def test_closing_question_without_options_still_finishes(tmp_path):
    conv, _, events, agent = run(tmp_path, '改完了吗', [
        [TextDelta('改完了，两遍都通过。要我顺手再跑一次全量测试吗？'), StreamEnd()],
    ])
    assert events[-1].outcome == 'answered' and conv.history[-1].turn_status == 'answered'
    assert agent.pending_clarification is None


def test_clarification_cannot_be_batched_with_file_writes(tmp_path):
    _, provider, _, _ = run(tmp_path, '需要修改文件', [
        [ToolCallComplete('q', 'ask_user', ask('a', 'b')),
         ToolCallComplete('w', 'write', {'path': 'unsafe.txt', 'content': 'no'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('本批操作未执行。'), StreamEnd()],
    ])
    assert not (tmp_path/'unsafe.txt').exists()
    assert all(json.loads(r.content)['code'] == 'clarification_isolation'
               for r in provider.requests[1].messages[-1].tool_results)


def test_mentions_are_not_automatic_consent_or_fuzzy_selection():
    assert Clarification.parse(ask('README.md', 'README.mdx')).redundant_value('不要修改 README.md') == 'README.md'
    assert Clarification.parse(ask('README.md', 'README.mdx')).redundant_value('比较 README.md 和 README.mdx') is None


def elsewhere_run(tmp_path, conv, scripts):
    """接着同一个会话再跑一轮（追问是分轮次的，链式检查要跨轮才看得见）。"""
    provider = Provider(scripts)
    agent = Agent(provider, new_default_registry(tmp_path), cwd=str(tmp_path),
                  permission_engine=PermissionEngine(tmp_path, user_dir=tmp_path/'user'))

    async def collect():
        return [event async for event in agent.run(conv)]
    return provider, asyncio.run(collect())


def test_the_same_question_is_not_asked_twice_in_one_task(tmp_path):
    """同一件事问过一次就够了：再问一遍会被打回，让模型按已有答案继续。"""
    question = ask('玉林', '榆林')
    conv, _, events, _ = run(tmp_path, '查天气', [
        [ToolCallComplete('q1', 'ask_user', question), StreamEnd(stop_reason='tool_calls')],
    ])
    assert events[-1].outcome == 'needs_input'
    conv.add_user('按你推荐的来')
    provider, events = elsewhere_run(tmp_path, conv, [
        [ToolCallComplete('q2', 'ask_user', question), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('按上次的选择继续。'), StreamEnd()],
    ])
    result = json.loads(provider.requests[1].messages[-1].tool_results[0].content)
    assert result['code'] == 'repeated_clarification'
    assert json.loads(result['content'])['status'] == 'already_asked'
    assert events[-1].outcome == 'answered' and conv.history[-1].turn_status == 'answered'


def test_a_chain_of_questions_is_capped_so_the_model_decides(tmp_path):
    """连续问两次已经到顶；第三次必须自己选默认值继续，不能继续打断用户。"""
    conv, _, events, _ = run(tmp_path, '生成视频', [
        [ToolCallComplete('q1', 'ask_user', ask('甲', '乙', question='用哪个模型？')), StreamEnd(stop_reason='tool_calls')],
    ])
    assert events[-1].outcome == 'needs_input'
    conv.add_user('按你推荐的来')
    _, events = elsewhere_run(tmp_path, conv, [
        [ToolCallComplete('q2', 'ask_user', ask('丙', '丁', question='用哪个分辨率？')), StreamEnd(stop_reason='tool_calls')],
    ])
    assert events[-1].outcome == 'needs_input'
    conv.add_user('都听你的')
    provider, events = elsewhere_run(tmp_path, conv, [
        [ToolCallComplete('q3', 'ask_user', ask('戊', '己', question='用哪个帧率？')), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('按 30fps 继续。'), StreamEnd()],
    ])
    result = json.loads(provider.requests[1].messages[-1].tool_results[0].content)
    assert result['code'] == 'clarification_budget'
    assert json.loads(result['content'])['status'] == 'clarification_budget'
    assert events[-1].outcome == 'answered'


def test_stubborn_questioning_after_the_budget_is_stopped(tmp_path):
    """追问预算打回之后还在追问：连着两轮就收尾，不能让模型把轮次全烧在问上。"""
    conv, _, events, _ = run(tmp_path, '生成视频', [
        [ToolCallComplete('q1', 'ask_user', ask('甲', '乙', question='用哪个模型？')), StreamEnd(stop_reason='tool_calls')],
    ])
    assert events[-1].outcome == 'needs_input'
    conv.add_user('听你的')
    _, events = elsewhere_run(tmp_path, conv, [
        [ToolCallComplete('q2', 'ask_user', ask('丙', '丁', question='用哪个分辨率？')), StreamEnd(stop_reason='tool_calls')],
    ])
    assert events[-1].outcome == 'needs_input'
    conv.add_user('都听你的')
    provider, events = elsewhere_run(tmp_path, conv, [
        [ToolCallComplete('q3', 'ask_user', ask('戊', '己', question='用哪个帧率？')), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('q4', 'ask_user', ask('庚', '辛', question='用哪个编码？')), StreamEnd(stop_reason='tool_calls')],
    ])
    assert len(provider.requests) == 2
    assert events[-1].outcome == 'blocked'
    assert '追问次数已到上限' in conv.history[-1].content


def test_rejection_counter_resets_when_the_model_does_real_work(tmp_path):
    """问一次被打回、干一段活、再被打回一次不算死循环；只有连着打转才收尾。"""
    conv, provider, events, _ = run(tmp_path, '查询玉林', [
        [ToolCallComplete('q1', 'ask_user', ask('玉林', '榆林')), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('r', 'read', {'path': 'notes.txt'}), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('q2', 'ask_user', ask('玉林', '榆林')), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('按原文的玉林继续。'), StreamEnd()],
    ])
    assert events[-1].outcome == 'answered'


def test_the_resume_reminder_reports_the_question_budget(tmp_path):
    """回答提问继续任务时，模型要在请求里看到追问预算：能定的都自己定。"""
    conv, _, events, _ = run(tmp_path, '生成视频', [
        [ToolCallComplete('q1', 'ask_user', ask('甲', '乙', question='用哪个模型？')), StreamEnd(stop_reason='tool_calls')],
    ])
    assert events[-1].outcome == 'needs_input'
    conv.add_user('听你的')
    provider, events = elsewhere_run(tmp_path, conv, [
        [TextDelta('按默认 30fps 继续。'), StreamEnd()],
    ])
    assert '已向用户追问 1 次' in provider.requests[0].reminder
    assert '再追问最多还有 1 次' in provider.requests[0].reminder
    assert events[-1].outcome == 'answered'


def test_the_budget_reminder_closes_the_question_channel(tmp_path):
    """追问到上限后用户再开口，reminder 明确说再问只会被打回，只能按默认继续。"""
    conv, _, events, _ = run(tmp_path, '生成视频', [
        [ToolCallComplete('q1', 'ask_user', ask('甲', '乙', question='用哪个模型？')), StreamEnd(stop_reason='tool_calls')],
    ])
    assert events[-1].outcome == 'needs_input'
    conv.add_user('甲')
    _, events = elsewhere_run(tmp_path, conv, [
        [ToolCallComplete('q2', 'ask_user', ask('丙', '丁', question='用哪个分辨率？')), StreamEnd(stop_reason='tool_calls')],
    ])
    assert events[-1].outcome == 'needs_input'
    conv.add_user('丙')
    provider, events = elsewhere_run(tmp_path, conv, [
        [TextDelta('按 30fps 继续。'), StreamEnd()],
    ])
    assert '达到上限' in provider.requests[0].reminder
    assert '只会被打回' in provider.requests[0].reminder
    assert events[-1].outcome == 'answered'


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


def test_batched_questions_parse_render_and_trigger_needs_input(tmp_path):
    batch = {
        'questions': [
            {'question': '用哪套接口？', 'missing_information': '接口', 'reason': '决定协议',
             'options': [{'label': 'REST', 'value': 'rest'}, {'label': 'GraphQL', 'value': 'gql'}]},
            {'question': '部署到哪里？', 'missing_information': '目标环境', 'reason': '决定打包配置',
             'options': [{'label': 'Docker', 'value': 'docker'}, {'label': '本地运行', 'value': 'local'}]},
        ],
    }
    parsed = Clarification.parse(batch)
    assert len(parsed.items) == 2
    assert '问题 1/2' in parsed.render() and '问题 2/2' in parsed.render()
    with pytest.raises(ValueError):
        Clarification.parse({'questions': [batch['questions'][0], batch['questions'][0]]})

    _, _, events, agent = run(tmp_path, '初始化服务', [
        [ToolCallComplete('q-batch', 'ask_user', batch), StreamEnd(stop_reason='tool_calls')],
    ])
    assert events[-1].outcome == 'needs_input'
    assert len(agent.pending_clarification.items) == 2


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


def test_batched_ask_user_counts_as_one_round_and_destructive_confirm_exempts_budget(tmp_path):
    """一次多题追问只算 1 轮；达到追问上限后，删除等高危不可逆二次确认仍允许弹 ask_user。"""
    batch = {
        'questions': [
            {'question': '要清理哪个工作区？', 'missing_information': '工作区', 'reason': '确定目录',
             'options': [{'label': '默认工作区', 'value': 'default'}, {'label': '当前项目', 'value': 'project'}]},
            {'question': '是否保留当前会话？', 'missing_information': '保留范围', 'reason': '避免误删当前对话',
             'options': [{'label': '保留当前会话（推荐）', 'value': 'keep'}, {'label': '全部删除', 'value': 'all'}]},
        ],
    }
    conv, _, events, _ = run(tmp_path, '帮我把测试会话都删了', [
        [ToolCallComplete('q-batch', 'ask_user', batch), StreamEnd(stop_reason='tool_calls')],
    ])
    assert events[-1].outcome == 'needs_input'
    conv.add_user('默认工作区；保留当前会话')

    # 第一轮是 2 题 batch，仅计 1 轮，因此第二轮普通追问仍允许，不会误触预算上限。
    provider2, events2 = elsewhere_run(tmp_path, conv, [
        [ToolCallComplete('q2', 'ask_user', ask('是', '否', question='顺便清理合成测试目录吗？')),
         StreamEnd(stop_reason='tool_calls')],
    ])
    assert '已向用户追问 1 次' in provider2.requests[0].reminder
    assert events2[-1].outcome == 'needs_input'
    conv.add_user('不清理')

    # 已用完 2 轮普通追问预算后，高危不可逆删除确认仍豁免预算上限并进入 needs_input。
    destructive_confirm = {
        'question': '确认删除这 11 条会话的方式？',
        'missing_information': '删除方式确认',
        'reason': '删除会话属于不可逆操作，需二次确认。',
        'options': [
            {'label': '移入回收站（推荐，可恢复）', 'value': 'trash'},
            {'label': '直接永久删除', 'value': 'permanent'},
        ],
    }
    _, events3 = elsewhere_run(tmp_path, conv, [
        [ToolCallComplete('q3', 'ask_user', destructive_confirm), StreamEnd(stop_reason='tool_calls')],
    ])
    assert events3[-1].outcome == 'needs_input'
