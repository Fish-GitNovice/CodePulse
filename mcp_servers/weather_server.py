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
async def get_weather(city: str, province: str = "", location_id: str = '') -> str:
    """多来源综合查询中国城市天气，返回具体日期、来源链接与分歧。仅 needs_confirmation 时核对同名候选；缺失字段不编造，US AQI 不套中国等级。"""
    import asyncio
    from pathlib import Path
    from codepulse.tool.weather import GetWeather

    tool = GetWeather(Path.cwd())
    try:
        result = await asyncio.wait_for(tool.execute({'city': city, 'province': province, 'location_id': location_id}), tool.timeout)
    except TimeoutError:
        return json.dumps({'status': 'unavailable', 'code': 'network_timeout', 'message': '天气查询超时，未生成天气结论。'}, ensure_ascii=False)
    # Preserve structured location ambiguity/errors as well as success payloads.
    try:
        payload = json.loads(result.content)
    except (ValueError, TypeError):
        payload = {'status': 'unavailable' if result.is_error else 'ok', 'message': result.content}
    if result.is_error:
        payload.update(is_error=True, code=result.code)
    return json.dumps(payload, ensure_ascii=False)


if __name__ == "__main__":
    mcp.run()
