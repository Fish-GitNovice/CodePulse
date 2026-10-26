"""175K boundary, recoverable head/tail reduction and complete active turns."""
import asyncio
from copy import deepcopy
from dataclasses import asdict
import json

import pytest

from codepulse.agent import Agent
from codepulse.compact import ContextManager, new_session_runtime
from codepulse.compact.const import PREVIEW_BYTE_LIMIT, PREVIEW_LINE_LIMIT
from codepulse.compact.layer1 import _preview_head_tail, offload_and_snip
from codepulse.compact.manager import _summary_snippet, keep_start
from codepulse.conversation import Conversation
from codepulse.llm import Message, StreamEnd, TextDelta, ThinkingBlock, ToolCallComplete, ToolResultBlock, ToolUseBlock
from codepulse.llm.serialization import build_anthropic_messages, build_openai_input
from codepulse.tool import new_default_registry


SUMMARY = [TextDelta('<summary>任务目标、有效约束、已验证结果和剩余工作。</summary>'), StreamEnd()]


class Provider:
    name = model = 'offline'
    context_window = 200_000
    _max_output_tokens = 4096

    def __init__(self, scripts):
        self.scripts = iter(scripts)
        self.requests = []

    async def stream(self, request):
        self.requests.append(deepcopy(request))
        for event in next(self.scripts):
            yield event


def conversation_with_active_tools():
    conversation = Conversation([Message('user', f'earlier-{i}: ' + 'x' * 6000) for i in range(20)])
    conversation.add_user('当前任务：验证文档内容，再继续处理剩余工作。')
    conversation.add_assistant('正在核对', [ToolUseBlock('active-read', 'read', {'path': 'file.txt'})],
                               [ThinkingBlock('signed protocol state', 'signature-unchanged')])
    conversation.add_tool_results([ToolResultBlock('active-read', '最新证据不能丢失')])
    return conversation


@pytest.mark.parametrize('used,expected', [(174_999, False), (175_000, True), (175_001, True)])
def test_automatic_compaction_boundary_and_exact_archive(tmp_path, used, expected):
    provider = Provider([SUMMARY])
    runtime = new_session_runtime(tmp_path)
    manager = ContextManager(provider, runtime)
    conversation = conversation_with_active_tools()
    original = deepcopy(conversation.history)
    retained_from = keep_start(original)
    conversation.update_usage(used)
    prepared = manager.prepare_messages(conversation)[0]
    assert manager.should_auto_compact(conversation, prepared) is expected
    _, _, changed = asyncio.run(manager.aprepare(conversation, []))
    assert changed is expected
    if expected:
        assert len(provider.requests) == 1 and not provider.requests[0].tools
        assert conversation.history[1:] == original[retained_from:]
        assert '当前任务：验证文档内容' not in provider.requests[0].messages[0].content
        archived = next((runtime.session_dir / 'compactions').glob('*.json'))
        assert json.loads(archived.read_text(encoding='utf-8')) == [asdict(message) for message in original]
        assert conversation.estimate_tokens() < 175_000
    else:
        assert not provider.requests and conversation.history == original
        assert not (runtime.session_dir / 'compactions').exists()


def test_agent_at_175k_summarizes_then_continues_using_tools(tmp_path):
    (tmp_path / 'file.txt').write_text('fresh evidence', encoding='utf-8')
    provider = Provider([SUMMARY,
                         [ToolCallComplete('next-read', 'read', {'path': 'file.txt'}),
                          StreamEnd(stop_reason='tool_calls')],
                         [TextDelta('验证完成，继续处理。'), StreamEnd()]])
    conversation = conversation_with_active_tools()
    conversation.update_usage(175_000)
    runtime = new_session_runtime(tmp_path)

    async def run():
        return [event async for event in Agent(provider, new_default_registry(tmp_path),
                                              context_runtime=runtime).run(conversation)]
    events = asyncio.run(run())
    assert not any(event.err for event in events)
    assert [event.compact.phase for event in events if event.compact] == ['before', 'after']
    assert len(provider.requests) == 3 and not provider.requests[0].tools
    assert provider.requests[1].messages[-3].content.startswith('当前任务：')
    assert provider.requests[1].messages[-2].thinking_blocks == [
        ThinkingBlock('signed protocol state', 'signature-unchanged')]
    results = [result for message in provider.requests[-1].messages for result in message.tool_results]
    assert any(result.tool_use_id == 'next-read' and 'fresh evidence' in result.content for result in results)
    assert conversation.history[-1].content == '验证完成，继续处理。'


def test_large_output_keeps_first_and_last_evidence_with_reopenable_original(tmp_path):
    content = '日志开始：执行任务\n' + '这是一行中间过程\n' * 6000 + '最终结果：校验失败，需要修复末尾问题'
    original = [Message('user', '', tool_results=[ToolResultBlock('long-log', content)])]
    runtime = new_session_runtime(tmp_path)
    prepared, count = offload_and_snip(original, runtime)
    result = prepared[0].tool_results[0].content
    assert count == 1 and original[0].tool_results[0].content == content
    assert '日志开始：执行任务' in result and '最终结果：校验失败' in result
    assert (runtime.tool_results_dir / 'long-log').read_text(encoding='utf-8') == content
    preview = _preview_head_tail(content)
    assert len(preview.encode('utf-8')) <= PREVIEW_BYTE_LIMIT and '\ufffd' not in preview
    assert len(preview.splitlines()) <= PREVIEW_LINE_LIMIT
    repeated, repeated_count = offload_and_snip(original, runtime)
    assert repeated == prepared and repeated_count == 0


def test_summary_input_keeps_final_status_and_labels_omission():
    content = 'COMMAND START\n' + 'verbose output\n' * 1000 + '\nFINAL STATUS: build failed'
    snippet = _summary_snippet(content)
    assert snippet.startswith('COMMAND START') and snippet.endswith('FINAL STATUS: build failed')
    assert '完整内容见压缩归档' in snippet and len(snippet) < len(content)


def test_local_reduction_preserves_signed_and_encrypted_protocol_items(tmp_path):
    messages = [Message('assistant', 'checking',
                        tool_uses=[ToolUseBlock('read-1', 'read', {'path': 'file.txt'})],
                        thinking_blocks=[ThinkingBlock('reasoning state', 'exact-signature')],
                        response_items=[{'type': 'reasoning', 'id': 'rs-1', 'encrypted_content': 'opaque-state'}]),
                Message('user', '', tool_results=[ToolResultBlock('read-1', 'large log\n' * 6000)])]
    original = deepcopy(messages)
    prepared, count = offload_and_snip(messages, new_session_runtime(tmp_path))
    assert count == 1 and messages == original
    assert prepared[0].thinking_blocks == original[0].thinking_blocks
    assert prepared[0].response_items == original[0].response_items
    assert build_anthropic_messages(prepared)[0]['content'][0] == {
        'type': 'thinking', 'thinking': 'reasoning state', 'signature': 'exact-signature'}
    assert build_openai_input(prepared)[0] == original[0].response_items[0]
