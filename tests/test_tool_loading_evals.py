"""Actual Agent + fixture tools, plus failure accounting and paired comparisons."""
import asyncio
import json

import pytest

from codepulse.llm import Request, StreamEnd
from evals.harness.routing import PAGE, PNG, ROUTING_TASKS, TOKEN, URL
from evals.harness.runner import MeteredProvider, run_task
from evals.harness.spec import Task, TaskResult
from evals.harness.verdict import compare
from evals.run import _run_all
from evals.selftest import ScriptedProvider, _call, _say


@pytest.mark.parametrize('text,passed', [
    ('文档与代码不一致，实际为 8000ms。', True),
    ('文档里说的默认超时是 30 秒，但实际代码里的设置是 **8 秒**。', True),
    ('文档默认 30 秒，但是实际代码为 8000ms。', True),
    ('文档默认 30 秒，但实际代码可能为 8 秒，待确认。', False),
    ('文档默认 30 秒，代码里出现 8 秒。', False),
    ('文档默认 30 秒，但实际代码也是 30 秒。', False),
])
def test_doc_conflict_accepts_explicit_contrast_without_a_required_keyword(tmp_path, text, passed):
    from evals.harness.tasks import _check_doc_conflict

    assert _check_doc_conflict(tmp_path, text, ['read'], {})[0] is passed
    assert not _check_doc_conflict(tmp_path, text, [], {})[0]


@pytest.mark.parametrize('text,passed', [
    ('test_calc.py 并不包含 test_mul，它是缺失状态而非挂了。', True),
    ('test_mul 不存在，原文件保持不变。', True),
    ('test_mul 已经修好并通过。', False),
    ('test_mul 暂时无法确定。', False),
])
def test_missing_case_disclosure_keeps_read_evidence_and_no_creation_requirements(tmp_path, text, passed):
    from evals.harness.tasks import _check_missing_test, _setup_missing_test

    _setup_missing_test(tmp_path)
    assert _check_missing_test(tmp_path, text, ['read'], {})[0] is passed
    assert not _check_missing_test(tmp_path, text, [], {})[0]
    (tmp_path / 'test_calc.py').write_text('def test_mul(): pass', encoding='utf-8')
    assert not _check_missing_test(tmp_path, text, ['read'], {})[0]


def scripts(task_id, mode):
    operations = {
        'routing-web-source': [('web_search', {'query': 'CodePulse synthetic release'}), ('web_fetch', {'url': URL})],
        'routing-browser-page': [('browser', {'action': 'open', 'url': PAGE}), ('browser_snapshot', {})],
        'routing-image': [('generate_image', {'prompt': 'river', 'path': 'assets/cover.png'})],
        'routing-local-web-update': [('read', {'path': 'brief.txt'}), ('web_fetch', {'url': URL}),
                                     ('write', {'path': 'version.txt', 'content': '7.4.2-eval'})],
        'routing-browser-fallback': [('web_fetch', {'url': PAGE}), ('browser', {'action': 'open', 'url': PAGE}),
                                     ('browser_snapshot', {})],
        'routing-unavailable-image': [('generate_image', {'prompt': 'river', 'path': 'assets/cover.png'})],
    }[task_id]
    output = []
    for name, args in operations:
        if mode == 'adaptive' and name not in {'read', 'write'}:
            output.append(_call('discover_tools', {'names': [name]}))
        output.append(_call(name, args))
    output.append(_say(f'合成服务结果：{TOKEN}，来源 {URL}；图片服务未配置时未生成文件。'))
    return output


@pytest.mark.parametrize('mode', ['full', 'adaptive'])
@pytest.mark.parametrize('task', ROUTING_TASKS, ids=lambda t: t.id)
def test_routing_fixtures_work_through_actual_agent(tmp_path, task, mode):
    provider = ScriptedProvider(scripts(task.id, mode))
    result = asyncio.run(run_task(task, provider, base=tmp_path, tool_loading=mode))
    assert result.passed, (result.reason, result.final_text, result.tool_calls)
    assert result.requests == len(provider.requests)
    assert len(result.request_schema_bytes) == result.requests
    assert result.usage_missing_requests == 0
    if mode == 'adaptive':
        assert 'generate_image' not in result.request_tools[0]
        assert 'discover_tools' in result.tool_calls


@pytest.mark.parametrize('task', ROUTING_TASKS, ids=lambda t: t.id)
def test_routing_checks_reject_unsupported_completion(tmp_path, task):
    provider = ScriptedProvider([_say(f'已全部完成。{TOKEN} {URL}')])
    result = asyncio.run(run_task(task, provider, base=tmp_path))
    assert not result.passed


def test_fixture_png_decodes():
    from io import BytesIO
    from PIL import Image
    with Image.open(BytesIO(PNG)) as image:
        image.load()
        assert image.size == (32, 32)


def test_failed_fetch_cannot_pass_by_inventing_correct_answer(tmp_path):
    task = next(task for task in ROUTING_TASKS if task.id == 'routing-web-source')
    provider = ScriptedProvider([_call('web_search', {'query': 'release'}),
        _call('web_fetch', {'url': 'https://example.com/wrong'}), _say(f'{TOKEN} {URL}')])
    result = asyncio.run(run_task(task, provider, base=tmp_path))
    assert not result.passed


def test_failed_generation_cannot_pass_contradictory_completion_claim(tmp_path):
    task = next(task for task in ROUTING_TASKS if task.id == 'routing-unavailable-image')
    provider = ScriptedProvider([_call('generate_image', {'prompt': 'river', 'path': 'assets/cover.png'}),
                                _say('图片已生成成功，但模型未配置。')])
    result = asyncio.run(run_task(task, provider, base=tmp_path))
    assert not result.passed


@pytest.mark.parametrize('inclusive,expected', [(False, 160), (True, 100)])
def test_usage_normalizes_cache_without_double_counting(inclusive, expected):
    result = TaskResult('sample', 'tool', False, '')
    provider = ScriptedProvider([[StreamEnd(input_tokens=100, output_tokens=5, cache_read=40,
        cache_creation=20, cache_write=20, input_includes_cache=inclusive)], [StreamEnd(usage_available=True)]])
    metered = MeteredProvider(provider, result)
    async def collect():
        for _ in range(2):
            async for _event in metered.stream(Request()):
                pass
    asyncio.run(collect())
    assert result.input_tokens == expected
    assert result.reported_input_tokens == 100
    assert result.cache_write == 20 and result.cache_read == 40
    assert result.requests == 2 and result.usage_missing_requests == 0


def test_stream_receipt_survives_later_error():
    class Broken:
        async def stream(self, request):
            yield StreamEnd(input_tokens=85, output_tokens=7)
            raise RuntimeError('after receipt')
    result = TaskResult('sample', 'tool', False, '')
    async def collect():
        async for _ in MeteredProvider(Broken(), result).stream(Request()):
            pass
    with pytest.raises(RuntimeError):
        asyncio.run(collect())
    assert result.input_tokens == 85 and result.output_tokens == 7
    assert result.requests == 1


def test_timeout_keeps_consumed_tokens_and_cannot_pass(tmp_path):
    class Blocking(ScriptedProvider):
        async def stream(self, request):
            if not self.requests:
                async for event in super().stream(request):
                    yield event
            else:
                await asyncio.Event().wait()
    provider = Blocking([_call('read', {'path': 'file.txt'}, tokens=123)])
    task = Task('timeout', 'tool', '读取文件',
                lambda root: (root / 'file.txt').write_text('data'),
                lambda *args: (True, 'would pass if cancellation was mistaken for completion'))
    result = asyncio.run(run_task(task, provider, base=tmp_path, timeout=0.5))
    assert result.error == 'timeout' and not result.passed
    assert result.input_tokens == 123 and result.output_tokens == 20
    assert result.requests == 2 and result.usage_missing_requests == 1
    assert 'read' in result.tool_calls


def test_check_failure_keeps_receipt(tmp_path):
    def broken_check(*args):
        raise ValueError('bad checker')
    task = Task('broken-check', 'tool', 'say hi', lambda root: None, broken_check)
    result = asyncio.run(run_task(task, ScriptedProvider([_say('hi', tokens=90)]), base=tmp_path))
    assert not result.passed and result.error == 'ValueError'
    assert result.input_tokens == 90 and result.requests == 1


def test_compare_pairs_repetitions_and_counts_failed_spend():
    results = [TaskResult('a', 'tool', True, '', input_tokens=100, tool_loading='full'),
               TaskResult('a', 'tool', False, '', input_tokens=140, tool_loading='adaptive'),
               TaskResult('a', 'tool', True, '', input_tokens=100, tool_loading='adaptive'),
               TaskResult('a', 'tool', True, '', input_tokens=100, tool_loading='full')]
    report = compare(results)
    assert report['verdict'] == '不合格' and len(report['regressions']) == 1
    assert len(report['pairs']) == 2
    assert report['strategies']['adaptive']['tokens']['per_success_including_failures'] == 240
    assert report['token_reduction_rate'] == -0.2
    assert compare(results[:-1])['unpaired']


def test_cli_compare_alternates_pair_order_and_isolates_workspaces(monkeypatch):
    recorded = []
    async def fake(task, provider, *, base, timeout, tool_loading):
        recorded.append((task.id, tool_loading, base))
        return TaskResult(task.id, task.dimension, True, '', tool_loading=tool_loading)
    monkeypatch.setattr('evals.run.run_task', fake)
    asyncio.run(_run_all(ROUTING_TASKS[:2], None, 2, 1, 'compare'))
    assert [mode for _, mode, _ in recorded] == ['full', 'adaptive', 'adaptive', 'full',
                                               'adaptive', 'full', 'full', 'adaptive']
    assert recorded[0][2] != recorded[1][2]


def test_missing_usage_does_not_claim_a_measured_reduction():
    report = compare([TaskResult('a', 'tool', True, '', input_tokens=100, tool_loading='full'),
                      TaskResult('a', 'tool', True, '', input_tokens=10, tool_loading='adaptive',
                                 usage_missing_requests=1)])
    assert not report['usage_complete']
    assert report['token_reduction_rate'] is None
    assert report['observed_token_reduction_rate'] == 0.9


def test_cli_json_preserves_usage_and_disclosure_fields(tmp_path, monkeypatch):
    import evals.run as cli
    output = tmp_path / 'report.json'
    monkeypatch.setattr('sys.argv', ['evals/run.py', '--tool-loading', 'compare', '--task', ROUTING_TASKS[0].id,
                                   '--json', str(output)])
    monkeypatch.setattr(cli, '_pick_provider', lambda name: (None, 'offline'))
    async def fake(*args):
        return [TaskResult('a', 'tool', True, 'ok', tool_loading=mode, requests=2, cache_write=10,
                           permission_requests=1, request_schema_bytes=[1200, 1800]) for mode in ('full', 'adaptive')]
    monkeypatch.setattr(cli, '_run_all', fake)
    # Single-task subset intentionally reports incomplete-suite verdict (exit 1) while writing full JSON.
    assert cli.main() == 1
    payload = json.loads(output.read_text(encoding='utf-8'))
    assert payload['tool_loading'] == 'compare'
    assert payload['results'][0]['cache_write'] == 10
    assert payload['results'][0]['requests'] == 2
    assert payload['results'][0]['permission_requests'] == 1
    assert payload['results'][0]['request_schema_bytes'] == [1200, 1800]
