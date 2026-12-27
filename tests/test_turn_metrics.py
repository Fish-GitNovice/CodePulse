"""Additive estimates, safe diagnostics and cross-session aggregation."""
import json
import math
import time

import pytest

from codepulse.compact.token import estimate_request, request_overhead, usage_categories
from codepulse.conversation import Conversation
from codepulse.llm import Message, Request, StreamEnd, System, TextDelta
from codepulse.metrics import CATEGORIES, report
from codepulse.request_trace import TurnTrace
from test_backend_chain import Provider, agent_for


@pytest.mark.parametrize('anchored', [False, True])
@pytest.mark.parametrize('skill', [False, True])
def test_categories_add_up_and_do_not_double_count_skill(anchored, skill):
    conv = Conversation()
    conv.add_user('中文和 English 历史消息' * 20)
    request = Request(messages=conv.messages(), system=System('系统指令' * 40, '环境信息' * 30),
                      reminder='当前轮次提醒' * 20,
                      tools=[{'name': 'read', 'input_schema': {'type': 'object'}}])
    if skill:
        request.messages.insert(0, Message('user', '技能指引' * 50))
    if anchored:
        conv.update_usage(12_000, messages=request.messages, request_overhead_tokens=request_overhead(request))
    result = usage_categories(request, conv, skill_message=skill)
    assert set(result) == set(CATEGORIES)
    assert sum(result.values()) == estimate_request(request, conv)
    assert all(type(value) is int and value >= 0 for value in result.values())
    assert (result['skill_block'] > 0) == skill
    assert result['history'] > 0 and result['tools'] > 0 and result['reminder'] > 0


def test_small_provider_anchor_cannot_produce_negative_categories():
    conv = Conversation()
    request = Request(system=System('x' * 4000, 'env'), reminder='reminder')
    conv.update_usage(1, request_overhead_tokens=request_overhead(request))
    result = usage_categories(request, conv)
    assert sum(result.values()) == 1
    assert all(value >= 0 for value in result.values())


@pytest.mark.parametrize('total', [0, 1, 17, 100_000])
def test_precomputed_estimate_is_reused_for_empty_and_populated_requests(monkeypatch, total):
    def unexpected_estimate(*args):
        raise AssertionError('request was already estimated')
    monkeypatch.setattr('codepulse.compact.token.estimate_request', unexpected_estimate)
    for request in (Request(), Request(messages=[Message('user', 'evidence')],
                                      system=System('policy', 'env'), reminder='reminder')):
        result = usage_categories(request, Conversation(), estimated_total=total)
        assert sum(result.values()) == total and min(result.values()) >= 0


def test_negative_category_weight_cannot_create_negative_tokens():
    from codepulse.compact.token import _allocate
    assert _allocate(10, {'negative': -1, 'positive': 1}) == {'negative': 0, 'positive': 10}
    assert _allocate(-1, {'positive': 1}) == {'positive': 0}


def test_trace_and_metrics_exclude_unknown_category_values_and_task_content(tmp_path):
    secret = 'DO_NOT_PERSIST_TASK_CONTENT'
    request = Request(messages=[Message('user', secret)], system=System(secret),
                      usage_by_category={'history': 100, 'system': 20, secret: 999, 'tools': secret})
    trace = TurnTrace(tmp_path / 'session', metrics_directory=tmp_path / 'metrics', turn_id='../a')
    record = trace.begin(request, 1)
    record('response', input_tokens=100, output_tokens=10, cache_read=80, input_includes_cache=True,
           usage_available=True)
    trace.write('tool_result', is_error=True)
    trace.write('compaction', duration_ms=10)
    trace.write('outcome', outcome='blocked', stop_reason='turn_deadline', iterations=2, retries=1, duration_ms=400)
    paths = list((tmp_path / 'metrics').glob('*.json'))
    assert len(paths) == 1
    assert secret not in paths[0].read_text(encoding='utf-8') + trace.path.read_text(encoding='utf-8')
    item = json.loads(paths[0].read_text(encoding='utf-8'))
    assert item['input_tokens'] == 100 and item['output_tokens'] == 10
    assert item['context_estimate'] == {'history': 100, 'system': 20}
    assert item['tool_errors'] == 1 and item['compactions'] == 1
    # Re-emitting a terminal record cannot count the turn twice.
    trace.write('outcome', outcome='blocked', stop_reason='turn_deadline', iterations=2)
    assert len(list((tmp_path / 'metrics').glob('*.json'))) == 1


def test_report_windows_concurrent_sessions_and_corrupt_records(tmp_path):
    now = time.time()
    for index, age in enumerate([0, 1, 8]):
        trace = TurnTrace(tmp_path / str(index), metrics_directory=tmp_path / 'metrics')
        record = trace.begin(Request(usage_by_category={'history': index + 1}), index + 1)
        record('response', input_tokens=20, cache_read=80, usage_available=True, input_includes_cache=False)
        # A missing receipt belongs to a separate request. Re-observing
        # the same response must not double its input tokens.
        record('response', input_tokens=20, cache_read=80, usage_available=True, input_includes_cache=False)
        second = trace.begin(Request(), index + 1)
        second('response', usage_available=False)
        trace.write('outcome', outcome='answered', iterations=index + 1, duration_ms=100 * (index + 1))
        path = tmp_path / 'metrics' / trace.metrics.filename
        item = json.loads(path.read_text(encoding='utf-8'))
        item['finished_at'] = now - age * 86400
        path.write_text(json.dumps(item), encoding='utf-8')
    (tmp_path / 'metrics' / 'broken.json').write_text('{', encoding='utf-8')
    (tmp_path / 'metrics' / 'oversized.json').write_text('x' * 40_000, encoding='utf-8')
    result = report(tmp_path / 'metrics', now=now)
    assert result['turns'] == 2 and result['skipped_files'] == 2
    assert result['stop_rates']['no_progress'] == 0
    assert result['totals']['input_tokens'] == 200
    assert result['totals']['responses'] == result['totals']['requests'] == 4
    assert result['totals']['usage_unavailable'] == 2
    assert result['distribution']['iterations'] == {'samples': 2, 'p50': 1.5, 'p95': 2}
    assert result['context_estimate']['history']['p50'] == 1.5
    assert report(tmp_path / 'missing')['turns'] == 0
    for days in [0, -1, math.inf, math.nan]:
        with pytest.raises(ValueError):
            report(tmp_path, days=days)


def test_real_agent_emits_estimates_and_persists_a_summary(tmp_path):
    import asyncio
    agent = agent_for(tmp_path, Provider([[TextDelta('结果'), StreamEnd(input_tokens=100, output_tokens=4, usage_available=True)]]))
    conv = Conversation(); conv.add_user('测试')
    async def run():
        return [event async for event in agent.run(conv)]
    events = asyncio.run(run())
    estimates = [event for event in events if event.usage_by_category]
    assert estimates and all(sum(event.usage_by_category.values()) == event.context_used for event in estimates)
    result = report(tmp_path / '.codepulse' / 'metrics' / 'turns')
    assert result['turns'] == 1 and result['outcomes'] == {'answered': 1}
    assert result['totals']['input_tokens'] == 100


def test_metrics_failure_does_not_abort_diagnostic_flow(tmp_path):
    blocker = tmp_path / 'blocker'; blocker.write_text('file')
    trace = TurnTrace(tmp_path / 'trace', metrics_directory=blocker)
    trace.write('outcome', outcome='answered')
    assert trace.path.exists()


def test_metrics_preserves_answered_completion_status(tmp_path):
    trace = TurnTrace(tmp_path / 'session', metrics_directory=tmp_path / 'metrics', turn_id='ans-1')
    trace.write('outcome', outcome='answered', completion_status='answered', iterations=1, duration_ms=50)
    record = json.loads((tmp_path / 'metrics' / trace.metrics.filename).read_text(encoding='utf-8'))
    assert record['completion_status'] == 'answered'
