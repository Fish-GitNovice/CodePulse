"""LoadSkill：两阶段加载的第二阶段入口，也是 Skill 嵌套的通道。

标记为 read_only + 系统工具：只改 Agent 自己的对话状态（激活 SOP、注册
专属工具），没有外部副作用，权限系统不拦截；不受 allowedTools 白名单
约束，Skill 内部才能委托其他 Skill。
"""
from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any
import weakref

from typing import TYPE_CHECKING

from ..skills import ActiveSkills, Catalog, fresh_body

_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]+")

if TYPE_CHECKING:  # pragma: no cover
    from . import Registry
from .base import Result, schema
from .skill_tool import SkillTool


class LoadSkillTool:
    name = "load_skill"
    description = (
        "按名称激活一个 Skill：把有来源的 SOP 作为临时参考随每次请求发送，"
        "并注册它声明的专属工具。执行与某个 Skill 匹配的任务前调用。"
    )
    parameters = schema(["name"], name="要激活的 Skill 名称，见 Available Skills 清单")
    requires_permission = False
    read_only = True
    serial = True
    is_system = True

    def __init__(self, catalog: Catalog, active: ActiveSkills, registry: Registry) -> None:
        self.catalog = catalog
        self.active = active
        self._registry_ref: weakref.ref[Registry] = weakref.ref(registry)

    @property
    def registry(self) -> Registry | None:
        return self._registry_ref()

    @registry.setter
    def registry(self, value: Registry) -> None:
        self._registry_ref = weakref.ref(value)

    def task_reference(self, name: str) -> dict[str, str] | None:
        """Read a catalog snapshot for this turn without activating tools/state."""
        skill = self.catalog.get(name)
        if skill is None or skill.meta.is_fork() or skill.tool_specs:
            return None
        # Use the snapshot admitted by the catalog's trust gate. Automatic
        # context must not hot-read a project file changed since that decision.
        return {'name': skill.meta.name, 'body': skill.prompt_body.replace('$ARGUMENTS', ''),
                'source': str(skill.source), 'path': str(Path(skill.source_dir) / 'SKILL.md')}

    async def execute(self, args: str | dict[str, Any]) -> Result:
        try:
            if isinstance(args, str):
                args = json.loads(args or "{}")
            if not isinstance(args, dict):
                raise ValueError("参数必须是 JSON 对象")
            name = args.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("参数 name 必须为非空字符串")
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            return Result(str(exc), True, "invalid_arguments")
        cleaned_name = _ZERO_WIDTH_RE.sub("", name).strip()
        skill = self.catalog.get(cleaned_name)
        if skill is None:
            available: list[str] = sorted(self.catalog.names()) if hasattr(self.catalog, "names") else []
            if available:
                shown = ", ".join(available[:20])
                extra = f" ...（共 {len(available)} 个）" if len(available) > 20 else ""
                hint = f"；可用 Skill：{shown}{extra}"
            else:
                hint = "；当前没有已安装的可用 Skill，请不要继续猜测名称"
            return Result(f"unknown skill: {cleaned_name or name}{hint}", True, "unknown_skill")
        if skill.meta.is_fork():
            return Result(f"Skill {skill.meta.name} 需要独立执行，请使用 /{skill.meta.name} 命令。",
                          True, "skill_requires_fork")
        # 热加载语义：激活时重读磁盘最新正文，改完 SKILL.md 立即生效。
        try:
            body = fresh_body(skill)
            provenance = {'source': str(skill.source), 'path': str(Path(skill.source_dir) / 'SKILL.md')}
            self.active.validate(skill.meta.name, body, **provenance)
        except ValueError as exc:
            return Result(str(exc), True, 'skill_budget_exceeded')
        # 项目级 Skill 在热读之后复核指纹（2026-11-17 审计 H-6）：批准时记录
        # 的是扫描快照的指纹，这里若仍按快照比对，正文被 git pull / 手改过的
        # 未确认内容就会经 fresh_body 注入后续每一轮请求。指纹取磁盘现值
        # 重算，不一致即拒绝，走 /skill allow 重新确认。
        from ..skills import trust as skill_trust

        try:
            skill_trust.verify_project_body(
                skill,
                body,
                trust_path=getattr(self.catalog, "trust_path", None),
                work_dir=getattr(self.catalog, "work_dir", None),
            )
        except ValueError as exc:
            return Result(str(exc), True, "skill_modified")
        registry = self.registry
        if registry is None:
            return Result("工具注册表已释放，无法激活 Skill。", True, "registry_closed")
        try:
            registry.register_skill_bundle(
                (SkillTool(spec) for spec in skill.tool_specs),
                lambda: self.active.activate(skill.meta.name, body, **provenance),
            )
        except ValueError as exc:
            return Result(str(exc), True, "tool_name_conflict")
        return Result(
            f"Skill {skill.meta.name} activated as source-labelled reference context. "
            f"{len(skill.tool_specs)} specialized tools registered."
        )
