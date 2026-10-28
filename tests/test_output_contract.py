import asyncio
from copy import deepcopy

import pytest

from codepulse.agent import Agent
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextComplete, TextDelta, ToolCallComplete
from codepulse.llm.output import OutputContract, OutputFormatError, infer_output_contract
from codepulse.llm.serialization import build_openai_input
from codepulse.tool import Registry
from codepulse.tool.files import WriteFile


@pytest.mark.parametrize('text', [
    '只输出JSON，键name和count。', '现在只输出约定的JSON。',
    '不要解释，只返回 JSON，不加代码围栏。', '输出JSON：count表示数量。',
    'Return only JSON.', 'Only output JSON', 'JSON only, please.',
])
def test_direct_json_instructions_opt_in(text):
    assert infer_output_contract(text) is not None


@pytest.mark.parametrize('text', [
    '请解释JSON的用途。', '请给出JSON示例。', '只输出一个JSON代码块。',
    '不要只输出JSON，请解释原因。', '不必只输出JSON。',
    '翻译“只输出JSON”这句话。', "分析 '只输出JSON' 的意思。",
    '> 只输出JSON\n请评价这条指令。', '```text\n只输出JSON\n```\n解释这段文字。',
    '请写一个Python函数。', '如果不确定，只输出JSON。',
])
def test_data_examples_and_normal_chat_do_not_opt_in(text):
    assert infer_output_contract(text) is None


@pytest.mark.parametrize('text', [
    '说明：{"ok":true}', '{"a":1}{"b":2}', '{"a":1,"a":2}',
    '{"value":NaN}', '{"value":Infinity}', '{"value":1e999}',
    '```python\nprint(1)\n```', '{"unclosed":', '',
])
def test_invalid_or_ambiguous_results_are_never_repaired_by_guessing(text):
    with pytest.raises(OutputFormatError):
        OutputContract().validate(text)


def test_fence_removal_keeps_values_and_numeric_spelling():
    original = '{"amount":1.2300,"literal":"```json","missing":null}'
    assert OutputContract().validate('```json\n' + original + '\n```') == original


def test_explicit_schema_rejects_wrong_type_and_unknown_keys():
    schema = {'type': 'object', 'properties': {'count': {'type': 'integer'}},
              'required': ['count'], 'additionalProperties': False}
    contract = OutputContract(schema)
    assert contract.validate('{"count":2}') == '{"count":2}'
    for answer in ['{"count":"2"}', '{"count":2,"guess":true}', '{}']:
        with pytest.raises(OutputFormatError):
            contract.validate(answer)
    schema['required'].clear()
    with pytest.raises(OutputFormatError):
        contract.validate('{}')
    with pytest.raises(ValueError, match='本地引用'):
        OutputContract({'$ref': 'https://example.invalid/private-schema'})


class ScriptProvider:
    name = model = 'offline'
    context_window = 200000

    def __init__(self, scripts):
        self.scripts = scripts
        self.requests = []

    async def stream(self, request):
        self.requests.append(deepcopy(request))
        for event in self.scripts[len(self.requests) - 1]:
            yield event


def run(tmp_path, scripts, *, prompt='只输出JSON。', contract=None, write=False, **agent_options):
    provider = ScriptProvider(scripts)
    registry = Registry(tmp_path)
    if write:
        registry.register(WriteFile(tmp_path, sandbox=registry.sandbox))

    async def approve(_request):
        return 'allow_once'

    conversation = Conversation()
    conversation.add_user(prompt)
    agent = Agent(provider, registry, 'custom rules', output_contract=contract,
                  cwd=str(tmp_path), permission_prompt=approve, **agent_options)

    async def collect():
        return [event async for event in agent.run(conversation)]
    events = asyncio.run(collect())
    return provider, conversation, events


def test_validated_stream_matches_persisted_text_and_responses_items(tmp_path):
    end = StreamEnd(response_items=[{'type': 'reasoning', 'id': 'r1'},
        {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': '```json\n{"ok":true}\n```'}]}])
    provider, conv, events = run(tmp_path, [[TextDelta('```json\n'), TextDelta('{"ok":true}\n```'), TextComplete(), end]])
    assert events[-1].done and events[-1].outcome == 'answered'
    assert ''.join(event.text for event in events) == '{"ok":true}'
    assert conv.history[-1].content == '{"ok":true}'
    replay = build_openai_input(conv.messages())
    assert replay[-1]['content'][0]['text'] == '{"ok":true}'
    assert {'type': 'reasoning', 'id': 'r1'} in replay
    assert len(provider.requests) == 1


@pytest.mark.parametrize('answer', ['{"ok":true}', '```json\n{"ok":true}\n```'])
def test_iteration_limit_keeps_valid_json_identical_to_history(tmp_path, answer):
    import json

    provider, conv, events = run(tmp_path, [
        [ToolCallComplete('w1', 'write', {'path': 'result.json', 'content': '{}'}), StreamEnd('tool_calls')],
        [TextDelta(answer), TextComplete(), StreamEnd()],
    ], write=True, max_iterations=1)
    terminal = events[-1]
    assert terminal.done and terminal.outcome == 'blocked'
    assert terminal.stop_reason == 'max_iterations'
    assert terminal.notice_kind == 'execution_limit' and '1 轮' in terminal.notice
    assert not terminal.text and not terminal.err
    body = ''.join(event.text for event in events)
    assert json.loads(body) == {'ok': True}
    assert body == conv.history[-1].content == '{"ok":true}'
    assert conv.history[-1].turn_status == 'blocked'
    assert provider.requests[-1].tools == []
    assert build_openai_input(conv.messages())[-1]['content'] == body


def test_iteration_limit_rejects_unoffered_tools_without_hidden_json(tmp_path):
    _, conv, events = run(tmp_path, [
        [ToolCallComplete('w1', 'write', {'path': 'result.json', 'content': '{}'}), StreamEnd('tool_calls')],
        [TextDelta('{"hidden":true}'),
         ToolCallComplete('w2', 'write', {'path': 'unexpected.txt', 'content': 'bad'}), StreamEnd('tool_calls')],
    ], write=True, max_iterations=1)
    assert isinstance(events[-1].err, OutputFormatError)
    assert not (tmp_path / 'unexpected.txt').exists()
    assert not any(event.text for event in events)
    assert not any('hidden' in message.content for message in conv.history)
    assert sum(len(message.tool_uses) for message in conv.history) == 1


def test_iteration_limit_format_retry_still_keeps_json_clean(tmp_path):
    provider, conv, events = run(tmp_path, [
        [ToolCallComplete('w1', 'write', {'path': 'result.json', 'content': '{}'}), StreamEnd('tool_calls')],
        [TextDelta('invalid'), StreamEnd()],
        [TextDelta('{"ok":false}'), StreamEnd()],
    ], write=True, max_iterations=1)
    assert len(provider.requests) == 3
    assert events[-1].outcome == 'blocked' and events[-1].notice
    assert ''.join(event.text for event in events) == conv.history[-1].content == '{"ok":false}'
    assert sum(len(message.tool_uses) for message in conv.history) == 1


def test_format_retry_cannot_repeat_completed_mutations(tmp_path):
    provider, conv, events = run(tmp_path, [
        [ToolCallComplete('w1', 'write', {'path': 'result.json', 'content': '{"ok":true}'}), StreamEnd('tool_calls')],
        [TextDelta('not JSON'), StreamEnd()],
        [TextDelta('{"ok":true}'), StreamEnd()],
    ], write=True)
    assert events[-1].done and events[-1].outcome == 'answered'
    assert (tmp_path / 'result.json').read_text() == '{"ok":true}'
    assert sum(len(message.tool_uses) for message in conv.messages()) == 1
    receipt = next(result for message in conv.messages() for result in message.tool_results)
    assert '程序已读回核验：落盘全文与提交内容一致' in receipt.content
    assert '这不代表内容正确性、排版或功能测试已通过' in receipt.content
    assert provider.requests[-1].tools == []
    assert ''.join(event.text for event in events) == '{"ok":true}'
    assert any(event.notice_kind == 'output_format' for event in events)


def test_second_invalid_answer_fails_instead_of_claiming_success(tmp_path):
    provider, conv, events = run(tmp_path, [[TextDelta('bad'), StreamEnd()], [TextDelta('still bad'), StreamEnd()]])
    assert len(provider.requests) == 2
    assert isinstance(events[-1].err, OutputFormatError)
    assert not any(event.done and event.outcome == 'answered' for event in events)
    assert 'still bad' not in [message.content for message in conv.history]


def test_tool_call_in_format_retry_is_rejected_without_execution(tmp_path):
    _, _, events = run(tmp_path, [
        [TextDelta('bad'), StreamEnd()],
        [ToolCallComplete('w1', 'write', {'path': 'bad.txt', 'content': 'forbidden'}), StreamEnd('tool_calls')],
    ], write=True)
    assert isinstance(events[-1].err, OutputFormatError)
    assert not (tmp_path / 'bad.txt').exists()


def test_schema_failure_gets_only_one_retry(tmp_path):
    contract = OutputContract({'type': 'object', 'required': ['amount']})
    provider, _, events = run(tmp_path, [[TextDelta('{}'), StreamEnd()], [TextDelta('{"amount":7}'), StreamEnd()]], contract=contract)
    assert len(provider.requests) == 2
    assert ''.join(event.text for event in events) == '{"amount":7}'


def test_normal_code_reply_keeps_its_streaming_and_fence(tmp_path):
    code = '```python\nprint(1)\n```'
    _, conv, events = run(tmp_path, [[TextDelta('```python\n'), TextDelta('print(1)\n```'), StreamEnd()]], prompt='请写Python代码。')
    assert [event.text for event in events if event.text] == ['```python\n', 'print(1)\n```']
    assert conv.history[-1].content == code
