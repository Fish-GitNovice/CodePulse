"""应用内置天气工具：普通聊天与任意项目均可用，不依赖项目 MCP 配置。"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from collections.abc import Mapping, Sequence
from typing import Any
import json
import time
from threading import Lock
from urllib.parse import urlencode
import weakref

from ..entities import resolve_places
from .base import BaseTool, Result, schema
from .weather_sources import (CHINA_TIME, WTTR_API, MET_API, AIR_API, number, in_horizon,
                              nearby, local_time, parse_wttr, parse_met, current_reference, merge_days)

GEOCODING_API = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_API = "https://api.open-meteo.com/v1/forecast"
# Open-Meteo 内部模型不计为三个服务来源。
MODELS = (("ecmwf_ifs025", "ECMWF"), ("gfs_seamless", "GFS"), ("icon_seamless", "ICON"))
DAILY_VARS = ("weather_code", "temperature_2m_min", "temperature_2m_max", "precipitation_probability_max")
SOURCE_TIMEOUT = 8.0
_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_CACHE_LOCK = Lock()
WMO_CODES: dict[float, str] = {0: "晴", 1: "基本晴", 2: "多云", 3: "阴", 45: "雾", 48: "雾凇",
             51: "小毛毛雨", 53: "毛毛雨", 55: "较强毛毛雨", 56: "轻微冻毛毛雨", 57: "冻毛毛雨",
             61: "小雨", 63: "中雨", 65: "大雨", 66: "冻雨", 67: "强冻雨",
             71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒", 80: "小阵雨", 81: "阵雨", 82: "强阵雨",
             85: "小阵雪", 86: "强阵雪", 95: "雷暴", 96: "雷暴伴冰雹", 99: "强雷暴伴冰雹"}


def _median(values: Sequence[float]) -> float:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[middle])
    return (ordered[middle - 1] + ordered[middle]) / 2


def _readings(daily: dict[str, Any], index: int) -> dict[str, dict[str, float]]:
    """取某一天各模式的读数；没有模式后缀时按单模式返回（兼容 best_match 响应）。"""
    readings: dict[str, dict[str, float]] = {}
    suffixed = any(f'{name}_{model}' in daily for model, _ in MODELS for name in DAILY_VARS)
    for model, label in (MODELS if suffixed else ((None, 'best_match'),)):
        row: dict[str, float] = {}
        for name in DAILY_VARS:
            series = daily.get(f'{name}_{model}' if model else name)
            raw = series[index] if isinstance(series, list) and index < len(series) else None
            value = number(raw, 0, 100) if name in ('weather_code', 'precipitation_probability_max') else number(raw)
            if value is not None:
                row[name] = value
        if (all(name in row for name in DAILY_VARS[:3])
                and row['weather_code'] in WMO_CODES
                and row['temperature_2m_min'] <= row['temperature_2m_max']):
            readings[label] = row
    return readings


def _agreement(readings: Mapping[str, Mapping[str, float]]) -> tuple[str, float]:
    if len(readings) < 2:
        return "单一模式", 0
    high = [row["temperature_2m_max"] for row in readings.values()]
    low = [row["temperature_2m_min"] for row in readings.values()]
    rain = [row['precipitation_probability_max'] for row in readings.values() if 'precipitation_probability_max' in row]
    spread_temp = max(max(high) - min(high), max(low) - min(low))
    spread_rain = max(rain) - min(rain) if rain else 0
    if spread_temp <= 2 and spread_rain <= 20:
        return "高", spread_temp
    if spread_temp <= 4 and spread_rain <= 40:
        return "中", spread_temp
    return "低", spread_temp


def _merge_day(readings: Mapping[str, Mapping[str, float]], date: str) -> dict[str, Any]:
    """以中位数作结论，天气现象取多数；分歧大时附各模式读数。"""
    codes = [row["weather_code"] for row in readings.values()]
    # 稳定排序：票数相同时保留 MODELS 顺序里靠前的模式（ECMWF 优先）。
    code = sorted(codes, key=lambda item: -codes.count(item))[0]
    verdict, spread = _agreement(readings)
    day: dict[str, Any] = {"日期": date, "天气": WMO_CODES.get(code, "未知"),
           "最低气温°C": round(_median([row["temperature_2m_min"] for row in readings.values()]), 1),
           "最高气温°C": round(_median([row["temperature_2m_max"] for row in readings.values()]), 1),
           "模式一致性": verdict}
    rain = [row['precipitation_probability_max'] for row in readings.values() if 'precipitation_probability_max' in row]
    if rain:
        day['降水概率%'] = round(_median(rain))
        day['概率口径'] = '各模式的时段降水概率最大值取中位数，非全天降雨概率'
    if verdict not in ("高", "单一模式"):
        day["各模式"] = {label: {"天气": WMO_CODES.get(row["weather_code"], "未知"),
                                 "最低气温°C": row["temperature_2m_min"], "最高气温°C": row["temperature_2m_max"],
                                 **({'降水概率%': row['precipitation_probability_max']} if 'precipitation_probability_max' in row else {})}
                         for label, row in readings.items()}
        day["温差分歧°C"] = round(spread, 1)
    return day


_WEATHER_CLIENTS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[bool, Any]] = weakref.WeakKeyDictionary()
_WORKING_TRUST_ENV: bool | None = None


MAX_WEATHER_RESPONSE_BYTES = 2 * 1024 * 1024


class WeatherBody:
    """Use the same limit for synchronous geocoding and async forecasts."""

    def __init__(self, headers: Mapping[str, str]) -> None:
        if headers.get('Content-Encoding', 'identity').strip().lower() != 'identity':
            raise ValueError('天气响应编码不受支持')
        size = headers.get('Content-Length')
        if size is not None and not 0 <= int(size) <= MAX_WEATHER_RESPONSE_BYTES:
            raise ValueError('天气响应超出大小上限')
        self.body = bytearray()

    def append(self, chunk: bytes) -> None:
        if len(self.body) + len(chunk) > MAX_WEATHER_RESPONSE_BYTES:
            raise ValueError('天气响应超出大小上限')
        self.body.extend(chunk)

    def parse(self) -> dict[str, Any]:
        data = json.loads(self.body)
        if not isinstance(data, dict):
            raise ValueError('天气响应不是对象')
        return data


def _is_real_httpx_client(cls: Any) -> bool:
    return isinstance(cls, type) and getattr(cls, '__module__', '').startswith('httpx')


def _get_weather_client(trust_env: bool) -> tuple[Any, bool]:
    import httpx

    if not _is_real_httpx_client(httpx.AsyncClient):
        return (
            httpx.AsyncClient(
                timeout=3.5,
                trust_env=trust_env,
                headers={'User-Agent': 'CodePulse/0.1 weather-client'},
            ),
            False,
        )
    loop = asyncio.get_running_loop()
    per_loop = _WEATHER_CLIENTS.setdefault(loop, {})
    client = per_loop.get(trust_env)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            timeout=3.5,
            trust_env=trust_env,
            headers={'User-Agent': 'CodePulse/0.1 weather-client'},
        )
        per_loop[trust_env] = client
    return client, True


async def _get_json(url: str, params: dict[str, Any]) -> dict[str, Any]:
    global _WORKING_TRUST_ENV
    # Fixed provider endpoints only; bounded cache also respects MET's Expires.
    import httpx
    key = (url, urlencode(params))
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached and cached[0] > time.monotonic():
            return cached[1]
    last_error: httpx.HTTPError | None = None
    real_client = _is_real_httpx_client(httpx.AsyncClient)
    order = (True, False) if (real_client and _WORKING_TRUST_ENV is True) else (False, True)
    for trust_env in order:
        raw_client, pooled = _get_weather_client(trust_env)
        entered = False
        try:
            if not pooled and hasattr(raw_client, '__aenter__'):
                client = await raw_client.__aenter__()
                entered = True
            else:
                client = raw_client
            async with client.stream('GET', url, params=params, headers={'Accept-Encoding': 'identity'}) as response:
                response.raise_for_status()
                body = WeatherBody(response.headers)
                async for chunk in response.aiter_bytes(64 * 1024):
                    body.append(chunk)
                data = body.parse()
            if real_client:
                _WORKING_TRUST_ENV = trust_env
            ttl = 60.0
            if response.headers.get('Expires'):
                from email.utils import parsedate_to_datetime
                try:
                    ttl = max(0, min(300, (parsedate_to_datetime(response.headers['Expires']) - datetime.now(timezone.utc)).total_seconds()))
                except (ValueError, TypeError, OverflowError):
                    pass
            if 'no-store' not in response.headers.get('Cache-Control', ''):
                with _CACHE_LOCK:
                    if len(_CACHE) >= 128:
                        _CACHE.pop(next(iter(_CACHE)))
                    _CACHE[key] = (time.monotonic() + ttl, data)
            return data
        except httpx.TransportError as exc:
            last_error = exc
        finally:
            if not pooled:
                if entered:
                    await raw_client.__aexit__(None, None, None)
                elif hasattr(raw_client, 'aclose'):
                    await raw_client.aclose()
    if last_error is not None:
        raise last_error
    raise RuntimeError('天气服务未能建立连接')


def _today() -> date:
    return datetime.now(CHINA_TIME).date()


async def _bounded_json(url: str, params: dict[str, Any]) -> dict[str, Any]:
    # Includes both connection plans and response parsing, not just socket IO.
    return await asyncio.wait_for(_get_json(url, params), SOURCE_TIMEOUT)


def _open_meteo(data: dict[str, Any], location: Mapping[str, Any], today: date) -> tuple[dict[str, dict[str, Any]], list[str]]:
    if 'latitude' in data and not nearby(data.get('latitude'), data.get('longitude'), location):
        raise ValueError('返回位置与目标城市不符')
    daily = data.get('daily') or {}
    days: dict[str, dict[str, Any]] = {}
    used: list[str] = []
    for index, day in enumerate(daily.get('time') or []):
        if not in_horizon(day, today):
            continue
        readings = _readings(daily, index)
        if readings:
            used.extend(label for label in readings if label not in used)
            days[day] = _merge_day(readings, day)
    return days, used


def _current(name: str, data: dict[str, Any]) -> dict[str, Any] | None:
    if name == 'Open-Meteo':
        # A multi-model response may only expose suffixed current variables.
        current = data.get('current') or {}
        suffix = next((f'_{model}' for model, _ in MODELS if f'temperature_2m_{model}' in current), '')
        return current_reference(name, current.get('time') or '', [
            (label, current.get(key + suffix), low, high) for label, key, low, high in (
                ('气温°C', 'temperature_2m', -100, 100), ('湿度%', 'relative_humidity_2m', 0, 100),
                ('风速km/h', 'wind_speed_10m', 0, 500), ('风向角度', 'wind_direction_10m', 0, 360))])
    if name == 'wttr.in':
        current = (data.get('current_condition') or [{}])[0]
        try:
            stamp = datetime.strptime(current['localObsDateTime'], '%Y-%m-%d %I:%M %p').replace(tzinfo=CHINA_TIME).isoformat()
        except (KeyError, ValueError, TypeError):
            return None
        return current_reference(name, stamp, [
            ('气温°C', current.get('temp_C'), -100, 100), ('湿度%', current.get('humidity'), 0, 100),
            ('风速km/h', current.get('windspeedKmph'), 0, 500), ('风向角度', current.get('winddirDegree'), 0, 360)])
    series = data.get('properties', {}).get('timeseries') or []
    now = datetime.now(timezone.utc)
    candidates = []
    for entry in series:
        try:
            candidates.append((abs((local_time(entry['time']) - now).total_seconds()), entry))
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
    if not candidates:
        return None
    entry = min(candidates, key=lambda pair: pair[0])[1]
    details = entry.get('data', {}).get('instant', {}).get('details') or {}
    speed = number(details.get('wind_speed'), 0, 150)
    return current_reference(name, entry.get('time'), [
        ('气温°C', details.get('air_temperature'), -100, 100), ('湿度%', details.get('relative_humidity'), 0, 100),
        ('风速km/h', round(speed * 3.6, 1) if speed is not None else None, 0, 540),
        ('风向角度', details.get('wind_from_direction'), 0, 360)])


async def _provider(name: str, url: str, params: dict[str, Any], location: Mapping[str, Any], today: date) -> dict[str, Any]:
    import httpx
    try:
        data = await _bounded_json(url, params)
        used: list[str] = []
        if name == 'Open-Meteo':
            days, used = _open_meteo(data, location, today)
        else:
            days = (parse_wttr if name == 'wttr.in' else parse_met)(data, location, today)
        if not days:
            raise ValueError('未返回目标位置未来七天内有效预报')
        try:
            current = _current(name, data)
        except (ValueError, KeyError, TypeError, AttributeError, IndexError):
            current = None  # Optional current fields must not discard a usable forecast.
        return {'name': name, 'days': days, 'current': current, 'models': used,
                'source': {'title': name + ('（挪威气象研究所）' if name == 'MET Norway' else ''),
                           'url': url + '?' + urlencode(params), 'type': 'weather'}}
    except (TimeoutError, httpx.TimeoutException):
        return {'name': name, 'error': 'timeout'}
    except httpx.HTTPError:
        return {'name': name, 'error': 'network_error'}
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        return {'name': name, 'error': 'invalid_data'}


async def _air_quality(location: Mapping[str, Any]) -> dict[str, Any] | None:
    import httpx
    params = {'latitude': location['latitude'], 'longitude': location['longitude'],
              'current': 'us_aqi,pm2_5', 'timezone': 'Asia/Shanghai', 'domains': 'cams_global', 'forecast_days': 1}
    try:
        data = await _bounded_json(AIR_API, params)
        if not nearby(data.get('latitude'), data.get('longitude'), location):
            return None
        current = data.get('current') or {}
        row = current_reference('Open-Meteo / CAMS', current.get('time') or '', [
            ('US AQI', current.get('us_aqi'), 0, 1000), ('PM2.5 μg/m³', current.get('pm2_5'), 0, 5000)])
        if not row:
            return None
        # 口径写在来源标题里随卡片展示；不放进数据字段，否则模型会原样抄进正文括号。
        row['source'] = {'title': 'Open-Meteo / CAMS 空气质量（模式估计，US AQI 美国口径）',
                         'url': AIR_API + '?' + urlencode(params), 'type': 'air_quality'}
        return row
    except (TimeoutError, httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        return None


class GetWeather(BaseTool):
    name = "get_weather"
    read_only = True
    timeout = 26.0
    description = (
        "查询中国城市真实天气与未来七天逐日预报，应用内置、无需项目配置。"
        "并行查询 Open-Meteo、wttr.in、MET Norway 三个服务并综合核对；Open-Meteo 内部多个模式只算一个服务。"
        "用户问天气、明天是否下雨或气温时优先调用这个工具，而非泛化网页搜索。"
        "city保留用户原文的城市汉字，用户给出省份时一并传province；不要混淆玉林与榆林。"
        "按返回的具体预报日期回答，不拿当前气温代替明天。仅真实候选无法区分时通过ask_user澄清。"
        "回答只给结论：所问日期的天气和气温，必要时加一句出行建议；问到当前情况才带风湿度，问到空气才带 AQI。"
        "不要复述核对过程、来源是否一致、口径差异或数据局限，不要用括号补充说明，也不要罗列来源名称"
        "（来源已由界面卡片展示，正文不必再提）。"
        "以下约束只用于你内部判断，不是要写进回答的内容：0%降水概率不代表保证无雨；"
        "US AQI 是美国口径，不套中国等级；当前时段风湿度不等于全天或明天数值；"
        "来源失败时按剩余来源作答，一个都没有就说暂时查不到，不编造紫外线、空气质量或来源。"
        "status为not_found或工具失败时可继续搜索可靠天气来源。"
    )
    parameters = schema(["city"], city="用户原文的中国城市名，如玉林", province="可选省份，如广西",
                        location_id="有多个真实候选时，可传入返回的地点标识")

    async def _execute(self, args: dict[str, Any]) -> Result:
        import httpx
        city = args["city"].strip()
        province = args.get("province", "").strip()
        if not city or len(city) > 80 or len(province) > 80:
            return Result("请提供有效城市名和可选省份", True, "invalid_arguments")
        try:
            data = await _bounded_json(GEOCODING_API, {"name": city, "language": "zh", "count": 10})
            locations = resolve_places(city, province, data.get("results") or [])
            for item in locations:
                item["location_id"] = str(item.get("id") or f"{item['latitude']},{item['longitude']}")
            if args.get("location_id"):
                locations = [item for item in locations if item["location_id"] == args["location_id"]]
            if not locations:
                return Result(json.dumps({"status": "not_found", "message": f"没有找到「{province}{city}」的精确地点匹配，请核对城市名。"}, ensure_ascii=False), True, "location_not_found")
            if len(locations) > 1:
                return Result(json.dumps({"status": "needs_confirmation", "query": {"city": city, "province": province},
                                          "options": [{"name": item["name"], "province": item.get("admin1", ""),
                                                       "location_id": item["location_id"],
                                                       "label": "".join(str(item.get(k, "")) for k in ("admin1", "admin2", "admin3", "name"))}
                                                      for item in locations]}, ensure_ascii=False))
            location = locations[0]
            coordinates = {"latitude": location["latitude"], "longitude": location["longitude"]}
            params = {**coordinates,
                      "daily": ",".join(DAILY_VARS), "models": ",".join(model for model, _ in MODELS),
                      'current': 'temperature_2m,relative_humidity_2m,wind_speed_10m,wind_direction_10m',
                      'wind_speed_unit': 'kmh', 'timezone': 'Asia/Shanghai', 'forecast_days': 7}
            today = _today()
            wttr_url = WTTR_API + f"{location['latitude']},{location['longitude']}"
            # gather preserves provider priority, isolates failures and propagates
            # outer cancellation to every HTTP request. No sequential slow tail.
            *results, air = await asyncio.gather(
                _provider('Open-Meteo', FORECAST_API, params, location, today),
                _provider('wttr.in', wttr_url, {'format': 'j1', 'lang': 'zh'}, location, today),
                _provider('MET Norway', MET_API, {'lat': location['latitude'], 'lon': location['longitude']}, location, today),
                _air_quality(location))
            available = [result for result in results if 'days' in result]
            days, notes = merge_days([(result['name'], result['days']) for result in available])
            if not days:
                code = 'network_timeout' if all(result.get('error') == 'timeout' for result in results) else 'weather_data_unavailable'
                return Result(json.dumps({'status': 'unavailable', 'message': '所有天气来源暂不可用，未生成天气结论。',
                                          '失败来源': results}, ensure_ascii=False), True, code)
            used: list[str] = next((result['models'] for result in available if result['name'] == 'Open-Meteo'), [])
            payload: dict[str, Any] = {"status": "ok", "地点": "".join(str(location.get(k, "")) for k in ("admin1", "name")),
                       'timezone': 'Asia/Shanghai', 'retrieved_at': datetime.now(timezone.utc).isoformat(),
                       '天气来源数量': len(available), '成功天气来源': [result['name'] for result in available],
                       '失败天气来源': [{result['name']: result['error']} for result in results if 'error' in result],
                       '当前时段参考': [result['current'] for result in available if result['current']],
                       'Open-Meteo内部模式': used,
                       "未来7天": days,
                       'sources': [result['source'] for result in available],
                       'location_source': {'title': 'Open-Meteo 地点解析数据', 'url': GEOCODING_API + '?' + urlencode({'name': city, 'language': 'zh', 'count': 10})},
                       'notice': '以下备注只供你内部判断，不要转述、不要写进回答：按所问日期选预报；'
                                 '全天极值与时段采样不混合；概率不跨口径平均，0%不保证无雨；'
                                 '风湿度使用带时间的当前参考，不代替未来全天数值；只引用实际成功来源，不凑来源数量。'
                                 '给用户的回答要短：天气、气温、必要时一句建议；不叙述来源、核对过程和口径。'
                                 '空气质量、风、湿度缺失则省略，不凭空补全。'}
            if notes:
                # 只在真有需要注意的地方出现；「未见冲突」不生成，免得模型转述。
                payload['核对备注'] = notes
            if air:
                payload['空气质量'] = {key: value for key, value in air.items() if key != 'source'}
                payload['sources'].append(air['source'])
            return Result(json.dumps(payload, ensure_ascii=False))
        except (TimeoutError, httpx.TimeoutException):
            return Result("天气服务请求超时，已尝试直连与环境代理；可重试或搜索可靠天气来源。", True, "network_timeout")
        except httpx.HTTPError:
            return Result("无法连接天气服务，或服务拒绝请求；可重试或搜索可靠天气来源。", True, "network_error")
        except (ValueError, KeyError, TypeError, AttributeError, IndexError):
            return Result("天气服务返回无效数据，未生成预报结论。", True, "weather_data_unavailable")
