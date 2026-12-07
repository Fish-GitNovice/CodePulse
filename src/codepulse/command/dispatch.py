"""Parse and dispatch slash commands against a shared command registry."""
from __future__ import annotations

from typing import TYPE_CHECKING

from .command import Kind

if TYPE_CHECKING:
    from .registry import Registry
    from .ui import UI


def parse(text: str) -> tuple[str, str, bool]:
    text = text.strip()
    if not text.startswith("/"):
        return "", "", False
    if len(text) > 1 and text[1].isspace():
        return "", text[1:].strip(), True
    parts = text[1:].split(maxsplit=1)
    return (parts[0].lower() if parts else "", parts[1] if len(parts) > 1 else "", True)


async def dispatch(text: str, registry: Registry, ui: UI) -> bool:
    """Run one slash command; returns False when the text is not a command."""
    name, arguments, slash = parse(text)
    if not slash:
        return False
    command = registry.lookup(name or ("help" if not arguments else ""))
    if command is None:
        ui.error(f"未知命令：/{name}。输入 /help 查看可用命令。")
    elif arguments and not command.accepts_arguments:
        ui.error(f"/{command.name} 不接受参数；输入 /help 查看可用命令。")
    elif command.execution_kind(arguments) != Kind.LOCAL and not ui.idle():
        ui.error("请等待当前任务完成。")
    else:
        try:
            await command.handler(ui, arguments)
        except Exception as exc:  # 命令失败只提示，不影响对话
            ui.error(f"命令 /{command.name} 执行失败：{exc}")
    return True
