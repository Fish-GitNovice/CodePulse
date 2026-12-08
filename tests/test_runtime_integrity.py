"""Regression gates for the runtime audit: complete evidence and bounded work."""
import asyncio
from copy import deepcopy
import json
import math
import os
from types import SimpleNamespace

import pytest

from codepulse.compact import ContextManager, new_session_runtime
from codepulse.compact.manager import ContextCompactionError
from codepulse.compact.token import text_units
from codepulse.config import ProviderConfig
from codepulse.conversation import Conversation
from codepulse.llm import (ImageBlock, Message, Request, StreamEnd, TextDelta, ToolCallComplete,
                           ToolCallDelta, ToolCallStart, ToolResultBlock, ToolUseBlock, ThinkingBlock)
from codepulse.llm.errors import NetworkError, PromptTooLongError, ResponseIncompleteError
from codepulse.memory.automatic import AutomaticMemory, snapshot
from codepulse.stream_contract import initialState, reduce


class Summary:
    context_window = 200_000
    name = model = 'offline'

    def __init__(self):
        self.requests = []

    async def stream(self, request):
        self.requests.append(deepcopy(request))
        yield TextDelta('目标与约束、已核对证据、未完成工作；原文见归档。')
        yield StreamEnd()


def extend_tools(conversation, start):
    for index in range(start, start + 60):
        identity = f'read-{index}'
        conversation.add_assistant('核查', [ToolUseBlock(identity, 'read', {'path': f'{index}.txt'})],
                                   [ThinkingBlock('state', f'signed-{index}')])
        conversation.add_tool_results([ToolResultBlock(identity, f'EVIDENCE-{index} ' + '资料' * 6000)])


def test_one_active_task_can_compact_twice_without_losing_user_or_tool_pairs(tmp_path):
    conversation = Conversation()
    conversation.add_user('必须保留原格式，继续完成全部要求。',
                          images=[ImageBlock('image/png', 'cGl4ZWxz', 'original.png')],
                          attachment_context='原始文档的限制与验收标准')
    original = deepcopy(conversation.messages()[0])
    provider = Summary()
    runtime = new_session_runtime(tmp_path)
    manager = ContextManager(provider, runtime)

    async def check():
        for offset in (0, 60):
            extend_tools(conversation, offset)
            before = conversation.estimate_tokens()
            assert await manager.acompact(conversation, [], reason='auto')
            assert conversation.estimate_tokens() < before // 2
            anchors = [message for message in conversation.messages() if message.images]
            assert anchors == [original]
            calls = {call.tool_use_id for message in conversation.messages() for call in message.tool_uses}
            results = {r.tool_use_id for message in conversation.messages() for r in message.tool_results}
            assert calls == results
            assert conversation.messages()[-2].thinking_blocks[0].signature == f'signed-{offset + 59}'
        assert len(list((runtime.session_dir / 'compactions').glob('*.json'))) == 2
    asyncio.run(check())


@pytest.mark.parametrize('error', [PromptTooLongError, ResponseIncompleteError])
def test_summary_retry_covers_both_early_requirements_and_later_corrections(tmp_path, error):
    provider = Summary()
    manager = ContextManager(provider, new_session_runtime(tmp_path))
    requests = []

    async def summarize(text):
        requests.append(text)
        if len(requests) == 1:
            raise error('offline rejection')
        return text
    manager._summary_once = summarize
    messages = [Message('user', f'REQUIREMENT-{i}: exact constraint') for i in range(10)]
    result = asyncio.run(manager.request_summary(messages))
    assert len(requests) == 3
    assert all(f'REQUIREMENT-{i}:' in result for i in range(10))
    assert 'REQUIREMENT-0:' in requests[1] and 'REQUIREMENT-9:' in requests[2]


def test_partial_chunk_failure_never_replaces_history(tmp_path):
    provider = Summary()
    manager = ContextManager(provider, new_session_runtime(tmp_path))
    conversation = Conversation([Message('user', 'constraint-' + str(i) + 'x' * 10000) for i in range(15)])
    before = deepcopy(conversation.messages())
    attempts = 0
    async def summarize(text):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise PromptTooLongError('partition')
        if attempts == 2:
            return 'first half'
        raise RuntimeError('second half unavailable')
    manager._summary_once = summarize
    with pytest.raises(ContextCompactionError):
        asyncio.run(manager.acompact(conversation, []))
    assert conversation.messages() == before


@pytest.mark.parametrize('reason', ['cancelled', 'content_filter', 'tool_calls'])
def test_abnormal_summary_end_never_replaces_source_history(tmp_path, reason):
    class Interrupted(Summary):
        async def stream(self, request):
            yield TextDelta('only a partial summary')
            yield StreamEnd(stop_reason=reason)
    conversation = Conversation([Message('user', 'original constraints')])
    extend_tools(conversation, 0)
    before = deepcopy(conversation.messages())
    manager = ContextManager(Interrupted(), new_session_runtime(tmp_path))
    with pytest.raises(ContextCompactionError, match='未完整结束'):
        asyncio.run(manager.acompact(conversation, [], reason='manual'))
    assert conversation.messages() == before


def test_summary_uses_its_own_smaller_window_and_covers_oversized_single_turn(tmp_path):
    summary = Summary()
    summary.context_window = 8000
    manager = ContextManager(Summary(), new_session_runtime(tmp_path), summary_provider=summary)
    asyncio.run(manager.request_summary([Message('user', 'x' * 100000)]))
    assert manager.summary_output_budget == 2000
    assert len(summary.requests) > 1
    for request in summary.requests:
        assert text_units(request.messages[0].content) + text_units(request.system.stable) + request.max_output_tokens < 8000
    successful_text = ''.join(request.messages[0].content for request in summary.requests)
    assert successful_text.count('x') == 100000


@pytest.mark.parametrize('transient,expected', [(False, 1), (True, 3)])
def test_memory_initialization_failure_has_a_finite_retry_budget(tmp_path, monkeypatch, transient, expected):
    attempts = []
    def factory(config):
        attempts.append(config)
        raise NetworkError('temporary') if transient else ValueError('invalid config')
    service = AutomaticMemory(SimpleNamespace(), ProviderConfig('offline', 'openai', 'unused', 'main'), provider_factory=factory)
    real_sleep = asyncio.sleep
    async def fast_sleep(_):
        await real_sleep(0)
    monkeypatch.setattr('codepulse.memory.automatic.asyncio.sleep', fast_sleep)
    async def check():
        task = service.submit(Conversation([Message('user', '记住原格式')]))
        await task
        await real_sleep(.01)
        assert len(attempts) == expected
        assert service.task is task and service.last_error
        await service.close()
        assert service.pending is None
    asyncio.run(check())


def test_long_memory_input_retains_preference_windows_at_beginning_middle_and_end():
    text = '以后保留原格式。' + '背景资料' * 2000 + '请记住中间的纠正：用中文。' + '其他资料' * 2000 + '下次使用公制单位。'
    result = json.loads(snapshot(Conversation([Message('user', text)])))
    assert len(json.dumps(result, ensure_ascii=False)) < 60000
    assert all(value in result[0]['content'] for value in ('以后保留原格式', '用中文', '公制单位'))


def test_delivery_index_is_balanced_and_old_states_remain_replay_safe():
    start = {'t': 'turn.start', 'turnId': 'offline'}
    original = reduce(initialState, start)
    state = original
    first = {'t': 'text.delta', 'itemId': 'text', 'text': 'same'}
    state = reduce(state, first)
    checkpoint = state
    for _ in range(10000):
        state = reduce(state, {'t': 'text.delta', 'itemId': 'text', 'text': 'same'})
    assert state.blocks[0].buf == 'same' * 10001
    assert reduce(state, first) is state
    assert reduce(state, start) is state
    assert not original.blocks and checkpoint.blocks[0].buf == 'same'
    assert len(checkpoint.deliveries) == 2
    assert state.deliveries.root.height < 2 * math.log2(len(state.deliveries) + 1)


@pytest.mark.parametrize('upstream_id', [None, 'real-upstream-id'])
def test_missing_tool_ids_are_response_scoped_and_all_events_agree(upstream_id):
    from codepulse.llm.openai_compat_provider import OpenAICompatProvider
    from test_provider_tools import FakeStream
    async def check():
        provider = OpenAICompatProvider(ProviderConfig('offline', 'openai-compat', 'unused', 'main'))
        await provider._client.close()
        async def create(**kwargs):
            chunks = []
            for arguments, identity in [('{"path":', None), ('"file.txt"}', upstream_id)]:
                function = SimpleNamespace(name='read' if not chunks else '', arguments=arguments)
                delta = SimpleNamespace(content=None, tool_calls=[SimpleNamespace(index=0, id=identity, function=function)])
                chunks.append(SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=None)]))
            chunks[-1].choices[0].finish_reason = 'tool_calls'
            return FakeStream(chunks)
        provider._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        ids = []
        for _ in range(2):
            events = [event async for event in provider.stream(Request(messages=[Message('user', 'read')]))]
            complete = next(event for event in events if isinstance(event, ToolCallComplete))
            ids.append(complete.tool_id)
            assert complete.arguments == {'path': 'file.txt'}
            assert all(event.tool_id == complete.tool_id for event in events if isinstance(event, (ToolCallStart, ToolCallDelta)))
        assert ids[0] != ids[1] if upstream_id is None else ids == [upstream_id, upstream_id]
    asyncio.run(check())


def test_validation_cache_checks_content_even_if_size_and_mtime_are_unchanged(tmp_path, monkeypatch):
    from codepulse.documents import document_validation as validation
    path = tmp_path / 'answer.txt'
    path.write_text('first', encoding='utf-8')
    original = validation._validate_file
    calls = []
    def inspect(path, cancelled=None):
        calls.append(path.read_bytes())
        return original(path, cancelled)
    monkeypatch.setattr(validation, '_validate_file', inspect)
    first = validation.validate_file(path)
    first['checks'].clear()
    assert validation.validate_file(path)['checks']
    assert calls == [b'first']
    stamp = path.stat()
    path.write_text('other', encoding='utf-8')
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert validation.validate_file(path)['status'] == 'structure_valid'
    assert calls == [b'first', b'other']


def test_browser_snapshot_can_read_later_and_scoped_content_without_silent_page_drift(tmp_path):
    from codepulse.automation.browser import BrowserWorker
    worker = BrowserWorker(tmp_path)
    text = 'A' * 20000 + 'IMPORTANT LATER CONTENT'
    region = SimpleNamespace(aria_snapshot=lambda **_: text)
    page = SimpleNamespace(url='https://example.invalid/', title=lambda: 'offline', locator=lambda _: region)
    worker._page = lambda *args: ('page', page)
    worker._sync_pages = lambda *args: {'page': page}
    try:
        first = worker._snapshot('project')
        second = worker._snapshot('project', offset=first['next_offset'], snapshot_id=first['snapshot_id'])
        assert first['snapshot'] + second['snapshot'] == text
        assert second['next_offset'] is None
        region.aria_snapshot = lambda **_: 'changed'
        with pytest.raises(ValueError, match='变化'):
            worker._snapshot('project', offset=18000, snapshot_id=first['snapshot_id'])
        worker._locator = lambda *args: SimpleNamespace(aria_snapshot=lambda **_: 'scoped evidence')
        scoped = worker._snapshot('project', locator={'by': 'role', 'role': 'main', 'value': 'main'})
        assert scoped['snapshot'] == 'scoped evidence'
    finally:
        worker.executor.shutdown(wait=False)


def test_background_model_respects_its_window_and_the_connection_cap():
    from dataclasses import replace
    config = ProviderConfig('offline', 'openai-compat', 'fake', 'main', context_window=1_000_000)
    assert config.for_background_model('gpt-4o').context_window == 128_000
    assert replace(config, context_window=60_000).for_background_model('gpt-4o').context_window == 60_000
    assert config.for_background_model('main').context_window == 1_000_000


def test_result_fingerprint_cache_invalidates_arguments_and_content():
    from codepulse.compact.layer1 import _repeat_references
    messages = []
    for identity in ('first', 'second'):
        messages.extend([Message('assistant', '', tool_uses=[ToolUseBlock(identity, 'read', {'path': 'a'})]),
                         Message('user', '', tool_results=[ToolResultBlock(identity, 'evidence' * 2000)])])
    assert 'second' in _repeat_references(messages)
    messages[-2].tool_uses[0].input['path'] = 'b'
    assert not _repeat_references(messages)
    messages[-2].tool_uses[0].input['path'] = 'a'
    messages[-1].tool_results[0].content += 'changed'
    assert not _repeat_references(messages)


@pytest.mark.parametrize('time_budget', [False, True])
def test_desktop_event_drain_yields_without_loss_or_reordering(monkeypatch, time_budget):
    import queue
    from collections import deque
    from codepulse.desktop.chat import desktop_conversations as module
    from codepulse.desktop.desktop_events import CommandOutput
    received = []
    view = object.__new__(module.DesktopConversationView)
    ticks = [0]
    if time_budget:
        def clock():
            ticks[0] += .002
            return ticks[0]
    else:
        def clock():
            return 0
    monkeypatch.setattr(module, 'time', SimpleNamespace(monotonic=clock))
    view.window = SimpleNamespace(transcript=SimpleNamespace(_stream_batch=False), messages=queue.Queue(),
                                  session_runs=SimpleNamespace(replay=deque()),
                                  busy=False,
                                  _command_output=lambda text, error: received.append(text))
    for index in range(600):
        view.window.messages.put(CommandOutput(str(index)))
    view._drain()
    assert 0 < len(received) < 600
    assert len(received) <= (4 if time_budget else 256)
    assert not view.window.transcript._stream_batch
    while not view.window.messages.empty():
        view._drain()
    assert received == list(map(str, range(600)))
    view.window.messages.put(CommandOutput('failure'))
    def fail(*args):
        raise ValueError('render failure')
    view.window._command_output = fail
    with pytest.raises(ValueError, match='render failure'):
        view._drain()
    assert not view.window.transcript._stream_batch
    previous = view.window.transcript
    def switch_page(*args):
        view.window.transcript = SimpleNamespace(_stream_batch=False)
    view.window._command_output = switch_page
    view.window.messages.put(CommandOutput('new page'))
    view._drain()
    assert view.window.transcript is not previous
    assert not previous._stream_batch and not view.window.transcript._stream_batch


def test_validation_waiting_for_shared_work_can_be_cancelled(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import CancelledError, ThreadPoolExecutor
    from codepulse.documents import document_images, document_validation
    path = tmp_path / 'answer.txt'
    path.write_text('answer', encoding='utf-8')
    lock = threading.Lock()
    entered, cancelled = threading.Event(), threading.Event()
    original = document_images._acquire
    def acquire(lock, token):
        entered.set()
        original(lock, token)
    monkeypatch.setattr(document_images, '_acquire', acquire)
    monkeypatch.setattr(document_validation, '_VALIDATION_LOCKS', [lock])
    lock.acquire()
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(document_validation.validate_file, path, cancelled)
        assert entered.wait(3)
        cancelled.set()
        with pytest.raises(CancelledError):
            future.result(timeout=3)
    finally:
        cancelled.set()
        lock.release()
        pool.shutdown(wait=True)


def test_cancelled_mcp_removal_still_joins_its_connection_cleanup():
    from codepulse.mcp import MCPManager
    async def check():
        entered, release = asyncio.Event(), asyncio.Event()
        closed = []
        async def close():
            entered.set()
            await release.wait()
            closed.append(True)
        manager = MCPManager([])
        manager.clients['local'] = SimpleNamespace(close=close)
        removing = asyncio.create_task(manager.disconnect('local'))
        await entered.wait()
        removing.cancel()
        await asyncio.sleep(0)
        assert not removing.done() and not closed
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await removing
        assert closed == [True] and not manager.clients
    asyncio.run(check())


@pytest.mark.parametrize('failed', [False, True])
def test_tui_waits_for_turn_cleanup_before_becoming_idle(failed, tmp_path):
    from codepulse.agent import Event
    from codepulse.tui.stream import consume_stream
    async def check():
        entered, release = asyncio.Event(), asyncio.Event()
        closed, finished = [], []
        async def flush():
            pass
        async def run(*args, **kwargs):
            try:
                yield Event(err=ValueError('failed')) if failed else Event(done=True)
            finally:
                entered.set()
                await release.wait()
                closed.append(True)
        def finish(*args, **kwargs):
            assert closed == [True]
            finished.append(True)
        app = SimpleNamespace(
            session_controller=SimpleNamespace(flush_checkpoints=flush, create_agent=lambda *a, **k: SimpleNamespace(), run=run),
            agent_system_prompt=lambda: '', team_mgr=None, coordinator_mode=False,
            provider=None, registry=None, version='', effective_cwd=lambda: str(tmp_path),
            cwd=tmp_path, user_config_path=tmp_path / 'user-config.yaml',
            preferences=SimpleNamespace(max_iterations=1), permission_engine=None,
            permission_prompt=None, on_loop_complete=None, active_skills=None,
            hook_engine=None, team_tool_filter=None, active_cwd='', turn_mode=None,
            _session_closing=False, first_output_at=None,
            finish_with_error=finish, finish_with_success=finish,
        )
        task = asyncio.create_task(consume_stream(app))
        await asyncio.wait_for(entered.wait(), 2)
        assert not task.done() and not finished
        release.set()
        await asyncio.wait_for(task, 2)
        assert finished == [True]
    asyncio.run(check())
