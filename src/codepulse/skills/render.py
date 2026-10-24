"""把 Skill 正文渲染成最终注入文本：$ARGUMENTS 替换与建议工具提示。"""
from __future__ import annotations

from pathlib import Path
from ..prompt.skills_block import render_active_skills_block
from .types import Skill

TOOL_HINT_TEMPLATE = "本 Skill 只应使用以下工具：{tools}。请优先在它们中间选择。"


def render_body(skill: Skill, args: str = "") -> str:
    """inline 与 fork 共用的渲染入口。

    - allowed_tools 非空时在顶部插一段建议工具提示（inline 模式不做硬过滤，
      安全由权限引擎兜底；fork 模式由子 Agent 的工具白名单真正收窄）。
    - 替换 $ARGUMENTS，并将正文与来源编码为参考数据；末尾单独记录用户调用。
    """
    body = skill.prompt_body
    if skill.meta.allowed_tools:
        hint = TOOL_HINT_TEMPLATE.format(tools="、".join(skill.meta.allowed_tools))
        body = f"{hint}\n\n---\n\n{body}"
    body = body.replace('$ARGUMENTS', args)
    reference = render_active_skills_block([{'name': skill.meta.name, 'body': body,
                                            'source': str(skill.source),
                                            'path': str(Path(skill.source_dir) / 'SKILL.md')}])
    return reference + '\n\n## User Request\n\n' + f'/{skill.meta.name}' + (f' {args}' if args.strip() else '')
