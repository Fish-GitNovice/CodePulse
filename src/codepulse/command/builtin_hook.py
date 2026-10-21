"""`/hooks` 命令：列出 Hook 规则与加载来源；确认项目级 shell / http 动作。

项目自带的 hooks.yaml 是"随仓库分发的外部执行"：shell / http 动作在用户确认
（`/hooks allow <名称>`，见 hook/trust.py）之前不进引擎，只在「未确认」区展示。
"""
from __future__ import annotations

from .ui import HookSummary, UI

NAME_WIDTH = 20
TYPE_WIDTH = 9


def _describe(rule) -> str:
    """给用户看的执行内容回显；待确认的动作只有 shell / http 两种。"""
    if getattr(rule.action, "shell", None) is not None:
        return f"将执行命令：{rule.action.shell.command}"
    http = rule.action.http
    return f"将请求 {http.method} {http.url}"


async def handle_hooks(ui: UI, arguments: str = "") -> None:
    arguments = (arguments or "").strip()
    if arguments:
        if not arguments.startswith("allow"):
            ui.error("用法：/hooks [allow <名称>]")
            return
        name = arguments[len("allow"):].strip()
        rule = next((item for item in ui.pending_hook_rules() if item.name == name), None)
        if rule is None:
            ui.error(f"没有待确认的 hook「{name}」。")
            return
        text = ui.allow_hook(name)
        if text is None:
            ui.error(f"确认 hook「{name}」失败。")
            return
        ui.println(f"已确认并激活 hook「{name}」。{text}")
        return

    hooks = ui.hook_summaries()
    pending = ui.pending_hook_rules()
    if not hooks and not pending:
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
    if pending:
        ui.println("未确认（来自项目配置，已停用）：")
        for rule in pending:
            ui.println(f"    {rule.name:<{NAME_WIDTH}} {rule.action.type:<{TYPE_WIDTH}} {_describe(rule)}")
        ui.println("确认执行：/hooks allow <名称>")
    sources = ui.hook_sources()
    if sources:
        ui.println("Loaded from: " + ", ".join(sources))
