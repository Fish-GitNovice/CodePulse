"""Advisory coverage checks over already visible structured reads, never a grading oracle."""
from __future__ import annotations

import json
import re

_MAX_BYTES = 256 * 1024
_MAX_RECORDS = 512


def _values(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from _values(item)
    elif isinstance(value, list):
        for item in value:
            yield from _values(item)
    elif isinstance(value, str) and value:
        yield value


def coverage_gap(records, output):
    """Report positions, not file values. An intentional filter is not an error."""
    if not 3 <= len(records) <= _MAX_RECORDS or not isinstance(output, (dict, list)):
        return ""
    present = set(_values(output))
    if not present:
        return ""
    candidates = set()
    for key in records[0]:
        values = [row.get(key) for row in records]
        if not all(isinstance(v, str) and v for v in values) or len(set(values)) != len(values):
            continue
        missing = tuple(i for i, v in enumerate(values, 1) if v not in present)
        if missing and len(missing) * 2 < len(values):
            candidates.add(missing)
    if len(candidates) != 1:
        return ""
    missing = candidates.pop()
    positions = ", ".join(map(str, missing[:8]))
    return (f"本轮已读的 {len(records)} 条结构化记录中，有一个逐条唯一的文本字段在产物中缺少 "
            f"{len(missing)} 个对应值（按读取顺序，序号从 1 开始：{positions}）。"
            "如要求全量汇总，请复核这些记录及相关统计。若为预期筛选则无需更改。")


def _records(history, write_id):
    pairs = []
    for msg in reversed(history[-128:]):
        if msg.role == "user" and not msg.tool_results:
            break
        if msg is history[-1]:
            if len(msg.tool_uses) != 1 or msg.tool_uses[0].tool_use_id != write_id:
                return []
            continue
        pairs.append(msg)
    else:
        return []
    pairs.reverse()
    if len(pairs) % 2:
        return []
    records = []
    seen = set()
    remaining = _MAX_BYTES
    for calls, results in zip(pairs[::2], pairs[1::2]):
        if len(calls.tool_uses) != 1 or len(results.tool_results) != 1:
            return []
        call, result = calls.tool_uses[0], results.tool_results[0]
        if call.name != "read" or call.tool_use_id != result.tool_use_id:
            return []
        if result.is_error:
            if json.loads(result.content).get("code") == "file_not_found":
                continue
            return []
        path = call.input.get("path")
        if (not path or path in seen or result.archive_path or result.raw_hash
                or not result.data_version or call.input.get("offset", 1) != 1):
            return []
        seen.add(path)
        remaining -= len(result.content)
        if remaining < 0:
            return []
        text = re.sub(r"(?m)^ *[0-9]+\t", "", result.content)
        doc = json.loads(text)
        rows = doc if isinstance(doc, list) else [doc]
        if len(records) + len(rows) > _MAX_RECORDS or not all(isinstance(v, dict) for v in rows):
            return []
        records.extend(rows)
    return records


def coverage_note(agent, write_id, content):
    """Bounded, no I/O, no model-provided markup or source identifiers in the note."""
    from ..prompt.request_hints import cache_friendly
    from ..runtime_context import current_caller

    caller = current_caller()
    if (not caller or caller[0] is not agent or len(content) > _MAX_BYTES
            or not content.lstrip().startswith((b"{", b"["))):
        return ""
    try:
        if not cache_friendly(agent) or not agent.registry.is_builtin_tool("read"):
            return ""
        output = json.loads(content)
        if isinstance(output, (list, dict)):
            return coverage_gap(_records(caller[1].history, write_id), output)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, RuntimeError):
        # An optional diagnostic must not convert a committed write into a retry.
        return ""
    return ""
