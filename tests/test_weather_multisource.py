"""Provider isolation, truthful synthesis and cancellation for the weather chain."""
import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
import json

import httpx
import pytest

from codepulse.tool import weather
from codepulse.tool.weather_sources import parse_met, parse_wttr, current_reference
from mcp_servers import weather_server

TODAY = date(2026, 10, 26)
PLACE = {'name': '玉林', 'admin1': '广西', 'latitude': 22.6554, 'longitude': 110.1782}


def open_data():
    data = {'latitude': PLACE['latitude'], 'longitude': PLACE['longitude'],
            'daily': {'time': [TODAY.isoformat()]}}
    for model, _ in weather.MODELS:
        for name, value in zip(weather.DAILY_VARS, (0, 20, 32, 0)):
            data['daily'][f'{name}_{model}'] = [value]
    return data


def wttr_data():
    return {'nearest_area': [{'latitude': PLACE['latitude'], 'longitude': PLACE['longitude']}],
            'weather': [{'date': TODAY.isoformat(), 'mintempC': '22', 'maxtempC': '30',
                         'hourly': [{'weatherCode': '116', 'chanceofrain': '60'}]}]}


def met_data():
    return {'geometry': {'coordinates': [PLACE['longitude'], PLACE['latitude'], 0]},
            'properties': {'meta': {'units': {'air_temperature': 'celsius'}}, 'timeseries': [
                {'time': '2026-10-26T03:00:00Z', 'data': {
                    'instant': {'details': {'air_temperature': 28, 'relative_humidity': 51, 'wind_speed': 4}},
                    'next_1_hours': {'summary': {'symbol_code': 'clearsky_day'}, 'details': {'precipitation_amount': 0}}}}]}}


def install(monkeypatch, *, failed=()):
    calls = []
    async def fetch(url, params):
        calls.append(url)
        if url == weather.GEOCODING_API:
            return {'results': [PLACE.copy()]}
        if url in failed:
            raise httpx.ReadTimeout('fixture')
        if url == weather.FORECAST_API:
            return open_data()
        if url.startswith(weather.WTTR_API):
            return wttr_data()
        if url == weather.MET_API:
            return met_data()
        return {}  # Optional AQ unavailable: never invent it.
    monkeypatch.setattr(weather, '_get_json', fetch)
    monkeypatch.setattr(weather, '_today', lambda: TODAY)
    return calls


def run(tmp_path):
    result = asyncio.run(weather.GetWeather(tmp_path).execute({'city': '玉林', 'province': '广西'}))
    return result, json.loads(result.content)


def test_three_services_equal_weight_and_no_fake_fields(monkeypatch, tmp_path):
    install(monkeypatch)
    result, payload = run(tmp_path)
    assert not result.is_error
    assert payload['天气来源数量'] == 3 and len(payload['sources']) == 3
    assert payload['Open-Meteo内部模式'] == ['ECMWF', 'GFS', 'ICON']
    day = payload['未来7天'][0]
    assert day['最低气温°C'] == 21 and day['最高气温°C'] == 31
    assert day['来源数量'] == 3 and day['天气存在差异']
    assert day['各来源']['MET Norway']['时段气温范围°C'] == [28, 28]
    assert '最低气温°C' not in day['各来源']['MET Norway']
    assert '降水概率%' not in day['各来源']['MET Norway']
    assert day['降水概率%'] == 0 and day['各来源时段降水概率%']['wttr.in'] == 60
    assert '空气质量' not in payload
    assert payload['未来7天'][0]['日期'] == '2026-10-26'


@pytest.mark.parametrize('failed', [(weather.FORECAST_API,), (weather.FORECAST_API, weather.MET_API)])
def test_other_services_survive_primary_failure(monkeypatch, tmp_path, failed):
    install(monkeypatch, failed=failed)
    result, payload = run(tmp_path)
    assert not result.is_error and payload['天气来源数量'] == 3 - len(failed)
    assert 'Open-Meteo' not in payload['成功天气来源']
    assert all(source['url'].split('?')[0] not in failed for source in payload['sources'])
    if len(failed) == 2:
        # 单源提示放在「核对备注」里，且不写进逐日数据——否则模型会把它当回答内容。
        assert any('只有一个来源' in note for note in payload['核对备注'])
        assert '核对结果' not in payload['未来7天'][0]


def test_single_unsuffixed_response_is_one_model_and_no_mixed_fallback():
    daily = {'weather_code': [0], 'temperature_2m_min': [20], 'temperature_2m_max': [30]}
    assert list(weather._readings(daily, 0)) == ['best_match']
    daily['weather_code_ecmwf_ifs025'] = [1]
    assert weather._readings(daily, 0) == {}


def test_null_rain_does_not_discard_valid_temperatures():
    data = open_data()
    for model, _ in weather.MODELS:
        data['daily'][f'precipitation_probability_max_{model}'] = [None]
    days, _ = weather._open_meteo(data, PLACE, TODAY)
    assert len(days) == 1 and '降水概率%' not in days[TODAY.isoformat()]


@pytest.mark.parametrize('value', [None, float('nan'), float('inf'), True, 'invalid', 200])
def test_invalid_temperature_is_not_synthesized(value):
    data = wttr_data()
    data['weather'][0]['mintempC'] = value
    assert parse_wttr(data, PLACE, TODAY) == {}


def test_provider_date_coordinate_and_units_validation():
    data = wttr_data()
    data['weather'][0]['date'] = '2026-10-25'
    assert not parse_wttr(data, PLACE, TODAY)
    data['nearest_area'][0]['latitude'] = 38
    with pytest.raises(ValueError):
        parse_wttr(data, PLACE, TODAY)
    data = met_data()
    data['properties']['meta']['units']['air_temperature'] = 'fahrenheit'
    with pytest.raises(ValueError):
        parse_met(data, PLACE, TODAY)


def test_met_utc_day_boundary_and_cross_midnight_interval():
    data = met_data()
    entry = data['properties']['timeseries'][0]
    entry['time'] = '2026-10-25T16:00:00Z'  # Beijing 26th midnight
    assert list(parse_met(data, PLACE, TODAY)) == ['2026-10-26']
    entry['time'] = '2026-10-26T15:30:00Z'  # Beijing 23:30, next hour is tomorrow
    day = parse_met(data, PLACE, TODAY)['2026-10-26']
    assert day['天气'] == '未知' and '降水概率%' not in day


def test_stale_current_fields_are_omitted():
    values = [('湿度%', 60, 0, 100)]
    assert current_reference('test', '2026-10-24T10:00:00+08:00', values,
                             now=datetime(2026, 10, 26, tzinfo=timezone.utc)) is None


def test_aqi_is_real_current_and_explicitly_us_standard(monkeypatch, tmp_path):
    install(monkeypatch)
    original = weather._get_json
    async def fetch(url, params):
        if url == weather.AIR_API:
            return {**PLACE, 'current': {'time': datetime.now(timezone.utc).isoformat(), 'us_aqi': 42, 'pm2_5': 12}}
        return await original(url, params)
    monkeypatch.setattr(weather, '_get_json', fetch)
    _, payload = run(tmp_path)
    assert payload['空气质量']['US AQI'] == 42
    # 口径不再作为数据字段（模型会原样抄进正文括号），改为随来源标题展示。
    assert '口径' not in payload['空气质量']
    assert 'US AQI' in next(s for s in payload['sources'] if s['type'] == 'air_quality')['title']
    assert payload['天气来源数量'] == 3 and len(payload['sources']) == 4


def test_sources_start_in_parallel_and_cancel_together(monkeypatch, tmp_path):
    started, stopped = set(), set()
    async def fetch(url, params):
        if url == weather.GEOCODING_API:
            return {'results': [PLACE.copy()]}
        started.add(url)
        try:
            await asyncio.Event().wait()
        finally:
            stopped.add(url)
    monkeypatch.setattr(weather, '_get_json', fetch)
    async def exercise():
        task = asyncio.create_task(weather.GetWeather(tmp_path).execute({'city': '玉林'}))
        for _ in range(20):
            await asyncio.sleep(0)
            if len(started) == 4:
                break
        assert len(started) == 4
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(exercise())
    assert stopped == started


def test_all_timeouts_are_bounded_and_not_success(monkeypatch, tmp_path):
    async def fetch(url, params):
        if url == weather.GEOCODING_API:
            return {'results': [PLACE.copy()]}
        await asyncio.Event().wait()
    monkeypatch.setattr(weather, '_get_json', fetch)
    monkeypatch.setattr(weather, 'SOURCE_TIMEOUT', .02)
    result, data = run(tmp_path)
    assert result.is_error and result.code == 'network_timeout' and data['status'] == 'unavailable'
    assert len(data['失败来源']) == 3


def test_mcp_uses_same_multisource_backend(monkeypatch, tmp_path):
    install(monkeypatch)
    _, builtin = run(tmp_path)
    mcp = json.loads(asyncio.run(weather_server.get_weather('玉林', '广西')))
    for key in ('未来7天', 'sources', '天气来源数量', '成功天气来源'):
        assert mcp[key] == builtin[key]


def test_fixed_endpoint_cache_expires_and_identifies_client(monkeypatch):
    clock, calls = [10.0], []
    monkeypatch.setattr(weather.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(weather, '_CACHE', {})
    class Client:
        def __init__(self, **options):
            assert options['headers']['User-Agent'].startswith('CodePulse/')
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        @asynccontextmanager
        async def stream(self, method, url, params, headers):
            assert method == 'GET' and headers['Accept-Encoding'] == 'identity'
            calls.append((url, params))
            yield httpx.Response(200, json={'value': len(calls)}, request=httpx.Request('GET', url))
    monkeypatch.setattr(httpx, 'AsyncClient', Client)
    async def exercise():
        first = await weather._get_json(weather.MET_API, {'lat': 22, 'lon': 110})
        assert await weather._get_json(weather.MET_API, {'lat': 22, 'lon': 110}) == first
        clock[0] += 61
        assert await weather._get_json(weather.MET_API, {'lat': 22, 'lon': 110}) != first
        assert len(calls) == 2
    asyncio.run(exercise())


def test_transport_failure_retries_proxy_without_caching_error(monkeypatch):
    calls = []
    monkeypatch.setattr(weather, '_CACHE', {})
    class Client:
        def __init__(self, **options): self.proxy = options['trust_env']
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        @asynccontextmanager
        async def stream(self, method, url, params, headers):
            calls.append(self.proxy)
            if not self.proxy:
                raise httpx.ConnectError('fixture')
            yield httpx.Response(200, json={'ok': True}, request=httpx.Request('GET', url))
    monkeypatch.setattr(httpx, 'AsyncClient', Client)
    assert asyncio.run(weather._get_json(weather.MET_API, {})) == {'ok': True}
    assert calls == [False, True]
