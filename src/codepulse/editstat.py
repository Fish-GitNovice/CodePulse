"""编辑类工具调用的行数增减估算（+A -D），两端共用。

放在独立模块而不是 desktop_chat 里，是因为终端版也要在工具结果行与回合变更汇总里
显示 ``+3 -1``；若从 desktop_chat 导入会把 PySide6 一起拖进终端进程。

这里只做**立即图个数量级**的估算：按工具入参里的字符串行数算。回合结束的权威
总计由检查点快照比对得出（见 FileHistory），不依赖这里的数字。
"""

from __future__ import annotations

# 会改动文件的工具；只有它们才有行数增减可谈。
EDIT_TOOLS = {"write", "edit"}


def edit_stats(name: str, arguments) -> tuple[int, int]:
    """(+added, -removed) lines for a file-writing tool call, from its arguments.

    The row only needs an immediate figure; the post-turn card recomputes the
    authoritative totals against the checkpoint snapshot.
    """
    if name not in EDIT_TOOLS or not isinstance(arguments, dict):
        return 0, 0
    def lines(text: str) -> int:
        return text.count("\n") + int(bool(text) and not text.endswith("\n")) if len(text) > 30_000 else len(text.splitlines())

    if name == "edit":
        edits = arguments.get("edits")
        if isinstance(edits, list) and edits and not arguments.get("old_string"):
            added = sum(lines(str(item.get("new_string") or "")) for item in edits if isinstance(item, dict))
            removed = sum(lines(str(item.get("old_string") or "")) for item in edits if isinstance(item, dict))
            return added, removed
        old = str(arguments.get("old_string") or "")
        new = str(arguments.get("new_string") or "")
    else:
        old = ""
        new = str(arguments.get("content") or "")

    return lines(new), lines(old)
