"""Skill 清单与已激活 SOP 的文本渲染；prompt 包不反向依赖 skills 包。

两份输出落在不同位置：清单（第一阶段）进 system prompt 的稳定前缀区享受
缓存；已激活 SOP（第二阶段）进环境上下文，每轮重建、永远靠前，多 Skill
嵌套激活时同时在场。
"""

from __future__ import annotations

from typing import Iterable

LOAD_SKILL_HINT = (
    'Call the LoadSkill tool with {"name": "<skill_name>"} to activate '
    "a skill's full SOP and specialized tools before executing it."
)


def render_skills_catalog(items: Iterable[tuple[str, str]]) -> str:
    """第一阶段：Skill 名单（name + description）；空清单返回空串由装配器跳过。"""
    items = list(items)
    if not items:
        return ""
    lines = ["## Available Skills", ""]
    lines.extend(f"- {name}: {description}" for name, description in items)
    lines.extend(["", LOAD_SKILL_HINT])
    return "\n".join(lines)


def render_active_skills_block(entries: Iterable[tuple[str, str]]) -> str:
    """第二阶段：已激活 Skill 的完整 SOP，按激活顺序拼接。"""
    entries = list(entries)
    if not entries:
        return ""
    blocks = ["## Active Skills", ""]
    for name, body in entries:
        blocks.extend([f"### Skill: {name}", "", body, ""])
    return "\n".join(blocks).rstrip()
