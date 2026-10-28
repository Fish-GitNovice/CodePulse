"""Model name formatting and unreadable hits must not hide real evidence."""
import asyncio
import json

import pytest

from codepulse.tool import web
from codepulse.tool.search_quality import excerpt_around, focus_mention, rewrite_queries, select_relevant


def entry(title, url):
    return {'title': title, 'url': url, 'snippet': '', 'published_at': ''}


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.delenv('TAVILY_API_KEY', raising=False)
    monkeypatch.setenv('CODEPULSE_SEARCH_PROVIDER', 'auto')
    async def offline(url):
        raise web.WebError('offline')
    monkeypatch.setattr(web, 'fetch_public_page', offline)


def execute(tmp_path):
    return asyncio.run(web.WebSearch(tmp_path).execute({'query': 'kimi-k3.1', 'focus': 'kimi-k3.1'}))


@pytest.mark.parametrize('name, displayed', [
    ('kimi-k3.1', 'Kimi K3.1 Pro'),
    ('Kimi K3.1', 'kimi-k3.1'),
    ('kimi-k3.1-pro', 'Kimi K3.1 Pro'),
    ('gpt-4.1', 'GPT 4.1'),
    ('claude-sonnet-4.5', 'Claude Sonnet 4.5'),
    ('gemini-2.5-pro', 'Gemini 2.5 Pro'),
])
def test_model_display_separators_preserve_relevant_results(name, displayed):
    item = entry(displayed, 'https://example.com/model')
    assert focus_mention(displayed, name)
    selected, rejected = select_relevant([item], name, name)
    assert selected == [item] and rejected == 0


@pytest.mark.parametrize('displayed', [
    'Kimi K3.10', 'Kimi K3.2', 'Kimi K31', 'Kimi K2.7',
    'Other K3.1', 'notkimi-k3.1', 'kimi-k3.1.2',
])
def test_other_versions_or_families_are_not_silently_substituted(displayed):
    assert not focus_mention(displayed, 'kimi-k3.1')
    assert select_relevant([entry(displayed, 'https://example.com')], 'kimi-k3.1', 'kimi-k3.1')[0] == []


def test_arbitrary_person_names_do_not_gain_fuzzy_aliases():
    assert not focus_mention('Ann Lee', 'Ann-Lee')
    assert not focus_mention('少宇', '少羽')


def test_model_query_rewrites_spacing_without_changing_the_version():
    variants = rewrite_queries('kimi-k3.1', 'kimi-k3.1')
    assert variants == ['kimi k3.1', '"kimi-k3.1"']
    text = 'irrelevant preamble ' * 200 + 'Kimi K3.1 official documentation'
    assert 'Kimi K3.1' in excerpt_around(text, 'kimi-k3.1', 160)


def test_official_display_name_survives_parser_filter_and_autoread(monkeypatch, tmp_path):
    calls = []
    async def request(method, url, **kwargs):
        calls.append(url)
        return b'<li class="b_algo"><h2><a href="https://docs.example/model">Kimi K3.1 Pro</a></h2><p>Official documentation</p></li>'
    async def fetch(url):
        return url, '<p>Kimi K3.1 official model documentation.</p>', 'text/html'
    monkeypatch.setattr(web, '_provider_request', request)
    monkeypatch.setattr(web, 'fetch_public_page', fetch)
    result = execute(tmp_path)
    data = json.loads(result.content)
    assert not result.is_error and len(calls) == 2  # Cross-check entity identity with another engine.
    assert data['results'][0]['title'] == 'Kimi K3.1 Pro'
    assert data['sources'][0]['focus_mentioned'] is True
    assert 'official model documentation' in data['sources'][0]['excerpt']
    assert data['evidence_status'] == 'available'


def test_readable_retelling_keeps_citable_url_without_claiming_original_verification(monkeypatch, tmp_path):
    url = 'https://notes.example/model-retelling'
    async def search(*args):
        return [entry('Kimi K3.1 third-party notes', url)]
    async def fetch(address):
        return address, '<p>Third-party notes about Kimi K3.1, without the original announcement.</p>', 'text/html'
    monkeypatch.setattr(web, '_search_provider', search)
    monkeypatch.setattr(web, 'fetch_public_page', fetch)
    data = json.loads(execute(tmp_path).content)
    # Available means a readable excerpt, not independent claim verification.
    assert data['evidence_status'] == 'available'
    assert data['sources'][0]['url'] == url
    assert '不代表身份、原话、完整观点或热度已经核实' in data['next_action']
    assert '转述不得冒充原文' in data['next_action']
    assert '返回 URL 的 Markdown 来源链接' in data['next_action']


@pytest.mark.parametrize('failure', ['connection', 'empty', 'challenge'])
def test_unreadable_first_hit_continues_to_another_engine(monkeypatch, tmp_path, failure):
    searches, reads = [], []
    bad = entry('kimi-k3.1 leaked', 'https://unreadable.example/article')
    good = entry('Kimi K3.1 documentation', 'https://docs.example/model')
    async def search(provider, query, key):
        searches.append(provider)
        return [bad] if provider == 'bing' else [bad, good]
    async def fetch(url):
        reads.append(url)
        if url == bad['url']:
            if failure == 'connection':
                raise web.WebError('connection failed')
            return url, '' if failure == 'empty' else '<p>Please sign in to continue.</p>', 'text/html'
        return url, '<p>Kimi K3.1 documentation with verified model details.</p>', 'text/html'
    monkeypatch.setattr(web, '_search_provider', search)
    monkeypatch.setattr(web, 'fetch_public_page', fetch)
    data = json.loads(execute(tmp_path).content)
    assert searches == ['bing', '360']
    assert reads.count(bad['url']) == 1
    assert [source['url'] for source in data['sources']] == [good['url']]
    assert data['results'][0]['url'] == good['url']
    assert [attempt['readable_count'] for attempt in data['attempts']] == [0, 1]


def test_exhausted_unreadable_hits_keep_results_without_claiming_lack_of_information(monkeypatch, tmp_path):
    reads = []
    async def search(*args):
        return [entry('Kimi K3.1 article', 'https://unreadable.example/article')]
    async def fetch(url):
        reads.append(url)
        raise web.WebError('no article body')
    monkeypatch.setattr(web, '_search_provider', search)
    monkeypatch.setattr(web, 'fetch_public_page', fetch)
    data = json.loads(execute(tmp_path).content)
    assert len(data['attempts']) == web.ATTEMPT_LIMIT
    assert len(reads) == 1 and data['results'] and not data['sources']
    assert data['evidence_status'] == 'unavailable'
    assert '不能证明公开资料很少' in data['next_action']


def test_failed_alternate_engine_still_allows_spacing_rewrite(monkeypatch, tmp_path):
    calls = []
    async def search(provider, query, key):
        calls.append((provider, query))
        if query == 'kimi k3.1':
            return [entry('Kimi K3.1 documentation', 'https://docs.example/model')]
        if provider == '360':
            return [entry('unrelated topic', 'https://other.example')]
        return [entry('Kimi K3.1 article', 'https://unreadable.example/article')]
    async def fetch(url):
        if url.startswith('https://docs.example/'):
            return url, '<p>Kimi K3.1 official documentation</p>', 'text/html'
        raise web.WebError('unreadable')
    monkeypatch.setattr(web, '_search_provider', search)
    monkeypatch.setattr(web, 'fetch_public_page', fetch)
    data = json.loads(execute(tmp_path).content)
    assert calls == [('bing', 'kimi-k3.1'), ('360', 'kimi-k3.1'), ('bing', 'kimi k3.1')]
    assert data['sources'][0]['url'] == 'https://docs.example/model'


def test_fallback_search_deadline_keeps_original_hits_and_cancels_work(monkeypatch, tmp_path):
    cancelled = []
    async def search(provider, *args):
        if provider == 'bing':
            return [entry('Kimi K3.1 article', 'https://unreadable.example/article')]
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)
    monkeypatch.setattr(web, '_search_provider', search)
    monkeypatch.setattr(web, 'SEARCH_BUDGET_SECONDS', .03)
    data = json.loads(execute(tmp_path).content)
    assert cancelled == [True] and data['results']
    assert data['attempts'][-1]['status'] == 'timeout'
    assert data['evidence_status'] == 'unavailable'
