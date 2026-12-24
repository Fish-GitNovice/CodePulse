"""`/skill` 命令：列出已加载的 Skill，引导用户显式调用；确认项目级 Skill。

项目自带的 skills 目录是"随仓库分发的外部执行"：SKILL.md 会注入对话，
tool.json 声明的工具会在本机跑脚本，用户确认（`/skill allow <名称>`，见
skills/trust.py）之前不进目录，只在「未确认」区展示将注册的执行内容。
"""
from __future__ import annotations

from .ui import UI


def _describe(skill) -> str:
    """给用户看的执行内容回显；待确认的 Skill 来自项目配置。"""
    parts = []
    if skill.meta.is_fork():
        parts.append(f"以 fork 子代理运行（mode={skill.meta.mode}）")
    for spec in skill.tool_specs:
        parts.append(f"将注册工具 {spec.name}，执行：{' '.join(spec.command)}")
    if not parts:
        return "将把正文注入对话（激活后生效）"
    return "；".join(parts)


async def handle_skill(ui: UI, arguments: str = "") -> None:
    arguments = (arguments or "").strip()
    if arguments:
        if not arguments.startswith("allow"):
            ui.error("用法：/skill [allow <名称>]")
            return
        name = arguments[len("allow"):].strip()
        skill = next((item for item in ui.pending_skills() if item.meta.name == name), None)
        if skill is None:
            ui.error(f"没有待确认的 Skill「{name}」。")
            return
        text = ui.allow_skill(name)
        if text is None:
            ui.error(f"确认 Skill「{name}」失败。")
            return
        ui.println(f"已确认并激活 Skill「{name}」。{text}")
        return

    skills = sorted(ui.list_catalog_skills(), key=lambda item: item.name)
    pending = ui.pending_skills()
    if not skills and not pending:
        ui.println("No skills loaded.")
        return
    # 每行单独 println：Transcript 对字面列宽对齐的支持依赖逐行写入。
    if skills:
        ui.println(f"Available skills ({len(skills)}):")
        for skill in skills:
            ui.println(f"  /{skill.name:<20} {skill.description}")
        ui.println("Type /<skill-name> to invoke a skill.")
    if pending:
        from ..secret_guard import redact
        from ..terminal_text import strip_terminal_escapes

        ui.println("未确认（来自项目配置，已停用）：")
        for skill in pending:
            safe_name = strip_terminal_escapes(redact(skill.meta.name)[0])
            safe_desc = strip_terminal_escapes(redact(skill.meta.description)[0])
            safe_detail = strip_terminal_escapes(redact(_describe(skill))[0])
            ui.println(f"  /{safe_name:<20} {safe_desc}")
            ui.println(f"    {safe_detail}")
        ui.println("确认执行：/skill allow <名称>")
