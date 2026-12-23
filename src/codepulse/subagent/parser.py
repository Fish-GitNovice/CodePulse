"""Agent 定义文件（Markdown + YAML frontmatter）的解析与字段校验。

结构与 Skill 的定义文件相同，但字段不同：Skill 用 `allowed_tools` 白名单
（「你只能用这几个」），Agent 用 `tools` 白名单 + `disallowedTools` 黑名单
（「排除这几个危险的，其余都能用」）。两个包的字段语义差别大，因此各自实现
一份解析器，避免互相依赖。

校验策略与 Skill 一致：字段写错只影响这一个文件，stderr 警告后降级或跳过。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

import yaml
from .. import bounded_yaml

from .definition import Definition, Source, VALID_ISOLATION, VALID_MODELS

FRONTMATTER_DELIMITER = "---"
# 大小写都允许：内置角色就叫 Explore / Plan。
AGENT_NAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")
_PERMISSION_MODES = ("default", "acceptEdits", "plan", "bypassPermissions")
DONT_ASK_MODE = "dontask"


def warn(message: str) -> None:
    print(f"[subagent] warning: {message}", file=sys.stderr)


def split_frontmatter_and_body(data: str) -> tuple[dict[str, Any], str]:
    """分离两行 `---` 之间的 frontmatter 与 Markdown 正文。"""
    text = data.lstrip("\ufeff")
    lines = text.splitlines()
    if not lines or lines[0].strip() != FRONTMATTER_DELIMITER:
        raise ValueError("定义文件缺少起始的 --- frontmatter 分隔行")
    try:
        close = next(index for index in range(1, len(lines)) if lines[index].strip() == FRONTMATTER_DELIMITER)
    except StopIteration:
        raise ValueError("frontmatter 没有闭合的 --- 分隔行") from None
    try:
        raw = bounded_yaml.loads("\n".join(lines[1:close])) or {}
    except yaml.YAMLError as exc:
        raise ValueError(f"frontmatter YAML 无效：{exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError("frontmatter 必须是键值映射")
    return raw, "\n".join(lines[close + 1:]).strip("\n")


def _string_list(raw: Any, key: str, name: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        warn(f"agent {name}: {key} 必须是列表，已忽略")
        return []
    return [str(item).strip() for item in raw if str(item).strip()]


def parse_definition(data: str | bytes, file_path: str, source: Source) -> Definition:
    """解析一个 Agent 定义；name / description 缺失或非法时抛 ValueError。

    其余字段非法只降级：model 未知 → inherit，permissionMode 未知 → default
    （不阻断启动，该角色仍可被 resolve 与调用）。
    """
    text = data.decode("utf-8", "replace") if isinstance(data, bytes) else data
    raw, body = split_frontmatter_and_body(text)
    name = str(raw.get("name", "") or "").strip()
    description = str(raw.get("description", "") or "").strip()
    if not AGENT_NAME_PATTERN.fullmatch(name):
        raise ValueError(f"非法的 Agent 名称：{name!r}（需匹配 {AGENT_NAME_PATTERN.pattern}）")
    if not description:
        raise ValueError(f"agent {name}: 缺少 description")

    model = str(raw.get("model", "") or "").strip().lower() or "inherit"
    if model not in VALID_MODELS:
        warn(f'agent {name}: unknown model "{model}" in {file_path} ... defaulting to inherit')
        model = "inherit"

    mode_raw = str(raw.get("permissionMode", "") or "").strip()
    dont_ask = mode_raw.lower() == DONT_ASK_MODE
    if dont_ask:
        permission_mode = "default"
    else:
        permission_mode = mode_raw or "default"
        if permission_mode not in _PERMISSION_MODES:
            warn(f'agent {name}: unknown permissionMode "{mode_raw}" in {file_path} ... defaulting to default')
            permission_mode = "default"

    try:
        max_turns = int(raw.get("maxTurns") or 0)
    except (TypeError, ValueError):
        warn(f"agent {name}: maxTurns 必须是整数，已按 0（沿用全局默认）处理")
        max_turns = 0

    isolation = str(raw.get("isolation", "") or "").strip().lower()
    if isolation not in VALID_ISOLATION:
        warn(f'agent {name}: unknown isolation "{raw.get("isolation")}" in {file_path} ... defaulting to none')
        isolation = ""

    return Definition(
        name=name,
        description=description,
        tools=_string_list(raw.get("tools"), "tools", name),
        disallowed_tools=_string_list(raw.get("disallowedTools"), "disallowedTools", name),
        model=model,
        max_turns=max(0, max_turns),
        permission_mode=permission_mode,  # type: ignore[arg-type]
        dont_ask=dont_ask,
        background=bool(raw.get("background") or False),
        isolation=isolation,
        system_prompt=body,
        file_path=file_path,
        source=source,
    )


def parse_file(path: str | Path, source: Source) -> Definition:
    target = Path(path)
    return parse_definition(target.read_bytes(), str(target.resolve()), source)


__all__ = ["AGENT_NAME_PATTERN", "FRONTMATTER_DELIMITER", "parse_definition", "parse_file", "split_frontmatter_and_body", "warn"]
