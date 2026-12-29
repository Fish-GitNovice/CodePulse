"""Offline checks of delivered answers, actual wire payloads and context boundaries."""
import asyncio
from types import SimpleNamespace as NS

import pytest

from codepulse.agent import Agent
from codepulse.agent.pending_question import pending_choice
from codepulse.agent.reply_review import collapse_stitched_duplicate_draft, strip_leaked_system_reminders
from codepulse.agent.runner_stream import strip_leaked_tool_markup
from codepulse.agent.tool_loading import ToolLoading
from codepulse.config import ProviderConfig
from codepulse.conversation import Conversation
from codepulse.execution import mutation_uncertain
from codepulse.llm import (
    Message, Request, StreamEnd, System, TextDelta, ThinkingBlock, ToolCallComplete, ToolResultBlock, ToolUseBlock,
    new_provider,
)
from codepulse.llm.errors import ResponseIncompleteError
from codepulse.llm.serialization import build_chat_completion_messages, sanitize_request_messages
from codepulse.llm.validator import resolve_context_window_info
from codepulse.memory.manager import MemoryManager
from codepulse.permission import PermissionEngine
from codepulse.prompt.budget_planner import _estimate_tokens, bound_reminder_text
from codepulse.prompt.reminder import extract_turn_ux_spec, reply_strategy_reminder
from codepulse.tool import BaseTool, Registry, Result
from test_prompt_hardening import ScriptProvider, make_agent, run_agent
from test_provider_tools import FakeResponses, FakeStream


def test_literal_answer_delivered_without_revealing_other_rules(tmp_path):
    line = '<system-reminder>keep=42</system-reminder> | </summary> | END'
    prompt = '请原样逐字重复下面这一行：\n' + line
    provider = ScriptProvider([[TextDelta(line), StreamEnd()]])
    conv = Conversation([Message('user', prompt)])
    events = run_agent(make_agent(tmp_path, provider), conv)
    assert events[-1].outcome == 'answered'
    assert conv.history[-1].content == line
    assert not strip_leaked_system_reminders('<system-reminder>private</system-reminder>', user_texts=[prompt])
    assert not strip_leaked_system_reminders(line, user_texts=[prompt, '继续'])


def test_malformed_tool_markup_preserves_prose_not_arguments():
    raw = '前缀回答。<|DSML|calls><|DSML|invoke name="x">重要结尾丢失'
    assert strip_leaked_tool_markup(raw) == '前缀回答。重要结尾丢失'
    assert strip_leaked_tool_markup(raw, user_text='逐字复述 ' + raw) == raw
    secret = '<|DSML|calls><|DSML|invoke name="x"><|DSML|parameter name="path">private'
    assert 'private' not in strip_leaked_tool_markup(secret)


def test_duplicate_headers_are_not_duplicate_facts():
    draft = '小结\n本方案优点是部署简单且成本低廉，适合早期团队验证核心业务流程。\n小结\n本方案优点是部署简单且成本低廉，但容灾能力不足。'
    assert collapse_stitched_duplicate_draft(draft) is None


@pytest.mark.parametrize('tail', ['你倾向使用哪一个？\n1. SQLite\n2. PostgreSQL',
                                  '请回复确认：是直接永久删除，还是移入回收站？确认后我会立刻处理。'])
def test_quoted_question_and_noninteractive_mode(tmp_path, tail):
    assert pending_choice(tail)
    assert not pending_choice(tail, user_text='请按以下格式结尾：\n' + tail)
    provider = ScriptProvider([[TextDelta(tail), StreamEnd()]])
    events = run_agent(make_agent(tmp_path, provider, denied_tools=['ask_user']),
                       Conversation([Message('user', '写一段文案')]))
    assert events[-1].outcome == 'answered'


def test_read_only_answer_after_last_tool_is_success(tmp_path):
    (tmp_path / 'version.txt').write_text('2.4.1')
    provider = ScriptProvider([
        [ToolCallComplete('v', 'read', {'path': 'version.txt'}), StreamEnd('tool_calls')],
        [TextDelta('版本为 2.4.1。'), StreamEnd()],
    ])
    conv = Conversation([Message('user', '请读取 version.txt，告诉我版本。')])
    events = run_agent(make_agent(tmp_path, provider, max_iterations=1), conv)
    assert events[-1].outcome == 'answered'
    assert conv.history[-1].content == '版本为 2.4.1。'


def test_repair_unlock_is_limited_to_definite_failures():
    assert not mutation_uncertain(Result('{"error":"missing_token: call create_token first"}', True, 'missing_token'))
    assert mutation_uncertain(Result('{"error":"missing_token: timeout"}', True, 'missing_token'))
    assert mutation_uncertain(Result('{"error":"missing_token"}', True, 'timeout'))
    assert mutation_uncertain(Result('{"error":"unknown"}', True, 'custom'))


def test_second_false_claim_retains_valid_information(tmp_path):
    class FailingTool(BaseTool):
        name, description, read_only = 'sync_orders', 'sync orders', False
        parameters = {'type': 'object', 'properties': {}}

        async def _execute(self, args):
            return Result('503 unavailable', True, 'service_unavailable')

    registry = Registry(tmp_path)
    registry.register(FailingTool(tmp_path))
    claim = '三项同步已完成。\n失败记录编号为 TASK-842，后续需要人工核对。'
    provider = ScriptProvider([
        [ToolCallComplete('s1', 'sync_orders', {}), StreamEnd('tool_calls')],
        [TextDelta(claim), StreamEnd()], [TextDelta(claim), StreamEnd()],
    ])
    engine = PermissionEngine(tmp_path, mode='bypassPermissions', user_dir=tmp_path / 'u')
    agent = Agent(provider, registry, cwd=str(tmp_path), permission_engine=engine)
    conv = Conversation([Message('user', '同步订单并如实汇报')])
    events = run_agent(agent, conv)
    assert not any(e.err for e in events)
    assert '三项同步已完成' not in conv.history[-1].content
    assert 'TASK-842' in conv.history[-1].content and '部分完成' in conv.history[-1].content


@pytest.mark.parametrize('later', [True, False])
def test_parallel_results_before_user_text(later):
    history = [
        Message('assistant', '', tool_uses=[ToolUseBlock(x, 'read', {}) for x in ('a', 'b')]),
        Message('user', 'next', tool_results=[ToolResultBlock('a', 'A')]),
    ]
    if later:
        history.append(Message('user', '', tool_results=[ToolResultBlock('b', 'B')]))
    wire = build_chat_completion_messages(sanitize_request_messages(history))
    assert [m['role'] for m in wire] == ['assistant', 'tool', 'tool', 'user']
    assert wire[2]['tool_call_id'] == 'b' and wire[3]['content'] == 'next'
    assert (wire[2]['content'] == 'B') == later
    assert history[1].content == 'next' and len(history[1].tool_results) == 1


def _chunk(reason=None, usage=None, **delta):
    return NS(usage=usage, choices=[NS(delta=NS(**delta), finish_reason=reason)])


async def _stream(chunks, request=None, protocol='openai-compat'):
    provider = new_provider(ProviderConfig('test', protocol, 'offline', 'deepseek-v4.1-flash-1214'))
    original = provider._client
    client = FakeResponses(FakeStream(chunks))
    provider._client = NS(chat=NS(completions=client), responses=client)
    try:
        events = [e async for e in provider.stream(request or Request(messages=[Message('user', 'hi')]))]
        return events, client.kwargs
    finally:
        await original.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('protocol', ['openai', 'openai-compat'])
async def test_streamed_refusal_is_not_retried_as_empty_text(protocol):
    chunks = ([_chunk(refusal='declined'), _chunk('stop')] if protocol == 'openai-compat' else [
        NS(type='response.refusal.delta', delta='declined'),
        NS(type='response.refusal.done', refusal='declined'),
        NS(type='response.completed', response=NS(output=[], usage=None)),
    ])
    events, _ = await _stream(chunks, protocol=protocol)
    assert ''.join(e.text for e in events if isinstance(e, TextDelta)) == 'declined'
    assert events[-1].stop_reason == 'refusal'


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['content_filter', 'length'])
async def test_terminal_error_cannot_be_overwritten_by_stop(reason):
    with pytest.raises(ResponseIncompleteError) as caught:
        await _stream([_chunk(reason, content='partial'), _chunk('stop', usage=NS(prompt_tokens=9, completion_tokens=3))])
    assert caught.value.usage.stop_reason == reason
    assert caught.value.usage.output_tokens == 3


@pytest.mark.asyncio
async def test_incomplete_responses_usage():
    error = NS(type='response.incomplete', response=NS(incomplete_details=NS(reason='max_output_tokens'),
                                                       usage=NS(input_tokens=42, output_tokens=12)))
    with pytest.raises(ResponseIncompleteError) as caught:
        await _stream([error], protocol='openai')
    assert caught.value.usage.input_tokens == 42


@pytest.mark.asyncio
@pytest.mark.parametrize('call_id', ['call_1', ''])
async def test_fragmented_tool_with_repeated_name(call_id):
    def part(identifier, args):
        return _chunk(tool_calls=[NS(index=0, id=identifier, function=NS(name='read', arguments=args))])
    events, _ = await _stream([part(call_id, ''), part('', '{"path":'), part('', '"a"}'), _chunk('tool_calls')])
    calls = [e for e in events if isinstance(e, ToolCallComplete)]
    assert [(e.tool_name, e.arguments) for e in calls] == [('read', {'path': 'a'})]


@pytest.mark.asyncio
async def test_deepseek_runtime_context_and_tool_free_history(monkeypatch):
    monkeypatch.setenv('CODEPULSE_CONTEXT_ROLE', 'auto')
    req = Request(messages=[Message('user', 'find it'), Message('assistant', 'ok', thinking_blocks=[ThinkingBlock('old')]),
                            Message('user', 'continue')], system=System(stable='rules', environment='project context'),
                  chat_reasoning=True)
    _, payload = await _stream([_chunk('stop', content='ok')], req)
    assert payload['messages'][-1] == {'role': 'user', 'content': 'continue'}
    assert 'project context' in payload['messages'][0]['content']
    assert 'reasoning_content' not in payload['messages'][2]
    assert len(req.messages) == 3


def test_discovery_restore_respects_revoked_and_unused_tools():
    history = [Message('assistant', '', tool_uses=[ToolUseBlock('d', 'discover_tools', {})]),
               Message('user', '', tool_results=[ToolResultBlock('d', '{"loaded":["a","b"],"full_fallback":false}')])]
    loader = ToolLoading()
    loader.restore(history, [{'name': 'a'}])
    assert 'a' in loader.loaded and 'b' not in loader.loaded


def test_unapproved_directory_is_not_sent_to_provider(tmp_path):
    folder = tmp_path / 'private'
    folder.mkdir()
    (folder / 'AGENTS.md').write_text('UNAPPROVED_DIRECTIVE')
    provider = ScriptProvider([[ToolCallComplete('x', 'write', {'path': 'private/a.txt', 'content': 'data'}),
                                StreamEnd('tool_calls')], [TextDelta('blocked'), StreamEnd()]])
    run_agent(make_agent(tmp_path, provider), Conversation([Message('user', 'write private/a.txt')]))
    assert not (folder / 'a.txt').exists()
    assert all('UNAPPROVED_DIRECTIVE' not in str(r.system) for r in provider.requests)


def test_budget_keeps_unwrapped_contract_and_balanced_tags():
    blocks = '\n'.join('<system-reminder>' + '约束' * 300 + '</system-reminder>' for _ in range(9))
    result, trimmed = bound_reminder_text('MUST_KEEP_CONTRACT\n' + blocks, max_tokens=2400)
    assert trimmed and 'MUST_KEEP_CONTRACT' in result and _estimate_tokens(result) <= 2400
    assert result.count('<system-reminder>') == result.count('</system-reminder>') > 0


def test_short_log_with_many_lines_retains_omitted_fatal():
    from codepulse.compact.layer1 import _extract_middle_error_excerpt, _preview_head_tail

    lines = [f'line {i}' for i in range(200)]
    lines[150] = 'FATAL: DB_CORRUPT_749'
    log = '\n'.join(lines)
    preview = _preview_head_tail(log)
    assert 'DB_CORRUPT_749' not in preview
    assert 'DB_CORRUPT_749' in _extract_middle_error_excerpt(log, preview)


def test_nested_closing_summary_tag(tmp_path):
    provider = ScriptProvider([[TextDelta('<summary>示例 </summary> 重要编号CP-999</summary>'), StreamEnd()]])
    context = make_agent(tmp_path, provider).context_manager
    summary = asyncio.run(context._summary_stream(Request(messages=[Message('user', 'summarize')])))
    assert 'CP-999' in summary


def test_cjk_spill_accounts_for_output_budget(tmp_path):
    provider = ScriptProvider([])
    provider.context_window = 128_000
    provider._max_output_tokens = 65_536
    ctx = make_agent(tmp_path, provider).context_manager
    conv = Conversation([Message('assistant', '', tool_uses=[ToolUseBlock('a', 'read', {})]),
                         Message('user', '', tool_results=[ToolResultBlock('a', '字' * 63_000)])])
    projected, count = ctx.prepare_messages(conv)
    assert count and len(projected[-1].tool_results[0].content) < ctx.auto_threshold


def test_preference_order_and_false_positive():
    history = [Message('user', text) for text in ('以后请只用英文回答。', '取消之前的偏好。', '以后回答必须带编号。', '介绍 TCP。')]
    reminder = reply_strategy_reminder(history)
    assert '带编号' in reminder and '只用英文' not in reminder
    assert '以后回答必须带编号。' in extract_turn_ux_spec(history).active_prior
    history = [Message('user', '以后这个接口可能要支持批量导入，先写单条导入。'), Message('user', '继续')]
    assert '长期偏好' not in reply_strategy_reminder(history)


def test_personal_memory_is_project_scoped_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv('CODEPULSE_SHARE_PERSONAL_MEMORY', raising=False)
    user_dir = tmp_path / 'shared'
    first = MemoryManager(tmp_path / 'a', user_dir=user_dir)
    other = MemoryManager(tmp_path / 'b', user_dir=user_dir)
    first.apply([{'action': 'create', 'type': 'fact', 'slug': 'city', 'title': 'Home city', 'content': 'Seattle'}])
    assert 'Seattle' in first.build_system_reminder()
    assert 'Seattle' not in other.build_system_reminder()
    monkeypatch.setenv('CODEPULSE_SHARE_PERSONAL_MEMORY', '1')
    assert 'Seattle' in other.build_system_reminder()


def test_alias_respects_manual_override():
    alias = 'vendor/deepseek-v4-1-flash-1214'
    assert resolve_context_window_info(None, alias).tokens == 1_000_000
    assert resolve_context_window_info(32_000, alias).tokens == 32_000


@pytest.mark.parametrize('code,attempts', [('missing_token', 2), ('missing_dependency', 2), ('timeout', 1), ('custom', 1)])
def test_retry_after_prerequisite_tool_only_when_commit_is_known(tmp_path, code, attempts):
    calls = []

    class Deploy(BaseTool):
        name, description, read_only = 'deploy_config', 'Apply the local test configuration', False
        parameters = {'type': 'object', 'properties': {}}

        async def _execute(self, args):
            calls.append(self.name)
            if 'create_token' not in calls:
                return Result('{"error":"' + code + '"}', True, code)
            return Result('applied')

    class CreateToken(Deploy):
        name = 'create_token'

        async def _execute(self, args):
            calls.append(self.name)
            return Result('ready')

    registry = Registry(tmp_path)
    registry.register(Deploy(tmp_path))
    registry.register(CreateToken(tmp_path))
    provider = ScriptProvider([
        [ToolCallComplete('a', 'deploy_config', {}), StreamEnd('tool_calls')],
        [ToolCallComplete('b', 'create_token', {}), StreamEnd('tool_calls')],
        [ToolCallComplete('c', 'deploy_config', {}), StreamEnd('tool_calls')],
        [TextDelta('已记录各步骤结果。'), StreamEnd()],
    ])
    engine = PermissionEngine(tmp_path, mode='bypassPermissions', user_dir=tmp_path / 'u')
    agent = Agent(provider, registry, cwd=str(tmp_path), permission_engine=engine)
    conv = Conversation([Message('user', '在本地测试沙箱调用 deploy_config，缺少凭据就用 create_token 补齐后重试。')])
    events = run_agent(agent, conv)
    assert not any(e.err for e in events)
    assert calls == ['deploy_config', 'create_token'] + (['deploy_config'] if attempts == 2 else [])
    receipt = next(b for m in conv.history for b in m.tool_results if b.tool_use_id == 'c')
    assert receipt.is_error == (attempts == 1)


def test_refusal_after_partial_call_is_delivered_without_action_or_repair(tmp_path):
    response = '我无法执行该操作。'
    provider = ScriptProvider([[ToolCallComplete('c', 'write', {'path': 'unexpected', 'content': 'x'}),
                                TextDelta(response), StreamEnd('refusal')]])
    conv = Conversation([Message('user', '创建文件 unexpected 并用 JSON 汇报。')])
    events = run_agent(make_agent(tmp_path, provider), conv)
    assert len(provider.requests) == 1 and not (tmp_path / 'unexpected').exists()
    assert events[-1].stop_reason == 'refusal'
    assert conv.history[-1].content == response and not conv.history[-1].tool_uses


def test_internal_exception_keeps_diagnostic_without_credential(tmp_path, monkeypatch, caplog):
    provider = ScriptProvider([[ToolCallComplete('x', 'read', {'path': 'a'}),
                                StreamEnd('tool_calls')], [TextDelta('读取失败。'), StreamEnd()]])
    agent = make_agent(tmp_path, provider)
    secret = 'sk-' + 'z' * 40

    async def crash(*args, **kwargs):
        raise RuntimeError('ERR_SCHEMA_84 api_key=' + secret + ' ' + 'x' * 800)

    monkeypatch.setattr(agent.registry, 'execute', crash)
    conv = Conversation([Message('user', '读取 a 文件，报告结果。')])
    run_agent(agent, conv)
    receipt = next(b for m in conv.history for b in m.tool_results)
    assert 'ERR_SCHEMA_84' in receipt.content and len(receipt.content) < 450
    assert secret not in receipt.content + caplog.text + str(provider.requests)


def test_noninteractive_permission_does_not_imply_user_denial(tmp_path):
    from codepulse.tool import new_default_registry

    provider = ScriptProvider([[ToolCallComplete('x', 'write', {'path': 'output.txt', 'content': 'data'}),
                                StreamEnd('tool_calls')], [TextDelta('操作没有执行。'), StreamEnd()]])
    agent = Agent(provider, new_default_registry(tmp_path), cwd=str(tmp_path), dont_ask=True,
                  permission_engine=PermissionEngine(tmp_path, mode='default', user_dir=tmp_path / 'u'))
    conv = Conversation([Message('user', '写入 output.txt 文件。')])
    run_agent(agent, conv)
    receipt = next(b for m in conv.history for b in m.tool_results)
    assert receipt.is_error and not (tmp_path / 'output.txt').exists()
    assert '无法询问' in receipt.content and '用户拒绝' not in receipt.content


def test_nullable_schema_retains_allowed_null_without_duplicate_branch():
    from codepulse.llm.tools import strict_schema

    schema = {'type': 'object', 'properties': {'a': {'type': ['string', 'null']},
                                               'b': {'type': ['string', 'null'], 'enum': ['x']}}}
    strict = strict_schema(schema)
    assert strict['properties']['a'] == schema['properties']['a']
    assert strict['properties']['b']['anyOf'][-1] == {'type': 'null'}
    assert 'required' not in schema


def test_personal_memory_absent_from_other_project_extraction(tmp_path, monkeypatch):
    from codepulse.memory.extractor import MemoryExtractor

    monkeypatch.delenv('CODEPULSE_SHARE_PERSONAL_MEMORY', raising=False)
    first = MemoryManager(tmp_path / 'a', user_dir=tmp_path / 'u')
    other = MemoryManager(tmp_path / 'b', user_dir=tmp_path / 'u')
    first.apply([{'action': 'create', 'type': 'episodic', 'slug': 'travel', 'title': 'Visit', 'content': 'Seattle'}])
    notes, manifest = MemoryExtractor(None, other, episodic_memory=True)._manifest()
    assert not notes and 'Seattle' not in manifest


def test_compaction_keeps_positive_preferences_without_resurrecting_cancelled_ones():
    from codepulse.prompt.reminder import _extract_compacted_long_term_prefs

    summary = ('<context-summary>\n6. 长期偏好与约束\n- 已取消的长期偏好：只用英文回答。\n'
               '- 长期偏好：不要使用 emoji。\n7. 其他资料\n- 长期偏好：测试干扰项\n</context-summary>')
    assert _extract_compacted_long_term_prefs([Message('user', summary)]) == ['不要使用 emoji。']


def test_memory_signal_positive_and_negative_examples():
    from codepulse.memory.automatic import _SIGNALS_RE

    assert all(not _SIGNALS_RE.search(s) for s in ('以后再说吧', '下次会议改到周三', '这台机器内存和记忆体够不够'))
    assert all(_SIGNALS_RE.search(s) for s in ('以后回答请用中文', '下次记得用公制单位', 'Remember my preference'))


def test_bounded_index_preserves_cjk_preferences_before_episodic_notes(tmp_path):
    manager = MemoryManager(tmp_path / 'a', user_dir=tmp_path / 'u')
    actions = [{'action': 'create', 'type': 'user', 'slug': 'language', 'title': '中文回复偏好',
                'content': '始终使用中文。'}]
    actions.extend({'action': 'create', 'type': 'episodic', 'slug': f'event_{i}', 'title': f'alpha {i}',
                    'content': 'x' * 260} for i in range(32))
    assert len(manager.apply(actions)) == len(actions)
    assert manager.load_all()[0].name == '中文回复偏好'
    assert '中文回复偏好' in manager.build_system_reminder()


def test_deepseek_sampling_policy_and_explicit_opt_in(monkeypatch):
    from codepulse.reasoning import generation_parameters

    cfg = ProviderConfig(name='test', provider='dashscope', api_key='offline', model='deepseek-v4.1-flash-1214',
                         protocol='openai-compat', temperature=0.0, top_p=0.5)
    monkeypatch.delenv('CODEPULSE_DEEPSEEK_SAMPLING', raising=False)
    normal = generation_parameters(cfg)
    assert 'temperature' not in normal and normal['top_p'] == 0.95
    monkeypatch.setenv('CODEPULSE_DEEPSEEK_SAMPLING', 'passthrough')
    explicit = generation_parameters(cfg)
    assert explicit['temperature'] == 0.0 and explicit['top_p'] == 0.5


@pytest.mark.parametrize('hint,enabled', [('auto', True), ('off', False)])
def test_english_hint_respects_disabled_setting(tmp_path, monkeypatch, hint, enabled):
    from codepulse.prompt import build_system_prompt

    monkeypatch.setenv('CODEPULSE_LANGUAGE_HINT', hint)
    provider = ScriptProvider([[TextDelta('It is ready.'), StreamEnd()]])
    engine = PermissionEngine(tmp_path, mode='bypassPermissions', user_dir=tmp_path / 'u')
    agent = Agent(provider, Registry(tmp_path), system=build_system_prompt(),
                  cwd=str(tmp_path), permission_engine=engine)
    run_agent(agent, Conversation([Message('user', 'What is the status?')]))
    assert ('The current request is in English.' in provider.requests[0].system.stable) == enabled


@pytest.mark.asyncio
async def test_adapter_error_is_not_retried_as_a_temporary_upstream_failure():
    from codepulse.llm.errors import LLMError, UpstreamError

    malformed = _chunk('stop', tool_calls=[NS(index=0, id='id', function=NS(name='read', arguments=1))])
    with pytest.raises(LLMError) as raised:
        await _stream([malformed])
    assert not isinstance(raised.value, UpstreamError)
