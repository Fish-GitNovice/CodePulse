"""`/worktree` 命令：手动管理 Git Worktree 隔离副本。

子 Agent 的隔离副本是自动开的、跑完自动清理；这个命令是给用户自己用的——想在
隔离目录里手动改点东西，或者 review 一下子 Agent 留下的副本。

手动创建的 Worktree 永远不走自动清理（`manual=True`），只有显式 `/worktree remove`
才会删掉它。
"""
from __future__ import annotations

from .ui import UI

NAME_WIDTH = 24
USAGE = (
    "用法：/worktree create <名称> | list | enter <名称> | exit [--remove] [--discard] | "
    "remove <名称> [--discard]"
)


async def handle_worktree(ui: UI, arguments: str = "") -> None:
    # 先看子命令再取访问器：参数写错时给用法提示，比「功能未启用」更有用。
    parts = arguments.split()
    if not parts or parts[0].lower() not in {"create", "list", "enter", "exit", "remove"}:
        ui.error(USAGE)
        return
    accessor = ui.worktree_accessor()
    if accessor is None:
        ui.error("Worktree 功能未启用：当前目录不是 git 仓库根目录，或管理器初始化失败。")
        return
    verb, rest = parts[0].lower(), parts[1:]
    try:
        if verb == "create":
            await _create(ui, accessor, rest)
        elif verb == "list":
            _list(ui, accessor)
        elif verb == "enter":
            await _enter(ui, accessor, rest)
        elif verb == "exit":
            await _exit(ui, accessor, rest)
        else:
            await _remove(ui, accessor, rest)
    except Exception as exc:  # 变更保护等错误直接回显原因
        ui.error(str(exc))


async def _create(ui: UI, accessor, rest: list[str]) -> None:
    if not rest:
        ui.error("用法：/worktree create <名称>")
        return
    path, branch = await accessor.create(rest[0])
    ui.println(f"Worktree 已创建：{path}（分支 {branch}）")


def _list(ui: UI, accessor) -> None:
    items = accessor.list()
    if not items:
        ui.println("当前没有 Worktree。")
        return
    ui.println(f"Worktree（{len(items)}）：")
    for item in items:
        flags = " ".join(flag for flag, on in (("[active]", item.active), ("[manual]", item.manual)) if on)
        ui.println(f"  {item.name:<{NAME_WIDTH}} {item.branch:<28} {flags}".rstrip())
        ui.println(f"  {'':<{NAME_WIDTH}} {item.path}")


async def _enter(ui: UI, accessor, rest: list[str]) -> None:
    if not rest:
        ui.error("用法：/worktree enter <名称>")
        return
    await accessor.enter(rest[0])
    target = next((item for item in accessor.list() if item.name == rest[0]), None)
    ui.println(f"已进入 {rest[0]}：{target.path if target else ''}")
    ui.println("接下来主 Agent 的工具调用都以这个目录为工作目录；/worktree exit 切回。")


async def _exit(ui: UI, accessor, rest: list[str]) -> None:
    action = "remove" if "--remove" in rest else "keep"
    discard = "--discard" in rest
    removed = await accessor.exit(action, discard)
    ui.println("已退出 Worktree 会话。" + ("副本已删除。" if removed else "副本保留在磁盘上。"))


async def _remove(ui: UI, accessor, rest: list[str]) -> None:
    if not rest or rest[0].startswith("--"):
        ui.error("用法：/worktree remove <名称> [--discard]")
        return
    await accessor.remove(rest[0], "--discard" in rest)
    ui.println(f"已删除 Worktree {rest[0]}。")


__all__ = ["handle_worktree"]
