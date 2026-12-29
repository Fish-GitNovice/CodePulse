"""统一工具定义转换为三个 API 方言，并保留参数解析失败信息。"""
from __future__ import annotations

import json
import re
import threading
from copy import deepcopy
from typing import Any

from . import ToolCallComplete

_VALIDATION: tuple[Any, Any] | None = None


def _validator_args() -> tuple[Any, Any]:
    """jsonschema 只在 null 与非 null 都要判断时才用得上，推迟到首次调用。"""
    global _VALIDATION
    if _VALIDATION is None:
        from jsonschema import validators
        from referencing import Registry as SchemaRegistry

        _VALIDATION = (validators, SchemaRegistry)
    return _VALIDATION


# 与 desktop_tools.SUMMARY_KEYS 保持同一优先级；这里单独列一份是为了让
# llm/ 不依赖界面模块。工具行只需要一个能代表调用的参数。
_PREVIEW_KEYS = ("query", "command", "path", "file_path", "pattern", "city", "url", "name", "description")
_PREVIEW_PATTERNS = tuple(
    (key, re.compile(r'(?<!\\)"' + re.escape(key) + r'"\s*:\s*"'))
    for key in _PREVIEW_KEYS
)
# Only a bounded prefix is inspected/retained while arguments stream. This keeps
# large `content` arguments from turning every delta into a multi-megabyte copy.
TOOL_ARGUMENT_PREVIEW_BYTES = 8 * 1024
_PREVIEW_WINDOW = TOOL_ARGUMENT_PREVIEW_BYTES
_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


def _read_json_string(text: str, index: int) -> str:
    """Decode a JSON string body, accepting a tail cut off mid-escape/mid-unicode."""
    chars: list[str] = []
    while index < len(text):
        char = text[index]
        if char == '"':
            break
        if char != "\\":
            chars.append(char)
            index += 1
            continue
        index += 1
        if index >= len(text):
            break
        escape = text[index]
        if escape == "u":
            digits = text[index+1:index+5]
            if len(digits) != 4 or any(item not in "0123456789abcdefABCDEF" for item in digits):
                break
            code = int(digits, 16)
            index += 5
            if 0xD800 <= code <= 0xDBFF and text[index:index+2] == "\\u":
                low = text[index+2:index+6]
                if len(low) == 4 and all(item in "0123456789abcdefABCDEF" for item in low):
                    low_code = int(low, 16)
                    if 0xDC00 <= low_code <= 0xDFFF:
                        code = 0x10000 + ((code - 0xD800) << 10) + (low_code - 0xDC00)
                        index += 6
            chars.append(chr(code))
            continue
        chars.append(_ESCAPES.get(escape, escape))
        index += 1
    return "".join(chars)


def preview_tool_arguments(raw: str) -> dict[str, Any]:
    """Best-effort summary from a tool-arguments JSON object that may still stream.

    Tool rows are created as soon as the model names a tool, before the argument
    JSON is complete. Returning only the display field keeps large `content`
    arguments out of each UI update; the full dict still arrives at execution.
    """
    raw = raw or ""
    parsed = None
    if raw[-64:].rstrip().endswith("}"):
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            parsed = None
    if isinstance(parsed, dict):
        for key in _PREVIEW_KEYS:
            value = parsed.get(key)
            if value not in (None, ""):
                return {key: value}
        return {}
    window = raw[:_PREVIEW_WINDOW]
    for key, pattern in _PREVIEW_PATTERNS:
        match = pattern.search(window)
        if match is None:
            continue
        value = _read_json_string(window, match.end())
        if value:
            return {key: value}
    return {}


def strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Adapt optional fields to nullable required fields without changing originals."""
    if not isinstance(schema, dict) or schema.get('type') != 'object':
        raise ValueError('Strict function tools require an explicit object schema')
    result = deepcopy(schema)

    def visit(node: Any) -> Any:
        if isinstance(node, list):
            return [visit(value) for value in node]
        if not isinstance(node, dict):
            return node
        node = dict(node)
        if any(key in node for key in ('$ref', 'anyOf', 'oneOf', 'allOf', 'if', 'patternProperties', 'prefixItems')):
            raise ValueError('Advanced schemas retain non-strict execution semantics')
        kind = node.get('type')
        if kind == 'object' or (isinstance(kind, list) and 'object' in kind) or 'properties' in node:
            if node.get('additionalProperties') not in (None, False):
                raise ValueError('Open-ended mappings require non-strict tools')
            required = set(node.get('required', []))
            properties: dict[str, Any] = {}
            for name, value in node.get('properties', {}).items():
                value = visit(value)
                kind = value.get('type') if isinstance(value, dict) else None
                nullable = kind == 'null' or (isinstance(kind, list) and 'null' in kind)
                if nullable and ('enum' in value or 'const' in value):
                    nullable = _schema_accepts_null(value, *_validator_args())
                properties[name] = value if name in required or nullable else {'anyOf': [value, {'type': 'null'}]}
            node.update(properties=properties, required=list(properties), additionalProperties=False)
        if 'items' in node:
            node['items'] = visit(node['items'])
        for key in ('$defs', 'definitions'):
            if key in node:
                node[key] = {name: visit(value) for name, value in node[key].items()}
        return node

    res: dict[str, Any] = visit(result)
    return res


import threading

_ACCEPTS_NULL_CACHE: dict[int, tuple[dict[str, Any], bool]] = {}
_ACCEPTS_NULL_LOCK = threading.Lock()


def _schema_accepts_null(child: dict[str, Any], validators: Any, SchemaRegistry: Any) -> bool:
    key = id(child)
    with _ACCEPTS_NULL_LOCK:
        cached = _ACCEPTS_NULL_CACHE.get(key)
        if cached is not None and cached[0] is child:
            return cached[1]
    try:
        accepts_null = bool(validators.validator_for(child)(child, registry=SchemaRegistry()).is_valid(None))
    except Exception:
        accepts_null = True
    with _ACCEPTS_NULL_LOCK:
        if len(_ACCEPTS_NULL_CACHE) >= 512:
            _ACCEPTS_NULL_CACHE.clear()
        _ACCEPTS_NULL_CACHE[key] = (child, accepts_null)
    return accepts_null


def strip_optional_nulls(arguments: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    """Strict wire format uses null for omitted fields; tools keep omission semantics."""
    validators, SchemaRegistry = _validator_args()

    def clean(value: Any, node: dict[str, Any]) -> Any:
        if isinstance(value, dict):
            required = node.get('required', [])
            properties = node.get('properties', {})
            result: dict[str, Any] = {}
            for name, item in value.items():
                child = properties.get(name, {})
                if item is None and name not in required and name in properties:
                    if not _schema_accepts_null(child, validators, SchemaRegistry):
                        continue
                result[name] = clean(item, child)
            return result
        if isinstance(value, list):
            items = node.get('items', {})
            return [clean(item, items if isinstance(items, dict) else {}) for item in value]
        return value

    cleaned: dict[str, Any] = clean(arguments, schema)
    return cleaned


_TOOL_DEFS_CACHE: list[tuple[str, bool, list[dict[str, Any]], tuple[dict[str, Any], ...]]] = []
_TOOL_DEFS_CACHE_MAX = 8
_TOOL_DEFS_LOCK = threading.Lock()


def build_tool_definitions(definitions: list[dict[str, Any]], protocol: str, *, strict: bool = False) -> list[dict[str, Any]]:
    with _TOOL_DEFS_LOCK:
        for index, (c_protocol, c_strict, c_defs, c_result) in enumerate(_TOOL_DEFS_CACHE):
            if c_protocol == protocol and c_strict == strict and c_defs == definitions:
                if index:
                    entry = _TOOL_DEFS_CACHE.pop(index)
                    _TOOL_DEFS_CACHE.insert(0, entry)
                return deepcopy(list(c_result))
    result = []
    for definition in definitions:
        parameters = deepcopy(definition["input_schema"])
        if protocol == "anthropic":
            result.append({"name": definition["name"], "description": definition["description"], "input_schema": parameters})
        else:
            use_strict = strict
            if use_strict:
                try:
                    parameters = strict_schema(parameters)
                except ValueError:
                    use_strict = False
            function: dict[str, Any] = {"name": definition["name"], "description": definition["description"], "parameters": parameters}
            if strict or protocol == "openai":
                function["strict"] = use_strict
            if protocol == "openai":
                result.append({"type": "function", **function})
            elif protocol == "openai-compat":
                result.append({"type": "function", "function": function})
            else:
                raise ValueError(f"未知工具协议：{protocol}")
    if len(definitions) <= 256:
        with _TOOL_DEFS_LOCK:
            _TOOL_DEFS_CACHE.insert(0, (protocol, strict, deepcopy(definitions), tuple(deepcopy(result))))
            del _TOOL_DEFS_CACHE[_TOOL_DEFS_CACHE_MAX:]
    return deepcopy(result)


def _reject_non_finite_constant(token: str) -> Any:
    raise ValueError(f"不允许非标准 JSON 数值常量：{token}")


def complete_tool_call(tool_id: str, name: str, raw: str) -> ToolCallComplete:
    raw = raw or "{}"
    try:
        args = json.loads(raw, parse_constant=_reject_non_finite_constant)
        if not isinstance(args, dict):
            raise ValueError("工具参数必须是 JSON 对象")
        return ToolCallComplete(tool_id, name, args, raw_arguments=raw)
    except (ValueError, TypeError, RecursionError) as exc:
        return ToolCallComplete(tool_id, name, {}, raw_arguments=raw, error=f"JSON 参数解析失败：{exc}")
