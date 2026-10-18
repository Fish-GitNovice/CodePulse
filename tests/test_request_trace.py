import json

from codepulse.llm import Message, Request, System
from codepulse.request_trace import TurnTrace, effective_generation, record_transport


def test_trace_only_contains_whitelisted_metadata(tmp_path):
    secret = 'PRIVATE_CONTENT_AND_API_KEY'
    request = Request(messages=[Message('user', secret)], system=System(secret, secret), reminder=secret,
                      tools=[{'name': 'read_file', 'input_schema': {'type': 'object'}}])
    trace = TurnTrace(tmp_path, turn_id='turn-a', provider='test', model='model-a',
                      context={'mcp_connections': {'weather': 'connected', 'fetch': secret}})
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
