"""普通聊天无需配置 MCP 也能查天气，并沿用精确地点、日期与权限边界。"""
import asyncio
import json
from datetime import date

import httpx
import pytest

from codepulse.tool import new_default_registry
from codepulse.tool import weather
from codepulse.permission import PermissionEngine
from codepulse.preferences import preferences_from_mapping


@pytest.fixture(autouse=True)
def weather_clock(monkeypatch):
    monkeypatch.setattr(weather, '_today', lambda: date(2026, 10, 18))


def location(name='玉林', province='广西壮族自治区', identifier=1):
    return {'id':identifier, 'name':name, 'country_code':'CN', 'admin1':province, 'latitude':22.65541, 'longitude':110.17819}


def forecast():
    return {'timezone':'Asia/Shanghai','daily':{'time':['2026-10-18','2026-10-19'], 'weather_code':[0,61],
            'temperature_2m_min':[23,20], 'temperature_2m_max':[33,28], 'precipitation_probability_max':[5,70]}}


def test_plain_chat_registry_has_weather_without_project_mcp(tmp_path):
    tool = new_default_registry(tmp_path).get('get_weather')
    assert tool and tool.read_only and not (tmp_path/'.codepulse.yaml').exists()


def test_exact_city_dates_and_sources_are_returned(monkeypatch, tmp_path):
    calls=[]
    async def fetch(url, params):
        calls.append((url,params))
        return {'results':[location(),location('榆林','陕西省',2)]} if url==weather.GEOCODING_API else forecast()
    monkeypatch.setattr(weather,'_get_json',fetch)
    result=asyncio.run(new_default_registry(tmp_path).execute('get_weather',{'city':'玉林','province':'广西'}))
    data=json.loads(result.content)
    assert not result.is_error and data['status']=='ok' and data['地点']=='广西壮族自治区玉林'
    assert data['未来7天'][1]['日期']=='2026-10-19'
    assert data['未来7天'][1]['最低气温°C']==20 and data['未来7天'][1]['天气']=='小雨'
    assert calls[0][1]['name']=='玉林' and calls[1][1]['forecast_days']==7
    assert data['sources'][0]['url'].startswith(weather.FORECAST_API+'?')
    assert data['天气来源数量'] == 1 and data['Open-Meteo内部模式'] == ['best_match']


def test_not_found_does_not_substitute_similar_city(monkeypatch,tmp_path):
    async def fetch(url,params):
        assert url==weather.GEOCODING_API
        return {'results':[location('榆林','陕西省')]}
    monkeypatch.setattr(weather,'_get_json',fetch)
    result=asyncio.run(weather.GetWeather(tmp_path).execute({'city':'玉林'}))
    assert result.is_error and result.code=='location_not_found'


def test_real_ambiguity_returns_candidate_ids(monkeypatch,tmp_path):
    async def fetch(url,params):
        a,b=location('同名',identifier=1),location('同名',identifier=2)
        b['longitude']=111
        return {'results':[a,b]}
    monkeypatch.setattr(weather,'_get_json',fetch)
    data=json.loads(asyncio.run(weather.GetWeather(tmp_path).execute({'city':'同名'})).content)
    assert data['status']=='needs_confirmation' and len(data['options'])==2
    assert [p['location_id'] for p in data['options']]==['1','2']


@pytest.mark.parametrize('mode,effect',[('default','allow'),('plan','allow'),('acceptEdits','allow'),('bypassPermissions','allow')])
def test_weather_respects_network_mode_and_parameters(tmp_path,mode,effect):
    engine=PermissionEngine(tmp_path,mode=mode,user_dir=tmp_path/'home')
    args={'city':'玉林','province':'广西'}
    decision=engine.check('get_weather',args)
    assert decision.effect==effect and engine.request('get_weather',args,decision).category=='network'
    assert '广西' in engine.request('get_weather',args,decision).content
    assert engine.check('get_weather',{'city':'玉林','inject':'extra'}).effect=='deny'


def test_partial_forecast_does_not_invent_days(monkeypatch,tmp_path):
    async def fetch(url,params):
        if url==weather.GEOCODING_API:return {'results':[location()]}
        data=forecast();data['daily']['temperature_2m_min']=[23];return data
    monkeypatch.setattr(weather,'_get_json',fetch)
    data=json.loads(asyncio.run(weather.GetWeather(tmp_path).execute({'city':'玉林'})).content)
    assert len(data['未来7天'])==1


def test_cancellation_stops_active_weather_request(monkeypatch,tmp_path):
    stopped=[]
    async def fetch(*args):
        try:await asyncio.Event().wait()
        finally:stopped.append(True)
    monkeypatch.setattr(weather,'_get_json',fetch)
    result=asyncio.run(new_default_registry(tmp_path).execute('get_weather',{'city':'玉林'},timeout=.03))
    assert result.code=='timeout' and stopped==[True]


def test_existing_network_preferences_add_weather_once():
    tools=['read','web_search','web_fetch']
    migrated=preferences_from_mapping({'enabled_tools':tools,'network_tools_version':1},1)
    assert 'get_weather' in migrated.enabled_tools
    disabled=preferences_from_mapping({'enabled_tools':tools,'network_tools_version':2},1)
    assert 'get_weather' not in disabled.enabled_tools


def test_timeout_is_failure_not_a_fabricated_forecast(monkeypatch,tmp_path):
    async def fetch(*args):raise httpx.ReadTimeout('fixture')
    monkeypatch.setattr(weather,'_get_json',fetch)
    result=asyncio.run(weather.GetWeather(tmp_path).execute({'city':'玉林'}))
    assert result.is_error and result.code=='network_timeout'
