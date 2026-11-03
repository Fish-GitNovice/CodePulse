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
