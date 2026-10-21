"""应用内置天气工具：普通聊天与任意项目均可用，不依赖项目 MCP 配置。"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from urllib.parse import urlencode

import httpx

from ..entities import resolve_places
from .base import BaseTool, Result, schema

GEOCODING_API = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_API = "https://api.open-meteo.com/v1/forecast"
WMO_CODES = {0: "晴", 1: "基本晴", 2: "多云", 3: "阴", 45: "雾", 48: "雾凇",
             51: "小毛毛雨", 53: "毛毛雨", 55: "较强毛毛雨", 56: "轻微冻毛毛雨", 57: "冻毛毛雨",
             61: "小雨", 63: "中雨", 65: "大雨", 66: "冻雨", 67: "强冻雨",
             71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒", 80: "小阵雨", 81: "阵雨", 82: "强阵雨",
             85: "小阵雪", 86: "强阵雪", 95: "雷暴", 96: "雷暴伴冰雹", 99: "强雷暴伴冰雹"}


async def _get_json(url, params):
    # Both endpoints are fixed. Prefer direct connections; try the user's
    # configured environment proxy once after a transport failure.
    last_error = None
    for trust_env in (False, True):
        try:
            async with httpx.AsyncClient(timeout=7, trust_env=trust_env) as client:
                response = await client.get(url, params=params)
                response.raise_for_status()
                return response.json()
        except httpx.TransportError as exc:
            last_error = exc
    raise last_error


class GetWeather(BaseTool):
    name = "get_weather"
    read_only = True
    timeout = 35.0
    description = (
        "查询中国城市真实天气与未来七天逐日预报，应用内置、无需项目配置。"
        "用户问天气、明天是否下雨或气温时优先调用这个工具，而非泛化网页搜索。"
        "city保留用户原文的城市汉字，用户给出省份时一并传province；不要混淆玉林与榆林。"
        "按返回的具体预报日期回答，不拿当前气温代替明天。仅真实候选无法区分时通过ask_user澄清。"
        "回答注明 Open-Meteo，并引用sources中的原始数据链接。"
        "status为not_found或工具失败时可继续搜索可靠天气来源。"
    )
    parameters = schema(["city"], city="用户原文的中国城市名，如玉林", province="可选省份，如广西",
                        location_id="有多个真实候选时，可传入返回的地点标识")

    async def _execute(self, args):
        city = args["city"].strip()
        province = args.get("province", "").strip()
        if not city or len(city) > 80 or len(province) > 80:
            return Result("请提供有效城市名和可选省份", True, "invalid_arguments")
        try:
            data = await _get_json(GEOCODING_API, {"name": city, "language": "zh", "count": 10})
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
            params = {"latitude": location["latitude"], "longitude": location["longitude"],
                      "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                      "timezone": "auto", "forecast_days": 7}
            data = await _get_json(FORECAST_API, params)
            daily = data.get("daily") or {}
            keys = ("time", "weather_code", "temperature_2m_min", "temperature_2m_max", "precipitation_probability_max")
            count = min((len(daily.get(key, [])) for key in keys), default=0)
            if not count:
                return Result("天气服务暂未返回完整逐日预报，无法确认所问日期的天气。", True, "weather_data_unavailable")
            url = FORECAST_API + "?" + urlencode(params)
            payload = {"status": "ok", "地点": "".join(str(location.get(k, "")) for k in ("admin1", "name")),
                       "timezone": data.get("timezone", "Asia/Shanghai"), "retrieved_at": datetime.now(timezone.utc).isoformat(),
                       "未来7天": [{"日期": daily["time"][i], "天气": WMO_CODES.get(daily["weather_code"][i], "未知"),
                                   "最低气温°C": daily["temperature_2m_min"][i], "最高气温°C": daily["temperature_2m_max"][i],
                                   "降水概率%": daily["precipitation_probability_max"][i]} for i in range(count)],
                       "sources": [{"title": "Open-Meteo 实时天气预报数据", "url": url}],
                       "notice": "按所问日期选择预报，不将今天的预报当作明天；没有覆盖所问日期时如实说明。"}
            return Result(json.dumps(payload, ensure_ascii=False))
        except httpx.TimeoutException:
            return Result("天气服务请求超时，已尝试直连与环境代理；可重试或搜索可靠天气来源。", True, "network_timeout")
        except httpx.HTTPError:
            return Result("无法连接天气服务，或服务拒绝请求；可重试或搜索可靠天气来源。", True, "network_error")
        except (ValueError, KeyError, TypeError):
            return Result("天气服务返回无效数据，未生成预报结论。", True, "weather_data_unavailable")
