"""Turn-local handling of explicit, literal read-only trials."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any


ORDER_HINT = "按用户指定的顺序执行，收到上一步结果后再进行依赖它的下一步。已提供定义的工具可直接调用。"
ENTRY_HINT = "用户给出了入口文件。路径明确时先按原路径 read，找不到或有歧义再 find。按文件线索推进，无需预先枚举目录。"
_ENTRY = re.compile(
    r'^\s*(?:请你?|帮我)?(?:先)?(?:读取?|查看|沿着?|按照?|根据|参照|从|(?:please\s+)?read\s+)'
    r'\s*[\x60"“]?(?:\./)?(?:[\w-]+/)*[\w-][\w.-]*\.'
    r'(?:md|txt|rst|json|toml|ya?ml|ini|csv|tsv|py|[jt]sx?)(?![a-z0-9_./\\-])', re.I,
)
_LOOKUP_CONSTRAINT = re.compile(
    r'查找|搜索|搜一下|先搜|定位文件|目录结构|遍历|枚举|同名|匹配|模糊|原样|禁止|暂停|等我|确认后|先用'
    r'|(?:不要|不得|别|不允许|不用|无需|请勿).{0,8}(?:读|打开|工具|访问)'
    r'|(?<![a-z0-9_])(?:find|search|glob|list|before|avoid|never|without|not)(?![a-z0-9_])|[*?？]', re.I,
)


def entry_file_requested(goal: str) -> bool:
    """Suggest a direct read only for an explicit opening instruction, never infer a path."""
    return bool(len(goal) <= 512 and _ENTRY.match(goal) and not _LOOKUP_CONSTRAINT.search(goal))


_PROBE = re.compile(
    r"(?:^|[。！？\n])\s*请?先(?:使用|用|调用)\s*`?"
    r"([a-zA-Z_][a-zA-Z0-9_.-]*)`?\s*原样(?:调用|试调|测试)(?:一次)?\s*[：:]?\s*`?(?=\{)"
)
_WAIT_FOR_RESULT = re.compile(
    r"`?\s*[，,。；;]?\s*(?:即使[^。\n]{1,80}?[，,])?(?:若失败|失败后|收到报错后|如失败|如果失败|收到结果后|返回后)"
)


def _canonical(args: dict[str, Any]) -> str:
    # JSON booleans, numbers and strings must remain distinguishable.
    return json.dumps(args, sort_keys=True, allow_nan=False)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate property")
    return obj


@dataclass
class FirstProbe:
    name: str
    arguments: str = field(repr=False)
    reminded: bool = False
    attempted: bool = False

    @classmethod
    def parse(cls, goal: str) -> FirstProbe | None:
        if len(goal) > 4096 or "原样" not in goal or "```" in goal:
            return None
        if re.search(r"(?:不要|禁止|切勿|不得|无需|别)(?:实际|真的|直接)?(?:执行|调用|试调|操作)", goal):
            return None
        matches = list(_PROBE.finditer(goal))
        if len(matches) != 1:
            return None
        match = matches[0]
        try:
            args, end = json.JSONDecoder(object_pairs_hook=_unique_object).raw_decode(goal, match.end())
            if not _WAIT_FOR_RESULT.match(goal, end):
                return None
            return cls(match[1], _canonical(args))
        except (ValueError, RecursionError):
            return None

    def accept(self, args: dict[str, Any]) -> bool:
        """Only one matching attempt in the batch. Retry after its result."""
        try:
            if self.attempted or _canonical(args) != self.arguments:
                return False
        except (ValueError, TypeError, RecursionError):
            return False
        self.attempted = True
        return True
