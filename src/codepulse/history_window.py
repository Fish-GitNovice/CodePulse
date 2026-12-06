"""会话恢复的分页预算：桌面端与终端端共用同一套口径。

一个会话的历史可以任意长，而"打开它"这件事**不应该**让界面停多久取决于
历史有多长。两端的做法是同一件事：只重放末尾一段记录（首屏），其余在用户
主动上翻时按页补齐。真正决定卡不卡的是**重放的 UI 工作量**，不是磁盘上档案
有多大——一条 200 KB 的助手回复和一个词的用户消息，落屏成本差三个数量级。

于是这里放两样东西：
  * 预算常量（首屏条数 / 每页条数 / 每页字符 / 单条预览上限）；
  * `record_display_chars()` —— 把一条消息折算成"落屏工作量"的估算，
    口径必须两端一致，否则同样的会话在桌面端分页、在终端不分页。

估算刻意只数**会被渲染出来的部分**（超长正文按预览上限截断），因为分页要
控制的是渲染耗时；被截断的尾巴不落屏就不计成本。这也解释了为什么它不需要
知道 provider 的上下文窗口——那是模型侧的事，和这里无关。
"""

from __future__ import annotations

import re

# 首屏：打开会话时立刻重放的记录条数上限。
INITIAL_HISTORY_RECORDS = 48
# 向上翻页：桌面端接近历史顶部时自动补齐，终端保留手动入口。
HISTORY_PAGE_RECORDS = 48
# 向上翻页的字符预算：条数与字符任一先到就停，避免"48 条但每条 200 KB"。
HISTORY_PAGE_CHARS = 60_000
# 单条消息的落屏预览上限（正文/思考/工具结果共用同一数量级的口径）。
ASSISTANT_PREVIEW_CHARS = 12_000
# 预览允许超出字符预算的上限——只服务一种情况：切点落在 ``` 围栏中间时，
# 把切点顺到闭合围栏，让整块代码带着框一起落屏。围栏里的代码正是用户说的
# "完整的代码"，切半个代码块出去既没有框、读起来也像渲染坏了；但总长仍封在
# 2 倍预算内，超了就整块退到「查看全文」后面，别为一块代码放弃预算。
FENCE_OVERSHOOT_CHARS = ASSISTANT_PREVIEW_CHARS

# 单条落屏成本的两个封顶：正文与思考用 ASSISTANT_PREVIEW_CHARS，
# 工具结果/工具入参用下面这个更大的值（它们本来就是多行块）。
_TOOL_RESULT_CAP = 30_000
_TOOL_INPUT_CAP = 30_000
# 非字符串（dict/list/int…）的入参折算成一个固定的小成本，不递归展开。
_NON_STRING_ARG_COST = 128


# 围栏标记行：``` 或 ~~~，允许前导空白。口径与 `ChatMessage._fence_contents`
# 的 `line.lstrip().startswith(("```", "~~~"))` 保持一致，两边认同一批围栏。
_FENCE_LINE = re.compile(r"^[ \t]*(?:```|~~~)")


def _fence_markers(text: str) -> list[tuple[int, int]]:
    """All fence marker lines as ``(start, line_end)`` absolute offsets."""
    markers = []
    offset = 0
    for line in text.splitlines(keepends=True):
        if _FENCE_LINE.match(line):
            markers.append((offset, offset + len(line)))
        offset += len(line)
    return markers


def _snap_cut(text: str, stop: int, hard_cap: int) -> int:
    """Snap the absolute cut at ``stop`` onto a fence boundary, never past ``hard_cap``.

    ``stop`` 落在围栏里时：闭合围栏行尾在 ``hard_cap`` 之内就顺过去，否则退回
    起始围栏之前。``stop`` 不在围栏里时原样返回。
    """
    markers = _fence_markers(text)
    opened = [marker for marker in markers if marker[0] < stop]
    if len(opened) % 2 == 0:
        return stop
    closer = next((marker for marker in markers if marker[0] >= stop), None)
    if closer is not None and closer[1] <= hard_cap:
        return closer[1]
    return opened[-1][0]


def fence_safe_cut(text: str, limit: int, *, overshoot: int = FENCE_OVERSHOOT_CHARS) -> int:
    """把字符预算的切点吸到围栏边界，返回 ``text`` 的安全截取长度。

    预览按字符数硬切，切在 ``` 围栏中间时，正文里的围栏就不再闭合：代码卡片
    只认**闭合**的围栏（流式进行中故意不画框），于是"完整的代码"退化成没有
    框的纯文本——用户反馈的丢框。规则：

    * 切点不在围栏里：原样返回 ``limit``，预算就是预算，零行为变化；
    * 切点在围栏里、闭合围栏在 ``limit + overshoot`` 之内：**顺**到闭合围栏
      行尾，整块代码连框一起留下。顺完之后如果还有剩余额度，继续往后接
      （接龙），直到硬顶或下一个围栏拦路——能整条看完的消息就不该藏一截到
      「查看全文」后面；
    * 围栏太大超过硬顶，或根本没有闭合围栏（流式中断）：**退**到起始围栏
      之前，整块代码留给「查看全文」按钮。
    """
    if limit <= 0 or limit >= len(text):
        return max(0, min(limit, len(text)))
    hard_cap = min(len(text), limit + overshoot)
    cut = _snap_cut(text, limit, hard_cap)
    if cut <= limit:
        return cut
    while cut < hard_cap:
        candidate = _snap_cut(text, hard_cap, hard_cap)
        if candidate <= cut:
            break
        cut = candidate
    return cut


def record_display_chars(message) -> int:
    """Estimate the UI work a restored record costs, not its context size.

    与桌面端 `desktop_conversations` 里首屏分页同一口径：
    正文按预览上限、思考块按预览上限、工具结果与工具入参各自封顶。
    这里不依赖任何 Qt/Textual 类型，两端都能调用。
    """
    count = min(len(message.content), ASSISTANT_PREVIEW_CHARS)
    count += sum(min(len(block.thinking), ASSISTANT_PREVIEW_CHARS) for block in message.thinking_blocks)
    count += sum(min(len(result.content), _TOOL_RESULT_CAP) for result in message.tool_results)
    for call in message.tool_uses:
        if not isinstance(call.input, dict):
            count += _NON_STRING_ARG_COST
            continue
        budget = _TOOL_INPUT_CAP
        for value in call.input.values():
            budget -= min(len(value), budget) if isinstance(value, str) else _NON_STRING_ARG_COST
            if budget <= 0:
                break
        count += _TOOL_INPUT_CAP - budget
    return count


# 结构性落屏成本（折算成字符当量）：一行消息、一张工具卡片、一块代码卡片、
# 一张表格各自要建控件、排版、高亮，耗时与字数关系不大。实测 12 轮
# 「工具调用 + 代码块 + 表格」的首屏只有约 5 万字符，却要在界面线程上画 1.5 s。
# 只用于「首屏要不要放后台」的判断，不参与分页切点（两端分页口径不变）。
_ROW_RENDER_COST = 500
_TOOL_CARD_RENDER_COST = 2_000
_CODE_CARD_RENDER_COST = 3_000
_TABLE_RENDER_COST = 3_000
_TABLE_RULE = re.compile(r"^[ \t]*\|?[ \t]*:?-{3,}:?[ \t]*(?:\|[ \t]*:?-{3,}:?[ \t]*)+\|?[ \t]*$", re.M)


def record_render_overhead(message) -> int:
    """Structural render cost of one record that ``record_display_chars`` cannot see."""
    text = message.content[:ASSISTANT_PREVIEW_CHARS + FENCE_OVERSHOOT_CHARS]
    cost = _ROW_RENDER_COST + _TOOL_CARD_RENDER_COST * len(message.tool_uses)
    if "```" in text or "~~~" in text:
        cost += _CODE_CARD_RENDER_COST * (len(_fence_markers(text)) // 2)
    if "|" in text:
        cost += _TABLE_RENDER_COST * len(_TABLE_RULE.findall(text))
    return cost


def history_window_start(history, end: int, *, record_limit: int = HISTORY_PAGE_RECORDS,
                         char_limit: int = HISTORY_PAGE_CHARS) -> int:
    """Return the first index to replay so ``history[start:end]`` fits the budget.

    Walks backwards from ``end`` accumulating `record_display_chars` until either
    the record limit or the character budget is reached. Always keeps at least one
    record, so a single oversized message still renders rather than producing an
    empty window that would look like a failed restore.
    """
    start, chars = end, 0
    while start > 0 and end - start < record_limit:
        cost = record_display_chars(history[start - 1])
        if start < end and chars + cost > char_limit:
            break
        start -= 1
        chars += cost
    return start
