"""人物查询不能在命中几个同名直播间后就结束研究。"""
import asyncio
import json

import pytest

from codepulse.permission import PermissionEngine
from codepulse.tool import new_default_registry, web


def result(title, url, snippet=''):
    return {'title': title, 'url': url, 'snippet': snippet, 'published_at': ''}


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setenv('CODEPULSE_SEARCH_PROVIDER', '360')
    monkeypatch.delenv('TAVILY_API_KEY', raising=False)
    async def unavailable(url):
        raise web.WebError('offline')
    monkeypatch.setattr(web, 'fetch_public_page', unavailable)


def search(tmp_path, **kwargs):
    args = {'query': '少羽 虎牙 主播', 'focus': '少羽', 'intent': 'person', **kwargs}
    return asyncio.run(new_default_registry(tmp_path).execute('web_search', args))


def test_person_query_supplements_room_directory_and_preserves_platform(monkeypatch, tmp_path):
    calls = []
    room = result('少羽直播间', 'https://a.example/room')
    biography = result('少羽代表内容介绍', 'https://b.example/profile', '少羽的游戏内容与公开账号')
    async def provider(name, query, key):
        calls.append(query)
        assert '虎牙' in query
        return [room] if len(calls) == 1 else [room, biography]
    monkeypatch.setattr(web, '_search_provider', provider)
    data = json.loads(search(tmp_path).content)
    assert len(calls) == 2 and calls[0] != calls[1]
    assert {x['url'] for x in data['results']} == {room['url'], biography['url']}
    assert len(data['results']) == 2  # 同一房间不因重复检索获得更高权重。
    assert data['intent'] == 'person' and len(data['attempts']) == 2
    assert 'popularity_score' not in data  # 不把搜索排名伪装成人气。


@pytest.mark.parametrize('failure', ['irrelevant', 'error', 'timeout'])
def test_failed_supplement_keeps_first_evidence_without_endless_retries(monkeypatch, tmp_path, failure):
    calls = []
    async def provider(*args):
        calls.append(args)
        if len(calls) == 1:
            return [result('少羽直播间', 'https://a.example/room')]
        if failure == 'error':
            raise web.WebError('offline')
        if failure == 'timeout':
            await asyncio.Event().wait()
        return [result('无关网页', 'https://other.example')]
    monkeypatch.setattr(web, '_search_provider', provider)
    if failure == 'timeout':
        monkeypatch.setattr(web, 'SEARCH_BUDGET_SECONDS', .02)
    data = json.loads(search(tmp_path).content)
    assert len(calls) == 2 and data['status'] == 'ok'
    assert data['results'][0]['title'] == '少羽直播间'
    assert data['attempts'][1]['status'] == failure


def test_general_queries_do_not_pay_for_profile_research(monkeypatch, tmp_path):
    async def fetch(url):
        return url, '<p>少羽公开的游戏作品介绍</p>', 'text/html'
    monkeypatch.setattr(web, 'fetch_public_page', fetch)
    calls = []
    async def provider(*args):
        calls.append(args)
        return [result('少羽直播间', 'https://a.example/room')]
    monkeypatch.setattr(web, '_search_provider', provider)
    data = json.loads(search(tmp_path, intent='general').content)
    assert len(calls) == 1 and data['intent'] == 'general'


def test_person_reads_diverse_sources_up_to_four(monkeypatch, tmp_path):
    reads = []
    entries = [result('少羽主播', f'https://{host}.example/{index}')
               for index, host in enumerate(['a', 'a', 'b', 'c', 'd', 'e'])]
    async def provider(*args):
        return entries
    async def fetch(url):
        reads.append(url)
        return url, '<p>少羽公开的游戏作品介绍</p>', 'text/html'
    monkeypatch.setattr(web, '_search_provider', provider)
    monkeypatch.setattr(web, 'fetch_public_page', fetch)
    data = json.loads(search(tmp_path).content)
    assert set(reads) == {entries[i]['url'] for i in [0, 2, 3, 4]}
    assert len(data['sources']) == 4


def test_person_intent_cannot_bypass_network_permission(tmp_path):
    home = tmp_path / 'home'
    home.mkdir()
    (home / 'permissions.yaml').write_text('rules:\n  - rule: web_search(少羽*)\n    effect: deny\n', encoding='utf-8')
    engine = PermissionEngine(tmp_path, mode='default', user_dir=tmp_path/'home')
    args = {'query': '少羽 虎牙 主播', 'focus': '少羽', 'intent': 'person'}
    assert engine.check('web_search', args).effect == 'deny'
    engine.allow_for_session('web_search', args)
    assert engine.check('web_search', args).effect == 'deny'
    assert engine.check('web_search', {**args, 'query': '其他人物'}).allowed


@pytest.mark.parametrize('kwargs', [{'intent': 'popular'}, {'focus': ''}])
def test_invalid_person_arguments_make_no_requests(monkeypatch, tmp_path, kwargs):
    async def unexpected(*args):
        raise AssertionError('unexpected network request')
    monkeypatch.setattr(web, '_search_provider', unexpected)
    assert search(tmp_path, **kwargs).code == 'invalid_arguments'
