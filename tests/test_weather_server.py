"""Weather MCP：7 天预报 + 直连优先/代理兜底的重试语义。"""

import json
import asyncio
from contextlib import contextmanager
from datetime import date
from codepulse.tool import weather

import httpx
import pytest

from mcp_servers import weather_server


def _mock_stream(monkeypatch, get):
    @contextmanager
    def stream(method, url, *, headers, **options):
        assert method == "GET" and headers == {"Accept-Encoding": "identity"}
        result = get(url, **options)
        if isinstance(result, dict):
            result = httpx.Response(200, json=result, request=httpx.Request(method, url))
        yield result

    monkeypatch.setattr(weather_server.httpx, "stream", stream)


def _payload(two_days=True):
    daily = {
        "time": ["2026-10-09", "2026-10-10"],
        "weather_code": [0, 61],
        "temperature_2m_min": [21.4, 19.0],
        "temperature_2m_max": [30.8, 27.0],
        "precipitation_probability_max": [2, 70],
    }
    if not two_days:
        daily = {key: values[:1] for key, values in daily.items()}
    return {
        "current": {
            "weather_code": 0,
            "temperature_2m": 24.3,
            "apparent_temperature": 26.6,
            "relative_humidity_2m": 71,
            "wind_speed_10m": 5.8,
        },
        "daily": daily,
    }


def _install_backend(monkeypatch, payload):
    requests = []
    async def fetch(url, params):
        requests.append((url, params))
        if url == weather.GEOCODING_API:
            return {'results': [{'name': '玉林', 'admin1': '广西', 'latitude': 22.65541, 'longitude': 110.17819}]}
        return payload
    monkeypatch.setattr(weather, '_get_json', fetch)
    monkeypatch.setattr(weather, '_today', lambda: date(2026, 10, 9))
    return requests


def test_get_weather_includes_seven_day_forecast(monkeypatch):
    requests = _install_backend(monkeypatch, _payload())
    result = json.loads(asyncio.run(weather_server.get_weather('玉林', '广西')))
    assert requests[1][1]['forecast_days'] == 7
    assert requests[1][1]['timezone'] == 'Asia/Shanghai'
    assert result['天气来源数量'] == 1
    assert result['未来7天'][0]['最低气温°C'] == 21.4
    assert result['未来7天'][1]['天气'] == '小雨'
    assert result['未来7天'][1]['降水概率%'] == 70
    assert result['sources'][0]['url'].startswith(weather.FORECAST_API)


def test_get_weather_reports_partial_daily_data(monkeypatch):
    _install_backend(monkeypatch, _payload(False))
    result = json.loads(asyncio.run(weather_server.get_weather('玉林', '广西')))
    assert len(result['未来7天']) == 1
    assert result['未来7天'][0]['日期'] == '2026-10-09'


def test_get_weather_handles_mismatched_daily_lengths(monkeypatch):
    payload = _payload()
    payload['daily']['temperature_2m_max'] = payload['daily']['temperature_2m_max'][:1]
    _install_backend(monkeypatch, payload)
    result = json.loads(asyncio.run(weather_server.get_weather('玉林', '广西')))
    assert len(result['未来7天']) == 1


def test_geocode_rejects_province_without_match(monkeypatch):
    results = {"results": [{
        "name": "玉林", "admin1": "广西壮族自治区", "latitude": 22.65, "longitude": 110.18,
    }]}
    _mock_stream(monkeypatch, lambda *args, **kwargs: results)

    with pytest.raises(ValueError, match="没有找到「陕西玉林」"):
        weather_server._geocode("玉林", "陕西")


def test_exact_hanzi_wins_over_homophone_candidates(monkeypatch):
    candidates = {'results': [
        {'name': '榆林', 'admin1': '陕西', 'latitude': 38.29, 'longitude': 109.75},
        {'name': '玉林', 'admin1': '广西', 'latitude': 22.65, 'longitude': 110.18}]}
    monkeypatch.setattr(weather_server, '_get_json', lambda *a, **k: candidates)
    assert weather_server._geocode('玉林', '')['admin1'] == '广西'
    assert weather_server._geocode('榆林', '')['admin1'] == '陕西'


def test_province_match_cannot_replace_the_requested_city(monkeypatch):
    candidates = {'results': [{'name': '桂林', 'admin1': '广西', 'latitude': 25.27, 'longitude': 110.29}]}
    monkeypatch.setattr(weather_server, '_get_json', lambda *a, **k: candidates)
    async def fetch(*args): return candidates
    monkeypatch.setattr(weather, '_get_json', fetch)
    result = json.loads(asyncio.run(weather_server.get_weather('玉林', '广西')))
    assert result['status'] == 'not_found'


def test_true_homonyms_return_structured_options_and_can_be_selected(monkeypatch):
    candidates = {'results': [
        {'id': 1, 'name': '长安', 'admin1': '甲省', 'admin2': '甲县', 'latitude': 30, 'longitude': 110},
        {'id': 2, 'name': '长安', 'admin1': '甲省', 'admin2': '乙县', 'latitude': 31, 'longitude': 111}]}
    monkeypatch.setattr(weather_server, '_get_json', lambda *a, **k: candidates)
    async def fetch(*args): return candidates
    monkeypatch.setattr(weather, '_get_json', fetch)
    result = json.loads(asyncio.run(weather_server.get_weather('长安', '甲省')))
    assert result['status'] == 'needs_confirmation'
    assert len(result['options']) == 2
    assert '请确认用户' not in json.dumps(result, ensure_ascii=False)
    assert weather_server._geocode('长安', '甲省', '2')['admin2'] == '乙县'


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError])
def test_transient_network_error_is_retried(monkeypatch, failure):
    calls = []
    monkeypatch.setattr(weather_server.time, "sleep", lambda delay: None)

    def get(url, *, params, timeout, trust_env):
        calls.append(trust_env)
        if len(calls) == 1:
            raise failure("temporary TLS interruption")
        return {"results": [{"name": "玉林", "admin1": "广西", "latitude": 22.65, "longitude": 110.18}]}

    _mock_stream(monkeypatch, get)
    result = weather_server._geocode("玉林", "广西")
    assert len(calls) == 2  # 直连失败一次后同路径重试即成功
    assert calls[0] is False
    assert result["name"] == "玉林"


def test_retries_cover_both_connection_plans(monkeypatch):
    calls = []
    monkeypatch.setattr(weather_server.time, "sleep", lambda delay: None)

    def get(url, *, params, timeout, trust_env):
        calls.append(trust_env)
        raise httpx.ConnectError("EOF")

    _mock_stream(monkeypatch, get)
    with pytest.raises(RuntimeError, match="均已重试"):
        weather_server._get_json(weather_server.FORECAST_API, {})
    # 直连与代理各重试一次，共 ATTEMPTS_PER_PLAN * len(CONNECTION_PLANS) 次
    assert calls == [False, False, True, True]


def test_http_status_error_is_not_retried(monkeypatch):
    calls = []

    def get(url, *, params, timeout, trust_env):
        calls.append(trust_env)
        request = httpx.Request("GET", url)
        return httpx.Response(400, request=request)

    _mock_stream(monkeypatch, get)
    with pytest.raises(httpx.HTTPStatusError):
        weather_server._get_json(weather_server.FORECAST_API, {})
    assert len(calls) == 1


def test_geocode_aborts_oversized_reply_without_retry(monkeypatch):
    calls = []

    def get(url, **_):
        calls.append(url)
        return {"results": ["large" * 100]}

    monkeypatch.setattr(weather, "MAX_WEATHER_RESPONSE_BYTES", 64)
    _mock_stream(monkeypatch, get)
    with pytest.raises(ValueError, match="上限"):
        weather_server._geocode("玉林", "广西")
    assert len(calls) == 1
