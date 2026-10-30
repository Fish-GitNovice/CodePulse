"""Skill 技能包：可复用的 AI 操作 = SKILL.md(frontmatter + SOP 正文)。

两阶段加载的第一阶段只看 name + description（见 catalog），第二阶段由
LoadSkill 工具把完整正文激活到环境上下文。executor / install 涉及 Agent
循环与网络下载，由调用方按需从子模块导入，保持本包核心零重依赖。
"""
from .active import ActiveSkills
from .adapter import PromptEntry, PromptItem, active_to_prompt_entries, catalog_to_prompt_items
from .catalog import BUILTIN_DIR, SYSTEM_TOOL_NAMES, Catalog, ValidationIssue, load_catalog, load_catalog_with_pending
from .parser import fresh_body, parse_frontmatter_and_body, parse_skill_dir, parse_tool_json, warn
from .render import render_body
from .types import ActiveEntry, Skill, SkillMeta, SkillSource, ToolSpec, tool_spec_to_definition

__all__ = [
    "ActiveEntry",
    "ActiveSkills",
    "PromptEntry",
    "PromptItem",
    "BUILTIN_DIR",
    "Catalog",
    "Skill",
    "SkillMeta",
    "SkillSource",
    "SYSTEM_TOOL_NAMES",
    "ToolSpec",
    "ValidationIssue",
    "fresh_body",
    "load_catalog",
    "load_catalog_with_pending",
    "parse_frontmatter_and_body",
    "parse_skill_dir",
    "parse_tool_json",
    "active_to_prompt_entries",
    "catalog_to_prompt_items",
    "render_body",
    "tool_spec_to_definition",
    "warn",
]
