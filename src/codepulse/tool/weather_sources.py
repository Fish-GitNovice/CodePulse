"""Normalize weather providers without confusing daily and partial forecasts."""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from typing import Any, SupportsFloat, cast
from datetime import date, datetime, timedelta, timezone
import math
from statistics import median
from zoneinfo import ZoneInfo

CHINA_TIME = ZoneInfo('Asia/Shanghai')
WTTR_API = 'https://wttr.in/'
MET_API = 'https://api.met.no/weatherapi/locationforecast/2.0/compact'
AIR_API = 'https://air-quality-api.open-meteo.com/v1/air-quality'


def number(value: object, low: float = -100, high: float = 100) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        value = float(cast(SupportsFloat, value))
    except (ValueError, TypeError, OverflowError):
        return None
    return value if math.isfinite(value) and low <= value <= high else None


def local_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    return (parsed.replace(tzinfo=CHINA_TIME) if parsed.tzinfo is None else parsed).astimezone(CHINA_TIME)


def in_horizon(value: str, today: date) -> bool:
    try:
        day = date.fromisoformat(value)
        return 0 <= (day - today).days < 7
    except (ValueError, TypeError):
        return False


def nearby(latitude: object, longitude: object, location: Mapping[str, Any]) -> bool:
    """Do not accept a provider's automatic fallback to an unrelated city."""
    lat, lon = number(latitude, -90, 90), number(longitude, -180, 180)
    if lat is None or lon is None:
        return False
    a, b = math.radians(lat), math.radians(float(location['latitude']))
    delta = math.radians(lon - float(location['longitude']))
    hav = math.sin((a-b)/2)**2 + math.cos(a)*math.cos(b)*math.sin(delta/2)**2
    return 6371 * 2 * math.asin(min(1, math.sqrt(hav))) <= 50


def condition_family(text: str) -> str:
    if '雷' in text:
        return '雷雨'
    if '雪' in text or '冰' in text:
        return '雨雪'
    if '雨' in text:
        return '雨'
    if '雾' in text:
        return '雾'
    if '阴' in text or '云' in text:
        return '多云或阴'
    if '晴' in text:
        return '晴'
    return text


_WWO_CODES: dict[float, str] = {
    113: '晴', 116: '多云', 119: '阴', 122: '阴', 143: '薄雾', 176: '局部雨',
    179: '局部雪', 182: '雨夹雪', 185: '冻毛毛雨', 200: '雷暴', 227: '风雪',
    230: '暴风雪', 248: '雾', 260: '冻雾', 263: '局部毛毛雨', 266: '毛毛雨',
    281: '冻毛毛雨', 284: '强冻毛毛雨', 293: '局部小雨', 296: '小雨', 299: '间歇中雨',
    302: '中雨', 305: '间歇大雨', 308: '大雨', 311: '小冻雨', 314: '冻雨',
    317: '小雨夹雪', 320: '雨夹雪', 323: '局部小雪', 326: '小雪', 329: '局部中雪',
    332: '中雪', 335: '局部大雪', 338: '大雪', 350: '冰粒', 353: '小阵雨',
    356: '阵雨', 359: '强阵雨', 362: '小雨夹雪阵雨', 365: '雨夹雪阵雨',
    368: '小阵雪', 371: '阵雪', 374: '冰粒阵雨', 377: '强冰粒阵雨',
    386: '局部雷雨', 389: '雷雨', 392: '雷阵雪', 395: '强雷阵雪',
}


def _wttr_weather(hour: dict[str, Any]) -> str:
    code = number(hour.get('weatherCode'), 0, 1000)
    return _WWO_CODES.get(code, '未知') if code is not None else '未知'


def parse_wttr(data: dict[str, Any], location: Mapping[str, Any], today: date) -> dict[str, dict[str, Any]]:
    areas = data.get('nearest_area') or []
    if not any(nearby(area.get('latitude'), area.get('longitude'), location) for area in areas):
        raise ValueError('返回位置与目标城市不符')
    days: dict[str, dict[str, Any]] = {}
    for item in data.get('weather') or []:
        day = item.get('date')
        if not in_horizon(day, today):
            continue
        low, high = number(item.get('mintempC')), number(item.get('maxtempC'))
        if low is None or high is None or low > high:
            continue
        hourly = item.get('hourly') or []
        conditions = [_wttr_weather(hour) for hour in hourly]
        conditions = [value for value in conditions if value != '未知']
        row = {'日期': day, '天气': Counter(conditions).most_common(1)[0][0] if conditions else '未知',
               '最低气温°C': low, '最高气温°C': high}
        probabilities = [value for value in (number(hour.get('chanceofrain'), 0, 100) for hour in hourly)
                         if value is not None]
        if probabilities:
            row['降水概率%'] = max(probabilities)
        days[day] = row
    return days


def _met_weather(symbol: str) -> str:
    if 'thunder' in symbol:
        return '雷雨'
    if 'sleet' in symbol:
        return '雨夹雪'
    if 'snow' in symbol:
        return '雪'
    if 'rain' in symbol:
        return '雨'
    return {'clearsky': '晴', 'fair': '基本晴', 'partlycloudy': '多云',
            'cloudy': '阴', 'fog': '雾'}.get(symbol.split('_')[0], '未知')


def parse_met(data: dict[str, Any], location: Mapping[str, Any], today: date) -> dict[str, dict[str, Any]]:
    coords = data.get('geometry', {}).get('coordinates', [])
    if len(coords) < 2 or not nearby(coords[1], coords[0], location):
        raise ValueError('返回位置与目标城市不符')
    properties = data.get('properties') or {}
    units = properties.get('meta', {}).get('units', {})
    if units.get('air_temperature') != 'celsius':
        raise ValueError('缺少摄氏气温单位')
    grouped: defaultdict[str, list[tuple[datetime, dict[str, Any]]]] = defaultdict(list)
    for entry in properties.get('timeseries') or []:
        try:
            stamp = local_time(entry['time'])
        except (ValueError, TypeError, KeyError):
            continue
        day = stamp.date().isoformat()
        if in_horizon(day, today):
            grouped[day].append((stamp, entry.get('data') or {}))
    days: dict[str, dict[str, Any]] = {}
    for day, entries in grouped.items():
        temps, symbols, probabilities = [], [], []
        for stamp, entry in entries:
            temp = number(entry.get('instant', {}).get('details', {}).get('air_temperature'))
            if temp is not None:
                temps.append(temp)
            # Use only the shortest interval wholly inside this local day.
            for hours in (1, 6, 12):
                period = entry.get(f'next_{hours}_hours')
                if period is not None and (stamp + timedelta(hours=hours, microseconds=-1)).date() == stamp.date():
                    symbol = _met_weather(period.get('summary', {}).get('symbol_code', ''))
                    if symbol != '未知':
                        symbols.append(symbol)
                    probability = number(period.get('details', {}).get('probability_of_precipitation'), 0, 100)
                    if probability is not None:
                        probabilities.append(probability)
                    break
        if not temps:
            continue
        days[day] = {'日期': day, '天气': Counter(symbols).most_common(1)[0][0] if symbols else '未知',
                     '时段气温范围°C': [min(temps), max(temps)],
                     '覆盖时段': [min(stamp for stamp, _ in entries).isoformat(), max(stamp for stamp, _ in entries).isoformat()]}
        if probabilities:
            days[day]['降水概率%'] = max(probabilities)
    return days


def current_reference(provider: str, stamp: str, values: Sequence[tuple[str, object, float, float]],
                      *, now: datetime | None = None) -> dict[str, Any] | None:
    try:
        parsed = local_time(stamp)
    except (ValueError, TypeError, AttributeError):
        return None
    now = now or datetime.now(timezone.utc)
    if abs((parsed - now).total_seconds()) > 3 * 3600:
        return None
    row: dict[str, Any] = {'来源': provider, '时间': parsed.isoformat()}
    for label, value, low, high in values:
        number_value = number(value, low, high)
        if number_value is not None:
            row[label] = number_value
    # 「来源 + 时间 + 至少一个实测值」才算有效参考；口径说明不进结果。
    return row if len(row) > 2 else None


def merge_days(providers: Sequence[tuple[str, Mapping[str, dict[str, Any]]]]) -> tuple[list[dict[str, Any]], list[str]]:
    """One service gets one vote; sampled temperatures never become daily extrema.

    返回 ``(days, notes)``。``days`` 只有数据；需要模型注意的核对结论单独放进
    ``notes``——「未见明显冲突」这类无事发生的结论刻意不生成，否则模型会把
    「各来源吻合」当成要转述的内容写进回答（用户报过：问天气却收到一段核对说明）。
    """
    dates = sorted({day for _, days in providers for day in days})
    result: list[dict[str, Any]] = []
    notes: list[str] = []
    for day in dates:
        sources = {name: days[day] for name, days in providers if day in days}
        complete = [row for row in sources.values() if '最低气温°C' in row and '最高气温°C' in row]
        conditions = list(dict.fromkeys(row['天气'] for row in sources.values() if row.get('天气') != '未知'))
        families = {condition_family(value) for value in conditions}
        merged: dict[str, Any] = {'日期': day, '天气': ' / '.join(conditions) or '未知', '来源数量': len(sources),
                  '天气存在差异': len(families) > 1, '各来源': sources}
        if complete:
            lows = [row['最低气温°C'] for row in complete]
            highs = [row['最高气温°C'] for row in complete]
            merged.update({'最低气温°C': round(median(lows), 1), '最高气温°C': round(median(highs), 1),
                           '最低气温范围°C': [min(lows), max(lows)], '最高气温范围°C': [min(highs), max(highs)]})
            spread = max(max(lows)-min(lows), max(highs)-min(highs))
        else:
            spread = None
            notes.append(f'{day}：只有时段采样，没有全天最低最高气温，回答时不要给全天极值。')
        probabilities = {name: row['降水概率%'] for name, row in sources.items() if '降水概率%' in row}
        if probabilities:
            # Retain a named reference rather than averaging different events.
            chosen = next(iter(probabilities))
            merged['降水概率%'] = probabilities[chosen]
            merged['降水概率来源'] = chosen
            merged['各来源时段降水概率%'] = probabilities
        disagreement = (len(families) > 1 or (spread is not None and spread > 3)
                        or (probabilities and max(probabilities.values())-min(probabilities.values()) > 30))
        if len(sources) == 1:
            notes.append(f'{day}：只有一个来源可用，不要声称多源一致。')
        elif disagreement:
            notes.append(f'{day}：来源有分歧，气温或天气给区间，必要时一句话说明差异。')
        result.append(merged)
    return result, notes
