"""`/skill` 命令：列出已加载的 Skill，引导用户显式调用。"""
from __future__ import annotations

from .ui import UI


async def handle_skill(ui: UI, arguments: str = "") -> None:
    skills = sorted(ui.list_catalog_skills(), key=lambda item: item.name)
    if not skills:
        ui.println("No skills loaded.")
        return
    # 每行单独 println：Transcript 对字面列宽对齐的支持依赖逐行写入。
    ui.println(f"Available skills ({len(skills)}):")
    for skill in skills:
        ui.println(f"  /{skill.name:<20} {skill.description}")
    ui.println("Type /<skill-name> to invoke a skill.")
