import asyncio
import json

import pytest

from codepulse.tool import new_default_registry


def count(tmp_path, payload, name='data.csv', **args):
    (tmp_path / name).write_bytes(payload)
    return asyncio.run(new_default_registry(tmp_path).execute('read', {'path': name, 'count_rows': True, **args}))


@pytest.mark.parametrize('payload,expected,headers', [
    (b'', 0, 0), (b'\n\n', 0, 0), (b'id,value\n', 0, 1),
    (b'\xef\xbb\xbfid,value\r\n1,a\r\n\r\n2,b', 2, 1),
    (b'id,value\n1,"a\nb"\n2,"c,d"\n', 2, 1),
])
def test_counts_records_not_physical_lines(tmp_path, payload, expected, headers):
    result = count(tmp_path, payload)
    assert not result.is_error
    assert json.loads(result.content)['data_rows'] == expected
    assert json.loads(result.content)['header_rows'] == headers
    assert json.loads(result.content)['complete'] is True
    assert result.file_snapshot is None


def test_tsv_statistics(tmp_path):
    result = count(tmp_path, b'id\tvalue\n1\tx\n2\ty\n', 'data.tsv')
    assert json.loads(result.content)['data_rows'] == 2


@pytest.mark.parametrize('payload,code', [
    (b'id\n1\n\xff', 'decode_error'), (b'id\n\x00', 'binary_file'),
    ('id\n\ufffd'.encode(), 'decode_error'), (b'id,value\n1,"unclosed', 'csv_parse_error'),
])
def test_unusable_file_never_returns_a_partial_count(tmp_path, payload, code):
    result = count(tmp_path, payload)
    assert result.is_error and result.code == code
    assert 'data_rows' not in result.content


def test_whole_file_is_validated_beyond_preview_and_cache(tmp_path):
    from codepulse.tool.files import MAX_READ_BYTES
    registry = new_default_registry(tmp_path)
    (tmp_path / 'data.csv').write_bytes(b'id,value\n' + b'1,a\n' * MAX_READ_BYTES + b'\xff')
    result = asyncio.run(registry.execute('read', {'path': 'data.csv', 'count_rows': True}))
    assert result.is_error and result.code == 'decode_error'


def test_size_and_pagination_limits_are_explicit(tmp_path, monkeypatch):
    monkeypatch.setattr('codepulse.tool.files.MAX_EDIT_BYTES', 8)
    assert count(tmp_path, b'id\n' + b'1\n' * 8).code == 'size_limit'
    result = count(tmp_path, b'id\n1\n2\n', offset=2, limit=1)
    assert json.loads(result.content)['data_rows'] == 2
    assert count(tmp_path, b'id\n1\n', 'data.txt').code == 'unsupported_format'


def test_statistics_pass_through_real_agent_permission_checks(tmp_path):
    from codepulse.agent import Agent
    from codepulse.conversation import Conversation
    from evals.selftest import ScriptedProvider, _call, _say
    (tmp_path / 'a.csv').write_bytes(b'id,value\n1,2\n')
    provider = ScriptedProvider([_call('read', {'path': 'a.csv', 'count_rows': True, 'offset': 1, 'limit': 800}),
                                 _say('1 行数据。')])
    agent = Agent(provider, new_default_registry(tmp_path), cwd=str(tmp_path))
    conv = Conversation()
    conv.add_user('统计 a.csv 的数据行数')
    async def run():
        return [event async for event in agent.run(conv)]
    events = asyncio.run(run())
    results = [e.tool.result for e in events if e.tool and e.tool.result]
    assert len(results) == 1 and not results[0].is_error
    assert json.loads(results[0].content)['data_rows'] == 1


def extreme(tmp_path, payload, *, stat='max', column='value', name='data.csv', **args):
    (tmp_path / name).write_bytes(payload)
    return asyncio.run(new_default_registry(tmp_path).execute('read',
        {'path': name, 'stat': stat, 'column': column, **args}))


@pytest.mark.parametrize('operation,value,record,line,end,ties', [
    ('max', '9', 1, 3, 4, 2), ('min', '-2', 2, 6, 6, 1),
])
def test_extreme_reports_exact_records_and_original_physical_lines(tmp_path, operation, value, record, line, end, ties):
    result = extreme(tmp_path, b'\nid,note,value\n1,"a\nb",9\n\n2,x,-2\n3,y,9\n', stat=operation, offset=900, limit=1)
    assert not result.is_error
    payload = json.loads(result.content)
    assert payload['value'] == value
    assert payload['data_record'] == record and payload['data_rows'] == 3
    assert (payload['line_number'], payload['line_end'], payload['ties']) == (line, end, ties)
    assert payload['complete'] and payload['header_rows'] == 1


def test_extreme_preserves_decimal_precision_and_supports_tsv_bom(tmp_path):
    result = extreme(tmp_path, b'\xef\xbb\xbfid\tvalue\n1\t9007199254740992.0000001\n2\t9007199254740992.0000002\n', name='data.tsv')
    payload = json.loads(result.content)
    assert payload['value'] == '9007199254740992.0000002' and payload['line_number'] == 3


@pytest.mark.parametrize('payload,code', [
    (b'id,value\n1,99\n2,not-a-number\n', 'non_numeric_column'),
    (b'id,value\n1,99\n2,NaN\n', 'non_numeric_column'),
    (b'id,value\n1,99\n2,Infinity\n', 'non_numeric_column'),
    (b'id,value\n1,99\n2,\n', 'non_numeric_column'),
    (b'id,value\n1,99\n2\n', 'non_numeric_column'),
    (b'id,value\n1,99\n2,' + b'9' * 1001, 'non_numeric_column'),
    (b'id,value,value\n1,99,88\n', 'invalid_column'),
    (b'id,other\n1,99\n', 'invalid_column'),
    (b'id,value\n', 'empty_table'),
    (b'id,value\n1,99\n2,\xff\n', 'decode_error'),
    (b'id,value\n1,99\n2,"unclosed', 'csv_parse_error'),
])
def test_extreme_does_not_return_partial_success_for_bad_or_empty_data(tmp_path, payload, code):
    result = extreme(tmp_path, payload)
    assert result.is_error and result.code == code
    assert '"value":' not in result.content


@pytest.mark.parametrize('options', [{'stat': 'sum', 'column': 'value'}, {'stat': 'max'}, {'column': 'value'},
                                    {'stat': 'max', 'column': ''}, {'stat': 1, 'column': 'value'}])
def test_extreme_arguments_are_validated(tmp_path, options):
    (tmp_path / 'data.csv').write_bytes(b'id,value\n1,99\n')
    result = asyncio.run(new_default_registry(tmp_path).execute('read', {'path': 'data.csv', **options}))
    assert result.is_error and result.code == 'invalid_arguments'


def test_large_table_extreme_is_computed_without_dumping_rows(tmp_path):
    rows = ['id,value'] + [f'{index},{9999999 if index == 142857 else index}' for index in range(1, 200001)]
    result = extreme(tmp_path, ('\n'.join(rows) + '\n').encode())
    payload = json.loads(result.content)
    assert payload['value'] == '9999999' and payload['line_number'] == 142858
    assert payload['data_rows'] == 200000 and len(result.content) < 1000


@pytest.mark.parametrize('mode', ['full', 'adaptive'])
def test_extreme_query_reaches_actual_agent_execution_in_one_tool_call(tmp_path, mode):
    from codepulse.agent import Agent
    from codepulse.conversation import Conversation
    from evals.selftest import ScriptedProvider, _call, _say
    (tmp_path / 'data.csv').write_bytes(b'id,value\n1,9\n2,42\n')
    provider = ScriptedProvider([_call('read', {'path': 'data.csv', 'stat': 'max', 'column': 'value'}),
                                 _say('42，文件第3行。')])
    agent = Agent(provider, new_default_registry(tmp_path), cwd=str(tmp_path), tool_loading=mode)
    conv = Conversation()
    conv.add_user('查询 data.csv 的 value 列最大值和原始行号')

    async def run():
        return [event async for event in agent.run(conv)]

    events = asyncio.run(run())
    results = [event.tool.result for event in events if event.tool and event.tool.result]
    assert len(provider.requests) == 2 and len(results) == 1 and not results[0].is_error
    assert json.loads(results[0].content)['value'] == '42'
