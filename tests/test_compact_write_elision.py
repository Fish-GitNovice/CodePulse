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


def test_older_tool_result_images_are_pruned_while_user_attachments_remain(tmp_path):
    from codepulse.compact.layer1 import TOOL_IMAGE_KEEP_RECENT
    from codepulse.llm import ImageBlock

    runtime = new_session_runtime(tmp_path)
    user_ref = ImageBlock('image/png', 'USER_REF_B64', 'orig.png')
    messages = [Message('user', '第一轮对照原图修改', images=[user_ref])]
    # Earlier turn produces several screenshots.
    for i in range(TOOL_IMAGE_KEEP_RECENT + 2):
        shot = ImageBlock('image/png', f'SHOT_{i}_' + 'A' * 500, f'shot-{i}.png')
        messages.append(Message('assistant', '', tool_uses=[ToolUseBlock(f'img-{i}', 'read_image', {'path': f'shots/s{i}.png'})]))
        messages.append(Message('user', '', tool_results=[ToolResultBlock(f'img-{i}', f'已读取 shot-{i}.png', False, image=shot)]))
    # New active user turn reads 3 fresh screenshots (desktop + mobile + state) — all must stay intact.
    messages.append(Message('user', '继续检查新截图'))
    for j in range(3):
        fresh = ImageBlock('image/png', f'FRESH_{j}_' + 'B' * 500, f'fresh-{j}.png')
        messages.append(Message('assistant', '', tool_uses=[ToolUseBlock(f'new-{j}', 'read_image', {'path': f'shots/new{j}.png'})]))
        messages.append(Message('user', '', tool_results=[ToolResultBlock(f'new-{j}', f'已读取 fresh-{j}.png', False, image=fresh)]))

    projected, _ = offload_and_snip(messages, runtime)

    # User attachment stays intact; stored history is never mutated.
    assert projected[0].images == [user_ref]
    assert messages[2].tool_results[0].image is not None

    tool_blocks = [m.tool_results[0] for m in projected if m.tool_results]
    # Earlier-turn older screenshots are pruned while the single most recent prior screenshot
    # stays available for adjacent-turn before/after comparison.
    for idx in range(TOOL_IMAGE_KEEP_RECENT + 1):
        assert tool_blocks[idx].image is None and f'shots/s{idx}.png' in tool_blocks[idx].content
    assert tool_blocks[TOOL_IMAGE_KEEP_RECENT + 1].image is not None
    # All 3 screenshots from the active current turn remain visible.
    assert all(block.image is not None for block in tool_blocks[-3:])


def test_older_large_successful_edits_are_elided(tmp_path):
    from codepulse.compact.layer1 import EDIT_ELIDE_KEEP_RECENT, EDIT_ELIDE_MIN_CHARS

    runtime = new_session_runtime(tmp_path)
    chunk = 'z' * (EDIT_ELIDE_MIN_CHARS // 2 + 200)
    messages = []
    for i in range(EDIT_ELIDE_KEEP_RECENT + 2):
        inp = {'path': f'mod{i}.js', 'old_string': chunk, 'new_string': chunk + '!'}
        raw = json.dumps(inp, ensure_ascii=False)
        messages.append(Message(
            'assistant', '',
            tool_uses=[ToolUseBlock(f'e{i}', 'edit', inp, raw)],
            response_items=[{'type': 'function_call', 'name': 'edit', 'call_id': f'e{i}', 'arguments': raw}],
        ))
        messages.append(Message('user', '', tool_results=[ToolResultBlock(f'e{i}', 'ok', False)]))

    projected, _ = offload_and_snip(messages, runtime)
    calls = [m.tool_uses[0] for m in projected if m.tool_uses]
    assert '已应用的 edit' in calls[0].input['old_string'] and calls[0].raw_arguments is None
    assert '已应用的 edit' in calls[1].input['new_string']
    assert calls[-1].input['old_string'] == chunk
    assert chunk not in projected[0].response_items[0]['arguments']


def test_current_turn_reference_images_stay_pinned_across_many_screenshots(tmp_path):
    from codepulse.compact.layer1 import CURRENT_TURN_IMAGE_KEEP
    from codepulse.llm import ImageBlock

    runtime = new_session_runtime(tmp_path)
    messages = [Message('user', '复刻植物大战僵尸并验收')]
    # First read an original reference image
    ref = ImageBlock('image/png', 'REF_PIXELS_' + 'R' * 400, 'pvz-ref.png')
    messages.append(Message('assistant', '', tool_uses=[ToolUseBlock('ref-1', 'read_image', {'path': 'shots/ref/pvz-orig.png'})]))
    messages.append(Message('user', '', tool_results=[ToolResultBlock('ref-1', '已读取参考图', False, image=ref)]))
    # Then read more than CURRENT_TURN_IMAGE_KEEP regular screenshots in the same turn
    for i in range(CURRENT_TURN_IMAGE_KEEP + 3):
        shot = ImageBlock('image/png', f'SHOT_{i}_' + 'S' * 400, f's{i}.png')
        messages.append(Message('assistant', '', tool_uses=[ToolUseBlock(f'shot-{i}', 'read_image', {'path': f'shots/s{i}.png'})]))
        messages.append(Message('user', '', tool_results=[ToolResultBlock(f'shot-{i}', f'已读取 s{i}', False, image=shot)]))

    projected, _ = offload_and_snip(messages, runtime)
    blocks = [m.tool_results[0] for m in projected if m.tool_results]
    # Reference image stays pinned; total kept images never exceeds CURRENT_TURN_IMAGE_KEEP.
    assert blocks[0].image is not None
    kept = [b for b in blocks if b.image is not None]
    assert len(kept) == CURRENT_TURN_IMAGE_KEEP
    assert blocks[-1].image is not None
