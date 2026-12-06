"""四种匹配类型，权限规则与 Hook 条件共用同一套语义。

显式匹配类型由规则串前缀决定，不带前缀则沿用单一通配：

    =value   整串精确相等
    ~regex   正则（search 语义，加载期编译并缓存）
    !inner   对内层 matcher 取反，可嵌套（!=value / !~regex / !glob）
    value    缺省 glob，沿用 wildcard / match_path 语义

glob 又分两种场景：Bash / glob / grep 这类「命令串」字段走整串 fnmatch，
文件路径走段感知匹配（`*` 不跨 `/`，`**/` 可跨多层目录）。Hook 条件里的
字段都是 payload 值，统一按路径语义处理（见 hook.matcher）。
"""

from __future__ import annotations

import fnmatch
from functools import lru_cache
import os
import re
from dataclasses import dataclass
from typing import Protocol


class Matcher(Protocol):
    """规则匹配的统一接口；四种实现：Exact / Glob / Regex / Not。"""

    def match(self, value: str) -> bool: ...

    def __str__(self) -> str: ...


_SHELL_PREFIX_RE = re.compile(r"^(\[(?:cmd|powershell|pwsh|sh|bash)\]\s+)(.*)$", re.DOTALL | re.IGNORECASE)


def match_command(pattern: str, value: str) -> bool:
    """整串通配：命令串不区分目录层级，`*` 可以跨空格和斜杠。"""
    prefix_match = _SHELL_PREFIX_RE.match(pattern)
    if prefix_match:
        value_match = _SHELL_PREFIX_RE.match(value)
        if not value_match:
            return False
        lhs = prefix_match.group(1).split()[0]
        rhs = value_match.group(1).split()[0]
        if (lhs.lower() != rhs.lower()) if os.name == "nt" else (lhs != rhs):
            return False
        pattern = prefix_match.group(2)
        value = value_match.group(2)
    if os.name == "nt":
        return fnmatch.fnmatch(value, pattern)
    return fnmatch.fnmatchcase(value, pattern)


@lru_cache(maxsize=512)
def _compile_path_regex(pattern: str, flags: int) -> re.Pattern[str]:
    # 折叠连续的 **/ 段：多段连续与单段匹配同构，避免在非命中长路径上触发指数级回溯。
    pattern = re.sub(r"(?:\*\*/){2,}", "**/", pattern.replace("\\", "/"))
    expression = ""
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            if index + 1 < len(pattern) and pattern[index + 1] == "*":
                if index + 2 < len(pattern) and pattern[index + 2] == "/":
                    expression += "(?:.*/)?"
                    index += 3
                    continue
                expression += ".*"
                index += 2
                continue
            expression += "[^/]*"
        elif char == "?":
            expression += "[^/]"
        else:
            expression += re.escape(char)
        index += 1
    return re.compile(rf"\A(?:{expression})\Z", flags)


def match_path(pattern: str, value: str) -> bool:
    """段感知 glob：`*` 不跨 `/`，`**/` 匹配任意层级目录。

    与 tool/search.matches 是两套**有意的**相近实现（搜索侧多宽容 `a/**`
    匹配 `a` 本身）。权限侧的语义改动只影响放行口径，不能顺手"对齐"搜索侧。
    """
    flags = re.I if os.name == "nt" else 0
    return _compile_path_regex(pattern, flags).match(value.replace("\\", "/")) is not None


@dataclass(frozen=True)
class ExactMatcher:
    value: str
    case_insensitive: bool = False
    normalize_sep: bool = False

    def match(self, value: str) -> bool:
        left, right = value, self.value
        if self.normalize_sep:
            left, right = left.replace("\\", "/"), right.replace("\\", "/")
        if self.case_insensitive:
            return left.casefold() == right.casefold()
        return left == right

    def __str__(self) -> str:
        return f"={self.value}"


@dataclass(frozen=True)
class GlobMatcher:
    pattern: str
    is_command: bool = False

    def match(self, value: str) -> bool:
        return match_command(self.pattern, value) if self.is_command else match_path(self.pattern, value)

    def __str__(self) -> str:
        return self.pattern


@dataclass(frozen=True)
class RegexMatcher:
    source: str
    compiled: re.Pattern[str]

    def match(self, value: str) -> bool:
        return self.compiled.search(value) is not None

    def __str__(self) -> str:
        return f"~{self.source}"


@dataclass(frozen=True)
class NotMatcher:
    inner: Matcher

    def match(self, value: str) -> bool:
        return not self.inner.match(value)

    def __str__(self) -> str:
        return f"!{self.inner}"


def compile_matcher(pattern: str, *, is_command: bool = False, is_path: bool = False) -> Matcher:
    """解析单条匹配描述串；非法写法抛 ValueError，由调用方报到 stderr。"""
    if not pattern:
        raise ValueError("empty matcher pattern")
    head, rest = pattern[0], pattern[1:]
    if head == "=":
        return ExactMatcher(rest, case_insensitive=(os.name == "nt" and is_path), normalize_sep=is_path)
    if head == "~":
        try:
            flags = re.I if (os.name == "nt" and is_path) else 0
            return RegexMatcher(rest, re.compile(rest, flags))
        except re.error as exc:
            raise ValueError(f"invalid regex {rest!r}: {exc}") from exc
    if head == "!":
        return NotMatcher(compile_matcher(rest, is_command=is_command, is_path=is_path))
    return GlobMatcher(pattern, is_command)


def matcher_any(matcher: Matcher, values: list[str]) -> bool:
    """候选形式（原始值 / 解析后绝对路径 / 项目内相对路径）任一命中即算命中。

    `not` 对整个候选集合取反：只有所有候选形式都不命中内层 matcher 时才算命中。
    逐候选取反会让同一个文件因为「相对路径不匹配」而自我命中反向规则。
    """
    if isinstance(matcher, NotMatcher):
        return not matcher_any(matcher.inner, values)
    return any(matcher.match(value) for value in values)
