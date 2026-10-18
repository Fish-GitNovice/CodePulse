"""CodePulse 天气查询 MCP Server。

中文城市名先精确核对地理编码候选，再按省份筛选和坐标消重。
搜索结果不匹配时报告未找到，不用相近名称替代用户原文。
免费公开 API，无需任何密钥。

在 .codepulse.yaml 中的接法：
  weather:
    type: stdio
    command: <python 路径>
    args: ["<本文件路径>"]
"""
from __future__ import annotations

import json
import time

import httpx
from mcp.server.fastmcp import FastMCP
from codepulse.entities import resolve_places

GEOCODING_API = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_API = "https://api.open-meteo.com/v1/forecast"
# MCPClient gives one tool call 30 seconds. Two connection plans with one
# retry each stay below that budget even when both paths are slow.
TIMEOUT = 6.0
RETRY_DELAY = 0.5
# 直连优先：Open-Meteo 在国内可直连，而本机代理链路不稳时会出现
# "SSL: UNEXPECTED_EOF_WHILE_READING" 或读超时。先直连，失败后再退回
# 系统代理兜底（兼容必须走代理才能出网的环境）。
CONNECTION_PLANS = (False, True)  # httpx trust_env 取值：False=直连，True=走系统代理
ATTEMPTS_PER_PLAN = 2
RETRYABLE_ERRORS = (httpx.TransportError,)  # 覆盖 ConnectError/SSLError/ReadTimeout/RemoteProtocolError 等


def _wmo_text(code) -> str:
    try:
        return WMO_CODES.get(int(code), f"天气代码 {code}")
    except (TypeError, ValueError):
        return "未知"


def _get_json(url: str, params: dict) -> dict:
    """Retry a transient TLS/network interruption on an idempotent GET.

    直连与系统代理两条路径各重试一次，任一路径成功即返回。
    """
    last_exc: Exception | None = None
    for trust_env in CONNECTION_PLANS:
        for attempt in range(ATTEMPTS_PER_PLAN):
            try:
                response = httpx.get(url, params=params, timeout=TIMEOUT, trust_env=trust_env)
                response.raise_for_status()
                return response.json()
            except RETRYABLE_ERRORS as exc:
                last_exc = exc
                if attempt + 1 < ATTEMPTS_PER_PLAN:
                    time.sleep(RETRY_DELAY)
        time.sleep(RETRY_DELAY)
    raise RuntimeError(
        f"天气服务连接失败（直连和系统代理均已重试）：{last_exc}"
    ) from last_exc
WMO_CODES = {
    0: "晴", 1: "基本晴", 2: "多云", 3: "阴",
    45: "雾", 48: "雾凇",
    51: "小毛毛雨", 53: "毛毛雨", 55: "大毛毛雨",
    61: "小雨", 63: "中雨", 65: "大雨",
    66: "冻雨", 67: "强冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒",
    80: "阵雨", 81: "强阵雨", 82: "暴雨",
    85: "小阵雪", 86: "大阵雪",
    95: "雷阵雨", 96: "雷阵雨伴冰雹", 99: "强雷阵雨伴冰雹",
}

mcp = FastMCP("codepulse-weather")


def _geocode(city: str, province: str, location_id: str = '') -> dict | list[dict]:
    """把中文城市名解析成坐标；有歧义时返回候选列表。"""
    data = _get_json(
        GEOCODING_API,
        {"name": city, "language": "zh", "count": 10},
    )
    results = resolve_places(city, province, data.get("results") or [])
    if not results:
        raise ValueError(f"没有找到「{province}{city}」的精确匹配，未用相近名称替代。")
    locations = [{**item, 'location_id': str(item.get('id') or f"{item['latitude']},{item['longitude']}")}
                 for item in results]
    if location_id:
        locations = [item for item in locations if item['location_id'] == location_id]
        if not locations:
            raise ValueError(f"没有找到「{province}{city}」对应的地点标识。")
    return locations[0] if len(locations) == 1 else locations


@mcp.tool(annotations={"readOnlyHint": True})
def get_weather(city: str, province: str = "", location_id: str = '') -> str:
    """按用户原文的中文城市名查询中国城市当前天气和七天预报。可附省份；仅工具返回 needs_confirmation 时结合上下文选候选，仍无法确定才询问；同省重名可用返回的 location_id 重查。"""
    try:
        resolved = _geocode(city, province, location_id) if location_id else _geocode(city, province)
    except ValueError as exc:
        return json.dumps({'status': 'not_found', 'query': {'city': city, 'province': province},
                           'message': str(exc)}, ensure_ascii=False)
    if isinstance(resolved, list):
        return json.dumps({'status': 'needs_confirmation', 'query': {'city': city, 'province': province},
                           'missing_information': '地点所属行政区或地点标识',
                           'options': [{'label': ''.join(str(item.get(k, '')) for k in ('admin1', 'admin2', 'admin3', 'name')),
                                        'value': str(item['name']), 'province': item.get('admin1', ''),
                                        'location_id': item.get('location_id', f"{item['latitude']},{item['longitude']}"),
                                        'latitude': item['latitude'], 'longitude': item['longitude']}
                                       for item in resolved]}, ensure_ascii=False)
    latitude, longitude = resolved["latitude"], resolved["longitude"]
    place = f"{resolved['admin1']}{resolved['name']}"
    data = _get_json(
        FORECAST_API,
        {
            "latitude": latitude,
            "longitude": longitude,
            "current": "temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,weather_code",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
            "timezone": "auto",
            "forecast_days": 7,
        },
    )
    current = data["current"]
    daily = data["daily"]
    forecast = {
        'status': 'ok',
        "地点": place,
        "坐标": f"{latitude},{longitude}",
        "当前天气": _wmo_text(current["weather_code"]),
        "气温": f'{current["temperature_2m"]}°C（体感 {current["apparent_temperature"]}°C）',
        "湿度": f'{current["relative_humidity_2m"]}%',
        "风速": f'{current["wind_speed_10m"]} km/h',
    }
    keys = ("time", "weather_code", "temperature_2m_min", "temperature_2m_max", "precipitation_probability_max")
    day_count = min((len(daily.get(key, [])) for key in keys), default=0)
    if day_count:
        forecast["未来7天"] = [
            {
                "日期": daily["time"][i],
                "天气": _wmo_text(daily["weather_code"][i]),
                "气温范围": f'{daily["temperature_2m_min"][i]}~{daily["temperature_2m_max"][i]}°C',
                "最高降水概率": f'{daily["precipitation_probability_max"][i]}%',
            }
            for i in range(day_count)
        ]
    else:
        forecast["未来7天"] = "天气服务暂未返回完整的每日预报数据"
    return json.dumps(forecast, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    mcp.run()
