"""Image evidence survives session, compaction and adapter boundaries."""
import asyncio
import base64
from copy import deepcopy
import json
from pathlib import Path

import pytest

from codepulse.compact import ContextManager, SessionRuntime, new_session_runtime
from codepulse.compact.layer1 import deduplicate_results
from codepulse.compact.manager import keep_start
from codepulse.compact.images import archive_images
from codepulse.conversation import Conversation
from codepulse.agent.fork import build_forked_messages
from codepulse.filehistory import FileHistory
from codepulse.agent import Agent
from codepulse.desktop.shell.desktop_runtime import DesktopProvider
from codepulse.llm import ImageBlock, Message, Request, StreamEnd, System, TextDelta, ToolCallComplete, ToolResultBlock, ToolUseBlock
from codepulse.llm import generation_options, new_provider
from codepulse.config import ProviderConfig
from codepulse.llm.errors import LLMError
from codepulse.compact.manager import ContextCompactionError
from codepulse.llm.serialization import (
    build_anthropic_messages, build_chat_completion_messages, build_openai_input, image_payload_counts,
)
from codepulse.request_trace import TurnTrace, record_transport
from codepulse.sessions import load_session, save_session
from codepulse.session.controller import SessionController
from codepulse.tool import new_default_registry
from types import SimpleNamespace
from test_compact import SummaryProvider
from test_compact_output_budget import _anthropic, _capture, _compat, _responses
from test_general_agent import Provider, collect
from test_image_input import PNG


BUILDERS = [
    pytest.param('anthropic', build_anthropic_messages, id='anthropic'),
    pytest.param('openai', build_openai_input, id='responses'),
    pytest.param('openai-compat', build_chat_completion_messages, id='chat-completions'),
]


def mixed_message():
    return Message('user', '查看本条附图',
                   images=[ImageBlock('image/png', 'USER_A', '截图.png'),
                           ImageBlock('image/png', 'USER_B', '另一张.png')],
                   tool_results=[ToolResultBlock('read-1', '已读取本地图片',
                                                 image=ImageBlock('image/png', 'TOOL_C', 'local.png'))])


@pytest.mark.parametrize('protocol,serialize', BUILDERS)
def test_mixed_user_images_and_tool_results_are_not_mutually_exclusive(protocol, serialize):
    message = mixed_message()
    before = deepcopy(message)
    payload = serialize([message])
    assert image_payload_counts([message], payload) == {
        'attached': 2, 'tool_results': 1, 'serialized': 3, 'missing': 0}
    assert message == before
    if protocol == 'openai-compat':
        assert payload[0]['role'] == 'tool'
        assert all(item['role'] == 'user' for item in payload[1:])
    if protocol == 'anthropic':
        # Extra user text or attached images cannot precede tool results.
        assert payload[0]['content'][0]['type'] == 'tool_result'


@pytest.mark.parametrize('protocol,serialize', BUILDERS)
def test_attachment_only_message_identifies_its_own_images_in_order(protocol, serialize):
    message = Message('user', '请查看我添加的图片或文件。', images=[
        ImageBlock('image/png', 'FIRST', '当前截图.png'),
        ImageBlock('image/png', 'SECOND', '对比图.png'),
    ])
    payload = serialize([message])
    content = payload[0]['content']
    text = content[0]['text']
    assert text.index('[Image #1] "当前截图.png"') < text.index('[Image #2] "对比图.png"')
    assert '本条用户消息附带的图片' in text and '不代表画面内容' in text
    assert image_payload_counts([message], payload)['serialized'] == 2


def test_context_only_attachment_survives_session_reload(tmp_path):
    conversation = Conversation()
    conversation.add_user('', attachment_context='文档中的正文')
    save_session(str(tmp_path), 'document-only', conversation)
    _, restored = load_session(str(tmp_path), 'document-only')
    assert len(restored.history) == 1
    assert restored.history[0].attachment_context == '文档中的正文'


@pytest.mark.parametrize('field', ['attachment_context', 'image_name'])
def test_controller_syncs_attachment_changes_even_when_message_text_is_unchanged(tmp_path, field):
    original = Conversation()
    original.add_user('分析附件', images=[ImageBlock('image/png', 'SAME_PIXELS', '原图.png')],
                      attachment_context='旧文件内容')
    save_session(str(tmp_path), 'changed-attachment', original)
    _, restored = load_session(str(tmp_path), 'changed-attachment')
    if field == 'attachment_context':
        restored.history[0].attachment_context = '更新的文件内容'
    else:
        restored.history[0].images[0].name = '修订图.png'
    controller = SessionController(tmp_path)
    try:
        controller.bind(tmp_path, restored, 'changed-attachment')
        controller.save()
        _, reopened = load_session(str(tmp_path), 'changed-attachment')
        assert reopened.history[0].attachment_context == restored.history[0].attachment_context
        assert reopened.history[0].images[0].name == restored.history[0].images[0].name
    finally:
        controller.close()


def test_tool_image_filename_survives_disk_resume(tmp_path):
    conversation = Conversation()
    conversation.add_user('查看本地图片')
    conversation.add_assistant('', [ToolUseBlock('read-1', 'read_image', {'path': 'local.png'})])
    conversation.add_tool_results([ToolResultBlock('read-1', '图片内容',
        image=ImageBlock('image/png', 'TOOL_IMAGE', 'local.png'))])
    save_session(str(tmp_path), 'tool-image-name', conversation)
    _, restored = load_session(str(tmp_path), 'tool-image-name')
    assert restored.history[-1].tool_results[0].image.name == 'local.png'


@pytest.mark.parametrize('protocol,serialize', BUILDERS)
def test_checkpoint_rewind_and_fork_keep_user_and_tool_image_evidence(tmp_path, protocol, serialize):
    encoded = base64.b64encode(PNG).decode('ascii')
    conversation = Conversation()
    conversation.add_user('比较这张图和本地图片', images=[ImageBlock('image/png', encoded, 'attached.png')],
                          attachment_context='用户附带的文档正文')
    conversation.add_assistant('', [ToolUseBlock('read-1', 'read_image', {'path': 'local.png'})])
    conversation.add_tool_results([ToolResultBlock('read-1', '读取本地图片',
        image=ImageBlock('image/png', encoded, 'local.png'))])
    history = FileHistory(tmp_path, 'checkpoint-images')
    history.make_snapshot(conversation.messages(), '比较图片')
    _, restored = FileHistory(tmp_path, 'checkpoint-images').rewind(0, restore_files=False)
    forked = build_forked_messages(restored, '继续比较')
    assert forked[0].images[0].name == 'attached.png'
    assert forked[0].attachment_context == '用户附带的文档正文'
    assert forked[2].tool_results[0].image.name == 'local.png'
    assert image_payload_counts(forked, serialize(forked)) == {
        'attached': 1, 'tool_results': 1, 'serialized': 2, 'missing': 0}
    forked[0].images[0].data = 'CHILD_ONLY'
    assert conversation.history[0].images[0].data == encoded
    assert restored[0].images[0].data == encoded


def test_summarized_images_are_reopenable_after_restart_and_further_compaction(tmp_path):
    encoded = base64.b64encode(PNG).decode('ascii')
    conversation = Conversation()
    conversation.add_user('这张截图有哪些模型', images=[ImageBlock('image/png', encoded, '原始截图.png')])
    for index in range(20):
        conversation.add_user(f'后续讨论 {index} ' + 'x' * 6000)
    conversation.add_user('继续分析之前的截图')
    runtime = new_session_runtime(tmp_path)
    assert asyncio.run(ContextManager(SummaryProvider(), runtime).acompact(conversation, []))
    assert not any(message.images for message in conversation.history)
    index_path = runtime.session_dir / 'compactions' / 'images' / 'index.json'
    rows = json.loads(index_path.read_text(encoding='utf-8'))
    assert len(rows) == 1 and rows[0]['name'] == '原始截图.png'
    assert rows[0]['source'] == 'user_attachment' and rows[0]['message'] == 1
    assert json.dumps(rows[0]['path']) in conversation.history[0].content
    registry = new_default_registry(tmp_path)
    result = asyncio.run(registry.execute('read_image', {'path': rows[0]['path']}))
    assert not result.is_error
    assert base64.b64decode(result.image.data) == PNG
    save_session(str(tmp_path), runtime.session_id, conversation)
    _, restored = load_session(str(tmp_path), runtime.session_id)
    for number in range(20):
        restored.add_user(f'重启后的讨论 {number} ' + 'x' * 6000)
    restored.add_user('再看看最早的截图')
    resumed_runtime = SessionRuntime(tmp_path, runtime.session_id)
    assert asyncio.run(ContextManager(SummaryProvider(), resumed_runtime).acompact(restored, []))
    assert json.dumps(rows[0]['path']) in restored.history[0].content
    assert json.loads(index_path.read_text(encoding='utf-8')) == rows


def test_archived_image_names_are_metadata_and_recovery_index_is_bounded(tmp_path):
    runtime = new_session_runtime(tmp_path)
    image = base64.b64encode(PNG).decode('ascii')
    messages = [Message('user', '附图', images=[ImageBlock('image/png', image, f'../fake-{i}.png')])
                for i in range(12)]
    recovery = archive_images(messages, runtime, runtime.session_dir / 'compactions' / 'raw.json')
    rows = json.loads((runtime.session_dir / 'compactions' / 'images' / 'index.json').read_text(encoding='utf-8'))
    assert len(rows) == 12
    assert all(Path(row['path']).parent == runtime.session_dir / 'compactions' / 'images'
               for row in rows)
    assert len(list((runtime.session_dir / 'compactions' / 'images').glob('*.png'))) == 1
    assert '../fake-0.png' not in recovery and '../fake-11.png' in recovery
    assert '完整图片索引' in recovery


def test_archive_images_normalizes_jpg_alias_and_whitespace_base64(tmp_path):
    runtime = new_session_runtime(tmp_path)
    jpeg = b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9'
    encoded = base64.b64encode(jpeg).decode('ascii')
    wrapped = encoded[:16] + '\n  ' + encoded[16:]
    messages = [Message('user', '附图', images=[ImageBlock('image/JPG; charset=binary', wrapped, 'photo.jpg')])]
    recovery = archive_images(messages, runtime, runtime.session_dir / 'compactions' / 'raw.json')
    rows = json.loads((runtime.session_dir / 'compactions' / 'images' / 'index.json').read_text(encoding='utf-8'))
    assert len(rows) == 1
    assert rows[0]['path'].endswith('.jpg')
    assert 'photo.jpg' in recovery


def test_failed_image_archival_never_replaces_original_conversation(tmp_path, monkeypatch):
    conversation = long_image_turn()
    conversation.history[0].images = [ImageBlock('image/png', base64.b64encode(PNG).decode('ascii'), 'old.png')]
    before = deepcopy(conversation.history)

    def fail(*args):
        raise OSError('磁盘写入失败')

    monkeypatch.setattr('codepulse.compact.manager.archive_images', fail)
    with pytest.raises(ContextCompactionError, match='磁盘写入失败'):
        asyncio.run(ContextManager(SummaryProvider(), new_session_runtime(tmp_path)).acompact(conversation, []))
    assert conversation.history == before


@pytest.mark.parametrize('reason', ['auto', 'manual', 'emergency'])
def test_compaction_can_shrink_active_tools_while_retaining_the_original_image(tmp_path, reason):
    conversation = long_image_turn()
    conversation.history = conversation.history[20:]
    before = deepcopy(conversation.history)
    provider = SummaryProvider()
    manager = ContextManager(provider, new_session_runtime(tmp_path))
    assert asyncio.run(manager.acompact(conversation, [], reason=reason))
    assert provider.requests
    assert conversation.history[1] == before[0]
    assert len(conversation.history) < len(before)
    assert conversation.history[-1] == before[-1]


def long_image_turn():
    conversation = Conversation()
    for index in range(20):
        conversation.add_user(f'旧问题 {index} ' + 'x' * 6000)
    conversation.add_user('分析我附带的截图', images=[ImageBlock('image/png', 'SCREENSHOT', 'current.png')],
                          attachment_context='当前附件 brief.docx 中的需求')
    for index in range(7):
        call = f'read-{index}'
        conversation.add_assistant('读取相关资料', [ToolUseBlock(call, 'read', {'path': f'{index}.txt'})])
        conversation.add_tool_results([ToolResultBlock(call, '材料' + 'x' * 18000)])
    return conversation


def test_recent_budgets_can_split_long_tool_continuations_at_complete_pairs():
    conversation = long_image_turn()
    start = keep_start(conversation.messages())
    assert start > 20  # Compaction pins the original user separately.
    assert conversation.messages()[start].tool_uses
    assert conversation.messages()[20].images[0].data == 'SCREENSHOT'


@pytest.mark.parametrize('protocol,serialize', BUILDERS)
def test_image_survives_disk_resume_spill_compaction_and_wire_conversion(tmp_path, protocol, serialize):
    conversation = long_image_turn()
    save_session(str(tmp_path), 'images', conversation, model='offline', provider='offline')
    _, restored = load_session(str(tmp_path), 'images')
    runtime = new_session_runtime(tmp_path)
    manager = ContextManager(SummaryProvider(), runtime)
    prepared, _ = manager.prepare_messages(restored)
    assert asyncio.run(manager.acompact(restored, [], messages=prepared))
    images = [message for message in restored.messages() if message.images]
    assert len(images) == 1
    assert images[0].images[0].name == 'current.png'
    assert images[0].images[0].data == 'SCREENSHOT'
    assert 'brief.docx' in images[0].attachment_context
    request = Request(messages=deduplicate_results(restored.messages()))
    payload = serialize(request.messages)
    record_transport(request, {'input' if protocol == 'openai' else 'messages': payload}, protocol)
    assert image_payload_counts(request.messages, payload)['missing'] == 0
    assert image_payload_counts(request.messages, payload)['serialized'] == 1


@pytest.mark.parametrize('damage', ['drop', 'replace_with_duplicate', 'change_pixels'])
def test_transport_rejects_missing_or_wrong_images_even_without_a_trace(damage):
    request = Request(messages=[mixed_message()])
    payload = build_chat_completion_messages(request.messages)
    if damage == 'drop':
        payload[-1]['content'].pop()
    elif damage == 'replace_with_duplicate':
        payload[-1]['content'][-1] = deepcopy(payload[-1]['content'][-2])
    else:
        payload[-1]['content'][-1]['image_url']['url'] = 'data:image/png;base64,WRONG_PIXELS'
    with pytest.raises(LLMError, match='图片未完整传入模型请求'):
        record_transport(request, {'messages': payload}, 'openai-compat')


@pytest.mark.parametrize('protocol,serialize', BUILDERS)
def test_late_sdk_extra_body_cannot_hide_dropped_images(protocol, serialize):
    request = Request(messages=[mixed_message()])
    key = 'input' if protocol == 'openai' else 'messages'
    kwargs = {key: serialize(request.messages), 'extra_body': {key: [{'role': 'user', 'content': '被旧设置覆盖'}]}}
    with pytest.raises(LLMError, match='图片未完整传入模型请求'):
        record_transport(request, kwargs, protocol)


@pytest.mark.parametrize('protocol,serialize', BUILDERS)
def test_real_sdk_http_body_preserves_images_despite_advanced_parameter_overrides(protocol, serialize):
    import importlib
    from anthropic import AsyncAnthropic
    from openai import AsyncOpenAI

    forbidden = {'messages': [], 'input': [], 'model': 'stale-model', 'system': 'stale-system',
                 'instructions': 'stale-instructions', 'tools': [], 'stream': False,
                 'max_tokens': 1, 'max_output_tokens': 1}
    cfg = ProviderConfig('offline', protocol, 'offline-test-key', 'gpt-test', max_retries=0,
                         params={**forbidden, 'extra_body': {**forbidden, 'vendor_flag': True}})
    before = deepcopy(cfg.params)
    options = generation_options(cfg)
    assert cfg.params == before
    assert options.get('extra_body') == {'vendor_flag': True}
    assert not set(options) & set(forbidden)
    captured = {}
    module = importlib.import_module('anthropic._client' if protocol == 'anthropic' else 'openai._client')
    http = getattr(module, 'httpx2', None) or getattr(module, 'httpx')

    def handle(request):
        assert request.url.host == 'offline.invalid'
        captured.update(json.loads(request.content))
        return http.Response(400, json={'error': {'type': 'invalid_request_error', 'message': 'offline capture'}})

    request = Request(messages=[mixed_message()], system=System('应用规则', '当前环境'))

    async def run():
        provider = new_provider(cfg)
        await provider._client.close()
        client = AsyncAnthropic if protocol == 'anthropic' else AsyncOpenAI
        provider._client = client(api_key='offline-test-key', base_url='https://offline.invalid/v1',
                                  max_retries=0, http_client=http.AsyncClient(transport=http.MockTransport(handle)))
        try:
            with pytest.raises(LLMError):
                async for _ in provider.stream(request):
                    pass
        finally:
            await provider._client.close()

    asyncio.run(run())
    assert captured['model'] == 'gpt-test'
    assert captured['vendor_flag'] is True
    assert image_payload_counts(request.messages, captured.get('input', captured.get('messages'))) == {
        'attached': 2, 'tool_results': 1, 'serialized': 3, 'missing': 0}


def test_trace_records_image_delivery_counts_without_names_or_pixels(tmp_path):
    request = Request(messages=[mixed_message()])
    trace = TurnTrace(tmp_path)
    trace.begin(request, 1)
    payload = build_chat_completion_messages(request.messages)
    record_transport(request, {'messages': payload}, 'openai-compat')
    raw = trace.path.read_text(encoding='utf-8')
    record = json.loads(raw.splitlines()[-1])
    assert json.loads(raw.splitlines()[0])['images'] == {'attached': 2, 'tool_results': 1}
    assert record['images'] == {'attached': 2, 'tool_results': 1, 'serialized': 3, 'missing': 0}
    assert all(private not in raw for private in ['USER_A', 'USER_B', 'TOOL_C', '截图.png', 'local.png'])


@pytest.mark.parametrize('protocol,serialize', BUILDERS)
def test_desktop_agent_tool_continuation_preserves_original_attachment_and_tool_image(tmp_path, protocol, serialize):
    (tmp_path / 'local.png').write_bytes(PNG)
    original = ImageBlock('image/png', 'ORIGINAL_ATTACHMENT', 'attached.png')
    conversation = Conversation()
    conversation.add_user('比较附件和 local.png', images=[original], attachment_context='本条文件中的需求')
    raw = Provider([
        [ToolCallComplete('image-read', 'read_image', {'path': 'local.png'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('已比较两张图。'), StreamEnd()],
    ])
    raw.capabilities = frozenset({'tool_use', 'streaming', 'vision'})
    desktop = DesktopProvider(raw, SimpleNamespace(), attachment_context='过期的包装层上下文')
    events = collect(Agent(desktop, new_default_registry(tmp_path)), conversation)
    assert events[-1].done and not any(event.err for event in events)
    assert len(raw.requests) == 2
    for index, request in enumerate(raw.requests):
        payload = serialize(request.messages)
        assert image_payload_counts(request.messages, payload) == {
            'attached': 1, 'tool_results': index, 'serialized': index + 1, 'missing': 0}
        assert request.messages[0].images == [original]
        assert request.messages[0].attachment_context == '本条文件中的需求'
        assert '过期的包装层上下文' not in request.messages[0].content
    assert conversation.history[0].images == [original]


ADAPTERS = [
    pytest.param(_compat, 'codepulse.llm.openai_compat_provider.build_chat_completion_messages', id='chat'),
    pytest.param(_responses, 'codepulse.llm.openai_provider.build_openai_input', id='responses'),
    pytest.param(_anthropic, 'codepulse.llm.anthropic_provider.build_anthropic_messages', id='anthropic'),
]


@pytest.mark.parametrize('build,serializer', ADAPTERS)
def test_every_adapter_preserves_both_image_sources_at_the_http_boundary(build, serializer):
    captured = {}
    request = Request(messages=[mixed_message()], system=System('应用规则', '当前运行环境'))
    _capture(build(captured), request)
    assert image_payload_counts(request.messages, captured.get('input', captured.get('messages'))) == {
        'attached': 2, 'tool_results': 1, 'serialized': 3, 'missing': 0}


@pytest.mark.parametrize('build,serializer', ADAPTERS)
def test_every_adapter_stops_before_http_if_serialization_loses_an_image(monkeypatch, build, serializer):
    captured = {}
    provider = build(captured)
    monkeypatch.setattr(serializer, lambda *args, **kwargs: [{'role': 'user', 'content': '仅剩文字'}])

    async def drain():
        async for _ in provider.stream(Request(messages=[mixed_message()])):
            pass

    with pytest.raises(LLMError, match='图片未完整传入模型请求'):
        asyncio.run(drain())
    assert captured == {}


def test_archive_images_handles_deep_project_paths(tmp_path):
    from codepulse.mutations import win_long_path

    # Make project dir ~185 chars so the nested .codepulse/sessions/.../compactions/images/...
    # path exceeds Windows 260-char MAX_PATH on both directory/index creation and image writes.
    deep_project = tmp_path / ('a' * max(16, 185 - len(str(tmp_path))))
    deep_project.mkdir(parents=True)
    runtime = new_session_runtime(deep_project)
    encoded = base64.b64encode(PNG).decode('ascii')
    messages = [Message('user', '深目录附图', images=[ImageBlock('image/png', encoded, 'deep.png')])]
    recovery = archive_images(messages, runtime, runtime.session_dir / 'compactions' / 'raw.json')
    index_path = runtime.session_dir / 'compactions' / 'images' / 'index.json'
    rows = json.loads(win_long_path(index_path).read_text(encoding='utf-8'))
    assert len(rows) == 1
    assert rows[0]['name'] == 'deep.png'
    assert Path(rows[0]['path']).name.endswith('.png')
    assert len(Path(rows[0]['path']).stem) == 24
    assert win_long_path(Path(rows[0]['path'])).exists()
    assert 'deep.png' in recovery
    registry = new_default_registry(deep_project)
    result = asyncio.run(registry.execute('read_image', {'path': rows[0]['path']}))
    assert not result.is_error
    assert base64.b64decode(result.image.data) == PNG
