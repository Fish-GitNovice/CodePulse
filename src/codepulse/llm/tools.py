"""统一工具定义转换为三个 API 方言，并保留参数解析失败信息。"""
from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

from . import ToolCallComplete


def build_tool_definitions(definitions: list[dict[str, Any]], protocol: str) -> list[dict[str, Any]]:
    result = []
    for definition in definitions:
        parameters = deepcopy(definition["input_schema"])
        if protocol == "anthropic":
            result.append({"name": definition["name"], "description": definition["description"], "input_schema": parameters})
        else:
            function = {"name": definition["name"], "description": definition["description"], "parameters": parameters, "strict": False}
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
