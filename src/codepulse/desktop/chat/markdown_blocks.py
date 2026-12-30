"""Paragraph boundaries, heading priority and Markdown block formatting."""
from __future__ import annotations

import re

from PySide6.QtCore import Qt
from PySide6.QtGui import QTextBlockFormat, QTextCharFormat, QTextCursor, QTextDocument, QTextFormat

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.chat.desktop_stream import PROSE_BOUNDARY, PROSE_MIN_WIDTH, set_prepared_markdown
from codepulse.desktop.workspace.desktop_tables import (
    is_quantity, strip_leading_empty_header_blocks, style_tables,
)
from codepulse.desktop.theme.desktop_typography import text_brush, text_font


# Fallback status offset while a fence has not yet grown into a card.
CODE_HEADER_HEIGHT = 22
CODE_VERTICAL_PADDING = 12
# 行首就是行内代码芯片时，首行右移出左内边距，使胶囊左边框与上下段落齐平且不被裁切。
INLINE_PILL_EDGE_INSET = 6
PRIORITY_TIER_PROP = QTextFormat.Property.UserProperty + 106
MAJOR_DIVIDER_PROP = QTextFormat.Property.UserProperty + 107
_PROSE_CONTINUATION = QTextFormat.Property.UserProperty + 108
_PROSE_SPLIT = QTextFormat.Property.UserProperty + 109

_PRIORITY_HIGH_RE = re.compile(
    r'^(?:(?:高|紧急|严重)(?:优先级|风险)|Critical(?:\s*/\s*高优先级)?|High\s+Priority|P0(?:\b|[：:\s（(]))',
    re.I,
)
_PRIORITY_MEDIUM_RE = re.compile(
    r'^(?:(?:中|一般|重要)(?:优先级|风险)|Warning(?:\s*/\s*中优先级)?|Medium\s+Priority|P1(?:\b|[：:\s（(]))',
    re.I,
)
_PRIORITY_LOW_RE = re.compile(
    r'^(?:(?:低|轻微|次要)(?:优先级|风险)|Info(?:\s*/\s*低优先级)?|Low\s+Priority|P2(?:\b|[：:\s（(]))',
    re.I,
)


def priority_tier(text: str) -> str | None:
    """识别成熟报告中的严重度/优先级小节标题，返回 'high' / 'medium' / 'low'。"""
    cleaned = text.strip().rstrip('：:').strip()
    if not cleaned or len(cleaned) > 24 or cleaned[-1] in '。！？.!?；;':
        return None
    for tier, pattern in (('high', _PRIORITY_HIGH_RE), ('medium', _PRIORITY_MEDIUM_RE), ('low', _PRIORITY_LOW_RE)):
        if pattern.match(cleaned):
            return tier
    return None

# 代码块语法高亮底色（对应 VS Code Light 风格，参考用户提供的截图）。
# 这里是"浅色档的字面量"，实际取色必须在绘制时过一遍 theme.color()——
# 写成模块级常量会在导入期冻死，主题切换时不会跟着变。


def _isolated_emphasis(text, paragraph, *, between_code=False):
    """A lone CJK connector between code spans should not become a bold island."""
    if not between_code:
        return False
    text = text.strip()
    return bool(text != paragraph.strip() and re.fullmatch(r'[\u3400-\u9fff]', text))


def _is_between_code_fragments(items, index):
    """Return True when the nearest non-whitespace fragments on both sides are code."""
    left_code = False
    for i in range(index - 1, -1, -1):
        txt, is_code = items[i]
        if txt.strip():
            left_code = is_code
            break
    if not left_code:
        return False
    for i in range(index + 1, len(items)):
        txt, is_code = items[i]
        if txt.strip():
            return is_code
    return False


# 模型写"小节标题"最常用的不是 `###`，而是**整行加粗**：`**他的身份和内容方向**`。
# 短小节名按三级标题排，使其具备清晰的段落领起；但带阿拉伯序号的条目
# （`**1. 修复…**`、`**2) …**`）属于列表项而非章节标题，保持正文字号+加粗，
# 避免把一串编号条目全都放大成巨型标题。
BOLD_HEADING_MAX_CHARS = 30
# 以这些收尾的是句子/标签，不是标题。
BOLD_HEADING_TAIL = '。！？.!?；;，,、：:'
_NUMBERED_ITEM_PREFIX = re.compile(r'^(?:\d+(?:\.(?!\d)|[)、．])|[（(]\d+[)）])')
_CSS_QUANTITY_RE = re.compile(
    r'[+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*(?:px|dp|sp|pt|rem|em|vw|vh|vmin|vmax|ch|ex|rpx|x|倍)\b',
    re.I,
)


def _split_long_prose(block):
    """Lay out complete thoughts without changing source, copy or structured blocks."""
    layout = block.blockFormat()
    if (block.length() <= PROSE_MIN_WIDTH or layout.boolProperty(_PROSE_SPLIT)
            or layout.headingLevel() or layout.indent() or block.textList()
            or layout.intProperty(QTextFormat.Property.BlockQuoteLevel)
            or layout.hasProperty(QTextFormat.Property.BlockCodeFence)
            or layout.hasProperty(QTextFormat.Property.BlockCodeLanguage)):
        return
    text = block.text()
    if ('\u2028' in text or not PROSE_BOUNDARY.search(text) or QTextCursor(block).currentTable() is not None
            or text.startswith(('{', '[', '    ', '\t'))):
        return

    # Work in approximate full-width characters, independent of viewport.
    # Collect UTF-16 positions once, before inserting any visual breaks.
    width = 0.
    pos = block.position()
    depth = 0
    quoted = False
    cursor = QTextCursor(block)
    candidates = []
    for i, ch in enumerate(text):
        width += .5 if ch.isascii() else 1
        pos += 1 + (ord(ch) > 0xffff)
        if ch == '"':
            quoted = not quoted
        elif not quoted and ch in '“‘（「『《【(':
            depth += 1
        elif not quoted and ch in '”’）」』》】)':
            depth = max(0, depth - 1)
        elif not depth and not quoted and ch in '。！？；' and width >= 32:
            if text[i + 1:i + 2] in ('！', '？', '。'):
                continue
            cursor.setPosition(pos)
            style = cursor.charFormat()
            if style.isAnchor() or style.fontFixedPitch() or style.fontWeight() >= 600:
                continue
            transition = text.startswith(('但', '而', '如果', '例如', '比如', '放在', '这意味', '因此',
                                          '另外', '同时', '相反', '换句话说', '所以', '不过'), i + 1)
            penalty = (45 if ch == '；' else 0) - (18 if transition else 0)
            candidates.append((width, pos, penalty))

    start = 0.
    breaks = []
    index = 0
    while width - start >= PROSE_MIN_WIDTH:
        target = min(78, (width - start) / 2)
        choices = []
        while index < len(candidates):
            end, offset, penalty = candidates[index]
            if width - end < 36 or (end - start > 108 and choices):
                break
            if end - start >= 32:
                choices.append((abs(end - start - target) + penalty, end, offset, index))
            index += 1
        if not choices:
            break
        _, start, offset, chosen = min(choices)
        breaks.append(offset)
        index = chosen + 1
    layout.setProperty(_PROSE_SPLIT, True)
    layout.setProperty(_PROSE_CONTINUATION, 'join')
    for offset in reversed(breaks):
        cursor.setPosition(offset)
        cursor.insertBlock(layout)


def _prose_breaks(document, start, end):
    """Yield only generated separators within the half-open UTF-16 range."""
    block = document.findBlock(start).next()
    while block.isValid() and block.position() <= end:
        kind = block.blockFormat().property(_PROSE_CONTINUATION)
        if kind:
            separator = {'join': '', 'space': ' ', 'wide': '\u3000'}[kind]
            yield block.position() - 1 - start, separator
        block = block.next()


def original_prose_text(browser):
    """Remove visual breaks from whole-message copy and cached text."""
    document = browser.document()
    text = browser.toPlainText()
    breaks = list(_prose_breaks(document, 0, document.characterCount() - 1))
    if not breaks:
        return text
    raw = text.encode('utf-16-le')
    chunks = []
    offset = 0
    for index, separator in breaks:
        pos = index * 2
        if raw[pos:pos + 2] == b'\n\x00':
            chunks.append(raw[offset:pos])
            chunks.append(separator.encode('utf-16-le'))
            offset = pos + 2
    chunks.append(raw[offset:])
    return b''.join(chunks).decode('utf-16-le')


def restore_prose_selection(cursor, mime):
    """Join a private rich fragment, preserving the live selection and real paragraphs."""
    if next(_prose_breaks(cursor.document(), cursor.selectionStart(), cursor.selectionEnd()), None) is None:
        return
    # Materialize Qt's lazy payload before replacing its text and HTML.
    mime.text()
    rich = QTextDocument()
    target = QTextCursor(rich)
    target.insertFragment(cursor.selection())
    # Use the fragment's own positions: lists and tables can add frame markers.
    for index, separator in reversed(list(_prose_breaks(rich, 0, rich.characterCount() - 1))):
        target.setPosition(index)
        target.deleteChar()
        if separator:
            target.insertText(separator)
    mime.setText(rich.toPlainText())
    mime.setHtml(rich.toHtml())


def _separate_bold_lead(block):
    """Use a short, complete bold lead as a visual subheading in long prose.

    Run only on the temporary, parsed answer. Replace one separating space
    with a paragraph break. Qt positions are UTF-16, including for emoji.
    """
    if block.length() < 100 or block.begin().atEnd():
        return
    first = block.begin().fragment()
    if not first.isValid() or not 4 <= first.length() <= 110:
        return
    style = first.charFormat()
    if (style.fontWeight() < 600 or style.isAnchor() or style.fontFixedPitch()
            or not first.text().endswith(('。', '？', '！', '：', '?', '!', ':'))):
        return
    layout = block.blockFormat()
    if (layout.headingLevel() or block.textList() is not None or layout.indent()
            or layout.intProperty(QTextFormat.Property.BlockQuoteLevel)
            or layout.hasProperty(QTextFormat.Property.BlockCodeFence)
            or layout.hasProperty(QTextFormat.Property.BlockCodeLanguage)):
        return
    cursor = QTextCursor(block)
    if cursor.currentTable() is not None:
        return
    tail = block.text()[len(first.text()):]
    ends_cjk_punct = first.text().endswith(('。', '？', '！', '：'))
    ends_colon = first.text().endswith(('：', ':'))
    short = first.length() <= BOLD_HEADING_MAX_CHARS
    if not short and (block.length() < 130 or len(tail) < 45):
        return
    if short and len(tail) < 90:
        return
    if not tail or '\u2028' in tail:
        return
    has_sep_space = tail[0] in (' ', '\u3000')
    if has_sep_space:
        if len(tail) < 2 or tail[1].isspace():
            return
    elif not ends_cjk_punct or tail[0].isspace():
        return
    cursor.setPosition(first.position() + first.length())
    if has_sep_space:
        cursor.deleteChar()
    separator = ('space' if tail[0] == ' ' else 'wide') if has_sep_space else 'join'
    layout.setProperty(_PROSE_CONTINUATION, separator)
    cursor.insertBlock(layout)
    if short and not ends_colon:
        heading = block.blockFormat()
        heading.setHeadingLevel(3)
        QTextCursor(block).setBlockFormat(heading)


def _standalone_bold(block):
    """整段只有一个加粗 run（`**标题**`）且非编号条目 → 当成小节标题。"""
    text = block.text().strip()
    if not 2 <= len(text) <= BOLD_HEADING_MAX_CHARS:
        return False
    if text[-1] in BOLD_HEADING_TAIL:
        return False
    if _NUMBERED_ITEM_PREFIX.match(text):
        return False
    # Keep bold measurements at body size, including labels such as 约 44.7 FPS or 32px.
    result = re.search(r'[¥￥$€£+−-]?\d[\d.,\u202f]*\s*[^\s\d]*$', text)
    if result and (
        is_quantity(result.group()) or _CSS_QUANTITY_RE.fullmatch(result.group().strip())
    ) and (not result.start() or not text[-1].isdigit()):
        return False
    visible = 0
    bold = 0
    iterator = block.begin()
    while not iterator.atEnd():
        fragment = iterator.fragment()
        if fragment.isValid() and fragment.text().strip():
            fmt = fragment.charFormat()
            # Qt/MD4C 与 _normalize_text_fonts 不会给行内代码芯片写粗体字重；
            # 只要同段其余非代码文字全部加粗，含芯片的小节标题同样成立。
            if fmt.fontFixedPitch():
                iterator += 1
                continue
            length = len(fragment.text())
            visible += length
            if fmt.fontWeight() >= 600:
                bold += length
        iterator += 1
    return bool(visible) and bold >= visible


def markdown_fragment(message_row, text, *, highlight=True, with_formats=False, at_start=True):
    scratch = QTextDocument()
    scratch.setUndoRedoEnabled(False)
    scratch.setLayoutEnabled(False)
    scratch.setDocumentMargin(0)
    scratch.setDefaultFont(message_row._body_font())
    scratch.setIndentWidth(max(24, round(message_row.font_size * 1.8)))
    set_prepared_markdown(scratch, text)
    strip_leading_empty_header_blocks(scratch)
    # When a streamed fragment starts with a rule, Qt inserts a dummy
    # paragraph before it. Keep the rule and its format, not the extra gap.
    first = scratch.firstBlock()
    if not first.text() and first.next().isValid():
        following = first.next().blockFormat()
        if following.hasProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth):
            trim = QTextCursor(first)
            trim.deleteChar()
            trim.setBlockFormat(following)
    # Raw HTML is disabled; additionally strip all link schemes outside http(s)
    # (and strip Markdown image elements to prevent automatic SMB/local fetches).
    from codepulse.public_http import is_safe_markdown_href

    block = scratch.firstBlock()
    unsafe = []
    unsafe_images = []
    while block.isValid():
        if message_row.role == 'assistant' and block.length() >= 100:
            _separate_bold_lead(block)
            _split_long_prose(block)
        it = block.begin()
        while not it.atEnd():
            fragment = it.fragment()
            if fragment.isValid():
                fmt = fragment.charFormat()
                href = fmt.anchorHref()
                if href and not is_safe_markdown_href(href):
                    unsafe.append((fragment.position(), fragment.length()))
                if fmt.isImageFormat():
                    raw_alt = fmt.stringProperty(QTextFormat.Property.ImageAltText)
                    alt = ''.join(ch if ch.isprintable() else ' ' for ch in str(raw_alt or '')).strip()
                    alt = ' '.join(alt.split())[:80]
                    label = f'[图片：{alt}（正文不支持内联显示，请在产物面板查看）]' if alt else '[图片（正文不支持内联显示，请在产物面板查看）]'
                    unsafe_images.append((fragment.position(), fragment.length(), label))
            it += 1
        block = block.next()
    cursor = QTextCursor(scratch)
    for position, length in unsafe:
        cursor.setPosition(position)
        cursor.setPosition(position+length, QTextCursor.MoveMode.KeepAnchor)
        fmt = QTextCharFormat()
        fmt.setAnchor(False)
        fmt.setAnchorHref('')
        cursor.mergeCharFormat(fmt)
    for position, length, label in reversed(unsafe_images):
        cursor.setPosition(position)
        cursor.setPosition(position + length, QTextCursor.MoveMode.KeepAnchor)
        cursor.insertText(label, QTextCharFormat())
    # Everything per-run happens on this throwaway document: ink colour,
    # explicit font families and syntax colours. Merging formats run by run
    # into the *live* document makes Qt re-shape the text on each merge, and
    # every later merge pays for the dirty layout too (measured: the library
    # session spent ~0.9 s of a 1.3 s page build styling one code block —
    # 905 colour merges at 0.6 ms each; the same merges cost ~4 ms here,
    # because this document is never laid out).
    end = max(0, scratch.characterCount()-1)
    cursor.setPosition(0)
    cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
    ink = QTextCharFormat()
    ink.setForeground(text_brush(theme.color(typography.INK)))
    cursor.mergeCharFormat(ink)
    message_row._normalize_text_fonts(0, end, document=scratch, imported=True)
    code_ranges = message_row._code_block_ranges(document=scratch)
    message_row._format_markdown_blocks(scratch, 0, end, at_start=at_start, code_ranges=code_ranges)
    if highlight and code_ranges:
        message_row._highlight_code_blocks(code_ranges, document=scratch)
    if '`' in text:
        important_code = message_row._important_code_occurrences(text)
        message_row._style_inline_code(scratch, important=important_code, code_ranges=code_ranges)
    # 链接最后收口：行内代码芯片会重写前景色，先上链接色就会被压回代码色。
    message_row._annotate_links(scratch, code_ranges=code_ranges)
    message_row._apply_inline_code_margins(scratch, 0, end, code_ranges=code_ranges)
    source = QTextCursor(scratch)
    source.select(QTextCursor.SelectionType.Document)
    if with_formats:
        first = scratch.firstBlock()
        return source.selection(), first.blockFormat(), first.charFormat()
    return source.selection()


def style_markdown(message_row, start, end):
    """Use the selected text face without losing Markdown emphasis or code."""
    if end <= start:
        return
    doc = message_row.body.document()
    expected_indent = typography.list_indent_width(message_row.font_size)
    if doc.indentWidth() != expected_indent:
        doc.setIndentWidth(expected_indent)
    # Text colour, families and syntax colours already arrived with the
    # fragment, including semantic paragraph/list/heading spacing. Applying
    # one fixed line height here used to squash the larger headings.
    ranges = message_row._code_block_ranges()
    framed = message_row._framed_ranges(ranges)
    # Even short fences imported as <pre> must wrap instead of clipping.
    # 是否已关由首块代表：markdown 导入时整段一起带 <pre>，这里的合并也是
    # 整段一次（或上次 _wrap_code_blocks 整段处理过），不会出现段内不一致。
    for begin, finish in ranges:
        if finish <= start:
            continue
        cursor = QTextCursor(message_row.body.document())
        cursor.setPosition(begin)
        if cursor.block().isValid() and cursor.block().blockFormat().nonBreakableLines():
            cursor.setPosition(finish-1, QTextCursor.MoveMode.KeepAnchor)
            wrapping = QTextBlockFormat()
            wrapping.setNonBreakableLines(False)
            cursor.mergeBlockFormat(wrapping)
    # 缩进/防裁折行只给真围栏块；行内代码独占行不上框也不动布局。
    message_row._wrap_code_blocks([pair for pair in framed if pair[1] > start] if start > 0 else framed)
    if not getattr(message_row, "_in_md_append", False):
        message_row._refresh_code_overlays()


def format_markdown_blocks(message_row, document, start, end, *, at_start=True, code_ranges=None):
    """A shared reading rhythm for paragraphs, headings and native lists.

        Run on the scratch document during streaming, before it is laid out;
        changing font preferences also reapplies these styles to existing text.

        ``at_start`` 表示这一段的起点就是文档开头（整篇渲染/整篇重排）。流式分片
        是**片段**：片段的首块即便是标题，也要照常抬头，否则冻结进正文后它比
        定稿少一档上距，定稿时整段又要往下跳一次。
        """
    document.setIndentWidth(typography.list_indent_width(message_row.font_size))
    seen_lists = set()
    seen_table = False
    number_gutters = {}
    if code_ranges is None:
        code_ranges = message_row._code_block_ranges(document=document)
    code_idx = 0
    code_len = len(code_ranges)
    block = document.findBlock(start)
    while block.isValid() and block.position() <= end:
        cursor = QTextCursor(block)
        layout = block.blockFormat()
        # A native Markdown rule occupies an empty block. Keep its identity
        # across font changes, but paint it ourselves in the theme colour.
        pos = block.position()
        while code_idx < code_len and code_ranges[code_idx][1] <= pos:
            code_idx += 1
        code_end = (
            code_ranges[code_idx][1]
            if code_idx < code_len and code_ranges[code_idx][0] <= pos
            else None
        )
        in_code = code_end is not None
        in_table = cursor.currentTable() is not None
        if in_table:
            seen_table = True
        separator = (not block.text() and not in_table
                     and block.textList() is None and not in_code)
        rule = separator and (layout.hasProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth)
                              or layout.boolProperty(MAJOR_DIVIDER_PROP))
        layout.clearProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth)
        layout.clearProperty(PRIORITY_TIER_PROP)
        layout.clearProperty(MAJOR_DIVIDER_PROP)
        if separator:
            layout.setTopMargin(0)
            layout.setBottomMargin(0)
            if rule:
                layout.setProperty(MAJOR_DIVIDER_PROP, True)
                # Margins collapse with neighboring paragraphs/headings.
                layout.setTopMargin(round(message_row.font_size * 1.35))
                layout.setBottomMargin(round(message_row.font_size * 1.35))
            layout.setLineHeight(1, QTextBlockFormat.LineHeightTypes.FixedHeight.value)
            cursor.setBlockFormat(layout)
            empty_fmt = cursor.blockCharFormat()
            if empty_fmt.property(QTextFormat.Property.FontPixelSize) != 1:
                empty_fmt.clearProperty(QTextFormat.Property.FontPointSize)
                empty_fmt.setProperty(QTextFormat.Property.FontPixelSize, 1)
                cursor.setBlockCharFormat(empty_fmt)
            block = block.next()
            continue
        level = layout.headingLevel()
        listing = block.textList()
        quote_level = layout.intProperty(QTextFormat.Property.BlockQuoteLevel)
        # `**小节标题**`（整行加粗）按三级标题排：字号本来就是正文号，只加字重
        # 在中文黑体上读不出层级。见 `_standalone_bold`。
        if (not level and listing is None and not in_code and not quote_level
                and not in_table and _standalone_bold(block)):
            level = 3
        if cursor.currentTable() is None:
            layout.setAlignment(Qt.AlignmentFlag.AlignLeft)
        layout.setTopMargin(0)
        layout.setBottomMargin(round(message_row.font_size * typography.CHAT_PARAGRAPH_GAP_RATIO))
        # A larger gap at the end of the author's paragraph distinguishes
        # a change of subject from a reading pause within the same thought.
        if (layout.boolProperty(_PROSE_SPLIT)
                and not block.next().blockFormat().boolProperty(_PROSE_SPLIT)):
            layout.setBottomMargin(round(message_row.font_size * 1.45))
        layout.setLeftMargin(0)
        layout.setRightMargin(0)
        layout.setTextIndent(0)
        line_height = typography.chat_line_height(message_row.font_size)
        if in_code:
            line_height = message_row.font_size+10
        if level:
            size = typography.chat_heading_size(message_row.font_size, level)
            gap = round(message_row.font_size * typography.chat_heading_lift_ratio(level))
            layout.setTopMargin(0 if at_start and block.position() == start else gap)
            layout.setBottomMargin(round(message_row.font_size * typography.CHAT_HEADING_DROP_RATIO))
            line_height = typography.chat_line_height(size)
            tier = priority_tier(block.text())
            if tier:
                layout.setProperty(PRIORITY_TIER_PROP, tier)
                layout.setLeftMargin(max(10, round(message_row.font_size * .68)))
            # Markdown's relative FontSizeAdjustment wins over pixel size.
            # Remove it from each run, preserving links and inline emphasis.
            runs = []
            iterator = block.begin()
            while not iterator.atEnd():
                fragment = iterator.fragment()
                if fragment.isValid():
                    runs.append((fragment.position(), fragment.length(), fragment.charFormat(), fragment.text()))
                iterator += 1
            run_flags = [(fragment_text, emphasis.fontFixedPitch()) for _, _, emphasis, fragment_text in runs]
            for idx, (position, length, emphasis, fragment_text) in enumerate(runs):
                emphasis.clearProperty(QTextFormat.Property.FontSizeAdjustment)
                emphasis.clearProperty(QTextFormat.Property.FontPointSize)
                emphasis.setProperty(QTextFormat.Property.FontPixelSize, size)
                emphasis.setBaselineOffset(0.0)
                between_code = _is_between_code_fragments(run_flags, idx)
                is_isolated = _isolated_emphasis(fragment_text, block.text(), between_code=between_code)
                emphasis.setFontStyleName('')
                emphasis.setFontWeight(400 if is_isolated else 700)
                if (not is_isolated and not quote_level and getattr(message_row, "role", None) != "user"
                        and not emphasis.isAnchor() and not emphasis.fontFixedPitch()):
                    fg = emphasis.foreground().color().name().lower()
                    if (not emphasis.hasProperty(QTextFormat.Property.ForegroundBrush)
                            or fg in {typography.LIGHT_INK, typography.DARK_INK,
                                      typography.LIGHT_STRONG_INK, typography.DARK_STRONG_INK}):
                        emphasis.setForeground(text_brush(theme.color(typography.STRONG_INK)))
                cursor.setPosition(position)
                cursor.setPosition(position+length, QTextCursor.MoveMode.KeepAnchor)
                cursor.setCharFormat(emphasis)
        quote_left = 0
        if quote_level and not in_code:
            quote_left = typography.quote_indent_width(message_row.font_size) + (quote_level - 1) * 10
            tier_left = layout.leftMargin() if layout.property(PRIORITY_TIER_PROP) else 0
            layout.setLeftMargin(quote_left + tier_left)
            layout.setRightMargin(8)
            prev_block = block.previous()
            if not prev_block.isValid() and document is not message_row.body.document():
                prev_block = message_row.body.document().lastBlock()
                while prev_block.isValid() and not prev_block.text().strip():
                    prev_block = prev_block.previous()
            prev_quote = (prev_block.isValid()
                          and prev_block.blockFormat().intProperty(QTextFormat.Property.BlockQuoteLevel))
            next_quote = (block.next().isValid()
                          and block.next().blockFormat().intProperty(QTextFormat.Property.BlockQuoteLevel))
            if not level:
                layout.setTopMargin(0 if prev_quote or (at_start and block.position() == start)
                                    else round(message_row.font_size * .25))
                layout.setBottomMargin(round(message_row.font_size * typography.CHAT_QUOTE_GAP_RATIO)
                                        if next_quote
                                        else round(message_row.font_size * typography.CHAT_PARAGRAPH_GAP_RATIO))
            quote_ink = theme.token_color('ink_soft')
            ink_color = theme.color(typography.INK)
            runs = []
            iterator = block.begin()
            while not iterator.atEnd():
                fragment = iterator.fragment()
                if fragment.isValid():
                    fmt = fragment.charFormat()
                    if (not fmt.isAnchor() and not fmt.fontFixedPitch()
                            and fmt.foreground().color() == ink_color):
                        runs.append((fragment.position(), fragment.length(), fmt))
                iterator += 1
            for position, length, fmt in runs:
                fmt.setForeground(text_brush(quote_ink))
                cursor.setPosition(position)
                cursor.setPosition(position + length, QTextCursor.MoveMode.KeepAnchor)
                cursor.setCharFormat(fmt)
        if listing is not None and not in_code:
            # 列表是长回复里主要的分条手段：遵循格式塔分组（父贴近子、同级拉开、末项退回段间距）。
            if not quote_level and not level:
                layout.setTopMargin(1)
                layout.setBottomMargin(typography.list_item_bottom_margin(message_row.font_size, block))
            marker = block.charFormat()
            identity = listing.objectIndex()
            unordered = listing.format().style() in typography.UNORDERED_LIST_STYLES
            if level:
                marker_font = (
                    text_font(size, family=message_row.font_family, scaled=False)
                    if unordered
                    else typography.ordered_marker_font(size, family=message_row.font_family, bold=True)
                )
                if unordered:
                    typography.apply_font_weight(marker_font, 700)
            elif unordered:
                marker_font = typography.unordered_marker_font(
                    message_row.font_size, family=message_row.font_family
                )
            else:
                marker_font = typography.ordered_marker_font(
                    message_row.font_size, family=message_row.font_family
                )
            marker.clearProperty(QTextFormat.Property.FontSizeAdjustment)
            marker.clearProperty(QTextFormat.Property.FontPointSize)
            marker.setFont(marker_font)
            marker.setForeground(theme.token_color('ink_soft') if quote_level else theme.color(typography.INK))
            cursor.setBlockCharFormat(marker)
            if identity not in seen_lists:
                seen_lists.add(identity)
                number_gutters[identity] = typography.format_list_container(
                    listing, marker_font, document.indentWidth(), unordered=unordered
                )
            if not unordered:
                layout.setLeftMargin(quote_left + number_gutters[identity])
        if (not layout.leftMargin() and listing is None and not quote_level
                and cursor.currentTable() is None):
            first_frag = None
            it = block.begin()
            while not it.atEnd():
                frag = it.fragment()
                if frag.isValid() and frag.text():
                    first_frag = frag
                    break
                it += 1
            if first_frag is not None and first_frag.charFormat().fontFixedPitch():
                multiline_code = any(
                    begin <= block.position() < finish
                    and document.findBlock(begin) != document.findBlock(max(begin, finish - 1))
                    for begin, finish in code_ranges
                )
                if not multiline_code:
                    layout.setTextIndent(INLINE_PILL_EDGE_INSET)
        layout.setLineHeight(line_height, QTextBlockFormat.LineHeightTypes.MinimumHeight.value)
        cursor.clearSelection()
        cursor.setPosition(block.position())
        # Consecutive paragraphs in a top-level fence have identical
        # spacing. Stop at the actual code range or any change in format.
        if (code_end is not None and not in_table and listing is None and not quote_level and not level
                and layout.hasProperty(QTextFormat.Property.BlockCodeFence)):
            original = block.blockFormat()
            probe = block.next()
            while (probe.isValid() and probe.position() < code_end and probe.position() <= end
                   and probe.blockFormat() == original):
                block = probe
                probe = block.next()
            cursor.setPosition(block.position(), QTextCursor.MoveMode.KeepAnchor)
        cursor.setBlockFormat(layout)
        block = block.next()

    if seen_table:
        wrap_w = (
            message_row.body.lineWrapColumnOrWidth()
            if (message_row.body.lineWrapMode() == message_row.body.LineWrapMode.FixedPixelWidth
                and message_row.body.lineWrapColumnOrWidth() > 0)
            else message_row.body.viewport().width()
        )
        style_tables(document, message_row._body_font(), width=wrap_w if wrap_w > 0 else None)
