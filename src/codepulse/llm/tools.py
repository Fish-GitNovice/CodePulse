"""统一工具定义转换为三个 API 方言，并保留参数解析失败信息。"""
from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

from jsonschema import validators
from referencing import Registry as SchemaRegistry

from . import ToolCallComplete


def strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Adapt optional fields to nullable required fields without changing originals."""
    if not isinstance(schema, dict) or schema.get('type') != 'object':
        raise ValueError('Strict function tools require an explicit object schema')
    result = deepcopy(schema)

    def visit(node):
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
            properties = {}
            for name, value in node.get('properties', {}).items():
                value = visit(value)
                properties[name] = value if name in required else {'anyOf': [value, {'type': 'null'}]}
            node.update(properties=properties, required=list(properties), additionalProperties=False)
        for key in ('items', 'anyOf', 'oneOf', 'allOf'):
            if key in node:
                node[key] = visit(node[key])
        for key in ('$defs', 'definitions'):
            if key in node:
                node[key] = {name: visit(value) for name, value in node[key].items()}
        return node

    return visit(result)


def strip_optional_nulls(arguments: dict, schema: dict) -> dict:
    """Strict wire format uses null for omitted fields; tools keep omission semantics."""
    def clean(value, node):
        if isinstance(value, dict):
            required = node.get('required', [])
            properties = node.get('properties', {})
            result = {}
            for name, item in value.items():
                child = properties.get(name, {})
                if item is None and name not in required and name in properties:
                    try:
                        accepts_null = validators.validator_for(child)(child, registry=SchemaRegistry()).is_valid(None)
                    except Exception:
                        accepts_null = True
                    if not accepts_null:
                        continue
                result[name] = clean(item, child)
            return result
        if isinstance(value, list):
            items = node.get('items', {})
            return [clean(item, items if isinstance(items, dict) else {}) for item in value]
        return value
    return clean(arguments, schema)


def build_tool_definitions(definitions: list[dict[str, Any]], protocol: str, *, strict: bool = False) -> list[dict[str, Any]]:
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
            function = {"name": definition["name"], "description": definition["description"], "parameters": parameters, "strict": use_strict}
            if protocol == "openai":
                result.append({"type": "function", **function})
            elif protocol == "openai-compat":
                result.append({"type": "function", "function": function})
            else:
                raise ValueError(f"未知工具协议：{protocol}")
    return result


def complete_tool_call(tool_id: str, name: str, raw: str) -> ToolCallComplete:
    raw = raw or "{}"
    try:
        args = json.loads(raw)
        if not isinstance(args, dict):
            raise ValueError("工具参数必须是 JSON 对象")
        return ToolCallComplete(tool_id, name, args, raw_arguments=raw)
    except (ValueError, TypeError) as exc:
        return ToolCallComplete(tool_id, name, {}, raw_arguments=raw, error=f"JSON 参数解析失败：{exc}")
