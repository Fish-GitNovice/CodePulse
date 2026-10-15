"""界面渲染辅助：继承宿主终端背景 + 近单色克制风格。

配色约定：
- 背景：由宿主终端提供，避免覆盖 PyCharm 或 Windows Terminal 的主题
- 强调蓝 #58a6ff：头部 >_ 与 tagline
- 暗灰 #7d8590：辅助信息（版本、计时、提示、› 前缀）
- 红 #f85149：错误
"""

from __future__ import annotations

from datetime import datetime

from rich.console import Group
from rich.markdown import Markdown
from rich.padding import Padding
from rich.table import Table
from rich.text import Text
from ..prompt import READY_HINT
from ..agent import Phase, ToolEvent
from ..tool import Result

ACCENT = "#58a6ff"
DIM = "#7d8590"
RED = "#f85149"


def header_block(version: str, tagline: str, cwd: str) -> Padding:
    """启动头部：>_ 名称 (版本) + tagline + 环境信息行。

    结尾带一个空行：第一条用户消息与头部之间保持与其他块一致的间距。
    """
    t = Text()
    t.append(">_ ", style=f"bold {ACCENT}")
    t.append("CodePulse", style="bold")
    t.append(f"  (v{version})\n\n", style=DIM)
    t.append(tagline + "\n\n", style=ACCENT)
    t.append(f"工作目录 {cwd} · {READY_HINT}\n", style=DIM)
    return Padding(t, (0, 0, 0, 2))


def user_block(text: str) -> Text:
    """用户消息：› 前缀 + 加粗文本，不绘制输入框背景。"""
    return Text.assemble(("› ", DIM), (text + "\n", "bold"))


def assistant_block(text: str) -> Table:
    """助手回复：用小点标记回复起点，正文仍交给 Rich Markdown 渲染。

    对齐规则与 user_block 一致：标记列宽 2（"• " 与 "› " 同宽），
    正文都从第 3 列开始；padding 必须为 0，多 1 格就会比用户行缩进。
    """
    block = Table.grid(padding=(0, 0))
    block.add_column(width=2, no_wrap=True)
    block.add_column(ratio=1)
    block.add_row(Text("•", DIM), Markdown(text))
    return block


def elapsed_block(total_seconds: int) -> Text:
    """回复定型后的耗时行：Worked for Ns · HH:MM。

    行距规则（所有定型块统一）：与上方回复之间空 1 行、缩进 2 格
    对齐正文列、与下方消息之间空 1 行——杜绝"贴着"的情况。
    """
    now = datetime.now().strftime("%H:%M")
    return Text(f"\n  Worked for {total_seconds}s · {now}\n", style=DIM)


def error_block(err: Exception) -> Text:
    """错误块：红色 ✗ 前缀，克制不加粗底。"""
    return Text.assemble(("✗ ", RED), (f"{err}\n", RED))


def earlier_block(count: int) -> Text:
    """首屏之上还有更早记录：可点击的浅色提示行（对齐桌面端「加载更早消息」）。"""
    return Text(f"\n  ↑ 还有 {count} 条更早的记录 · 点击或按 Ctrl+O 加载\n", style=DIM)


def thinking_block(text: str) -> Text:
    """思考过程：弱化色 + ※ 前缀，缩进对齐正文列，安静不抢视线。"""
    body = text.strip()
    if not body:
        return Text("")
    indented = "\n".join(("  " + line) if line else line for line in body.splitlines())
    return Text.assemble(("  ※ 思考过程\n", DIM), (indented + "\n", DIM))


def streaming_view(reply: str, elapsed_seconds: int, frame: str, thinking: str = "") -> Text | Group:
    """正文在最终位置渲染；思考过程与等待状态随同回复一起滚动。"""
    status = f"{frame} Imagining… ({elapsed_seconds}s)"
    blocks = []
    if thinking:
        blocks.append(thinking_block(thinking))
    if reply:
        blocks.append(assistant_block(reply))
        blocks.append(Text("  " + status, style=DIM))
    else:
        blocks.append(Text("• " + status, style=DIM))
    return blocks[0] if len(blocks) == 1 else Group(*blocks)


def status_bar(model: str, provider: str, input_tokens: int = 0, output_tokens: int = 0, cache_read: int = 0, cache_write: int = 0, show_usage: bool = True, permission_mode: str = "default") -> Table:
    """底部状态栏：左侧显示模型和权限模式，右侧显示快捷键提示。

    provider 参数保留用于兼容现有调用方，但不再展示 provider 名称。
    """
    bar = Table.grid(expand=True)
    bar.add_column(justify="left", ratio=1)
    bar.add_column(justify="right")
    left = Text()
    left.append(model, style="bold")
    usage = f" · {input_tokens}/{output_tokens} tokens" if show_usage and (input_tokens or output_tokens) else ""
    cache = f" · cache {cache_read}/{cache_write}" if show_usage and (cache_read or cache_write) else ""
    mode_labels = {"default": "请求批准", "acceptEdits": "帮我批准", "plan": "规划", "bypassPermissions": "完全访问"}
    mode_colors = {"default": DIM, "acceptEdits": "green", "plan": "yellow", "bypassPermissions": "red"}
    left.append("  ·  ", style=DIM)
    left.append(mode_labels.get(permission_mode, permission_mode), style=mode_colors.get(permission_mode, DIM))
    right = Text(f"Shift+Tab 模式 · ← 设置 · Esc 取消{usage}{cache}", style=DIM)
    bar.add_row(left, right)
    return bar


def tool_line(name: str, arguments: dict) -> Text:
    labels = {"read_file": "Read", "read_image": "Image", "write_file": "Write", "edit_file": "Edit", "bash": "Bash", "glob": "Glob", "grep": "Grep"}
    key = "command" if name == "bash" else "pattern" if name in {"glob", "grep"} else "path"
    preview = str(arguments.get(key, "" )).replace("\n", " ")
    if len(preview) > 120:
        preview = preview[:120] + "…"
    return Text.assemble(("● ", ACCENT), (f"{labels.get(name, name)}({preview})", "bold"))


def tool_result_summary(result: Result) -> Text:
    lines = result.content.splitlines() or ["（无输出）"]
    summary = "\n".join("  ⎿ " + line[:200] for line in lines[:8])
    if len(lines) > 8 or any(len(line) > 200 for line in lines[:8]):
        summary += "\n    …（界面摘要，完整结果已回传模型）"
    return Text(summary, style=RED if result.is_error else DIM)


def tool_running_view(tools: ToolEvent | list[ToolEvent], elapsed: int, frame: str, thinking: str = "") -> Text | Group:
    active = tools if isinstance(tools, list) else [tools]
    view = Text()
    for index, tool in enumerate(active):
        if index:
            view.append("\n")
        view.append(tool_line(tool.name, tool.arguments).plain)
    action = "Preparing" if any(tool.phase == Phase.REQUESTED for tool in active) else "Running"
    view.append(f"\n  {frame} {action}… ({elapsed}s)", style=DIM)
    return Group(thinking_block(thinking), view) if thinking else view
