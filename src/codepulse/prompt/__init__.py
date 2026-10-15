"""Prompt assembly and UI copy."""

from __future__ import annotations

from pathlib import Path

from .environment import Environment, gather_environment
from .modules import Module, fixed_modules, optional_modules
from .reminder import EXECUTE_DIRECTIVE, plan_reminder, system_reminder
from .skills_block import render_active_skills_block, render_skills_catalog

TAGLINE = "You bring the idea. I'll bring the paws."
READY_HINT = "输入问题开始对话，输入 /help 查看可用命令"


def assemble_system(modules: list[Module]) -> str:
    ordered = sorted(modules, key=lambda item: item.priority)
    return "\n\n".join(item.content.strip() for item in ordered if item.content.strip())


def build_system_prompt(
    cwd: str | Path | None = None,
    model: str = "",
    provider: str = "",
    *,
    instructions: str = "",
    memory: str = "",
    skills_catalog: str = "",
) -> str:
    """Return the stable prompt; legacy arguments remain accepted but stay dynamic."""
    if not instructions and not memory and provider == "" and model and cwd is not None and not Path(str(cwd)).exists():
        # The current compact API is build_system_prompt(instructions, memory),
        # an earlier revision used (cwd, model, provider).
        instructions, memory = str(cwd), model
    return assemble_system(fixed_modules() + optional_modules(instructions, memory, skills_catalog))


__all__ = [
    "EXECUTE_DIRECTIVE",
    "Environment",
    "Module",
    "TAGLINE",
    "READY_HINT",
    "assemble_system",
    "build_system_prompt",
    "fixed_modules",
    "gather_environment",
    "optional_modules",
    "plan_reminder",
    "render_active_skills_block",
    "render_skills_catalog",
    "system_reminder",
]
