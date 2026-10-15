"""`/hooks` 命令：按事件分组列出已加载的 Hook 规则与加载来源。"""
from __future__ import annotations

from .ui import HookSummary, UI

NAME_WIDTH = 20
TYPE_WIDTH = 9


async def handle_hooks(ui: UI, arguments: str = "") -> None:
    hooks = ui.hook_summaries()
    if not hooks:
        ui.println("No hooks loaded.")
        return
    grouped: dict[str, list[HookSummary]] = {}
    for hook in hooks:
        grouped.setdefault(hook.event, []).append(hook)
    ui.println(f"Loaded hooks ({len(hooks)}):")
    for event, items in grouped.items():
        ui.println(f"  [{event}]")
        for hook in items:
            line = f"    {hook.name:<{NAME_WIDTH}} {hook.action_type:<{TYPE_WIDTH}} {hook.flags()}"
            # 每行单独 println：Transcript 的字面列宽对齐依赖逐行写入。
            ui.println(line.rstrip())
    sources = ui.hook_sources()
    if sources:
        ui.println("Loaded from: " + ", ".join(sources))
