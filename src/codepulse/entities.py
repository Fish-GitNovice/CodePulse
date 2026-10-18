"""Exact entity matching shared by tools and clarification validation.

Similarity is useful for suggestions, never as proof that two names identify
the same thing. Domain adapters may supply explicit normalization and aliases.
"""
from __future__ import annotations

import re
import math
import unicodedata


def literal_name(value: str) -> str:
    return unicodedata.normalize('NFC', value).strip()


def mentions(text: str, value: str) -> bool:
    """Find a literal value without confusing a file/model name with its prefix."""
    value = literal_name(value)
    text = unicodedata.normalize('NFC', text)
    if not value:
        return False
    latin_token = r'[A-Za-z0-9_.+/-]'
    left = rf'(?<!{latin_token})' if re.match(latin_token, value[0]) else ''
    right = rf'(?!{latin_token})' if re.match(latin_token, value[-1]) else ''
    return bool(re.search(left+re.escape(value)+right, text))


def exact_candidates(query, candidates, *, normalize=literal_name):
    key = normalize(query)
    return [item for item in candidates if any(
        normalize(name) == key for name in (item.get('name', ''), *item.get('aliases', []))
        if isinstance(name, str) and name.strip())]


def city_name(value: str) -> str:
    value = literal_name(value)
    # Administrative suffix only; never transliterate, fuzzy match or strip 县/区.
    return value[:-1] if len(value) > 2 and value.endswith('市') else value


def province_name(value: str) -> str:
    return re.sub(r'(壮族自治区|回族自治区|维吾尔自治区|特别行政区|自治区|省|市)$', '', literal_name(value))


def resolve_places(city: str, province: str, candidates: list[dict]) -> list[dict]:
    """Retain exact Chinese names and distinct locations, preserving API order."""
    matches = exact_candidates(city, [item for item in candidates if isinstance(item, dict)
                                      and str(item.get('country_code', 'CN')).upper() == 'CN'], normalize=city_name)
    if province:
        matches = [item for item in matches if province_name(str(item.get('admin1', ''))) == province_name(province)]
    distinct = {}
    for item in matches:
        try:
            coordinates = (round(float(item['latitude']), 5), round(float(item['longitude']), 5))
        except (KeyError, ValueError, TypeError):
            continue
        if not all(math.isfinite(v) for v in coordinates) or not (-90 <= coordinates[0] <= 90 and -180 <= coordinates[1] <= 180):
            continue
        identity = (item.get('country_code', 'CN'), coordinates,
                    *(str(item.get(key, '')) for key in ('name', 'admin1', 'admin2', 'admin3', 'admin4')))
        distinct.setdefault(identity, item)
    return list(distinct.values())
