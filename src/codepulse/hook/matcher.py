"""条件求值：把 payload 的字段路径喂给 permission.matcher 的匹配器。

条件表达式与权限规则共用同一套匹配实现：这里只负责「按点号取
嵌套字段」和「all_of / any_of 组合」，不重复实现 exact / regex / glob。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from .rule import COMBINE_ANY_OF, AtomCondition, Condition, Payload


def to_text(value: Any) -> str:
    """把字段值转成参与匹配的文本形式。

    布尔值统一成小写 `true` / `false`，这样 YAML 里写 `value: "false"` 就能
    命中 `is_error: false`——Go 版 fmt.Sprint 的语义，也是用户凭直觉会写的写法。
    """
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return str(value)


def lookup_path(payload: Payload, path: str) -> tuple[bool, str]:
    """按 `.` 分隔取嵌套字段；返回 (是否存在, 文本形式)。

    路径不存在不报错，按空字符串处理——模板渲染需要区分
    「字段不存在」和「字段为空」，所以额外返回存在性。
    """
    current: Any = payload
    for part in str(path).split("."):
        if not part:
            return False, ""
        if isinstance(current, Mapping):
            if part not in current:
                return False, ""
            current = current[part]
        elif isinstance(current, Sequence) and not isinstance(current, (str, bytes)):
            if not part.isdigit() or int(part) >= len(current):
                return False, ""
            current = current[int(part)]
        else:
            return False, ""
    return True, to_text(current)


def get_by_path(payload: Payload, path: str) -> str:
    return lookup_path(payload, path)[1]


def eval_atom(atom: AtomCondition, payload: Payload) -> bool:
    return atom.matcher.match(get_by_path(payload, atom.field))


def eval_condition(condition: Condition | None, payload: Payload) -> bool:
    """condition 为 None 表示无条件触发。"""
    if condition is None:
        return True
    if condition.mode == COMBINE_ANY_OF:
        return any(eval_atom(atom, payload) for atom in condition.atoms)
    return all(eval_atom(atom, payload) for atom in condition.atoms)
