"""Reproduce the irrelevant streamer results; validate evidence, not HTTP success."""
import asyncio
import json

import httpx
import pytest

from codepulse.tool import new_default_registry
from codepulse.tool import web
from codepulse.tool.search_quality import focus_from_query, rewrite_queries, select_relevant, terms
from codepulse.permission import PermissionEngine


@pytest.mark.parametrize('date', ['November 1', 'November 1, 2026', '1 November 2026',
                                  '2026-11-01', '2026年11月1日', '11月1日'])
def test_quoted_dates_are_constraints_not_entity_names(date):
    query = f'"{date}" plane crash United States deaths'
    assert focus_from_query(query) == ''
    assert terms(query) == ['plane', 'crash', 'united', 'states', 'deaths']
    assert rewrite_queries(query, focus_from_query(query)) == []


def test_date_quote_does_not_hide_a_real_quoted_entity():
    assert focus_from_query('"November 1" "Boeing" crash') == 'Boeing'
    assert focus_from_query('2026 2026 plane crash') == ''


def test_replayed_news_query_does_not_accept_calendar_pages(monkeypatch, tmp_path):
    calls = []

    async def search(provider, query, key):
        calls.append(query)
        return [item('November 1 Holidays and Observances', 'Birthdays, Deaths, Events'),
                item('On This Day November 1', 'Historical events and famous deaths')]

    monkeypatch.setattr(web, '_search_provider', search)
    result = execute(tmp_path, query='"November 1" 2026 plane crash United States deaths')
    data = json.loads(result.content)
    assert result.is_error and data['status'] == 'insufficient_evidence'
    assert data['focus'] == '' and not data['results'] and not data['sources']
    assert len(calls) == 2 and all('plane crash' in query for query in calls)
    assert '不能证明事件没有发生' in data['next_action']


def test_explicit_date_focus_returns_actionable_validation_error(monkeypatch, tmp_path):
    async def unexpected(*args):
        raise AssertionError('date-only entity search must not reach provider')

    monkeypatch.setattr(web, '_search_provider', unexpected)
    result = execute(tmp_path, query='"November 1" plane crash', focus='November 1')
    assert result.code == 'invalid_arguments' and '日期是时间约束' in result.content


def item(title, snippet='', url='https://example.com/profile'):
    return {'title':title,'snippet':snippet,'url':url,'published_at':''}


@pytest.fixture(autouse=True)
def no_credentials(monkeypatch):
    monkeypatch.delenv('TAVILY_API_KEY', raising=False)
    monkeypatch.setenv('CODEPULSE_SEARCH_PROVIDER', 'auto')
    async def offline(url):
        raise web.WebError('离线用例不访问真实网络')
    monkeypatch.setattr(web, 'fetch_public_page', offline)


def execute(tmp_path, query='网络主播 少羽 主播 少羽', **extra):
    return asyncio.run(new_default_registry(tmp_path).execute('web_search',{'query':query,**extra}))


def test_primary_360_preserves_original_source_and_filters_related_navigation(monkeypatch,tmp_path):
    monkeypatch.setenv('CODEPULSE_SEARCH_PROVIDER', '360')
    async def fetch(url):return url,'<p>少羽公开的游戏直播资料</p>','text/html'
    monkeypatch.setattr(web,'fetch_public_page',fetch)
    html='''<ul class="result"><li class="res-list"><h3 class="res-title"><a href="https://www.so.com/link?m=opaque" data-mdurl="https://www.huya.com/123">少羽的直播间</a></h3><div><span data-result-summary>游戏主播少羽</span></div></li><li><h3>其他人还搜了</h3><a href="/s?q=other">相关推荐</a></li></ul>'''
    async def request(method,url,**kwargs):
        assert url=='https://www.so.com/s' and kwargs['params']['q']=='网络主播 少羽 主播 少羽'
        return html.encode()
    monkeypatch.setattr(web,'_provider_request',request)
    result=execute(tmp_path,focus='少羽');data=json.loads(result.content)
    assert not result.is_error and data['provider']=='360 Search'
    assert data['results']==[item('少羽的直播间','游戏主播少羽','https://www.huya.com/123')]
    assert len(data['attempts'])==1


def test_name_lookup_checks_another_index_and_retains_both_candidates(monkeypatch, tmp_path):
    calls, fetched = [], []

    async def search(provider, query, key):
        calls.append((provider, query))
        if provider == '360':
            return [item('Muse Android assistant', url='https://local.example/muse')]
        return [item('Muse personal AI agent', url='https://agent.example/muse')]

    async def fetch(url):
        fetched.append(url)
        return url, '<p>Muse product documentation</p>', 'text/html'

    monkeypatch.setattr(web, '_search_provider', search)
    monkeypatch.setattr(web, 'fetch_public_page', fetch)
    data = json.loads(execute(tmp_path, query='Muse AI助手 是什么', focus='Muse').content)
    assert [name for name, _ in calls] == ['360', 'bing']
    assert all(query == 'Muse AI助手 是什么' for _, query in calls)
    assert {s['url'] for s in data['sources']} == set(fetched) == {
        'https://local.example/muse', 'https://agent.example/muse'}
    assert len(data['results']) == 2
    assert '不能把这些结果说成所有同名' in data['next_action']


@pytest.mark.parametrize('failure', ['error', 'empty', 'unreadable', 'duplicate', 'timeout'])
def test_coverage_failure_preserves_first_evidence_without_repeated_fetches(monkeypatch, tmp_path, failure):
    calls, fetched = [], []
    first = 'https://local.example/muse'

    async def search(provider, query, key):
        calls.append(provider)
        if provider == '360':
            return [item('Muse assistant', url=first)]
        if failure == 'error':
            raise web.WebError('search unavailable')
        if failure == 'timeout':
            await asyncio.Event().wait()
        if failure == 'empty':
            return []
        return [item('Muse assistant', url=first if failure == 'duplicate' else 'https://other.example/muse')]

    async def fetch(url):
        fetched.append(url)
        if url != first:
            raise web.WebError('page unavailable')
        return url, '<p>Muse assistant documentation</p>', 'text/html'

    monkeypatch.setattr(web, '_search_provider', search)
    monkeypatch.setattr(web, 'fetch_public_page', fetch)
    if failure == 'timeout':
        monkeypatch.setattr(web, 'SEARCH_BUDGET_SECONDS', .1)
    result = execute(tmp_path, query='Muse AI助手 是什么', focus='Muse')
    data = json.loads(result.content)
    assert not result.is_error and calls == ['360', 'bing']
    assert [s['url'] for s in data['sources']] == [first]
    assert fetched.count(first) == 1


def test_irrelevant_primary_switches_provider_instead_of_returning_network_tutorials(monkeypatch,tmp_path):
    async def fetch(url):return url,'<p>少羽公开的游戏直播资料</p>','text/html'
    monkeypatch.setattr(web,'fetch_public_page',fetch)
    calls=[]
    async def search(provider,query,key):
        calls.append(provider)
        return [item('测速网'),item('计算机网络基础')] if provider=='360' else [item('少羽官方直播间','平台公开主页')]
    monkeypatch.setattr(web,'_search_provider',search)
    result=execute(tmp_path,focus='少羽');data=json.loads(result.content)
    assert not result.is_error and calls==['360','bing']
    assert [x['status'] for x in data['attempts']]==['irrelevant','matched']
    assert data['quality']['rejected_count']==2
    assert all('少羽' in x['title'] for x in data['results'])


def test_no_match_rewrites_and_returns_structured_insufficient_evidence(monkeypatch,tmp_path):
    calls=[]
    async def search(provider,query,key):
        calls.append((provider,query));return [item('网络测速','计算机网络教程')]
    monkeypatch.setattr(web,'_search_provider',search)
    result=execute(tmp_path,focus='少羽');data=json.loads(result.content)
    assert result.is_error and result.code=='search_irrelevant'
    assert data['status']=='insufficient_evidence' and not data['results'] and not data['sources']
    # 两个服务各一次 + 首选服务上两次有限改写，不再无界重试。
    assert [name for name,_ in calls]==['360','bing','360','360']
    assert calls[2][1]=='"少羽" 网络主播' and calls[3][1]=='"少羽"'
    assert data['focus']=='少羽' and '同名' in data['next_action']


def test_rewrite_can_recover_without_unbounded_model_retries(monkeypatch,tmp_path):
    async def fetch(url):return url,'<p>少羽公开的游戏直播资料</p>','text/html'
    monkeypatch.setattr(web,'fetch_public_page',fetch)
    async def search(provider,query,key):
        return [item('少羽直播主页')] if query.startswith('"少羽"') else [item('无关页面')]
    monkeypatch.setattr(web,'_search_provider',search)
    result=execute(tmp_path,focus='少羽');data=json.loads(result.content)
    assert not result.is_error and len(data['attempts'])==3


def test_matching_is_not_satisfied_by_echoed_query_in_url():
    selected,rejected=select_relevant([item('网络教程','宽带测速','https://example.com/?q=少羽')],'网络主播 少羽',focus='少羽')
    assert not selected and rejected==1


def test_explicit_name_does_not_match_similar_but_different_name():
    selected,rejected=select_relevant([item('少宇主播'),item('少羽主播')],'少羽 主播','少羽')
    assert [x['title'] for x in selected]==['少羽主播'] and rejected==1


def test_legacy_query_without_focus_can_recover_repeated_name(monkeypatch,tmp_path):
    assert focus_from_query('网络主播 少羽 主播 少羽')=='少羽'
    assert focus_from_query('搜索 "Open-Meteo" API')=='Open-Meteo'
    async def search(*args):return [item('网络测速'),item('少羽的直播间')]
    monkeypatch.setattr(web,'_search_provider',search)
    data=json.loads(execute(tmp_path).content)
    assert data['focus']=='少羽' and len(data['results'])==1


def test_api_auth_failure_can_fall_back_without_leaking_key(monkeypatch,tmp_path):
    monkeypatch.setenv('TAVILY_API_KEY','secret-fixture-do-not-log')
    async def search(provider,query,key):
        if provider=='tavily':raise web.WebError('搜索服务拒绝访问，请检查搜索密钥、额度或网络限制')
        return [item('少羽直播间')]
    monkeypatch.setattr(web,'_search_provider',search)
    result=execute(tmp_path,focus='少羽');data=json.loads(result.content)
    assert not result.is_error and data['provider']=='360 Search'
    assert data['attempts'][0]['status']=='error' and 'secret-fixture' not in result.content


def test_explicit_provider_is_respected(monkeypatch,tmp_path):
    monkeypatch.setenv('CODEPULSE_SEARCH_PROVIDER','bing');providers=[]
    async def search(provider,*args):providers.append(provider);return [item('无关页面')]
    monkeypatch.setattr(web,'_search_provider',search)
    result=execute(tmp_path,focus='少羽')
    assert result.is_error and set(providers)=={'bing'} and len(providers)<=3


def test_bad_focus_and_unknown_arguments_are_not_sent(monkeypatch,tmp_path):
    async def unexpected(*args):raise AssertionError('must not make a request')
    monkeypatch.setattr(web,'_search_provider',unexpected)
    assert execute(tmp_path,focus='另一个名字').code=='invalid_arguments'
    assert execute(tmp_path,injected='extra').code=='invalid_arguments'


def test_provider_budget_cancels_network_work(monkeypatch,tmp_path):
    stopped=[]
    async def search(*args):
        try:await asyncio.Event().wait()
        finally:stopped.append(True)
    monkeypatch.setattr(web,'SEARCH_BUDGET_SECONDS',.02)
    monkeypatch.setattr(web,'_search_provider',search)
    result=execute(tmp_path,focus='少羽');data=json.loads(result.content)
    assert result.is_error and stopped==[True] and data['attempts'][0]['status']=='timeout'


def test_rank_before_limiting_prevents_hiding_relevant_late_result(monkeypatch,tmp_path):
    async def search(*args):return [item('无关'+str(i),url=f'https://example.com/{i}') for i in range(9)]+[item('少羽本人主页')]
    monkeypatch.setattr(web,'_search_provider',search)
    result=execute(tmp_path,focus='少羽');data=json.loads(result.content)
    assert not result.is_error and data['results'][0]['title']=='少羽本人主页'


def test_focus_parameter_preserves_network_permission_scope(tmp_path):
    home=tmp_path/'home'
    home.mkdir()
    (home/'permissions.yaml').write_text('rules:\n  - rule: web_search(少羽*)\n    effect: deny\n',encoding='utf-8')
    engine=PermissionEngine(tmp_path,mode='default',user_dir=tmp_path/'home')
    args={'query':'少羽 主播','focus':'少羽'}
    assert engine.check('web_search',args).effect=='deny'
    engine.allow_for_session('web_search',args)
    assert engine.check('web_search',args).effect=='deny'
    assert engine.check('web_search',{'query':'另一个人','focus':'另一个人'}).allowed


def test_profile_public_description_is_retained_without_executing_scripts(monkeypatch,tmp_path):
    async def fetch(url):return url,'<title>少羽的主页</title><meta name="description" content="公开的游戏主播主页"><script>steal()</script>','text/html'
    monkeypatch.setattr(web,'fetch_public_page',fetch)
    result=asyncio.run(web.WebFetch(tmp_path).execute({'url':'https://example.com'}))
    data=json.loads(result.content)
    assert not result.is_error and '公开的游戏主播主页' in data['content'] and 'steal()' not in data['content']


def test_terms_strip_generic_affixes_inside_continuous_chinese():
    # “少羽主播是谁”若整体当成关键词，相关页面会被字面匹配全部过滤掉。
    assert terms('少羽主播是谁')==['少羽']
    assert terms('网络主播 少羽 主播 少羽')==['少羽']
    assert terms('玉林 明天天气')==['玉林','明天天气']


def test_rewrite_keeps_one_discriminator_then_falls_back_to_the_bare_name():
    assert rewrite_queries('网络主播 少羽 主播 少羽','少羽')==['"少羽" 网络主播','"少羽"']
    assert rewrite_queries('少羽 主播','少羽')==['"少羽" 主播','"少羽"']
    assert rewrite_queries('少羽','少羽')==['"少羽"']


def test_rewrite_without_focus_only_collapses_duplicates():
    assert rewrite_queries('AI agent news')==[]
    assert rewrite_queries('少羽 少羽 主播')==['少羽 主播']


def test_provider_order_follows_script_and_credentials():
    assert web._provider_order('少羽 主播','','auto')==['360','bing']
    assert web._provider_order('Open-Meteo API','','auto')==['bing','360']
    assert web._provider_order('少羽','key','auto')==['tavily','360','bing']
    assert web._provider_order('少羽','key','bing')==['bing']


def test_matched_sources_attach_real_text_so_the_model_can_answer(monkeypatch,tmp_path):
    async def search(*args):return [item('少羽的直播间','游戏主播')]
    async def fetch(url):return url,'<title>少羽</title><p>'+'导语'*400+'少羽是虎牙主播，2024年出道。</p>','text/html'
    monkeypatch.setattr(web,'_search_provider',search)
    monkeypatch.setattr(web,'fetch_public_page',fetch)
    data=json.loads(execute(tmp_path,focus='少羽').content)
    assert data['status']=='ok' and data['results']
    assert data['sources'][0]['focus_mentioned'] is True
    assert '虎牙主播' in data['sources'][0]['excerpt']
    assert data['next_action'].startswith('sources 已附带')


def test_unreadable_sources_are_reported_instead_of_faked(monkeypatch,tmp_path):
    async def search(*args):return [item('少羽的直播间')]
    monkeypatch.setattr(web,'_search_provider',search)
    data=json.loads(execute(tmp_path,focus='少羽').content)
    assert data['sources']==[] and '必须用 web_fetch' in data['next_action']


def test_provider_supplied_article_text_skips_a_second_fetch(monkeypatch,tmp_path):
    fetched=[]
    async def search(*args):
        return [{'title':'少羽简介','snippet':'','url':'https://example.com/a','published_at':'',
                 'content':'少羽，游戏主播，直播间在虎牙。'*40}]
    async def fetch(url):fetched.append(url);return url,'','text/plain'
    monkeypatch.setattr(web,'_search_provider',search)
    monkeypatch.setattr(web,'fetch_public_page',fetch)
    data=json.loads(execute(tmp_path,focus='少羽').content)
    assert '虎牙' in data['sources'][0]['excerpt'] and fetched==[]


def test_autoread_stays_inside_its_own_budget(monkeypatch,tmp_path):
    async def search(*args):return [item('少羽的直播间')]
    async def fetch(url):await asyncio.Event().wait()
    monkeypatch.setattr(web,'_search_provider',search)
    monkeypatch.setattr(web,'fetch_public_page',fetch)
    monkeypatch.setattr(web,'AUTOREAD_BUDGET_SECONDS',.02)
    data=json.loads(execute(tmp_path,focus='少羽').content)
    assert data['status']=='ok' and data['results'] and data['sources']==[]


def test_one_stalled_source_does_not_discard_the_other(monkeypatch,tmp_path):
    async def search(*args):return [item('少羽的直播间','','https://example.com/a'),item('少羽主页','','https://example.com/b')]
    async def fetch(url):
        if url.endswith('/b'):await asyncio.Event().wait()
        return url,'<title>少羽</title><p>少羽是虎牙主播。</p>','text/html'
    monkeypatch.setattr(web,'_search_provider',search)
    monkeypatch.setattr(web,'fetch_public_page',fetch)
    monkeypatch.setattr(web,'AUTOREAD_BUDGET_SECONDS',.3)
    data=json.loads(execute(tmp_path,focus='少羽').content)
    assert [s['url'] for s in data['sources']]==['https://example.com/a']
    assert data['next_action'].startswith('sources 已附带')


def test_one_stalled_source_does_not_discard_the_other(monkeypatch,tmp_path):
    async def search(*args):return [item('少羽的直播间','','https://example.com/a'),item('少羽主页','','https://example.com/b')]
    async def fetch(url):
        if url.endswith('/b'):await asyncio.Event().wait()
        return url,'<title>少羽</title><p>少羽是虎牙主播。</p>','text/html'
    monkeypatch.setattr(web,'_search_provider',search)
    monkeypatch.setattr(web,'fetch_public_page',fetch)
    monkeypatch.setattr(web,'AUTOREAD_BUDGET_SECONDS',.3)
    data=json.loads(execute(tmp_path,focus='少羽').content)
    assert [s['url'] for s in data['sources']]==['https://example.com/a']
    assert data['next_action'].startswith('sources 已附带')


def test_one_keyword_hit_is_not_enough_for_a_multi_term_query():
    # “OpenAI 招生页”命中 openai 一个词，不能当作“最新模型发布说明”。
    selected,rejected=select_relevant([item('OpenAI','招生项目申请','https://openai.smapply.org')],'OpenAI latest model release notes')
    assert not selected and rejected==1


def test_date_terms_do_not_count_against_coverage():
    selected,_=select_relevant([item('Forecast','Tomorrow: rain 玉林')],'玉林 2026-10-19 天气')
    assert selected


def test_results_without_title_or_summary_are_dropped(monkeypatch,tmp_path):
    async def search(*args):
        return [{'title':'','snippet':'','url':'https://example.com/x','published_at':''},item('少羽的直播间')]
    monkeypatch.setattr(web,'_search_provider',search)
    data=json.loads(execute(tmp_path,focus='少羽').content)
    assert [x['title'] for x in data['results']]==['少羽的直播间']
