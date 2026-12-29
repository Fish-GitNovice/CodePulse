"""Bound optional prompt data without cutting the application's core rules."""
from __future__ import annotations

import json
from typing import Any

INSTRUCTION_BYTES = 24_000
USER_INSTRUCTION_BYTES = 8_000
DIRECTIVE_BYTES = 2_000
MEMORY_BYTES = 6_000
CATALOG_BYTES = 6_000
ROLE_BYTES = 12_000
ACTIVE_SKILL_BYTES = 12_000
ACTIVE_SKILLS_BYTES = 24_000
SKILL_FILE_BYTES = 128_000
SCOPED_INSTRUCTION_BYTES = 12_000


def bounded_text(text: str, limit: int, label: str) -> str:
    data = text.encode('utf-8')
    if len(data) <= limit:
        return text
    notice = f'\n[{label}超过注入预算，已截断；请按来源路径分段读取，不得将片段当作完整规范。]'
    if len(notice.encode('utf-8')) > limit:
        return notice.encode('utf-8')[:max(0, limit)].decode('utf-8', errors='ignore')
    room = max(0, limit - len(notice.encode('utf-8')))
    return data[:room].decode('utf-8', errors='ignore') + notice


def data_json(value: Any) -> str:
    """Keep metadata/content inside one JSON value, including hostile delimiters."""
    return (json.dumps(value, ensure_ascii=False).replace('<', '\\u003c')
            .replace('>', '\\u003e').replace('&', '\\u0026'))


def bounded_data_text(text: str, limit: int, label: str) -> str:
    """Bound a string by its serialized size, keeping its JSON envelope valid."""
    if len(data_json(text).encode('utf-8')) <= limit:
        return text
    notice = f'\n[{label}超过注入预算，已截断；请按来源路径分段读取完整规范。]'
    if len(data_json(notice).encode('utf-8')) > limit:
        raise ValueError('参考数据预算不足，无法保留截断提示。')
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if len(data_json(text[:middle] + notice).encode('utf-8')) <= limit:
            low = middle
        else:
            high = middle - 1
    return text[:low] + notice
