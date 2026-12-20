"""界面渲染辅助：深色终端风格，品牌蓝强调 + 克制的近单色正文。

配色约定：
- 背景由 App 的 CSS 提供（深色主背景 + 略亮的 chrome 行），这里只负责前景色
- 品牌蓝 ``ACCENT``：logo、用户标记、工具图标、Markdown 标题、当前活动状态
- 正文 ``TEXT``：用户问题与模型回答
- 次要灰 ``DIM`` / 更弱灰 ``FAINT``：辅助信息、文件路径、耗时、分隔符
- 成功绿 ``GREEN`` / 失败红 ``RED``：工具执行结果
- 琥珀 ``AMBER``：过程警告（自动重试等），与权限确认条同色

降级：布局不依赖颜色——状态另有 ``✓`` / ``✗`` / 旋转帧等字符标记，单色终端下
Rich 自行剥离颜色后信息仍然完整。

流式详情：状态行与本轮耗时行带上轮次 / token / 首字延迟，工具结果带耗时与
退出码、错误带异常类名——出问题时第一屏就能看出卡在哪一步、哪一类错误。
"""

from __future__ import annotations

import json
from ..failure_visibility import is_visible_failure
from datetime import datetime

from pygments.styles.monokai import MonokaiStyle
from pygments.token import Token

import rich.markdown as _markdown
from rich import box
from rich.cells import cell_len
from rich.console import ConsoleRenderable, Group
from rich.markdown import Markdown
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text
from rich.theme import Theme

from ..capability import CAPABILITY_MODES, CAPABILITY_TITLES
from ..compact.budget import evaluate_context_pressure
from ..permission.settings import MODE_SHORT_LABELS, PERMISSION_MODES
from ..tool import Result
from ..toolnames import canonical_tool_name
from .model_menu import MAX_ROWS as MODEL_MENU_ROWS

# ── 调色板 ────────────────────────────────────────────────
# 与设计源 codepulse-terminal-demo.html 的 CSS 变量一一对应：
# --blue/--fg/--muted/--green/--red/--line，终端取同值保证两端观感一致。
ACCENT = "#319cff"   # 品牌蓝（--blue）
TEXT = "#e4eaf4"     # 正文（--fg）
DIM = "#8290a6"      # 次要信息（--muted）
FAINT = "#6d7f94"    # 更弱灰（设计稿 result-foot 的灰）
GREEN = "#42d67c"    # 成功（--green）
AMBER = "#f8ca34"    # 警告 / 挡位 bolt（设计稿 .bolt 色）
RED = "#ff6e75"      # 失败（--red）
LINE = "#344354"     # 结构线：thread 竖线、代码块边框（--line 系）
CODE_SURFACE = "#111b2b"  # 代码块内部底色（设计稿 .codebox 渐变起点）

# 行数增减：终端里用命名色，跟随宿主终端主题（深/浅底都清楚）。
ADD = "green"
DEL = "red"

# Markdown 主题：把 Rich 默认的洋红标题换成品牌蓝，代码块改用轻底色，
# 由 App 在启动时注入 console（见 app.py 的 MARKDOWN_THEME 注册）。
MARKDOWN_THEME = Theme({
    "markdown.h1": f"bold {ACCENT}",
    "markdown.h2": f"bold {ACCENT}",
    "markdown.h3": f"bold {TEXT}",
    "markdown.h4": f"bold {TEXT}",
    "markdown.h5": f"bold {DIM}",
    "markdown.h6": DIM,
    "markdown.code": f"{TEXT} on {CODE_SURFACE}",
    "markdown.code_block": TEXT,
    "markdown.item.bullet": ACCENT,
    "markdown.item.number": ACCENT,
    "markdown.link": ACCENT,
    "markdown.link_url": f"underline {ACCENT}",
    "markdown.block_quote": DIM,
    "markdown.table.border": FAINT,
    "markdown.table.header": f"bold {TEXT}",
    "markdown.hr": FAINT,
})


class CodePulseCodeStyle(MonokaiStyle):
    """代码块配色：沿用 Monokai 的语法高亮，只把底色换成界面的轻灰。"""

    background_color = CODE_SURFACE
    highlight_color = "#21262d"
    styles = dict(MonokaiStyle.styles)
    styles[Token.Text] = TEXT
    styles[Token.Whitespace] = TEXT


class _HashHeading(_markdown.Heading):
    """标题保留 ``#`` 标记：``# 项目概述``。

    终端没有字号，层级只能靠符号表达。把 Markdown 的 ``#`` 直接留在屏幕上，
    比"靠颜色深浅区分 h1/h2"更可靠——单色终端下也不会退化。
    """

    def __rich_console__(self, console, options):
        level = int(self.tag[1:]) if self.tag[1:].isdigit() else 1
        text = self.text.copy()
        # h1 默认居中，与"整屏留白"的文档观感不符；对话里所有标题都左对齐。
        text.justify = "left"
        yield Text.assemble(("#" * level + " ", f"bold {ACCENT}"), text)


class _BorderedCode(_markdown.CodeBlock):
    """代码块：圆角边框 + 右上角语言名，而不是整块铺深底色。

    桌面端代码块是"浅色卡片"；终端里铺满底色会和正文抢注意力，改成细边框
    圈定范围、内部只比主背景亮一点点，长时间阅读更稳。
    """

    def __rich_console__(self, console, options):
        code = str(self.text).rstrip()
        syntax = Syntax(code, self.lexer_name, theme=self.theme, word_wrap=True, padding=0)
        yield Panel(
            syntax,
            box=box.ROUNDED,
            border_style=LINE,
            title=Text(self.lexer_name, style=DIM),
            title_align="right",
            padding=(0, 1),
            style=f"on {CODE_SURFACE}",
        )


def _clean_markdown_tokens(tokens, space_sentinel: str | None, br_sentinel: str | None) -> None:
    """Strip removable CJK sentinels and convert table ``<br>`` sentinels to newlines."""
    for token in tokens:
        if token.content:
            content = token.content
            if space_sentinel is not None and space_sentinel in content:
                content = content.replace(space_sentinel, "")
            if br_sentinel is not None and br_sentinel in content:
                content = content.replace(br_sentinel, "\n")
            token.content = content
        if token.children:
            _clean_markdown_tokens(token.children, space_sentinel, br_sentinel)


class CodePulseMarkdown(Markdown):
    """对话正文的 Markdown 渲染器：只替换标题与代码块两个元素，并兼容中文强调与尖括号。

    其余元素（列表、表格、引用、链接）沿用 Rich 默认实现 + ``MARKDOWN_THEME``
    覆盖配色，避免为了两个样式把整套渲染重写一遍。
    """

    elements = {
        **Markdown.elements,
        "heading_open": _HashHeading,
        "fence": _BorderedCode,
        "code_block": _BorderedCode,
    }

    def __init__(self, markup: str, *args, **kwargs) -> None:
        super().__init__(markup, *args, **kwargs)
        from markdown_it import MarkdownIt
        from ..stream_markdown import (
            ensure_table_blank_line, prepare_cjk_markdown, prepare_table_line_breaks,
        )

        prepared = ensure_table_blank_line(markup)
        prepared, space_sentinel = prepare_cjk_markdown(prepared)
        prepared, br_sentinel = prepare_table_line_breaks(prepared)
        parser = (
            MarkdownIt()
            .enable("strikethrough")
            .enable("table")
            .disable(["html_inline", "html_block"])
        )
        self.parsed = parser.parse(prepared)
        if space_sentinel is not None or br_sentinel is not None:
            _clean_markdown_tokens(self.parsed, space_sentinel, br_sentinel)


DISPLAY_LINE_MAX = 200   # 工具结果单行展示上限
_SHOWN_OK = 8            # 成功结果展示的行数上限
_SHOWN_ERROR = 12        # 失败结果展示的行数上限（超出时取首尾）
_ERROR_EDGE = 5          # 首尾各取几行
_TURN_CHANGE_LINES = 8   # 回合变更汇总里逐文件明细最多显示几行
_SUMMARY_MAX = 96        # 工具行参数摘要的长度上限

# 工具类型图标：纯 Unicode 几何符号，宽度稳定，不依赖 emoji 字体。
TOOL_ICONS = {
    "read": "▤",
    "read_image": "▣",
    "write": "✎",
    "edit": "✎",
    "run": "❯",
    "find": "▸",
    "search": "⌕",
    "web_search": "◎",
    "web_fetch": "↗",
    "get_weather": "☀",
    "ask_user": "？",
    "load_skill": "✦",
    "deliver": "⤓",
}


def topbar_view(version: str) -> Table:
    """固定顶栏：左侧品牌标识，右侧常用快捷键。

    只放"任何时候都成立"的信息，不放运行状态（状态归状态栏），这样顶栏在
    整个会话里保持静止，不会因为一轮对话的进度而重绘。

    只留不显然的两个开关：团队与挡位。帮助入口收在命令总览里、退出是终端
    常识、权限键位挂在状态栏——同一提示只出现一处，基础键不常驻。快捷键
    之间用 ``|`` 分隔而不是连续文字——终端里竖线比圆点更像"键位分隔符"。
    """
    bar = Table.grid(expand=True)
    bar.add_column(justify="left", ratio=1)
    bar.add_column(justify="right")
    left = Text()
    left.append(">_ ", style=f"bold {ACCENT}")
    left.append("CodePulse", style=f"bold {TEXT}")
    left.append(f"  (v{version})", style=FAINT)
    bar.add_row(left, Text("Ctrl+T 团队  |  Ctrl+G 挡位", style=FAINT))
    return bar



def startup_block(cwd: str) -> Text:
    """启动提示：工作目录。

    写在转录流最前面（而不是顶栏）：顶栏要保持静止，环境信息属于会话内容。
    帮助入口收在 Ctrl+K 总览与 /help 命令里（chrome 不常驻提示），这里也不重复。
    """
    return Text(f"\n  工作目录 {cwd}\n\n", style=FAINT)


from ..terminal_text import strip_terminal_escapes as strip_terminal_escapes


def user_block(text: str) -> Text:
    """用户消息：圆环标记 + 正文。

    标记用弱化灰（``◉``）而不是品牌蓝——蓝色是"系统正在做的事"的专属色
    （思考环、工具图标、标题），用户输入保持中性，视线自然落在内容上。
    """
    return Text.assemble(("◉ ", DIM), (strip_terminal_escapes(text) + "\n", f"bold {TEXT}"))


def assistant_block(text: str) -> Table:
    """助手回复：正文交给 Markdown 渲染，左侧留 2 格空档对齐用户消息正文。

    回复本身不加标记——用户消息有 ``◉`` 说明"这是我说的"，回答紧跟其后，
    再加一个符号只是噪音。空档宽度与 ``user_block`` 的标记列一致，正文因此
    和用户消息的左边界完全对齐。
    """
    block = Table.grid(padding=(0, 0))
    block.add_column(width=2, no_wrap=True)
    block.add_column(ratio=1, overflow="fold")
    block.add_row(Text(""), CodePulseMarkdown(strip_terminal_escapes(text), code_theme=CodePulseCodeStyle))
    return block


def compact_count(value: int) -> str:
    """12345 → 12.3K；用于状态行与耗时行的 token 展示。"""
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M".replace(".0M", "M")
    if value >= 1_000:
        return f"{value / 1_000:.1f}K".replace(".0K", "K")
    return str(value)


def stream_meta(iteration: int = 0) -> str:
    """流式状态行的详情段：只在多轮工具循环时补一句"第几轮"。

    本轮 token 不再塞进这里——它已经在状态栏常驻，思考行上再重复一遍只会
    让这行变成数字瀑布，反而看不出"还在动"。
    """
    return f"第 {iteration} 轮" if iteration > 1 else ""



def elapsed_block(total_seconds: int, *, first_seconds: float | None = None, rounds: int = 0,
                  input_tokens: int = 0, output_tokens: int = 0) -> Text:
    """回复定型后的耗时行：Worked for Ns · 详情 · HH:MM。

    详情段（首字延迟 / 轮次数 / 本轮累计 token）用于排查"为什么慢、贵在哪轮"；
    行距规则（所有定型块统一）：与上方回复之间空 1 行、缩进 2 格对齐正文列、
    与下方消息之间空 1 行——杜绝"贴着"的情况。
    """
    now = datetime.now().strftime("%H:%M")
    details: list[str] = []
    if first_seconds is not None:
        details.append(f"首字 {first_seconds:.1f}s")
    if rounds > 1:
        details.append(f"{rounds} 轮")
    if input_tokens or output_tokens:
        details.append(f"↑{compact_count(input_tokens)} ↓{compact_count(output_tokens)}")
    detail = (" · " + " · ".join(details)) if details else ""
    return Text(f"\n  Worked for {total_seconds}s{detail} · {now}\n", style=FAINT)


def error_block(err: Exception | str) -> Text:
    """错误块：红色 ✗ 前缀；异常带类名（如 [NetworkError]），便于直接定位来源。"""
    if isinstance(err, Exception):
        message = strip_terminal_escapes(str(err).strip())
        text = f"[{type(err).__name__}] {message}" if message else type(err).__name__
    else:
        text = strip_terminal_escapes(str(err))
    return Text.assemble(("✗ ", RED), (f"{text}\n", RED))


def failure_context_block(model: str, round_number: int, elapsed_seconds: float) -> Text:
    """错误下方的诊断行：模型 · 第几轮 · 已运行多久。"""
    model_part = f"模型 {model} · " if model else ""
    return Text(f"  ↳ {model_part}第 {round_number} 轮 · 已运行 {elapsed_seconds:.0f}s\n", style=FAINT)


def notice_block(text: str, kind: str = "") -> Table | Text:
    """过程提示：重试类走琥珀色警告行，其余（上下文落盘等）保留原有样式。"""
    if kind == "retry":
        return Text.assemble(("⟳ ", AMBER), (f"{text}\n", AMBER))
    return assistant_block(f"[上下文] {text}")


def earlier_block(count: int) -> Text:
    """首屏之上还有更早记录：可点击的浅色提示行（对齐桌面端「加载更早消息」）。"""
    return Text(f"\n  ↑ 还有 {count} 条更早的记录 · 点击或按 Ctrl+O 加载\n", style=FAINT)


def hint_block(text: str) -> Text:
    """本地操作提示（粘贴图片、打开条目等）：浅色一行，不冒充模型输出也不进历史。"""
    return Text(f"  {text}\n", style=FAINT)


def thinking_block(text: str) -> Text:
    """思考过程：弱化色 + ※ 前缀，缩进对齐正文列，安静不抢视线。"""
    body = strip_terminal_escapes(text).strip()
    if not body:
        return Text("")
    indented = "\n".join(("  " + line) if line else line for line in body.splitlines())
    return Text.assemble(("  ※ 思考过程\n", FAINT), (indented + "\n", FAINT))


def status_line(frame: str, label: str, elapsed_seconds: int | None = None, meta: str = "",
                *, indent: int = 0, muted: bool = False) -> Text:
    """``⠹ Thinking... 12s`` —— 一行活的状态。

    ``muted`` 用于"正文已经在输出"的场景：那时读者看的是正文，状态行只需
    静静待着，不该再抢色。没有正文时（思考 / 工具执行）反过来，标签走品牌蓝，
    让"机器正在忙"一眼可见。

    ``elapsed_seconds`` 为 ``None`` 时不显示耗时——流已经结束、只剩回放动画时
    没有"已经跑了多久"可言，硬写一个 0s 会误导。
    """
    line = Text(" " * indent)
    line.append(f"{frame} ", style=FAINT if muted else ACCENT)
    line.append(f"{label}...", style=FAINT if muted else f"bold {ACCENT}")
    if elapsed_seconds is not None:
        line.append(f"  {elapsed_seconds}s", style=FAINT)
    if meta:
        line.append(f"  {meta}", style=FAINT)
    return line


def streaming_view(reply: str | ConsoleRenderable, elapsed_seconds: int, frame: str,
                   thinking: str | ConsoleRenderable | None = "", meta: str = "",
                   *, working: bool = False) -> Text | Group:
    """正文在最终位置渲染；思考过程与等待状态随同回复一起滚动。

    ``meta`` 是 ``stream_meta()`` 拼出的详情段（多轮循环时的轮次），追加在
    耗时后面，方便一眼看出现在跑的是第几轮。

    ``working`` 为真时说明本轮正卡在工具执行上，状态文案从 "Thinking" 改成
    "Running"——工具行的状态由工具行自己更新，这里只交代整体在做什么。
    """
    if reply:
        label = "Writing"
    elif working:
        label = "Running"
    else:
        label = "Thinking"
    blocks = []
    if thinking:
        blocks.append(thinking_block(thinking) if isinstance(thinking, str) else thinking)
    if reply:
        # TypingReply supplies its own lightweight live renderable. Strings
        # keep the normal Markdown path for callers outside the animated UI.
        blocks.append(assistant_block(reply) if isinstance(reply, str) else reply)
        blocks.append(status_line(frame, label, elapsed_seconds, meta, indent=2, muted=True))
    else:
        blocks.append(status_line(frame, label, elapsed_seconds, meta))
    return blocks[0] if len(blocks) == 1 else Group(*blocks)


def context_meter(tokens: int, window: int, threshold: int = 0) -> Text | None:
    """上下文窗口占用：``ctx 44% (132.1K/300.0K)``，超窗时显式报 ``ctx 已超窗 (...)``。

    对应桌面端模型名左侧的上下文圆环——终端没有圆环，就用同一份口径的状态 +
    已用/窗口数值做可视化。接近自动压缩阈值（80%）转琥珀色、达到阈值或超窗转红，
    绝不把跨模型超窗显示成反直觉的 ``112%``。
    """
    if window <= 0:
        return None
    pressure = evaluate_context_pressure(tokens, window, threshold)
    if pressure.is_overflow:
        return Text(
            f"ctx 已超窗 ({compact_count(pressure.used)}/{compact_count(pressure.window_tokens)},"
            f" +{compact_count(pressure.overflow_tokens)})",
            style=RED,
        )
    if threshold and pressure.used >= threshold:
        style = RED
    elif threshold and pressure.used >= threshold * 0.8:
        style = AMBER
    else:
        style = DIM
    return Text(
        f"ctx {pressure.clamped_ratio * 100:.0f}% ({compact_count(pressure.used)}/{compact_count(pressure.window_tokens)})",
        style=style,
    )


_STATUS_SEP = "  |  "


def _segments_text(segments: list[Text | None]) -> Text:
    """把若干段拼成一行，段间用竖线分隔（终端里比圆点更像分隔符）。

    ``None`` 表示该段当前没有内容（比如还没测出上下文占用、本轮没有 token
    用量），直接跳过——不能让一个空段把整行状态栏拖没。
    """
    present = [segment for segment in segments if segment is not None]
    line = Text()
    for index, segment in enumerate(present):
        if index:
            line.append(_STATUS_SEP, style=FAINT)
        line.append_text(segment)
    return line


def status_bar(model: str, provider: str, input_tokens: int = 0, output_tokens: int = 0,
               cache_read: int = 0, cache_write: int = 0, show_usage: bool = True,
               permission_mode: str = "default", context_tokens: int = 0,
               context_window: int = 0, context_threshold: int = 0,
               *, capability: str = "", width: int = 0) -> Table:
    """底部状态栏：左侧运行状态，右侧挡位与权限键位。

    左侧按"模型 > 权限 > 上下文 > 用量"排列，右侧是 ``⚡ 挡位`` +
    ``Shift+Tab 权限``——权限切换的唯一常驻提示。帮助 / 命令 / 退出这类
    入口要么基础、要么已在顶栏与命令总览里，不再常驻第二遍。
    provider 参数保留用于兼容现有调用方，但不再展示 provider 名称——模型名
    本身已经能定位到是哪一路。

    **降级按实际宽度选档**：``width`` 给了就逐档试，取第一个装得下的组合
    （全量 → 去掉用量 → 只留模型和上下文）；右侧的挡位与权限键位始终保留，
    不再随宽度丢。写死一个列数阈值的问题是模型名一长就溢出，而模型名长度
    完全不受控。
    """
    bar = Table.grid(expand=True)
    bar.add_column(justify="left", ratio=1)
    bar.add_column(justify="right")

    model_seg = Text.assemble(("● ", GREEN), (model, f"bold {TEXT}"))
    mode_colors = {"default": DIM, "acceptEdits": GREEN, "plan": AMBER, "bypassPermissions": RED}
    perm_seg = Text(MODE_SHORT_LABELS.get(permission_mode, permission_mode),
                    style=mode_colors.get(permission_mode, DIM))
    ctx_seg = context_meter(context_tokens, context_window, context_threshold)

    usage_parts: list[str] = []
    if show_usage and (input_tokens or output_tokens):
        usage_parts.append(f"{input_tokens}/{output_tokens} tokens")
    if show_usage and (cache_read or cache_write):
        usage_parts.append(f"cache {compact_count(cache_read)}/{compact_count(cache_write)}")
    usage_seg = Text(" · ".join(usage_parts), style=DIM) if usage_parts else None

    # 右侧：挡位徽标 + 权限键位。帮助 / 命令 / 退出入口不再常驻——同一提示
    # 只出现在一处，基础键不占位置。
    right = Text()
    if capability:
        # 挡位徽标：bolt 琥珀 + 模式名品牌蓝加粗（设计稿 .speed-control）。
        right.append("⚡ ", style=AMBER)
        right.append(CAPABILITY_TITLES.get(capability, capability), style=f"bold {ACCENT}")
        right.append(_STATUS_SEP, style=FAINT)
    right.append("Shift+Tab 权限", style=FAINT)

    # 从最富到最简：先减用量，再减权限段。右侧的权限键位不随宽度丢——它是
    # 权限切换唯一的常驻入口。
    candidates = [
        (_segments_text([model_seg, perm_seg, ctx_seg, usage_seg]), right),
        (_segments_text([model_seg, perm_seg, ctx_seg]), right),
        (_segments_text([model_seg, ctx_seg]), right),
    ]
    left, right = candidates[0]
    if width:
        # 状态行右内边距 1 列。
        available = width - 1
        for candidate_left, candidate_right in candidates:
            needed = cell_len(candidate_left.plain) + cell_len(candidate_right.plain) + 2
            if needed <= available:
                left, right = candidate_left, candidate_right
                break
        else:
            left, right = candidates[-1]
    bar.add_row(left, right)
    return bar


def permission_strip(mode: str, width: int = 0) -> Text:
    """权限模式的一行回显：四个档位 + 当前项 + 下一步提示。

    与 ``/model`` 的模型面板**刻意不同**：不占块、不带边框、不接管按键、
    没有确认步骤——Shift+Tab 是"拨一下开关"，切完这一行把新状态摆出来看一眼，
    几秒后自动消失（等不及按 Enter 立即收起），而不是打开一个选择器。

    ``width`` 给了就按实际宽度降级：装不下四个档位时只报当前档位 + 键位。
    """
    colors = {"default": DIM, "acceptEdits": GREEN, "plan": AMBER, "bypassPermissions": RED}
    if width and width < 88:
        return Text.assemble(
            ("  权限模式  ", FAINT),
            ("● ", colors.get(mode, DIM)),
            (MODE_SHORT_LABELS.get(mode, mode), f"bold {colors.get(mode, TEXT)}"),
            ("   Shift+Tab 切换 · Enter 收起", FAINT),
        )
    view = Text("  权限模式  ", style=FAINT)
    for index, key in enumerate(PERMISSION_MODES):
        if index:
            view.append("   ", style=FAINT)
        current = key == mode
        view.append("● " if current else "○ ", style=colors.get(key, DIM) if current else FAINT)
        view.append(
            MODE_SHORT_LABELS.get(key, key),
            style=f"bold {colors.get(key, TEXT)}" if current else FAINT,
        )
    view.append("     Shift+Tab 继续切换 · Enter 收起", style=FAINT)
    return view


def capability_menu_view(cursor: int) -> Text:
    """性能挡位选择器（纯键盘）：↑/↓ 移动、数字直选、Enter 确认、Esc 取消。"""
    view = Text()
    for index, (title, _key, description) in enumerate(CAPABILITY_MODES):
        if index:
            view.append("\n")
        selected = index == cursor
        view.append("  › " if selected else "    ", style=f"bold {ACCENT}" if selected else FAINT)
        view.append(f"{index + 1}. {title}", style=f"bold {ACCENT}" if selected else f"bold {TEXT}")
        view.append(f"   {description}", style=ACCENT if selected else FAINT)
    view.append("\n    ↑/↓ 选择 · Enter 确认 · 1/2/3 直选 · Esc 取消", style=FAINT)
    return view


MODEL_PANEL_SURFACE = "#16202e"   # 选中行的底色（比主背景亮一档，与设置页高亮同族）


def model_menu_view(menu, rows: int = MODEL_MENU_ROWS) -> Panel:
    """模型选择面板：标题 / 搜索行 / 模型列表 / 快捷键提示。

    版式对齐设计稿：整块圆角面板（与输入框同一种描边），首行是命令与关闭提示，
    第二行是搜索框，列表每条两行——模型名 + 右侧状态（``✓ 当前使用``），
    下面一行是协议 · 端点。选中行铺一层浅底，光标不再只靠颜色区分。
    """
    table = Table.grid(expand=True, padding=0)
    # 每条只占两行：副标题里的端点可能很长，用省略号截断而不是折行——
    # 一折行就会把选中行的底色和整个面板的高度算错。
    table.add_column(ratio=1, no_wrap=True, overflow="ellipsis")
    table.add_column(justify="right", no_wrap=True)

    table.add_row(
        Text.assemble(("❯ ", ACCENT), ("/model", f"bold {ACCENT}"), ("  选择下次对话使用的模型", DIM)),
        Text("Esc 关闭", style=FAINT),
    )

    if menu.query:
        search = Text.assemble(("  搜索 ", DIM), (menu.query, TEXT), ("▏", f"bold {ACCENT}"))
    else:
        search = Text.assemble(("  搜索 ", DIM), ("模型名称 / 提供商…", FAINT))
    matched = menu.filtered()
    count = (
        f"共 {len(menu.entries)} 个模型"
        if len(matched) == len(menu.entries)
        else f"匹配 {len(matched)} / {len(menu.entries)} 个"
    )
    table.add_row(search, Text(count, style=FAINT))

    if not matched:
        table.add_row(Text("  没有匹配的模型，换个关键词试试。", style=FAINT), Text(""))
    for entry in menu.visible(rows):
        selected = entry is menu.selected()
        title = Text()
        title.append("❯ " if selected else "  ", style=f"bold {ACCENT}" if selected else FAINT)
        title.append(entry.model, style=f"bold {ACCENT}" if selected else f"bold {TEXT}")
        subtitle = Text(f"  {entry.protocol} · {entry.endpoint}",
                        style=DIM if selected else FAINT)
        badge = (
            Text("✓ 当前使用", style=f"bold {GREEN}")
            if entry.index == menu.current
            else Text("Enter 切换", style=FAINT)
        )
        row_style = f"on {MODEL_PANEL_SURFACE}" if selected else None
        table.add_row(title, badge, style=row_style)
        table.add_row(subtitle, Text(""), style=row_style)

    table.add_row(
        Text("↑↓ 选择   Enter 确认   Esc 取消", style=FAINT),
        Text("切换立即生效 · API Key 不变", style=FAINT),
    )
    return Panel(table, box=box.ROUNDED, border_style=LINE, padding=(0, 1), expand=True)


def model_switch_block(model: str, cleared: bool = False) -> Text:
    """切换模型的回执：绿勾 + 模型名，并说明后续对话的影响。"""
    tail = "，已开启新会话。\n" if cleared else "，后续对话将使用该模型。\n"
    return Text.assemble(("✓ ", GREEN), ("已切换到 ", DIM), (model, f"bold {TEXT}"), (tail, DIM))


def turn_change_block(files) -> Text:
    """回合结束的变更汇总：已编辑 N 个文件 +A -D、逐文件明细与撤销入口。

    对应桌面端的「已编辑 N 个文件」变更卡；终端把明细直接铺在对话里，
    并提示 ``/rewind`` 可回滚本轮改动。
    """
    added = sum(item[1] for item in files)
    removed = sum(item[2] for item in files)
    view = Text()
    view.append("\n  ✎ ", style=ACCENT)
    view.append(f"已编辑 {len(files)} 个文件", style=f"bold {TEXT}")
    view.append("  ")
    view.append_text(diff_stat_text(added, removed))
    view.append("\n")
    for path, file_added, file_removed in files[:_TURN_CHANGE_LINES]:
        view.append(f"    ⎿ {path}  ", style=FAINT)
        view.append_text(diff_stat_text(file_added, file_removed))
        view.append("\n")
    if len(files) > _TURN_CHANGE_LINES:
        view.append(f"    …另有 {len(files) - _TURN_CHANGE_LINES} 个文件\n", style=FAINT)
    view.append("    · 输入 /rewind 可撤销本轮改动\n", style=FAINT)
    return view


def tool_summary(name: str, arguments: dict) -> str:
    """工具行的参数摘要：run 取命令、搜索取模式、其余取路径。

    工具名先归一化：历史会话里存着 `read_file` / `bash` / `grep` 这些旧注册名，
    不归一的话图标、摘要分支全部落到兜底路径上，老会话回放会丢掉命令与模式。
    """
    name = canonical_tool_name(name)
    if name == "run":
        value = arguments.get("command", "")
    elif name == "web_search":
        value = arguments.get("query", "")
    elif name == "web_fetch":
        value = arguments.get("url", "")
    elif name == "get_weather":
        value = " ".join(str(arguments.get(key, "")) for key in ("province", "city")).strip()
    elif name == "ask_user":
        # 追问行的摘要是"问的是什么"，不是路径：这是用户唯一能看懂的信息。
        items = arguments.get("questions")
        first = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {}
        value = (
            arguments.get("question")
            or arguments.get("missing_information")
            or first.get("question")
            or first.get("missing_information", "")
        )
    elif name in {"find", "search"}:
        value = arguments.get("pattern", "")
    else:
        value = arguments.get("path") or arguments.get("file_path") or ""
    preview = " ".join(strip_terminal_escapes(str(value)).split())
    if len(preview) > _SUMMARY_MAX:
        preview = preview[:_SUMMARY_MAX] + "…"
    return preview


_TOOL_NAME_W = 14        # 工具名列宽（含与摘要之间的 1 格间隙）
_TOOL_STATUS_COL = 36    # 状态列起始列：短摘要时状态左对齐到这一列
_TOOL_STATUS_W = 12      # 状态列预留宽度（标记 + 耗时 + 运行中后缀）


def _clip_to(text: str, limit: int) -> str:
    """按**显示宽度**截断（CJK 占两格），保证工具行永远只占一行。"""
    if limit <= 0:
        return ""
    if cell_len(text) <= limit:
        return text
    kept: list[str] = []
    used = 0
    for char in text:
        width = cell_len(char)
        if used + width > limit - 1:
            break
        kept.append(char)
        used += width
    return "".join(kept) + "…"


def tool_line(name: str, arguments: dict, *, status: str = "", frame: str = "⠋",
              duration: float | None = None, width: int = 0) -> Text:
    """工具调用行：``  │  ⌕ search  PermissionEngine        ✓ 1.1s``。

    对应设计稿的 ``.work-timeline``：工具条目挂在一条竖向 thread 线右侧
    （HTML 用 ``border-left`` 实现，终端用 ``│`` 字符画在 marker 列），线在
    ``│`` 列、图标统一缩进到第 5 列，形成"挂在时间线上"的观感。

    三列固定布局——图标+工具名、参数摘要、状态+耗时。状态列在**短摘要时左对齐
    到固定列**（像一张清单），摘要过长时顺延，但整行永远只有一行：摘要按
    ``width`` 截断，不会换行把清单撑乱。

    状态覆盖工具调用的五个阶段：``"pending"``（模型刚请求、参数还在解析）、
    ``"running"``（执行中，旋转帧随时间推进）、``"ok"`` / ``"error"``（终态）、
    ``"cancelled"``（回合被取消或中断，没等到 END 事件）；``""`` 表示只显示
    名称与摘要。
    """
    line = Text("  ")
    line.append("│  ", style=LINE)
    name = canonical_tool_name(name)
    line.append(f"{TOOL_ICONS.get(name, '◆')} ", style=ACCENT)
    # 工具行直接显示工具名（read / run / find…），超宽按显示宽度截断。
    label = name if cell_len(name) < _TOOL_NAME_W else _clip_to(name, _TOOL_NAME_W)
    line.append(label + " " * max(_TOOL_NAME_W - cell_len(label), 1), style=TEXT)

    # 摘要可用宽度 = 总宽 - 状态列预留；没有 width（单测直接调用）时用固定上限。
    limit = (width - _TOOL_STATUS_COL - _TOOL_STATUS_W) if width else _SUMMARY_MAX
    summary = _clip_to(tool_summary(name, arguments), max(limit, 8))
    if summary:
        line.append(summary, style=FAINT)

    line.append(" " * max(_TOOL_STATUS_COL - cell_len(line.plain), 2))
    if status == "pending":
        line.append("○", style=FAINT)
    elif status == "waiting":
        line.append("等待你的授权", style=AMBER)
    elif status == "denied":
        line.append("已拒绝", style=AMBER)
    elif status == "running":
        line.append(frame, style=ACCENT)
    elif status == "ok":
        line.append("✓", style=GREEN)
    elif status == "error":
        line.append("✗", style=RED)
    elif status == "uncertain":
        line.append("?", style=AMBER)
    elif status == "notice":
        line.append("未完成", style=TEXT)
    elif status == "cancelled":
        line.append("⊘", style=AMBER)
    if status and duration is not None:
        line.append(" ")
        line.append(f"{duration:.1f}s" if duration < 10 else f"{duration:.0f}s", style=FAINT)
    if status == "running":
        line.append("  ....", style=FAINT)
    return line


def tool_failure_notice(result: Result, state: str) -> Text:
    """One plain, bounded explanation; full diagnostics remain in the result."""
    from ..tool_catalog import failure_reason
    label = {'notice': '未完成', 'uncertain': '结果不确定'}.get(state, '执行失败')
    reason = failure_reason(result.content)
    return Text('  ' + label + (' · ' + reason if reason else ''), style=TEXT)


def diff_stat_text(added: int, removed: int) -> Text:
    """``+A -D`` 彩色片段；两端都为零时返回空 Text（调用方据此决定要不要留位）。"""
    text = Text()
    if added:
        text.append(f"+{added}", style=ADD)
    if added and removed:
        text.append(" ")
    if removed:
        text.append(f"-{removed}", style=DEL)
    return text


def tool_result_summary(result: Result, duration: float | None = None,
                        stats: tuple[int, int] | None = None) -> Text:
    """工具结果摘要：内容行 + 末尾一行耗时/退出码等排查信息。

    run 的结果是 ``{"stdout": …, "stderr": …, "exit_code": …}`` 的 JSON；这里
    把它拆开显示（stderr 带 ``[stderr]`` 标记），而不是把 JSON 结构糊在界面上。
    失败结果展示更多行，且超过窗口时取首尾两段——报错的堆栈和结论通常在尾部。

    ``stats`` 是写文件类工具的 ``(+A, -D)`` 行数增减（桌面端工具记录同样展示），
    与耗时 / 退出码一起落在末尾的元信息行。
    """
    lines, exit_code = _tool_output(result)
    lines = [strip_terminal_escapes(line) for line in lines]
    shown, hidden_note = _window_lines(lines or ["（无输出）"], error=result.is_error)
    clipped = any(len(line) > DISPLAY_LINE_MAX for line in shown)
    body = "\n".join("  ⎿ " + line[:DISPLAY_LINE_MAX] for line in shown)
    if hidden_note or clipped:
        reasons = "；".join(part for part in (hidden_note, "单行超长已截断" if clipped else "") if part)
        body += f"\n    …（界面摘要：{reasons}，完整结果已回传模型）"
    meta = _result_meta(result, duration, exit_code, stats)
    if meta is not None:
        body += "\n    "
        return _assemble_body(body, meta, result)
    return Text(body, style=RED if result.is_error and is_visible_failure(result.code) else FAINT)


def _assemble_body(body: str, meta: Text, result: Result) -> Text:
    """内容行用统一颜色，末尾的元信息行（含彩色 +A -D）单独拼。"""
    text = Text(body, style=RED if result.is_error and is_visible_failure(result.code) else FAINT)
    text.append_text(meta)
    return text


def _tool_output(result: Result) -> tuple[list[str], int | None]:
    """把工具结果拆成展示行；run 的 JSON 结构顺带解析出退出码。"""
    content = result.content or ""
    if content.lstrip().startswith("{"):
        try:
            data = json.loads(content)
        except ValueError:
            data = None
        if isinstance(data, dict) and {"stdout", "stderr", "exit_code"} <= set(data):
            lines: list[str] = []
            stdout = str(data.get("stdout") or "").rstrip("\n")
            stderr = str(data.get("stderr") or "").rstrip("\n")
            if stdout:
                lines.extend(stdout.splitlines())
            if stderr:
                lines.append("[stderr]")
                lines.extend(stderr.splitlines())
            try:
                exit_code: int | None = int(data.get("exit_code", 0))
            except (TypeError, ValueError):
                exit_code = None
            return lines, exit_code
    return content.splitlines(), None


def _window_lines(lines: list[str], *, error: bool) -> tuple[list[str], str]:
    """按结果性质裁剪行数；返回（展示行，被裁说明）。"""
    limit = _SHOWN_ERROR if error else _SHOWN_OK
    if len(lines) <= limit:
        return lines, ""
    if error:
        return [*lines[:_ERROR_EDGE], "…", *lines[-_ERROR_EDGE:]], f"共 {len(lines)} 行，显示首尾"
    return lines[:limit], f"共 {len(lines)} 行"


def _result_meta(result: Result, duration: float | None, exit_code: int | None,
                 stats: tuple[int, int] | None = None) -> Text | None:
    """工具结果末尾的元信息行：耗时 / 退出码 / 行数增减（彩色）。"""
    meta = Text()
    parts: list[str] = []
    if duration is not None:
        parts.append(f"⏱ {duration:.1f}s" if duration < 10 else f"⏱ {duration:.0f}s")
    if exit_code:
        parts.append(f"exit {exit_code}")
    if result.is_error and result.code != 'ok' and is_visible_failure(result.code):
        parts.append(result.code)
    if parts:
        meta.append(" · ".join(parts), style=FAINT)
    added, removed = stats or (0, 0)
    if added or removed:
        if parts:
            meta.append(" · ", style=FAINT)
        meta.append_text(diff_stat_text(added, removed))
    return meta if (parts or added or removed) else None
