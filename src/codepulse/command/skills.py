"""把 Catalog 里的 Skill 自动注册为 Slash Command（Kind.PROMPT）。

对用户完全透明：`/commit` 和内置命令走同一个注册中心、同一套补全和
/help，唯一区别是描述带 [skill] 标记。本模块不依赖 skills 包——
Skill 摘要由调用方转换成 SkillSummary，执行器按 SkillRunner 协议鸭子类型。
"""
from __future__ import annotations

from typing import Awaitable, Callable, Protocol

from .command import Command, Kind
from .registry import Registry
from .ui import SkillSummary


class SkillRunner(Protocol):
    async def execute(self, ui, name: str, args: str = "") -> None: ...


def register_skills_as_commands(reg: Registry, summaries: list[SkillSummary], executor: SkillRunner) -> list[str]:
    """注册成功返回名字列表；与内置命令冲突的 Skill 跳过（内置命令保护）。"""
    registered: list[str] = []
    for summary in summaries:
        async def handler(ui, arguments="", *, skill_name=summary.name, runner=executor):
            # 关键字默认值显式绑定循环变量：Python 闭包是后期绑定，
            # 不拷贝的话所有命令都会指向最后一个 Skill。
            await runner.execute(ui, skill_name, arguments)

        try:
            reg.register(Command(
                summary.name,
                f"{summary.description} [skill]",
                Kind.PROMPT,
                handler,
                accepts_arguments=True,
                is_skill=True,
            ))
        except (RuntimeError, ValueError):
            continue
        registered.append(summary.name)
    return registered


def remove_skill_commands(reg: Registry) -> list[str]:
    return reg.remove_if(lambda cmd: cmd.is_skill)
