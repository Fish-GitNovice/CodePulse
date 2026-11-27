"""Worktree 名称（slug）校验与扁平化。

名称会被拼进文件系统路径和 Git 分支名，而它可能来自 LLM——不可信输入。所以这里
是防路径遍历的第一道闸：`../../etc/passwd` 这种名字必须在进入任何路径拼接之前
就被拒绝。

允许 `/` 是为了嵌套命名（Agent Team 的 `team-refactor/alice`），但 `/` 在 Git
分支名里是命名空间分隔符，会造成 `worktree-team` 与 `worktree-team/alice` 的
D/F 冲突，所以落盘和建分支时统一替换成 `+`。
"""

from __future__ import annotations

import re

# 每段允许的字符：字母、数字、点、连字符、下划线。
SEGMENT_PATTERN = re.compile(r"^[a-zA-Z0-9._-]+$")
MAX_SLUG_LENGTH = 64
# 临时 Worktree 的命名模式：SubAgent 创建的用 agent-a<7 位 hex>。
EPHEMERAL_PATTERN = re.compile(r"^agent-a[0-9a-f]{7}$")


def validate_slug(name: str) -> None:
    """校验 Worktree 名称；不合法抛 ValueError 并说明原因。"""
    if not name:
        raise ValueError("Worktree 名称不能为空")
    if len(name) > MAX_SLUG_LENGTH:
        raise ValueError(f"Worktree 名称过长（{len(name)} > {MAX_SLUG_LENGTH}）")
    if name.startswith("/") or name.endswith("/"):
        raise ValueError(f"Worktree 名称不能以 / 开头或结尾：{name}")
    if "//" in name:
        raise ValueError(f"Worktree 名称不能包含连续的 //：{name}")
    for segment in name.split("/"):
        # 点号本身合法（v1.0），但 .、.. 及 Git 分支禁止的段内 .. 或 .lock 必须显式拒绝。
        if segment in {".", ".."} or ".." in segment:
            raise ValueError(f"Worktree 名称不能包含 . 或 .. 路径段：{name}")
        if segment.lower().endswith(".lock"):
            raise ValueError(f"Worktree 名称不能包含 .lock 后缀：{name}")
        if not SEGMENT_PATTERN.fullmatch(segment):
            raise ValueError(f"Worktree 名称包含非法字符：{segment!r}（只允许字母、数字、点、连字符、下划线）")


def flat_slug(name: str) -> str:
    """把嵌套 slug 压平：`team/alice` → `team+alice`。"""
    return name.replace("/", "+")


def unflat_slug(flat: str) -> str:
    """扁平名还原成原始 slug：`team+alice` → `team/alice`。

    `+` 不在允许字符集里，所以这个反推没有歧义。
    """
    return flat.replace("+", "/")


def is_ephemeral(name: str) -> bool:
    """是否是 SubAgent 创建的临时 Worktree（只有这类才会被后台清理）。"""
    return EPHEMERAL_PATTERN.fullmatch(flat_slug(name)) is not None


__all__ = ["EPHEMERAL_PATTERN", "MAX_SLUG_LENGTH", "SEGMENT_PATTERN", "flat_slug", "is_ephemeral", "unflat_slug", "validate_slug"]
