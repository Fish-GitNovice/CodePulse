"""把 Skill 正文渲染成最终注入文本：$ARGUMENTS 替换与建议工具提示。"""
from __future__ import annotations

from .types import Skill

TOOL_HINT_TEMPLATE = "本 Skill 只应使用以下工具：{tools}。请优先在它们中间选择。"


def render_body(skill: Skill, args: str = "") -> str:
    """inline 与 fork 共用的渲染入口。

    - allowed_tools 非空时在顶部插一段建议工具提示（inline 模式不做硬过滤，
      安全由权限引擎兜底；fork 模式由子 Agent 的工具白名单真正收窄）。
    - 有 $ARGUMENTS 占位符则整体替换；没有且参数非空则追加到末尾，
      让 Skill 作者可以用「如果没有指定…」兜底无参数的情况。
    """
    body = skill.prompt_body
    if skill.meta.allowed_tools:
        hint = TOOL_HINT_TEMPLATE.format(tools="、".join(skill.meta.allowed_tools))
        body = f"{hint}\n\n---\n\n{body}"
    if "$ARGUMENTS" in body:
        return body.replace("$ARGUMENTS", args)
    if args.strip():
        return f"{body}\n\n## User Request\n\n{args}"
    return body
