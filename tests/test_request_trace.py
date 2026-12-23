import json

from codepulse.llm import Message, Request, System
from codepulse.request_trace import TurnTrace, effective_generation, record_transport


def test_trace_only_contains_whitelisted_metadata(tmp_path):
    secret = 'PRIVATE_CONTENT_AND_API_KEY'
    request = Request(messages=[Message('user', secret)], system=System(secret, secret), reminder=secret,
                      tools=[{'name': 'read', 'input_schema': {'type': 'object'}}])
    trace = TurnTrace(tmp_path, turn_id='turn-a', provider='test', model='model-a',
                      context={'mcp_connections': {'weather': 'connected', 'fetch': secret},
                               'ui_workflow': {'active': True, 'game': False, 'visual_channel': 'review_ui',
                                               'screenshots': 2, 'pending_screenshots': 1,
                                               'goal': secret, 'path': secret}})
    record = trace.begin(request, 1)
    record_transport(request, {'max_output_tokens': 4096, 'reasoning': {'effort': 'high', 'secret': secret},
                               'api_key': secret, 'input': secret, 'extra_headers': {'Authorization': secret}}, 'openai')
    record('response', stop_reason='end_turn', response_model='model-reported', response_id='response-a')
    trace.write('outcome', outcome='answered')
    raw = trace.path.read_text(encoding='utf-8')
    assert secret not in raw
    records = [json.loads(line) for line in raw.splitlines()]
    assert {r['turn_id'] for r in records} == {'turn-a'}
    assert records[0]['mcp_connections'] == {'weather': 'connected'}
    assert records[0]['ui_workflow'] == {'active': True, 'game': False, 'visual_channel': 'review_ui',
                                        'screenshots': 2, 'pending_screenshots': 1}
    assert records[1]['generation']['reasoning'] == {'effort': 'high'}
    assert records[2]['request_id'] == records[0]['request_id']


def test_failed_trace_write_does_not_abort_requests(tmp_path):
    blocker = tmp_path/'file'
    blocker.write_text('file', encoding='utf-8')
    trace = TurnTrace(blocker)
    trace.begin(Request(), 1)('response', stop_reason='end_turn')


def test_unknown_generation_fields_are_not_persisted():
    assert effective_generation({'temperature': .4, 'reasoning': {'effort': 'SECRET', 'summary': 'auto'},
                                 'password': 'secret'}) == {'temperature': .4, 'reasoning': {'summary': 'auto'}}


def test_transport_records_bounded_prefix_metadata_and_detects_changed_system(tmp_path):
    trace = TurnTrace(tmp_path)
    request = Request()
    payload = {'instructions': 'stable', 'input': [{'role': 'user', 'content': 'first'}]}
    trace.begin(request, 1)
    record_transport(request, payload, 'openai')
    trace.begin(request, 2)
    record_transport(request, {**payload, 'input': payload['input'] + [{'role': 'assistant', 'content': 'reply'}]}, 'openai')
    trace.begin(request, 3)
    record_transport(request, {**payload, 'instructions': 'changed'}, 'openai')
    records = [json.loads(line) for line in trace.path.read_text(encoding='utf-8').splitlines()]
    transports = [item for item in records if item['event'] == 'transport']
    assert [item['shared_input_items'] for item in transports] == [None, 1, 0]
    assert all('input_hashes' not in item for item in transports)


def test_analyzer_distinguishes_missing_usage_and_provider_cache_accounting():
    import runpy
    from pathlib import Path
    analyze = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts' / 'analyze_requests.py'))['analyze']
    report = analyze([
        {'event': 'response', 'input_tokens': 100, 'cache_read': 80, 'input_includes_cache': True,
         'usage_available': True, 'cache_read_available': True, 'elapsed_ms': 10},
        {'event': 'response', 'input_tokens': 20, 'cache_read': 80, 'input_includes_cache': False,
         'usage_available': True, 'cache_read_available': True, 'elapsed_ms': 30},
        {'event': 'response', 'usage_available': False},
    ])
    assert report['cache_hit_fraction'] == .8
    assert report['usage_unavailable'] == 1
    assert report['timings_ms']['model_response'] == {'samples': 2, 'p50': 20, 'p95': 30}


def test_analyzer_exposes_missing_or_unused_visual_channels_and_keeps_turns_separate():
    import runpy
    from pathlib import Path
    analyze = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts' / 'analyze_requests.py'))['analyze']
    report = analyze([
        {'event': 'request', 'turn_id': 'old', 'tools': [{'name': 'run'}]},
        {'event': 'request', 'turn_id': 'unused', 'tools': [{'name': 'review_ui'}]},
        {'event': 'request', 'turn_id': 'failed', 'tools': [{'name': 'review_ui'}]},
        {'event': 'tool_result', 'turn_id': 'failed', 'tool_name': 'review_ui', 'code': 'timeout', 'is_error': True},
        {'event': 'request', 'turn_id': 'new', 'tools': [{'name': 'read_image'}],
         'ui_workflow': {'active': True, 'pending_screenshots': 1}},
        {'event': 'tool_result', 'turn_id': 'new', 'tool_name': 'read_image', 'code': 'ok', 'is_error': False},
        {'event': 'request', 'turn_id': 'new', 'tools': []},
    ])['ui_workflows']
    assert [item['visual_status'] for item in report] == ['unavailable', 'not_attempted', 'attempt_failed', 'tool_completed']
    assert report[0]['active'] is None  # Older traces cannot prove task intent.
    assert report[-1]['visual_channel'] == 'direct' and report[-1]['pending_screenshots'] == 1


def test_payload_trace_off_by_default_and_redacts_when_enabled(tmp_path, monkeypatch):
    monkeypatch.delenv('CODEPULSE_TRACE_PAYLOAD', raising=False)
    trace = TurnTrace(tmp_path, turn_id='turn-off')
    request = Request()
    trace.begin(request, 1)
    record_transport(request, {'input': 'hello', 'headers': {'Authorization': 'Bearer sk-secret1234567890'}}, 'openai')
    payload_path = tmp_path / 'payload-trace.jsonl'
    assert not payload_path.exists()

    monkeypatch.setenv('CODEPULSE_TRACE_PAYLOAD', '1')
    trace2 = TurnTrace(tmp_path, turn_id='turn-on')
    req2 = Request()
    trace2.begin(req2, 1)
    b64 = 'A' * 200
    record_transport(
        req2,
        {
            'input': 'check',
            'headers': {'Authorization': 'Bearer sk-secret1234567890', 'x-api-key': 'raw-key-value'},
            'image': f'data:image/png;base64,{b64}',
            'source': {'type': 'base64', 'media_type': 'image/png', 'data': b64},
        },
        'anthropic',
    )
    assert payload_path.exists()
    text = payload_path.read_text(encoding='utf-8')
    assert 'sk-secret1234567890' not in text
    assert 'raw-key-value' not in text
    assert b64 not in text
    row = json.loads(text.splitlines()[0])
    assert row['protocol'] == 'anthropic'
    assert row['payload']['headers']['Authorization'] == '<redacted>'
    assert row['payload']['image']['omitted_data_url'] is True
    assert row['payload']['image']['base64_chars'] == len(b64)
    assert row['payload']['source']['data'].startswith('<omitted base64:')
