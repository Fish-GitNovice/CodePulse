"""历史里已落盘的 write 正文只留占位符：长链任务的增长主要来自它。"""
import json

from codepulse.compact import new_session_runtime
from codepulse.compact.layer1 import WRITE_ELIDE_MIN_CHARS, offload_and_snip
from codepulse.llm import Message, ToolResultBlock, ToolUseBlock
from codepulse.llm.serialization import build_chat_completion_messages


def _write_round(tool_id: str, path: str, content: str, *, error: bool = False) -> list[Message]:
    raw = json.dumps({'path': path, 'content': content}, ensure_ascii=False)
    return [Message('assistant', '', tool_uses=[ToolUseBlock(tool_id, 'write', {'path': path, 'content': content}, raw)]),
            Message('user', '', tool_results=[ToolResultBlock(tool_id, f'已写入 {path}', error)])]


def _body() -> str:
    return 'x' * (WRITE_ELIDE_MIN_CHARS + 200)


def test_only_older_large_successful_writes_are_elided(tmp_path):
    runtime = new_session_runtime(tmp_path)
    messages = []
    for index in range(4):
        messages.extend(_write_round(f'w{index}', f'file{index}.py', _body()))

    projected, _ = offload_and_snip(messages, runtime)

    writes = [message.tool_uses[0] for message in projected if message.tool_uses]
    assert '已写入' in writes[0].input['content'] and 'file0.py' in writes[0].input['content']
    assert '已写入' in writes[1].input['content']
    # 最近两次保持原样：模型还要拿它做增量修改
    assert writes[2].input['content'] == _body() and writes[3].input['content'] == _body()
    # raw_arguments 优先于 input 被序列化，必须一并清空
    assert writes[0].raw_arguments is None


def test_projection_never_touches_the_stored_history(tmp_path):
    runtime = new_session_runtime(tmp_path)
    messages = []
    for index in range(3):
        messages.extend(_write_round(f'w{index}', f'file{index}.py', _body()))

    offload_and_snip(messages, runtime)

    assert messages[0].tool_uses[0].input['content'] == _body()
    assert messages[0].tool_uses[0].raw_arguments is not None


def test_failed_or_small_writes_keep_their_payload(tmp_path):
    runtime = new_session_runtime(tmp_path)
    messages = []
    messages.extend(_write_round('bad', 'broken.py', _body(), error=True))
    messages.extend(_write_round('small', 'tiny.py', 'x' * 50))
    messages.extend(_write_round('ok1', 'a.py', _body()))
    messages.extend(_write_round('ok2', 'b.py', _body()))
    messages.extend(_write_round('ok3', 'c.py', _body()))

    projected, _ = offload_and_snip(messages, runtime)
    writes = [message.tool_uses[0] for message in projected if message.tool_uses]

    assert writes[0].input['content'] == _body()   # 失败：正文可能还要用来排查
    assert writes[1].input['content'] == 'x' * 50  # 太小，省不了什么
    assert '已写入' in writes[2].input['content']


def test_elision_actually_shrinks_the_serialized_request(tmp_path):
    runtime = new_session_runtime(tmp_path)
    messages = []
    for index in range(4):
        messages.extend(_write_round(f'w{index}', f'file{index}.py', _body()))

    projected, _ = offload_and_snip(messages, runtime)
    before = len(json.dumps(build_chat_completion_messages(messages), ensure_ascii=False))
    after = len(json.dumps(build_chat_completion_messages(projected), ensure_ascii=False))

    assert after < before - 2 * WRITE_ELIDE_MIN_CHARS


def test_responses_protocol_items_are_elided_too(tmp_path):
    runtime = new_session_runtime(tmp_path)
    messages = []
    for index in range(3):
        path = f'file{index}.py'
        raw = json.dumps({'path': path, 'content': _body()}, ensure_ascii=False)
        message = Message('assistant', '', tool_uses=[ToolUseBlock(f'w{index}', 'write', {'path': path, 'content': _body()}, raw)],
                          response_items=[{'type': 'function_call', 'name': 'write',
                                           'call_id': f'w{index}', 'arguments': raw}])
        messages.extend([message, Message('user', '', tool_results=[ToolResultBlock(f'w{index}', 'ok', False)])])

    projected, _ = offload_and_snip(messages, runtime)
    arguments = projected[0].response_items[0]['arguments']

    assert '已写入' in json.loads(arguments)['content']
    assert _body() not in arguments
