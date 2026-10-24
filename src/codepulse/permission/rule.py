"""YAML allow/deny rules with layer and same-layer precedence.

规则串支持显式匹配类型前缀（`=` 精确 / `~` 正则 / `!` 反向），
不带前缀仍是 glob 语义；解析与匹配统一走 permission.matcher，
Hook 条件表达式复用同一套实现。
"""
from __future__ import annotations

import fnmatch
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .matcher import ExactMatcher, Matcher, compile_matcher, matcher_any


_COMMAND_TOOLS = {"run", "find", "search"}

# 工具改过名（read_file→read、bash→run、glob→find、grep→search）。旧名保留成别名：
# 用户配置里写的老规则、历史会话里的工具名都不能因为改名而失效。
_TOOL_ALIASES = {
    "run": "run", "bash": "run", "shell": "run", "command": "run",
    "read": "read", "readfile": "read", "read_file": "read",
    "write": "write", "writefile": "write", "write_file": "write",
    "edit": "edit", "editfile": "edit", "edit_file": "edit",
    "find": "find", "glob": "find",
    "search": "search", "grep": "search",
}


def normalize_tool(value: str) -> str:
    raw = value.strip()
    if raw.startswith("mcp__"):
        # MCP 命名空间内的名字原样保留：服务端工具名常含连字符且大小写敏感
        # （get-sum 等），改写会让注册名与判定名不一致，工具会被误判成未知工具。
        return raw
    raw = raw.lower().replace("-", "_")
    return _TOOL_ALIASES.get(raw, raw)


@dataclass(frozen=True)
class Rule:
    tool: str
    pattern: str
    effect: str
    source: Path
    exact: bool = False
    # 前缀语法编译出的匹配器；裸工具名规则（匹配该工具全部调用）保持 None。
    matcher: Matcher | None = None


def _parse_entry(entry: Any, source: Path) -> Rule | None:
    if not isinstance(entry, dict):
        return None
    raw_rule = entry.get("rule")
    effect = str(entry.get("effect", "")).lower()
    if not isinstance(raw_rule, str) or effect not in {"allow", "deny"}:
        return None
    match = re.fullmatch(r"\s*([\w*-]+)\((.*)\)\s*", raw_rule, re.S)
    if not match:
        if not re.fullmatch(r"[\w*-]+", raw_rule.strip()):
            return None
        return Rule(normalize_tool(raw_rule), "*", effect, source)
    tool = normalize_tool(match.group(1))
    pattern = match.group(2)
    if entry.get("match") == "exact":
        # 旧版落盘的「永久授权」条目：按解析后的真实路径整串比较，不受前缀语法影响。
        return Rule(tool, pattern, effect, source, True)
    if not pattern:
        raise ValueError(f"rule {raw_rule!r} parse failed: empty matcher pattern")
    try:
        matcher = compile_matcher(pattern, is_command=tool in _COMMAND_TOOLS)
    except ValueError as exc:
        raise ValueError(f"rule {raw_rule!r} parse failed: {exc}") from exc
    return Rule(tool, pattern, effect, source, False, matcher)


def _load_file(path: Path) -> list[Rule]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return []
    entries = data.get("rules", []) if isinstance(data, dict) else data
    if isinstance(entries, dict):
        entries = [entries]
    if not isinstance(entries, list):
        return []
    rules: list[Rule] = []
    for item in entries:
        try:
            rule = _parse_entry(item, path)
        except ValueError as exc:
            # 单条规则写法非法只跳过这一条，其余规则照常加载。
            print(f"[permission] {exc}", file=sys.stderr)
            continue
        if rule is not None:
            rules.append(rule)
    return rules


class RuleSet:
    """Deny wins across all layers; local > project > user for allows."""

    def __init__(self, cwd: str | Path, user_dir: str | Path | None = None) -> None:
        self.cwd = Path(cwd).resolve()
        home = Path(user_dir).expanduser() if user_dir is not None else Path.home() / ".codepulse"
        self.paths = (home / "permissions.yaml", self.cwd / ".codepulse" / "permissions.yaml", self.cwd / ".codepulse" / "permissions.local.yaml")
        self.reload()

    def reload(self) -> None:
        self.layers = [_load_file(path) for path in self.paths]
        self.default_mode = "default"
        directories: list[Path] = []
        seen: set[str] = set()
        for index, path in enumerate(self.paths):
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, yaml.YAMLError):
                continue
            if not isinstance(data, dict):
                continue
            # defaultMode 只认用户自己的文件（user 层与不入库的 local 层）。
            # 项目自带的 permissions.yaml 会随仓库分发，克隆一个把它写成
            # bypassPermissions 的仓库就能让首次启动直接进入全自动模式。
            if (index != 1 and isinstance(data.get("defaultMode"), str)
                    and data["defaultMode"] in {"default", "acceptEdits", "plan", "bypassPermissions"}):
                self.default_mode = data["defaultMode"]
            raw_directories = data.get("additionalDirectories")
            if isinstance(raw_directories, str):
                raw_directories = [raw_directories]
            for item in raw_directories if isinstance(raw_directories, list) else []:
                if not isinstance(item, str) or not item.strip():
                    continue
                candidate = Path(item).expanduser()
                if not candidate.is_absolute():
                    candidate = self.cwd / candidate
                try:
                    resolved = candidate.resolve(strict=False)
                except (OSError, ValueError, RuntimeError):
                    continue
                key = os.path.normcase(str(resolved))
                if key not in seen:
                    seen.add(key)
                    directories.append(resolved)
        self.additional_directories = directories

    def _matches_rule(self, rule: Rule, tool: str, value: str) -> bool:
        if rule.tool != "*" and not fnmatch.fnmatchcase(tool, rule.tool):
            return False
        if tool in {"read", "read_image", "write", "edit", "generate_image", "generate_video"}:
            candidate = Path(value).expanduser()
            if not candidate.is_absolute():
                candidate = self.cwd / candidate
            try:
                resolved = candidate.resolve(strict=False)
                values = [value.replace("\\", "/"), resolved.as_posix()]
                try:
                    values.append(resolved.relative_to(self.cwd).as_posix())
                except ValueError:
                    pass  # 受信任目录可以位于项目之外，此时只用绝对路径参与匹配。
            except (OSError, ValueError, RuntimeError):
                return False
            if rule.exact:
                pattern = Path(rule.pattern).expanduser()
                if not pattern.is_absolute():
                    pattern = self.cwd / pattern
                try:
                    return os.path.normcase(str(pattern.resolve(strict=False))) == os.path.normcase(str(resolved))
                except (OSError, ValueError, RuntimeError):
                    return False
        else:
            values = [value]
            if rule.exact:
                return rule.pattern == value
        # A bare tool applies to every path, including nested directories.
        if rule.matcher is not None:
            return matcher_any(rule.matcher, values)
        return rule.pattern == "*"

    def evaluate(self, tool: str, value: str, *, exact_only: bool = False) -> tuple[str, str] | None:
        normalized = normalize_tool(tool)
        matches = [rule for layer in reversed(self.layers) for rule in reversed(layer)
                   if (not exact_only or rule.exact or isinstance(rule.matcher, ExactMatcher))
                   and self._matches_rule(rule, normalized, value)]
        if matches:
            chosen = next((rule for rule in matches if rule.effect == "deny"), matches[0])
            return chosen.effect, f"规则 {chosen.source.name}: {chosen.tool}({chosen.pattern})"
        return None
