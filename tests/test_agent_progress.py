import asyncio

import pytest

from codepulse.agent import Agent
from codepulse.agent.progress import ToolProgress
from codepulse.conversation import Conversation
from codepulse.llm import Request, StreamEnd, TextDelta, ToolCallComplete, ToolResultBlock
from codepulse.tool import new_default_registry


def observation(tracker, name='read', value='same', path='a'):
    call = ToolCallComplete('id', name, {'path': path})
    return tracker.observe([call], [ToolResultBlock('id', value)])


def test_repeated_and_alternating_checks_count_but_new_evidence_resets():
    tracker = ToolProgress()
    assert observation(tracker) == 0
    assert observation(tracker, path='b') == 0
    assert observation(tracker) == 1
    assert observation(tracker, path='b') == 2
    assert observation(tracker) == 3
    assert observation(tracker, value='changed') == 0
    assert observation(tracker, name='write', value='written') == 0


def test_task_status_polling_is_not_a_stalled_task():
    tracker = ToolProgress()
    for _ in range(10):
        assert observation(tracker, name='TaskGet') == 0


def test_progress_update_requires_fresh_success_not_retries_or_polling():
    tracker = ToolProgress()
    assert not tracker.has_new_result
    observation(tracker)
    assert tracker.has_new_result
    observation(tracker)
    assert not tracker.has_new_result
    observation(tracker, name='TaskGet', value='pending')
    assert not tracker.has_new_result
    tracker.observe([ToolCallComplete('id', 'read', {'path': 'b'})], [ToolResultBlock('id', 'missing', True)])
    assert not tracker.has_new_result
    observation(tracker, value='changed')
    assert tracker.has_new_result
    observation(tracker, name='update_plan', value='step completed')
    assert not tracker.has_new_result
    observation(tracker, name='search', value='same match', path='first')
    assert tracker.has_new_result
    observation(tracker, name='search', value='same match', path='second')
    assert not tracker.has_new_result


def test_cache_receipt_does_not_cancel_a_fresh_result_in_the_same_batch():
    tracker = ToolProgress()
    tracker.observe(
        [ToolCallComplete('1', 'read', {'path': 'a'}), ToolCallComplete('2', 'read', {'path': 'b'})],
        [ToolResultBlock('1', 'new evidence'), ToolResultBlock('2', '{"code":"already_read","content":"cached"}')],
    )
    assert tracker.has_new_result


def test_preview_retries_cannot_be_reset_by_unrelated_successes():
    tracker = ToolProgress()
    for index in range(6):
        call = ToolCallComplete(str(index), 'open_preview', {'url': f'http://localhost:{8000+index}/game.html'})
        tracker.observe([call], [ToolResultBlock(str(index), f'changed failure {index}', True)])
        observation(tracker, name='read', value=f'log {index}')
        if index == 2:
            assert '不要继续只换端口' in tracker.continuation_reminder()
    assert tracker.stalled
    observation(tracker, name='start_preview', value='ready')
    assert not tracker.stalled and tracker.preview_failures == 0


def test_local_http_probe_success_resets_preview_failures_but_launch_does_not():
    tracker = ToolProgress()
    for index in range(3):
        call = ToolCallComplete(f'p-{index}', 'run', {'command': 'curl -sS http://127.0.0.1:8000/'})
        tracker.observe([call], [ToolResultBlock(f'p-{index}', f'connection refused {index}', True)])
    assert tracker.preview_failures == 3
    # 启动服务器本身退出码 0 不能算服务探活成功
    launch = ToolCallComplete('launch', 'run', {'command': 'python -m http.server 8000'})
    tracker.observe([launch], [ToolResultBlock('launch', 'started', False)])
    assert tracker.preview_failures == 3
    # 真正的本机 HTTP 探活成功应清零 preview_failures，避免长任务分散失败累加判停
    probe_ok = ToolCallComplete('ok', 'run', {'command': 'curl -sS http://127.0.0.1:8000/'})
    tracker.observe([probe_ok], [ToolResultBlock('ok', 'HTTP 200 OK', False)])
    assert tracker.preview_failures == 0 and not tracker.stalled


class RepeatingProvider:
    name = model = 'offline'
    context_window = 128000

    def __init__(self, recover=False):
        self.requests = []
        self.recover = recover

    async def stream(self, request: Request):
        self.requests.append(request)
        index = len(self.requests)
        if not request.tools:
            # Even a provider ignoring the empty tool list must not execute it.
            yield TextDelta('无法推进，文件内容没有变化。')
            yield ToolCallComplete('ignored', 'write', {'path': 'must-not-write', 'content': 'bad'})
        elif self.recover and index == 5:
            yield TextDelta('根据文件内容，已经找到原因。')
        else:
            yield TextDelta('你好！先检查当前状态。')
            yield ToolCallComplete(str(index), 'read', {'path': 'a.txt'})
        raw_calls = [{'type': 'function_call', 'call_id': 'ignored', 'name': 'write',
                      'arguments': '{"path":"must-not-write","content":"bad"}'}] if not request.tools else []
        yield StreamEnd(stop_reason='end_turn' if self.recover and index == 5 else 'tool_calls',
                        response_items=raw_calls)


def run_agent(tmp_path, recover=False):
    (tmp_path/'a.txt').write_text('unchanged', encoding='utf-8')
    conv = Conversation()
    conv.add_user('检查文件并解释原因')
    provider = RepeatingProvider(recover)
    async def collect():
        return [event async for event in Agent(provider, new_default_registry(tmp_path), 'system').run(conv)]
    return conv, provider, asyncio.run(collect())


def test_no_progress_gets_recovery_then_tool_free_conclusion(tmp_path):
    conv, provider, events = run_agent(tmp_path)
    # 7 个工具轮 + 1 个收尾轮：第 2 次读取拿到的是 read 缓存的 already_read
    # 回执（与首次内容不同，算一条新证据），从第 3 轮起才算停顿，累计 5 轮后停。
    assert len(provider.requests) == 8
    reminded = [index for index, request in enumerate(provider.requests) if '任务没有推进' in (request.reminder or '')]
    assert len(reminded) == 1 and reminded[0] < len(provider.requests) - 1
    assert provider.requests[-1].tools == []
    assert events[-1].done and events[-1].stop_reason == 'no_progress'
    assert not any(event.err for event in events)
    assert not (tmp_path/'must-not-write').exists()
    calls = [call.tool_use_id for message in conv.history for call in message.tool_uses]
    results = [result.tool_use_id for message in conv.history for result in message.tool_results]
    assert calls == results
    assert conv.history[-1].turn_status == 'blocked'
    assert not conv.history[-1].response_items
    assert all('工具续接' not in message.content for message in conv.history)


def test_model_can_recover_without_forced_stop(tmp_path):
    conv, provider, events = run_agent(tmp_path, recover=True)
    assert len(provider.requests) == 5
    assert events[-1].outcome == 'answered'
    assert conv.history[-1].content == '根据文件内容，已经找到原因。'


def test_stalled_run_to_completion_reports_failure(tmp_path):
    (tmp_path/'a.txt').write_text('unchanged', encoding='utf-8')
    conv = Conversation()
    agent = Agent(RepeatingProvider(), new_default_registry(tmp_path), 'system')
    with pytest.raises(RuntimeError, match='停止重复执行'):
        asyncio.run(agent.run_to_completion(conv, '检查文件'))


def test_parallel_same_failures_count_once_per_round_and_lru_evicts_stalest():
    tracker = ToolProgress()
    calls = [
        ToolCallComplete('a', 'web_fetch', {'url': 'https://example.invalid/a'}),
        ToolCallComplete('b', 'web_fetch', {'url': 'https://example.invalid/a'}),
    ]
    results = [
        ToolResultBlock('a', 'timed out', True),
        ToolResultBlock('b', 'timed out', True),
    ]
    tracker.observe(calls, results)
    assert tracker.repeated_failures == 1

    # Re-hit key 'a' while 32 entries are cached (a + 31 others): LRU eviction must keep 'a'.
    for index in range(31):
        c = ToolCallComplete(f'u-{index}', 'web_fetch', {'url': f'https://host-{index}.invalid/p'})
        tracker.observe([c], [ToolResultBlock(c.tool_id, f'err {index}', True)])
    assert len(tracker.failure_counts) == 32
    tracker.observe([ToolCallComplete('a2', 'web_fetch', {'url': 'https://example.invalid/a'})],
                    [ToolResultBlock('a2', 'timed out', True)])
    c_extra = ToolCallComplete('extra', 'web_fetch', {'url': 'https://extra.invalid/p'})
    tracker.observe([c_extra], [ToolResultBlock('extra', 'extra err', True)])
    assert len(tracker.failure_counts) == 32
    # Key for 'a' had count 2 after its second hit and must survive eviction of older keys.
    assert max(tracker.failure_counts.values()) == 2


def test_sustained_independent_progress_decays_stale_failures():
    tracker = ToolProgress()
    for index in range(3):
        tracker.observe([ToolCallComplete(f'f-{index}', 'web_fetch', {'url': 'https://flaky.invalid'})],
                        [ToolResultBlock(f'f-{index}', 'timed out', True)])
    assert tracker.repeated_failures == 3
    for step in range(6):
        tracker.observe([ToolCallComplete(f'w-{step}', 'write', {'path': f'out-{step}.txt'})],
                        [ToolResultBlock(f'w-{step}', f'saved {step}', False)])
    assert not tracker.failure_counts
    assert not tracker.stalled


def test_repeated_failures_with_new_edits_avoid_early_stall_but_hit_global_cap():
    tracker = ToolProgress()
    for step in range(5):
        calls = [
            ToolCallComplete(f'w-{step}', 'write', {'path': f'f-{step}.py', 'content': f'v{step}'}),
            ToolCallComplete(f'r-{step}', 'run', {'command': 'pytest'}),
        ]
        results = [
            ToolResultBlock(f'w-{step}', f'saved {step}', False),
            ToolResultBlock(f'r-{step}', '{"exit_code": 1, "stderr": "AssertionError", "stdout": ""}', True),
        ]
        tracker.observe(calls, results)
    assert tracker.repeated_failures < 5
    assert not tracker.stalled

    # Even with continuous edits, hitting the global cap (10) still stops infinite loops.
    for step in range(5, 10):
        calls = [
            ToolCallComplete(f'w-{step}', 'write', {'path': f'f-{step}.py', 'content': f'v{step}'}),
            ToolCallComplete(f'r-{step}', 'run', {'command': 'pytest'}),
        ]
        results = [
            ToolResultBlock(f'w-{step}', f'saved {step}', False),
            ToolResultBlock(f'r-{step}', '{"exit_code": 1, "stderr": "AssertionError", "stdout": ""}', True),
        ]
        tracker.observe(calls, results)
    assert tracker.stalled


def test_identical_task_polling_eventually_warns_and_stalls():
    tracker = ToolProgress()
    call = ToolCallComplete('poll', 'TaskGet', {'id': 'bg-1'})
    for step in range(25):
        stale = tracker.observe([call], [ToolResultBlock('poll', 'running')])
        assert stale == 0
        if step < 12:
            assert not tracker.stalled
    assert tracker.stalled

    # New polling evidence resets the polling streak.
    tracker.observe([call], [ToolResultBlock('poll', 'completed')])
    assert tracker.poll_rounds == 0 and not tracker.stalled


def test_agent_reads_required_file_after_five_optional_misses(tmp_path):
    import asyncio
    from codepulse.agent import Agent
    from codepulse.conversation import Conversation
    from codepulse.llm import StreamEnd, TextDelta
    from codepulse.tool import new_default_registry

    (tmp_path / 'required.txt').write_text('REQUIRED_CONTENT_OK', encoding='utf-8')
    seen_tools = []
    step = {'index': 0}

    class Provider:
        name, model, context_window = 'offline', 'test-model', 128_000

        async def stream(self, request):
            idx = step['index']
            step['index'] += 1
            seen_tools.append({t['name'] for t in request.tools})
            if idx < 5:
                yield ToolCallComplete(f'opt-{idx}', 'read', {'path': f'optional_{idx}.txt'})
                yield StreamEnd(stop_reason='tool_calls')
            elif idx == 5:
                assert 'read' in seen_tools[-1]
                assert 'find' not in seen_tools[-1] and 'search' not in seen_tools[-1]
                yield ToolCallComplete('req', 'read', {'path': 'required.txt'})
                yield StreamEnd(stop_reason='tool_calls')
            else:
                assert any('REQUIRED_CONTENT_OK' in r.content for m in request.messages for r in m.tool_results)
                yield TextDelta('已读取必要文件 required.txt。')
                yield StreamEnd()

    conv = Conversation()
    conv.add_user('检查 5 个可选文件，最后读取 required.txt。')
    agent = Agent(Provider(), new_default_registry(tmp_path), 'system', cwd=str(tmp_path))

    async def collect():
        return [ev async for ev in agent.run(conv)]

    events = asyncio.run(collect())
    assert events[-1].outcome == 'answered'
    assert '已读取必要文件' in conv.history[-1].content


def test_search_miss_with_new_command_result_does_not_stall(tmp_path):
    import asyncio
    from codepulse.agent import Agent
    from codepulse.conversation import Conversation
    from codepulse.llm import StreamEnd, TextDelta
    from codepulse.permission import PermissionEngine
    from codepulse.tool import new_default_registry

    step = {'index': 0}

    class Provider:
        name, model, context_window = 'offline', 'test-model', 128_000

        async def stream(self, request):
            idx = step['index']
            step['index'] += 1
            if idx < 7:
                yield ToolCallComplete(f's-{idx}', 'search', {'pattern': f'NO_SUCH_TOKEN_{idx}'})
                yield ToolCallComplete(f'r-{idx}', 'run', {'command': f'echo progress-{idx}'})
                yield StreamEnd(stop_reason='tool_calls')
            else:
                yield TextDelta('全部独立命令已取得新结果。')
                yield StreamEnd()

    conv = Conversation()
    conv.add_user('每轮同时搜索和运行独立命令，最后汇总。')
    agent = Agent(
        Provider(),
        new_default_registry(tmp_path),
        'system',
        cwd=str(tmp_path),
        permission_engine=PermissionEngine(tmp_path, mode='bypassPermissions', user_dir=tmp_path / 'u'),
    )

    async def collect():
        return [ev async for ev in agent.run(conv)]

    events = asyncio.run(collect())
    assert events[-1].outcome == 'answered'
    assert events[-1].stop_reason != 'no_progress'
    run_results = [r for m in conv.history for r in m.tool_results if r.tool_use_id.startswith('r-')]
    assert len(run_results) == 7 and all(not r.is_error and 'progress-' in r.content for r in run_results)
    assert not any('停止重复执行' in (ev.notice or '') for ev in events)
