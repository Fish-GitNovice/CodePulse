"""Fence detection, code block ranges, padding and syntax highlighting."""
from __future__ import annotations

import re

from PySide6.QtGui import QTextBlockFormat, QTextCharFormat, QTextCursor, QTextFormat

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.workspace.desktop_tables import TABLE_CELL_BLOCK
from codepulse.desktop.theme.desktop_typography import text_brush
from codepulse.stream_markdown import (
    fence_blocks, _fence_closer, _match_fence_opener_indent, _strip_fence_indent,
)

from codepulse.desktop.chat.markdown_blocks import CODE_VERTICAL_PADDING


CODE_COLORS = {
    "keyword": "#a626a4",   # 关键字：紫
    "type": "#c18401",      # 类型/类名：橙
    "method": "#4078f2",    # 方法调用：蓝
    "number": "#2e7d32",    # 数字：绿
    "string": "#2e7d32",    # 字符串：绿
    "key": "#d6336c",       # JSON / dict 键：玫红
    "comment": "#9da5b4",   # 注释：灰（斜体）
}

# 常见语言关键字并集（Java/Python/JS/C），聊天里的代码片段够用了。
CODE_KEYWORDS = {
    "public", "private", "protected", "class", "interface", "static", "final", "void",
    "return", "new", "if", "else", "for", "while", "import", "package", "extends",
    "implements", "this", "super", "try", "catch", "throw", "throws", "finally",
    "abstract", "synchronized", "enum", "null", "true", "false", "break", "continue",
    "case", "switch", "default", "do", "instanceof", "assert", "def", "elif", "lambda",
    "pass", "with", "as", "from", "yield", "async", "await", "let", "const", "var",
    "function", "not", "and", "or", "is", "in", "of", "del", "global", "raise", "except",
}

CODE_TOKEN_RE = re.compile(
    r'(?P<comment>//[^\n]*|#[^\n]*|/\*(?:[^*]|\*(?!/))*\*/)'
    r'|(?P<string>"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\')'
    r'|(?P<number>\b\d+(?:\.\d+)?\b)'
    r'|(?P<word>[A-Za-z_]\w*)'
)
_KEY_SUFFIX = re.compile(r'\s*:')
_CALL_SUFFIX = re.compile(r'\s*\(')
_DIGIT_SHAPE = bytes.maketrans(b'123456789', b'000000000')


def record_native_card(message_row):
    """Record the literal range just inserted, without scanning its fragments."""
    stream = message_row._markdown_stream
    if (not stream.code or message_row._sealed_md_sources or message_row.role != 'assistant'
            or not message_row._md_text.endswith(stream.tail)):
        return False
    begin = stream.tail_position
    if begin:
        prefix = message_row._md_text[:-len(stream.tail)]
        if (not stream.frozen or stream.start_pos or not prefix.endswith('\n\n')
                or '`' in prefix or '~~~' in prefix or '    ' in prefix or '\t' in prefix):
            return False
    language, body, _closed = stream.code
    first_line, _, rest = body.partition('\n')
    if not first_line.strip() or not rest.strip():
        return False
    doc = message_row.body.document()
    first = doc.findBlock(begin).blockFormat()
    if not first.hasProperty(QTextFormat.Property.BlockCodeLanguage):
        return False
    plain = doc.toPlainText()
    if plain != body and (not begin or not plain.endswith('\n' + body)):
        return False
    end = doc.characterCount()
    revision = doc.revision()
    ranges = [(begin, end)]
    message_row._code_ranges_cache[id(doc)] = (doc, revision, ranges)
    key = (doc, revision, len(message_row._md_text), (), tuple(ranges))
    message_row._framed_blocks_cache = (key, [(begin, end, language or 'text')])
    return True


def code_block_ranges(message_row, *, document=None):
    """找出围栏代码块：连续整行都是等宽字体的段落。

        行内 code span 会和正文混在同一行，只有整段等宽的连续行才可能是
        ``` 包起来的块——这正是要加卡片和复制按钮的对象。
        """
    if document is None:
        document = message_row.body.document()
    # 同一帧里 _style_markdown 与 _refresh_code_overlays（defer 出口）各调
    # 一次；文档没变（revision 相同）就直接复用上一次的全量扫描。
    # 缓存必须按文档分槽：流式期间正文文档与每帧新建的 scratch 文档交替
    # 调用这里，单槽会被互相顶掉，正文就又回到每帧全量扫描。
    key = id(document)
    caches = message_row._code_ranges_cache
    cache = caches.get(key)
    revision = document.revision()
    if cache is not None and cache[0] is document and cache[1] == revision:
        return cache[2]
    # 流式追加只影响文档末尾：已扫过的块判定不会翻转（后续格式处理只作用于
    # 已判定为代码的块，不会扩大或缩小范围），所以从上次最后一块续扫。
    total = document.characterCount()
    scans = message_row._code_ranges_scan
    scan = scans.get(key)
    # 只有“纯文本变长”才能续扫。换行重排、主题切字体会改变块结构，
    # 字符数却不变；这类 revision 变化必须全量重扫。
    if (scan is not None and scan[0] is document and scan[1] < total
            and 0 <= scan[2] <= total - 1):
        runs, current, start = list(scan[3]), scan[4], scan[2]
        # 上一次末尾的未闭合 run 已被追加；续扫会重新得出它，先移除旧值。
        if current is not None and runs and runs[-1][0] == current[0]:
            runs.pop()
    else:
        runs, current, start = [], None, 0
    block = document.findBlock(start)
    last_pos = start
    while block.isValid():
        last_pos = block.position()
        text = block.text()
        end = block.position() + block.length()
        if not text.strip():
            blk_fmt = block.blockFormat()
            in_fence_blank = (
                blk_fmt.hasProperty(QTextFormat.Property.BlockCodeLanguage)
                or blk_fmt.hasProperty(QTextFormat.Property.BlockCodeFence)
            )
            # 空行在代码块内部很常见：既包括块中/块尾空行，也包括围栏第一行就是空行。
            if current:
                if not in_fence_blank and not blk_fmt.hasProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth):
                    probe = block.next()
                    while probe.isValid() and not probe.text().strip():
                        probe_fmt = probe.blockFormat()
                        if probe_fmt.hasProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth):
                            probe = probe.next()
                            break
                        probe = probe.next()
                    if (probe.isValid() and probe.text().strip()
                            and not probe.blockFormat().headingLevel()
                            and probe.textList() is None):
                        in_fence_blank = QTextCursor(probe).currentTable() is None
                        it_p = probe.begin()
                        while in_fence_blank and not it_p.atEnd():
                            frag_p = it_p.fragment()
                            if frag_p.isValid() and frag_p.text().strip() and not frag_p.charFormat().fontFixedPitch():
                                in_fence_blank = False
                            it_p += 1
                if in_fence_blank:
                    current = (current[0], end)
                else:
                    runs.append(current)
                    current = None
            elif in_fence_blank and QTextCursor(block).currentTable() is None:
                # 围栏首行即空行：确认下方紧接同一围栏里的非空代码行后再起段，
                # 保证与 `_fence_blocks` 的行数对齐，不丢代码卡片与复制按钮。
                probe = block.next()
                has_code_body = False
                while probe.isValid():
                    pfmt = probe.blockFormat()
                    if not (pfmt.hasProperty(QTextFormat.Property.BlockCodeLanguage)
                            or pfmt.hasProperty(QTextFormat.Property.BlockCodeFence)):
                        break
                    if probe.text().strip():
                        has_code_body = True
                        break
                    probe = probe.next()
                if has_code_body:
                    current = (block.position(), end)
            block = block.next()
            continue
        # 标题、列表项和表格单元格都不是围栏里的代码行，哪怕整行只有一个 code span：
        # `#### \`disconnect(name)\``、`- \`backend/run.py\`` 与 `| \`pytest\` |` 不得被算进代码块。
        layout = block.blockFormat()
        code_line = not layout.headingLevel() and block.textList() is None
        # A native fenced block carries its own marker. Syntax colouring
        # can split a single line into dozens of otherwise identical runs.
        if code_line and not layout.hasProperty(QTextFormat.Property.BlockCodeLanguage):
            iterator = block.begin()
            while not iterator.atEnd():
                fragment = iterator.fragment()
                if (fragment.isValid() and fragment.text().strip()
                        and not fragment.charFormat().fontFixedPitch()):
                    code_line = False
                    break
                iterator += 1
        if code_line and (
            layout.boolProperty(TABLE_CELL_BLOCK)
            or QTextCursor(block).currentTable() is not None
        ):
            code_line = False
        if code_line:
            if current and current[1] == block.position():
                current = (current[0], end)
            else:
                if current:
                    runs.append(current)
                current = (block.position(), end)
        elif current:
            runs.append(current)
            current = None
        block = block.next()
    pending = None
    if current:
        runs.append(current)
        # 下次从最后一块重新判定；用该块起点接上当前 run 的右边界。
        pending = (current[0], last_pos)
    # 记录块级续扫点：下次只重扫最后一块，而不是整个未闭合 run。
    if len(scans) > 4:
        scans.clear()
    scans[key] = (document, total, last_pos, runs, pending)
    if len(caches) > 4:
        caches.clear()
    caches[key] = (document, revision, runs)
    return runs


def scan_fence_state(message_row):
    """增量扫描 `_md_text` 的围栏代码块，返回 `(closed_blocks, open_block)`。

        流式期间每帧都会连续问 `include_open=True` 和 `include_open=False`（见
        `_framed_code_blocks`），早前单槽缓存互相踢出导致每帧重扫全文两遍。
        同时 `_md_text` 在流式期只向尾部追加：把最后一个换行符之前的完整行状态
        记下来，下次只扫新增的完整行，把 O(n²) 的全文 `splitlines + fullmatch`
        降成 O(增量)。
        """
    sealed_sources = message_row._sealed_md_sources
    sealed_key = tuple(len(source) for source in sealed_sources)
    sealed_cache = getattr(message_row, "_sealed_fence_cache", None)
    if sealed_cache is None or sealed_cache[0] != sealed_key:
        sealed_blocks = []
        for source in sealed_sources:
            sealed_blocks.extend(fence_blocks(source, include_open=False))
        sealed_cache = message_row._sealed_fence_cache = (sealed_key, sealed_blocks)
    sealed_blocks = sealed_cache[1]

    text = message_row._md_text
    if not text:
        return sealed_blocks, None
    memo = getattr(message_row, "_live_fence_memo", None)
    if memo is not None and memo[0] == text:
        return sealed_blocks + memo[1], memo[2]

    scan = getattr(message_row, "_live_fence_scan", None)
    if scan is not None and text.startswith(scan[0]):
        prev_cut = len(scan[0])
        closed = list(scan[1])
        body = None if scan[2] is None else list(scan[2])
        marker, language, indent = scan[3], scan[4], scan[5]
    else:
        prev_cut = 0
        closed, body, marker, language, indent = [], None, None, '', 0

    last_nl = text.rfind("\n")
    new_cut = last_nl + 1 if last_nl >= 0 else 0
    if new_cut > prev_cut:
        for line in text[prev_cut:new_cut].splitlines():
            if body is None:
                opened = _match_fence_opener_indent(line)
                if opened is not None:
                    marker, language, indent = opened
                    body = []
            elif _fence_closer(marker[0], len(marker)).fullmatch(line):
                closed.append((language, body))
                body, marker, language, indent = None, None, '', 0
            else:
                body.append(_strip_fence_indent(line, indent))
        message_row._live_fence_scan = (
            text[:new_cut],
            tuple(closed),
            None if body is None else tuple(body),
            marker,
            language,
            indent,
        )

    # 未以换行结束的最后一行单独试探，不污染已冻结的 `new_cut` 状态。
    tail_closed = closed
    open_block = None
    if new_cut < len(text):
        tail_line = text[new_cut:]
        if body is None:
            opened = _match_fence_opener_indent(tail_line)
            if opened is not None:
                open_block = (opened[1], [])
        elif _fence_closer(marker[0], len(marker)).fullmatch(tail_line):
            tail_closed = [*closed, (language, body)]
        else:
            open_block = (language, [*body, _strip_fence_indent(tail_line, indent)])
    elif body is not None:
        open_block = (language, body)

    message_row._live_fence_memo = (text, tail_closed, open_block)
    return sealed_blocks + tail_closed, open_block


def row_fence_blocks(message_row, *, include_open=False):
    """从 markdown 源里取出 ``` 围栏的 (语言, 内容行)，按出现顺序返回。"""
    closed, open_block = message_row._scan_fence_state()
    if include_open and open_block is not None:
        return [*closed, open_block]
    return closed


def fence_contents(message_row, *, include_open=False):
    """从 markdown 源里取出 ``` 围栏的内容行，按出现顺序返回。

        只有闭合的围栏才算：尾部未闭合的（流式进行中）不返回。
        """
    return [lines for _language, lines in message_row._fence_blocks(include_open=include_open)]


def framed_code_blocks(message_row, ranges=None):
    """围栏块 → (起点, 终点, 语言)，只给多行围栏配卡片。

        单行围栏（`manager.tools_of("server_name")` 这种一句示例）如果也配
        整块卡片和复制图标，一篇讲解下来就是十几个空荡荡的框。它按行内
        代码渲染成一枚芯片即可，复制整条消息本来就够用。
        """
    document = message_row.body.document()
    if ranges is None:
        ranges = message_row._code_block_ranges()
    cache_key = (document, document.revision(), len(message_row._md_text),
                 tuple(len(source) for source in message_row._sealed_md_sources),
                 tuple(ranges))
    cached = getattr(message_row, "_framed_blocks_cache", None)
    if cached is not None and cached[0] == cache_key:
        return cached[1]
    blocks = message_row._fence_blocks(include_open=True)
    closed_count = len(message_row._fence_blocks(include_open=False))
    sealed_lens = tuple(len(source) for source in message_row._sealed_md_sources)
    ranges_tuple = tuple(ranges)
    prefix = getattr(message_row, "_framed_prefix_cache", None)
    framed = []
    used = [False] * len(blocks)
    cursor = 0
    start_index = 0
    if (prefix is not None and prefix[0] is document and prefix[1] == sealed_lens
            and len(ranges_tuple) >= len(prefix[2])
            and ranges_tuple[:len(prefix[2])] == prefix[2]
            and prefix[5] <= closed_count):
        framed = list(prefix[3])
        for idx in prefix[4]:
            if idx < len(used):
                used[idx] = True
        cursor = prefix[5]
        start_index = len(prefix[2])
    stream = getattr(message_row, "_markdown_stream", None)
    frozen_end = stream.end if stream is not None else 0
    frozen_len = start_index
    frozen_cursor = cursor
    frozen_used = set(prefix[4]) if start_index else set()
    for index in range(start_index, len(ranges_tuple)):
        begin, finish = ranges_tuple[index]
        lines = []
        block = document.findBlock(begin)
        while block.isValid() and block.position() < finish:
            lines.append(block.text().rstrip())
            block = block.next()
        match = message_row._match_fence(blocks, used, lines, cursor)
        if match is None and cursor:
            # 代码范围也可能不是围栏（整段行内代码），顺序不同步时退回全查。
            match = message_row._match_fence(blocks, used, lines, 0)
        if match is None:
            continue
        used[match] = True
        cursor = max(cursor, match + 1)
        framed.append((begin, finish, blocks[match][0] or 'text'))
        if stream is not None and finish <= frozen_end and match < closed_count:
            frozen_len = index + 1
            frozen_cursor = cursor
            frozen_used.add(match)
    if stream is not None and frozen_len:
        message_row._framed_prefix_cache = (
            document, sealed_lens, ranges_tuple[:frozen_len],
            tuple(framed[:len(frozen_used)]) if len(framed) == len(frozen_used) else tuple(
                item for item in framed if item[1] <= frozen_end
            ),
            frozenset(frozen_used), frozen_cursor,
        )
    message_row._framed_blocks_cache = (cache_key, framed)
    return framed


def match_fence(blocks, used, lines, start):
    """Return the first unused multi-line fence matching ``lines``, or None."""
    for index in range(start, len(blocks)):
        if used[index]:
            continue
        language, content = blocks[index]
        if len([line for line in content if line.strip()]) <= 1:
            continue
        # 行数不等必然不匹配，先挡掉再建比较列表；Qt Markdown 导入器会丢掉
        # 围栏开头的纯空行，首行空时同时允许按去前导空行对齐。
        if len(content) == len(lines) and [line.rstrip() for line in content] == lines:
            return index
        first_non_empty = 0
        while first_non_empty < len(content) and not content[first_non_empty].strip():
            first_non_empty += 1
        if first_non_empty:
            trimmed = content[first_non_empty:]
            if len(trimmed) == len(lines) and [line.rstrip() for line in trimmed] == lines:
                return index
    return None


def framed_ranges(message_row, ranges=None):
    """Only genuine multi-line fences get a card, from their first line onward.

        Inline code occupying a whole paragraph remains an inline annotation.
        Keeping short and pending fences framed prevents height jumps at EOF.
        """
    return [(begin, finish) for begin, finish, _language in message_row._framed_code_blocks(ranges)]


def pad_stream_card(message_row, begin, cursor):
    # The newly inserted paragraphs share the unpadded body format.
    # Only the two outside edges need special margins.
    head = QTextCursor(message_row.body.document().findBlock(begin))
    top = QTextBlockFormat()
    top.setRightMargin(48)
    top.setTopMargin(CODE_VERTICAL_PADDING)
    head.mergeBlockFormat(top)
    bottom = QTextBlockFormat()
    bottom.setBottomMargin(CODE_VERTICAL_PADDING)
    cursor.mergeBlockFormat(bottom)


def wrap_code_blocks(message_row, ranges):
    """代码块留出卡片内边距；圆角底色由 ChatTextBrowser.paintEvent 绘制。

        markdown 导入的代码块带 nonBreakableLines（<pre> 语义），长行不会折、
        直接被右边界裁掉——这里显式关掉，让它按正文宽度折行。

        流式期间每帧都带着全部围栏块走到这里。早年逐行 merge 让文档每行重排
        一次（图书馆会话 652 行 ≈ 344ms），改成整段 merge 后仍有残留：每帧对
        从未变化的块重复 merge，文档每帧都标脏重排，逐帧耗时随正文长度线性
        上涨（基准实测 45KB 回答 1.7ms → 23ms）。现在逐块比对期望格式，只回写
        真正变化的块——冻结区一旦排好就不再动，尾部增长只碰它自己。

        已排好的块连比对也不必重做：块边距只由本函数写入，而流式重写只会丢掉
        文档末尾那一段，围栏块首段与末段的边距足够区分“已处理”与“刚重建”。
        于是每帧只探测两个段落，而不是逐块遍历（140 块的回答实测逐帧全量比对
        仍要 1.7ms）。
        """
    document = message_row.body.document()
    for begin, finish in ranges:
        if message_row._range_has_card_padding(document, begin, finish):
            continue
        # Merge the common margins in one edit, without rewriting the
        # language, alignment, list or quote properties of each block.
        first = document.findBlock(begin)
        last = document.findBlock(finish - 1)
        if first.isValid() and last.isValid() and last.blockNumber() - first.blockNumber() >= 64:
            span = QTextCursor(first)
            span.setPosition(last.position(), QTextCursor.MoveMode.KeepAnchor)
            common = QTextBlockFormat()
            common.setLeftMargin(14)
            common.setRightMargin(14)
            common.setTextIndent(0)
            common.setTopMargin(0)
            common.setBottomMargin(0)
            common.setNonBreakableLines(False)
            span.mergeBlockFormat(common)
            message_row._pad_stream_card(begin, QTextCursor(last))
            code_fmt = None
            probe = first
            while probe.isValid() and probe.position() < finish:
                if probe.length() == 1 and not probe.charFormat().fontFixedPitch():
                    if code_fmt is None:
                        code_fmt = message_row._plain_stream_format(code=True)
                    QTextCursor(probe).mergeBlockCharFormat(code_fmt)
                probe = probe.next()
            continue
        blocks = []
        probe = document.findBlock(begin)
        while probe.isValid() and probe.position() < finish:
            blocks.append(probe)
            probe = probe.next()
        if not blocks:
            continue
        last = len(blocks) - 1
        for index, block in enumerate(blocks):
            # Qt imports empty fenced lines without a font run. Give the
            # empty paragraph the same metrics it had while streaming.
            if not block.text() and not block.charFormat().fontFixedPitch():
                QTextCursor(block).mergeBlockCharFormat(message_row._plain_stream_format(code=True))
            layout = block.blockFormat()
            layout.setLeftMargin(14)
            layout.setTextIndent(0)
            # Reserve the copy action beside the first paragraph instead
            # of adding an otherwise empty toolbar above the content.
            layout.setRightMargin(48 if index == 0 else 14)
            layout.setTopMargin(CODE_VERTICAL_PADDING if index == 0 else 0)
            layout.setBottomMargin(CODE_VERTICAL_PADDING if index == last else 0)
            layout.setNonBreakableLines(False)
            current = block.blockFormat()
            if (round(current.leftMargin()) != round(layout.leftMargin())
                    or round(current.textIndent()) != 0
                    or round(current.rightMargin()) != round(layout.rightMargin())
                    or round(current.topMargin()) != round(layout.topMargin())
                    or round(current.bottomMargin()) != round(layout.bottomMargin())
                    or bool(current.nonBreakableLines())):
                QTextCursor(block).mergeBlockFormat(layout)


def range_has_card_padding(document, begin, finish) -> bool:
    """这个围栏块是否已排好卡片内边距。

        只探测首段与末段：重写总是从某个位置一直重到文档末尾，围栏块要么整体
        重建、要么只剩尾部几段被重建，两种都会让末段回到 markdown 的默认边距。
        “待输入”的围栏直接插入时也只带 14/14 边距，首段的 48 能把它区分出来。
        """
    first = document.findBlock(begin)
    if not first.isValid():
        return False
    head = first.blockFormat()
    if (round(head.leftMargin()) != 14 or round(head.textIndent()) != 0
            or round(head.rightMargin()) != 48
            or round(head.topMargin()) != CODE_VERTICAL_PADDING
            or head.nonBreakableLines()):
        return False
    if finish <= begin:
        return round(head.bottomMargin()) == CODE_VERTICAL_PADDING
    tail = document.findBlock(finish - 1)
    if not tail.isValid():
        return False
    if first.position() == tail.position():
        return round(head.bottomMargin()) == CODE_VERTICAL_PADDING
    if round(head.bottomMargin()) != 0:
        return False
    # Closed blocks can end with a blank line inside the fence. Once
    # _wrap_code_blocks marks empty blocks fixed-pitch and sets margins,
    # keep skipping the whole block on subsequent streaming frames.
    if not tail.text() and not tail.charFormat().fontFixedPitch():
        return False
    end = tail.blockFormat()
    return (round(end.leftMargin()) == 14 and round(end.rightMargin()) == 14
            and round(end.topMargin()) == 0
            and round(end.bottomMargin()) == CODE_VERTICAL_PADDING
            and round(end.textIndent()) == 0
            and not end.nonBreakableLines())


def code_lines(document, begin, finish, literal):
    if literal is not None:
        for line in literal.split('\n'):
            yield begin, line
            begin += len(line) + 1
        return
    block = document.findBlock(begin)
    while block.isValid() and block.position() < finish:
        yield block.position(), block.text()
        block = block.next()


def highlight_code_blocks(message_row, ranges, *, document=None, literal=None):
    """轻量语法高亮：关键字/类型/方法/数字/字符串/键/注释，按块逐行上色。"""
    if not ranges:
        return
    if document is None:
        document = message_row.body.document()
    # 每次绘制都重新取色：主题可能在两次渲染之间被切换过。
    # Fresh literal text uses one known font. Keep the same grayscale
    # ink brush for gaps and preserve mixed rich-text styles elsewhere.
    base = message_row._plain_stream_format(code=True) if literal is not None else QTextCharFormat()
    formats = {}
    for kind in ("comment", "key", "string", "number", "keyword", "method", "type"):
        fmt = QTextCharFormat(base)
        fmt.setForeground(text_brush(theme.token_color("code_" + kind)))
        formats[kind] = fmt
    cursor = QTextCursor(document)
    keep = QTextCursor.MoveMode.KeepAnchor
    apply_format = cursor.setCharFormat if literal is not None else cursor.mergeCharFormat
    set_position = cursor.setPosition
    finditer = CODE_TOKEN_RE.finditer
    key_match = _KEY_SUFFIX.match
    call_match = _CALL_SUFFIX.match
    keywords = CODE_KEYWORDS
    digit_shape = _DIGIT_SHAPE
    fmt_comment = formats["comment"]
    fmt_key = formats["key"]
    fmt_string = formats["string"]
    fmt_number = formats["number"]
    fmt_keyword = formats["keyword"]
    fmt_method = formats["method"]
    fmt_type = formats["type"]
    if literal is None:
        ink = QTextCharFormat()
        ink.setForeground(text_brush(theme.token_color("code_ink")))
    for begin, finish in ranges:
        if literal is None:
            set_position(begin)
            set_position(finish-1, keep)
            cursor.mergeCharFormat(ink)
        previous_shape = None
        previous_length = 0
        spans = []
        for offset, text in message_row._code_lines(document, begin, finish, literal):
            # Generated rows often differ only in numeric values. ASCII
            # digit substitutions preserve token boundaries, suffixes and
            # keyword membership. Keep offsets for just the preceding line
            # in this block, never document text or styles across frames.
            shape = None
            text_len = len(text)
            repeated_width = text_len == previous_length
            previous_length = text_len
            if repeated_width and 0 < text_len <= 512 and text.isascii():
                shape = text.encode('ascii').translate(digit_shape)
                if shape == previous_shape:
                    for start, end, style in spans:
                        set_position(offset + start)
                        set_position(offset + end, keep)
                        apply_format(style)
                    continue
            previous_shape = shape
            spans.clear()
            for match in finditer(text):
                kind = match.lastgroup
                style = None
                if kind == "comment":
                    style = fmt_comment
                elif kind == "string":
                    # A quoted token followed by ':' is a JSON / dict key;
                    # keep values green and keys rose, as in the reference.
                    # Check just the suffix delimiter. Copying the entire
                    # remainder for every token is quadratic on long lines.
                    m_end = match.end()
                    if m_end < text_len:
                        nxt = text[m_end]
                        is_key = nxt == ':' or (nxt.isspace() and key_match(text, m_end))
                    else:
                        is_key = False
                    style = fmt_key if is_key else fmt_string
                elif kind == "number":
                    style = fmt_number
                else:
                    word = match.group("word")
                    if word in keywords:
                        style = fmt_keyword
                    else:
                        m_end = match.end()
                        if m_end < text_len:
                            nxt = text[m_end]
                            is_call = nxt == '(' or (nxt.isspace() and call_match(text, m_end))
                        else:
                            is_call = False
                        if is_call:
                            style = fmt_method
                        elif word[0].isupper():
                            style = fmt_type
                if style is None:
                    continue
                start, end = match.span()
                if shape is not None:
                    spans.append((start, end, style))
                set_position(offset + start)
                set_position(offset + end, keep)
                apply_format(style)
