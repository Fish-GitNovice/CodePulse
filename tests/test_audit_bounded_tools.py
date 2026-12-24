"""Regression cases for audit P2-T8 at tool input and resource boundaries."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import sys
from types import SimpleNamespace
from zipfile import ZipFile

import httpx
import pytest

from codepulse import formula_worker
from codepulse.config import MCPServerConfig
from codepulse.documents import document_layout as layout
from codepulse.mcp.client import MCPClient
from codepulse.permission import os_sandbox
from codepulse.tool import repo_map, symbols, weather, web
from codepulse.tool.search import ScanBudget


@pytest.mark.parametrize('formula', [
    '=A1&A1&A1&A1&A1&A1',
    '=CONCAT(A1,A1,A1,A1,A1,A1)',
    '=CONCATENATE(A1,CONCAT(A1,A1),A1)&A1&A1',
    '=CONCAT(A1:A5000)',
    '=A1:A5000&"x"',
])
def test_formula_join_budget_checked_before_model(monkeypatch, formula):
    monkeypatch.setitem(sys.modules, 'formulas', SimpleNamespace(ExcelModel=lambda: pytest.fail('started')))
    report = formula_worker.calculate({'cells': {'A1': 'a', 'B1': formula}, 'targets': ['B1']})
    assert report['status'] == 'unverified' and '拼接' in report['reason']


def test_formula_budget_shared_by_mixed_operators_and_calls(monkeypatch):
    monkeypatch.setitem(sys.modules, 'formulas', SimpleNamespace(ExcelModel=lambda: pytest.fail('started')))
    cells = {'A1': 'text', 'A2': '=A1&A1', 'A3': '=A2&A2', 'A4': '=CONCAT(A3,A3,A3)', 'A5': '=A4&A4'}
    report = formula_worker.calculate({'cells': cells, 'targets': list(cells)[1:]})
    assert report['status'] == 'unverified' and '拼接' in report['reason']
    assert formula_worker.calculate({'cells': cells, 'targets': [[]]})['status'] == 'unverified'
    expr = formula_worker._expression('=CONCAT(IF(A1,"&&&&&","""CONCAT(A1:A9)"""),A1)&"&&"')
    assert formula_worker._concat_cost(expr) == 2


@pytest.mark.parametrize('attrs', [
    'Target="file:///private.png"',
    'Target="https%3A%2F%2Fexample.invalid/x"',
    'Target="%5c%5chost%5cshare"',
    'Target="//example.invalid/x"',
    'Target="relative.png" TargetMode=" External "',
    'Target="file:///private" TargetMode="External" Type="fake/hyperlink"',
    'Target="file:///private" TargetMode="External" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"',
])
def test_docx_external_relation_blocks_even_without_mode(tmp_path, attrs):
    source = tmp_path / 'sample.docx'
    with ZipFile(source, 'w') as archive:
        archive.writestr('word/document.xml', '<document/>')
        archive.writestr('_rels/.rels', f'<Relationships><Relationship {attrs}/></Relationships>')
    with pytest.raises(ValueError, match='外部资源'):
        layout._source_xml(source)


def test_docx_all_xml_reject_dtd_and_accept_static_links(tmp_path):
    source = tmp_path / 'sample.docx'
    with ZipFile(source, 'w') as archive:
        archive.writestr('word/document.xml', '<document/>')
        archive.writestr('_rels/.rels', '<Relationships><Relationship Target="word/document.xml"/>'
                         '<Relationship TargetMode="External" Target="https://example.org" '
                         'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"/>'
                         '</Relationships>')
    assert layout._source_xml(source).tag == 'document'
    with ZipFile(source, 'a') as archive:
        archive.writestr('docProps/core.xml', '<!DOCTYPE a><a/>')
    with pytest.raises(ValueError, match='DTD'):
        layout._source_xml(source)


def test_renderer_network_isolation_required_even_if_shell_disabled(tmp_path, monkeypatch):
    output, profile = tmp_path / 'out', tmp_path / 'profile'
    output.mkdir()
    profile.mkdir()
    monkeypatch.setenv(os_sandbox.OS_SANDBOX_ENV, 'off')
    monkeypatch.setattr(layout, 'os', SimpleNamespace(name='posix'))
    monkeypatch.setattr(os_sandbox, '_is_nt', lambda: False)
    monkeypatch.setattr(os_sandbox.sys, 'platform', 'linux')
    monkeypatch.setattr(os_sandbox, '_bwrap_available', lambda: None)
    executable = tmp_path / 'office' / 'program' / 'soffice'
    executable.parent.mkdir(parents=True)
    with pytest.raises(layout.RendererUnavailable, match='隔离'):
        layout._isolate_renderer(['soffice'], executable, output, profile)
    monkeypatch.setattr(os_sandbox, '_bwrap_available', lambda: '/usr/bin/bwrap')
    args = layout._isolate_renderer(['soffice'], executable, output, profile)
    assert '--unshare-net' in args and str(output) in args and str(profile) in args
    assert args[args.index(str(executable.parent.parent)) - 1] == '--ro-bind'
    monkeypatch.setattr(os_sandbox.sys, 'platform', 'darwin')
    monkeypatch.setattr(type(output), 'is_file', lambda self: True)
    args = layout._isolate_renderer(['soffice'], executable, output, profile)
    assert '(deny network*)' in args[2]


def test_html_hidden_subtrees_never_supply_titles_text_or_image_metadata():
    page = web._PageText('https://example.org/')
    page.feed('''<title>Public</title><div hidden><div>secret</div><span>secret</span>
        <meta name="description" content="secret"><img src="/secret"><title>secret</title></div>
        <img hidden src="x"><br hidden><p aria-hidden="True">secret</p>
        <p style="opacity: 0.00 !important">secret</p><p style="VISIBILITY : hidden">secret</p>
        <p style="color:red; display : none !important;">secret</p><template>secret</template>
        <svg><title>secret</title></svg><img src="https://@example.org/x">
        <p style="opacity:0.8">ok</p><img src="ok.jpg" alt="visible">''')
    assert page.text() == 'ok' and page.title_parts == ['Public']
    assert page.images == [{'url': 'https://example.org/ok.jpg', 'alt': 'visible'}]
    assert not page.descriptions


@pytest.mark.parametrize('userinfo', ['@', ':@'])
def test_search_rejects_empty_redirect_userinfo(monkeypatch, userinfo):
    class Client:
        @asynccontextmanager
        async def stream(self, method, url):
            assert '@' not in url
            yield httpx.Response(302, headers={'Location': f'https://{userinfo}www.bing.com/x'},
                                 request=httpx.Request(method, url))

    monkeypatch.setattr(web, '_get_provider_client', lambda **_: (Client(), True))
    with pytest.raises(web.WebError, match='重定向'):
        asyncio.run(web._provider_request_once('GET', 'https://www.bing.com/search'))


@pytest.mark.parametrize('headers', [{}, {'Content-Length': '100'}, {'Content-Encoding': 'gzip'}])
def test_weather_checks_headers_and_stream_before_caching(monkeypatch, headers):
    events = []

    async def chunks(size):
        assert not headers
        yield b'{"a":1}'
        yield b'   '
        pytest.fail('kept reading after exceeding limit')

    class Client:
        @asynccontextmanager
        async def stream(self, method, url, **kwargs):
            try:
                yield SimpleNamespace(headers=headers, aiter_bytes=chunks, raise_for_status=lambda: None)
            finally:
                events.append('closed')

    monkeypatch.setattr(weather, '_CACHE', {})
    monkeypatch.setattr(weather, 'MAX_WEATHER_RESPONSE_BYTES', 9)
    monkeypatch.setattr(weather, '_get_weather_client', lambda _: (Client(), True))
    with pytest.raises(ValueError, match='天气响应'):
        asyncio.run(weather._get_json(weather.MET_API, {}))
    assert events == ['closed'] and weather._CACHE == {}


def test_mcp_validates_the_exposed_name_across_pages(monkeypatch, capsys):
    name = 'a' * (64 - len('mcp__svc__'))
    client = MCPClient(MCPServerConfig('svc', 'http', url='https://mcp.invalid'))

    async def request(method, params, timeout=None):
        if method == 'initialize':
            return {'result': {}}
        if params:
            return {'result': {'tools': [{'name': name}, {'name': name + 'x'}, {'name': 'bad\u202e\n'}]}}
        return {'result': {'tools': [{'name': name, 'description': 'ab\u202ecd\u2069'}], 'nextCursor': '2'}}

    async def notify(*_):
        pass

    monkeypatch.setattr(client, '_request', request)
    monkeypatch.setattr(client, '_notify', notify)
    tools = asyncio.run(client.connect())
    assert [(info.name, info.description) for info in tools] == [(name, 'abcd')]
    assert [reason for _, reason in client.skipped_tools] == ['duplicate_name', 'illegal_name', 'illegal_name']
    assert '\u202e' not in capsys.readouterr().err


def test_symbols_deep_ast_and_long_c_header_fallback(monkeypatch, tmp_path):
    def too_deep(*args, **kwargs):
        raise RecursionError

    with monkeypatch.context() as patch:
        patch.setattr(symbols.ast, 'parse', too_deep)
        found = symbols.extract_symbols(tmp_path / 'a.py', 'def hello():\n    pass')
    assert [item.name for item in found] == ['hello']
    source = 'int' + ' ' * 50000 + 'bad\nstatic unsigned long Box::size() const { return 0; }'
    assert [item.name for item in symbols.extract_symbols(tmp_path / 'a.cpp', source)] == ['Box::size']


def test_map_expiry_preserves_partial_outline_and_stops_scanning(tmp_path, monkeypatch):
    path = tmp_path / 'sample.py'
    path.write_text('def hello(): pass', encoding='utf8')
    budget = ScanBudget()
    index = repo_map._index_file

    def expire(candidate):
        assert candidate == path
        budget.deadline = 0
        return index(candidate)

    monkeypatch.setattr(repo_map, '_index_file', expire)
    result = repo_map.build_repo_map([(path, 'sample.py'), (tmp_path / 'b.py', 'b.py')], budget=budget)
    assert result.truncated and '扫描时间预算' in result.content and 'hello' in result.content
    result = repo_map.build_repo_map([(path, 'sample.py')], budget=budget)
    assert result.truncated and '扫描时间预算' in result.content and 'hello' not in result.content
