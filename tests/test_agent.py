import asyncio
import base64
import json
import pytest

from codepulse.agent import Agent, ToolPhase
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextComplete, TextDelta, ThinkingComplete, ThinkingDelta, ToolCallComplete, ToolCallDelta, ToolCallStart
from codepulse.tool import new_default_registry


class FakeProvider:
    name = 'test'
    model = 'test'
    # Leave room for the full built-in tool schemas plus an image result.
    # Context-budget behavior has dedicated small-window tests.
    context_window = 64000

    def __init__(self, scripts):
        self.scripts = scripts
        self.requests = []

    async def stream(self, conversation, system='', tools=None):
        index = len(self.requests)
        self.requests.append((conversation.messages(), tools))
        for event in self.scripts[index]:
            if isinstance(event, Exception):
                raise event
            yield event


def execute(tmp_path, scripts, *, tool_loading=None):
    conv = Conversation()
    conv.add_user('task')
    provider = FakeProvider(scripts)
    async def collect():
        async def approve(request):
            return 'allow_once'
        return [event async for event in Agent(provider, new_default_registry(tmp_path), 'system', permission_prompt=approve,
                                               tool_loading=tool_loading).run(conv)]
    events = asyncio.run(collect())
    return conv, provider, events


def test_plain_text_one_request_and_no_duplicate_history(tmp_path):
    conv, provider, events = execute(tmp_path, [[TextDelta('hi'), TextDelta(' there'), StreamEnd()]])
    assert len(provider.requests) == 1
    assert [m.role for m in conv.history] == ['user', 'assistant']
    assert conv.history[-1].content == 'hi there'
    assert events[-1].done


def test_text_complete_is_not_agent_completion_and_does_not_skip_tools(tmp_path):
    conv, provider, events = execute(tmp_path, [
        [TextDelta('先写入文件。'), TextComplete(),
         ToolCallComplete('write', 'write', {'path': 'proof.txt', 'content': 'verified'}),
         StreamEnd(stop_reason='tool_calls')],
        [TextDelta('已完成。'), TextComplete(), StreamEnd()],
    ])
    assert (tmp_path/'proof.txt').read_text(encoding='utf-8') == 'verified'
    assert len(provider.requests) == 2
    assert sum(e.text_done for e in events) == 2
    assert not any(e.done for e in events if e.text_done)
    assert events[-1].done and conv.history[-1].content == '已完成。'


def test_real_tool_round_with_multiple_calls_and_thinking(tmp_path):
    conv, provider, events = execute(tmp_path, [
        [ThinkingComplete('think', 'sig'), TextDelta('I will write'),
         ToolCallStart('a', 'write'), ToolCallComplete('a', 'write', {'path': 'a.txt', 'content': 'actual'}),
         ToolCallComplete('b', 'read', {'path': 'a.txt'}), StreamEnd(stop_reason='tool_calls', input_tokens=10)],
        [TextDelta('The file contains actual'), StreamEnd()],
    ], tool_loading='full')
    assert (tmp_path / 'a.txt').read_text(encoding='utf-8') == 'actual'
    assert len(provider.requests) == 2
    tool_names = [tool['name'] for tool in provider.requests[0][1]]
    assert {'read', 'write', 'verify_task', 'task_executions', 'continue_task'} <= set(tool_names)
    assert len(tool_names) == len(set(tool_names))
    messages = provider.requests[1][0]
    assert messages[1].thinking_blocks[0].signature == 'sig'
    assert [r.tool_use_id for r in messages[2].tool_results] == ['a', 'b']
    assert 'actual' in messages[2].tool_results[1].content
    assert [e.tool.phase for e in events if e.tool and e.tool.phase != ToolPhase.REQUESTED] == [ToolPhase.START, ToolPhase.END, ToolPhase.START, ToolPhase.END]
    assert conv.history[-1].content == 'The file contains actual'


def test_streamed_tool_arguments_reach_ui_before_execution(tmp_path):
    (tmp_path / 'a.txt').write_text('actual', encoding='utf-8')
    conv, provider, events = execute(tmp_path, [
        [ToolCallStart('a', 'read'),
         ToolCallDelta('{"path": "a', 'a'),
         ToolCallDelta('.txt"}', 'a'),
         ToolCallComplete('a', 'read', {'path': 'a.txt'}),
         StreamEnd(stop_reason='tool_calls')],
        [TextDelta('done'), StreamEnd()],
    ])
    previews = [event.tool.arguments.get('path') or '' for event in events
                if event.tool and event.tool.phase == ToolPhase.REQUESTED]
    # 分片解析：先占位，随后路径随参数到达即时补上，而不是等整轮结束。
    assert previews == ['', 'a', 'a.txt']
    assert provider.requests[1][0][2].tool_results[0].content
    assert conv.history[-1].content == 'done'


def test_thinking_deltas_surface_for_display_and_block_is_saved(tmp_path):
    conv, provider, events = execute(tmp_path, [[
        ThinkingDelta('先看结构'), ThinkingDelta('，再动手'),
        ThinkingComplete('先看结构，再动手', 'sig'),
        TextDelta('done'), StreamEnd(),
    ]])
    # 展示路径：思考增量逐段转成 Event.thinking，界面据此渲染"思考过程"。
    assert ''.join(e.thinking for e in events) == '先看结构，再动手'
    assert not any(e.text == '先看结构' for e in events)   # 不混进正文
    # 持久化路径：完整带签名的思考块仍随回复入库，供下一轮原样回传。
    assert conv.history[-1].thinking_blocks[0].signature == 'sig'


def test_image_tool_round_passes_image_to_next_request(tmp_path):
    image = base64.b64decode(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9WlGAAAAAElFTkSuQmCC'
    )
    (tmp_path / 'screen.png').write_bytes(image)
    conv, provider, _ = execute(tmp_path, [
        [ToolCallComplete('image-1', 'read_image', {'path': 'screen.png'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('A tiny image'), StreamEnd()],
    ])
    block = provider.requests[1][0][2].tool_results[0]
    assert base64.b64decode(block.image.data) == image
    assert conv.history[-1].content == 'A tiny image'


def test_tool_failure_is_returned_then_final_answer(tmp_path):
    conv, provider, events = execute(tmp_path, [
        [ToolCallComplete('a', 'read', {'path': 'missing'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('File not found'), StreamEnd()],
    ])
    result = provider.requests[1][0][2].tool_results[0]
    assert result.is_error and json.loads(result.content)['is_error']
    assert events[-1].done and conv.history[-1].content == 'File not found'


@pytest.mark.parametrize('name,code,status', [
    ('run', 'nonzero_exit', 'uncertain'),
    ('read', 'file_not_found', 'failed'),
    ('browser', 'automation_error', 'uncertain'),
    ('browser', 'automation_precondition', 'failed'),
])
def test_tool_status_metadata_matches_recovery_without_changing_model_error(tmp_path, monkeypatch, name, code, status):
    from codepulse.tool import Result
    args = {'command': 'check'} if name == 'run' else {'path': 'missing'} if name == 'read' else {'action': 'close'}
    registry = new_default_registry(tmp_path)
    async def failed(*_args, **_kwargs):
        return Result('diagnostic output', True, code)
    monkeypatch.setattr(registry, 'execute', failed)
    provider = FakeProvider([
        [ToolCallComplete('call', name, args), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('已检查结果'), StreamEnd()],
    ])
    conv = Conversation()
    conv.add_user('check')
    async def collect():
        async def approve(_):
            return 'allow_once'
        agent = Agent(provider, registry, 'system', permission_prompt=approve)
        return [event async for event in agent.run(conv)]
    events = asyncio.run(collect())
    ended = next(event.tool for event in events if event.tool and event.tool.phase == ToolPhase.END)
    block = conv.history[2].tool_results[0]
    assert ended.execution_status == block.execution_status == status
    assert ended.result.is_error and block.is_error
    assert json.loads(block.content) == {'is_error': True, 'code': code, 'content': 'diagnostic output'}


def test_invalid_json_not_executed_and_returned(tmp_path):
    conv, provider, events = execute(tmp_path, [
        [ToolCallComplete('a', 'write', {'path': 'bad', 'content': 'bad'}, error='JSON broken'), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('Arguments failed'), StreamEnd()],
    ])
    assert not (tmp_path / 'bad').exists()
    assert 'JSON broken' in provider.requests[1][0][2].tool_results[0].content
    assert events[-1].done


def test_multiple_tool_rounds_continue_until_model_finishes(tmp_path):
    conv, provider, events = execute(tmp_path, [
        [ToolCallComplete('a', 'write', {'path': 'first', 'content': 'ok'}), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('b', 'write', {'path': 'second', 'content': 'bad'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('finished'), StreamEnd()],
    ])
    assert len(provider.requests) == 3
    assert (tmp_path / 'first').exists() and (tmp_path / 'second').exists()
    assert conv.history[-1].content == 'finished'
    assert all(not e.err for e in events)


def test_failed_stream_cannot_execute_buffered_call(tmp_path):
    conv, provider, events = execute(tmp_path, [[
        ToolCallComplete('a', 'write', {'path': 'bad', 'content': 'bad'}), RuntimeError('stream failed'),
    ]])
    assert not (tmp_path / 'bad').exists()
    assert events[-1].err and conv.history[-1].role == 'assistant'
    assert conv.history[-2].tool_results[0].is_error


def test_failed_stream_persists_generated_text_separately_from_failure(tmp_path):
    from codepulse.llm.errors import LLMError
    from codepulse.sessions import load_session, save_session
    error = 'Error code: 403 - Free quota exhausted. AllocationQuota.FreeTierOnly'
    conv, provider, events = execute(tmp_path, [[
        TextDelta('已经生成的内容。\n\n```python\n'), TextDelta('print(42)\n'), LLMError(error),
    ]])
    assert events[-1].err and len(provider.requests) == 1
    assert conv.history[-1].content == '已经生成的内容。\n\n```python\nprint(42)\n'
    assert conv.history[-1].turn_status == 'failed'
    assert conv.history[-1].turn_error == error
    save_session(str(tmp_path), 'failed-partial', conv)
    _, restored = load_session(str(tmp_path), 'failed-partial')
    assert restored.history[-1].content == conv.history[-1].content
    assert restored.history[-1].turn_error == error


def test_failed_followup_preserves_completed_tools_and_partial_answer(tmp_path):
    from codepulse.llm.errors import LLMError
    conv, provider, events = execute(tmp_path, [
        [TextDelta('先创建文件。'),
         ToolCallComplete('saved-write', 'write', {'path': 'preserved.txt', 'content': 'actual artifact'}),
         StreamEnd(stop_reason='tool_calls')],
        [TextDelta('文件已经创建，下一步启动服务。'), LLMError('Free quota exhausted')],
    ])
    assert (tmp_path/'preserved.txt').read_text(encoding='utf-8') == 'actual artifact'
    assert len(provider.requests) == 2 and events[-1].err
    assert conv.history[1].content == '先创建文件。'
    assert conv.history[2].tool_results[0].tool_use_id == 'saved-write'
    assert not conv.history[2].tool_results[0].is_error
    assert conv.history[-1].content == '文件已经创建，下一步启动服务。'
    assert conv.history[-1].turn_status == 'failed'


def test_failed_followup_without_new_text_keeps_earlier_generated_content(tmp_path):
    from codepulse.llm.errors import LLMError
    conv, _, events = execute(tmp_path, [
        [TextDelta('已经检查了目录。'), ToolCallComplete('listing', 'find', {'pattern': '*'}),
         StreamEnd(stop_reason='tool_calls')],
        [LLMError('Free quota exhausted')],
    ])
    assert events[-1].err
    assert conv.history[1].content == '已经检查了目录。'
    assert conv.history[-1].turn_status == 'failed'
    assert conv.history[-1].turn_error == 'Free quota exhausted'


def test_duplicate_call_id_rejected_before_effects(tmp_path):
    # Keep both protocol pairs but suppress the duplicate side effect.
    call = ToolCallComplete('a', 'write', {'path': 'bad', 'content': 'bad'})
    conv, provider, events = execute(tmp_path, [
        [call, call, StreamEnd(stop_reason='tool_calls')],
        [TextDelta('已写一次。'), StreamEnd(stop_reason='end_turn')],
    ])
    assert (tmp_path / 'bad').read_text(encoding='utf-8') == 'bad'
    assert not [ev for ev in events if ev.err]
    assistant = next(m for m in conv.history if m.role == 'assistant' and m.tool_uses)
    ids = [u.tool_use_id for u in assistant.tool_uses]
    assert ids == ['a', 'a__d2']
    assert [r.is_error for m in conv.history for r in m.tool_results] == [False, True]


def test_empty_followup_gets_visible_placeholder(tmp_path):
    conv, provider, events = execute(tmp_path, [
        [ToolCallComplete('a', 'find', {'pattern': '*'}), StreamEnd(stop_reason='tool_calls')],
        [StreamEnd()], [StreamEnd()], [StreamEnd()],
    ])
    assert conv.history[-1].content and events[-1].done
    assert len(provider.requests) == 4
    assert events[-1].outcome == 'failed' and events[-1].stop_reason == 'empty_reply'
