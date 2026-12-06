"""Native Markdown reading layout, with an independent source view."""
import re
from PySide6.QtCore import Qt
from PySide6.QtGui import (
    QTextBlockFormat, QTextCharFormat, QTextCursor, QTextFormat, QTextFrameFormat,
    QTextLength, QTextListFormat, QTextTable,
)
from PySide6.QtWidgets import QTextEdit

from codepulse.desktop.chat.desktop_chat_code import PRIORITY_TIER_PROP, _standalone_bold, priority_tier
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_typography import text_font, workspace_mono_font


READING_WIDTH = 960
CODE_RADIUS = 4
CODE_FRAME = QTextFormat.Property.UserProperty + 104
RULE_BLOCK = QTextFormat.Property.UserProperty + 105


def preserve_quote_lines(source):
    """Keep metadata on separate quote lines, as in a Markdown reading view."""
    lines = source.splitlines(keepends=True)
    fence = None
    for index, line in enumerate(lines):
        content = re.sub(r'^(?:[ \t]*>)+[ \t]?', '', line).lstrip()
        marker = re.match(r'(`{3,}|~{3,})', content)
        if marker:
            run = marker.group(1)
            if fence is None:
                fence = run
            elif run[0] == fence[0] and len(run) >= len(fence) and not content[len(run):].strip():
                fence = None
            continue
        if (fence is not None or not line.lstrip().startswith('>') or not content.strip()
                or index + 1 == len(lines) or not lines[index + 1].lstrip().startswith('>')):
            continue
        next_content = re.sub(r'^(?:[ \t]*>)+[ \t]?', '', lines[index + 1])
        body = line.rstrip('\r\n')
        if next_content.strip() and not body.endswith(('  ', '\\')):
            lines[index] = body + '  ' + line[len(body):]
    return ''.join(lines)


def _collect_frame_info(frame, code_ranges, tables_out):
    for child in frame.childFrames():
        if isinstance(child, QTextTable):
            tables_out.append(child)
        elif child.frameFormat().boolProperty(CODE_FRAME):
            code_ranges.append((child.firstPosition(), child.lastPosition()))
        _collect_frame_info(child, code_ranges, tables_out)


def _pos_in_ranges(pos, ranges, hint_index):
    n = len(ranges)
    while hint_index < n and ranges[hint_index][1] < pos:
        hint_index += 1
    inside = hint_index < n and ranges[hint_index][0] <= pos <= ranges[hint_index][1]
    return inside, hint_index


def _block_is_code_fast(block, style):
    return (style.hasProperty(QTextFormat.Property.BlockCodeFence)
            or style.hasProperty(QTextFormat.Property.BlockCodeLanguage))


def frame_code_blocks(document):
    groups = []
    block = document.firstBlock()
    while block.isValid():
        if not _block_is_code_fast(block, block.blockFormat()):
            # Fallback only if block is already inside an existing CODE_FRAME
            if not QTextCursor(block).currentFrame().frameFormat().boolProperty(CODE_FRAME):
                block = block.next()
                continue
        start = block.position()
        nxt = block.next()
        while nxt.isValid() and (
            _block_is_code_fast(nxt, nxt.blockFormat())
            or QTextCursor(nxt).currentFrame().frameFormat().boolProperty(CODE_FRAME)
        ):
            block = nxt
            nxt = block.next()
        groups.append((start, block.position() + block.length() - 1))
        block = block.next()
    cursor = QTextCursor(document)
    cursor.beginEditBlock()
    try:
        for start, end in reversed(groups):
            cursor.setPosition(start)
            cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
            style = QTextFrameFormat()
            style.setProperty(CODE_FRAME, True)
            style.setPadding(12)
            style.setTopMargin(12)
            style.setBottomMargin(16)
            # The browser paints a rounded surface underneath this native frame.
            style.setBorder(0)
            cursor.insertFrame(style)
        code_ranges = []
        _collect_frame_info(document.rootFrame(), code_ranges, [])
        code_ranges.sort()
        range_idx = 0
        block = document.firstBlock()
        while block.isValid():
            if not block.text():
                style = block.blockFormat()
                if _block_is_code_fast(block, style):
                    in_code, range_idx = _pos_in_ranges(block.position(), code_ranges, range_idx)
                    if not in_code:
                        style.clearProperty(QTextFormat.Property.BlockCodeFence)
                        style.clearProperty(QTextFormat.Property.BlockCodeLanguage)
                        cursor.setPosition(block.position())
                        cursor.setBlockFormat(style)
            block = block.next()
    finally:
        cursor.endEditBlock()


def code_block(block):
    if not block.isValid():
        return False
    style = block.blockFormat()
    return (style.hasProperty(QTextFormat.Property.BlockCodeFence)
            or style.hasProperty(QTextFormat.Property.BlockCodeLanguage)
            or QTextCursor(block).currentFrame().frameFormat().boolProperty(CODE_FRAME))


def style_markdown(document):
    """Qt's Markdown importer ignores CSS for code and relative heading sizes."""
    cursor = QTextCursor(document)
    cursor.beginEditBlock()
    try:
        document.setIndentWidth(typography.list_indent_width(16))
        # The native importer can leave a spare paragraph in the first header cell
        # after a fenced block. It shifts that heading below the rest of the row.
        for frame in document.rootFrame().childFrames():
            if isinstance(frame, QTextTable):
                cell = frame.cellAt(0, 0)
                cell_cursor = cell.firstCursorPosition()
                if not cell_cursor.block().text() and cell_cursor.block().next().position() <= cell.lastCursorPosition().position():
                    cell_cursor.deleteChar()
        frame_code_blocks(document)
        refresh_markdown_typography(document)
    finally:
        cursor.endEditBlock()


def _font_attrs(font):
    return (
        font.families(),
        font.styleHint(),
        font.styleStrategy(),
        font.hintingPreference(),
        font.letterSpacingType(),
        font.letterSpacing(),
        font.kerning(),
    )


def _apply_font_attrs(char, attrs, fixed, pixel_size, *, bold=False,
                      _pt_prop=QTextFormat.Property.FontPointSize,
                      _adj_prop=QTextFormat.Property.FontSizeAdjustment,
                      _px_prop=QTextFormat.Property.FontPixelSize):
    families, style_hint, style_strategy, hinting, spacing_type, spacing, kerning = attrs
    char.setFontFamilies(families)
    # The importer gives code a Courier hint and default raster flags;
    # changing families alone leaves those overrides active.
    char.setFontStyleHint(style_hint, style_strategy)
    char.setFontHintingPreference(hinting)
    char.setFontFixedPitch(fixed)
    char.setFontLetterSpacingType(spacing_type)
    char.setFontLetterSpacing(spacing)
    char.setFontKerning(kerning)
    char.clearProperty(_pt_prop)
    char.clearProperty(_adj_prop)
    char.setProperty(_px_prop, pixel_size)
    if bold:
        char.setFontWeight(700)


def refresh_markdown_typography(document):
    """Reflow existing native blocks without reparsing or nesting code frames."""
    body, mono = text_font(16), workspace_mono_font(15)
    body_attrs = _font_attrs(body)
    mono_attrs = _font_attrs(mono)
    unit = body.pixelSize()
    mono_px = mono.pixelSize()
    code_top_margin = round(mono_px * .45)
    para_bottom = round(unit * typography.CHAT_PARAGRAPH_GAP_RATIO)
    heading_drop = round(unit * typography.CHAT_HEADING_DROP_RATIO)
    fixed_height_mode = QTextBlockFormat.LineHeightTypes.FixedHeight.value
    min_height_mode = QTextBlockFormat.LineHeightTypes.MinimumHeight.value
    single_height_mode = QTextBlockFormat.LineHeightTypes.SingleHeight.value
    heading_sizes = {
        h: max(unit + (2 if h <= 3 else 1),
               round(unit * typography.CHAT_HEADING_SCALES.get(h, typography.CHAT_HEADING_TAIL_SCALE)))
        for h in range(1, 7)
    }
    heading_lifts = {h: round(unit * typography.chat_heading_lift_ratio(h)) for h in range(1, 7)}
    unordered_styles = {
        QTextListFormat.Style.ListDisc,
        QTextListFormat.Style.ListCircle,
        QTextListFormat.Style.ListSquare,
    }

    cursor = QTextCursor(document)
    cursor.beginEditBlock()
    try:
        document.setDefaultFont(body)
        code_ranges, tables_list = [], []
        _collect_frame_info(document.rootFrame(), code_ranges, tables_list)
        code_ranges.sort()
        has_tables = bool(tables_list)
        range_idx = 0
        prev_code = False
        seen_lists = set()
        block = document.firstBlock()
        while block.isValid():
            pos = block.position()
            cursor.setPosition(pos)
            style = block.blockFormat()
            in_frame, range_idx = _pos_in_ranges(pos, code_ranges, range_idx)
            code = in_frame or _block_is_code_fast(block, style)
            heading = style.headingLevel()
            quote_level = style.intProperty(QTextFormat.Property.BlockQuoteLevel)
            listing = block.textList()
            text = block.text()
            table = cursor.currentTable() if has_tables else None
            # 表格单元格里的加粗是**表头**，不是「整行加粗的小节标题」。
            # 不排除的话表头会被当成 h3 放大到 unit*1.12，同一行里
            # 命中与未命中的单元格字号还不一样（16 vs 18）。
            if (not heading and listing is None and not code and not quote_level
                    and table is None and _standalone_bold(block)):
                heading = 3
            style.clearProperty(PRIORITY_TIER_PROP)
            style.setLeftMargin(0)
            style.setRightMargin(0)
            if style.hasProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth):
                style.clearProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth)
                style.setProperty(RULE_BLOCK, True)
            if heading:
                size = heading_sizes.get(heading) or max(
                    unit + (2 if heading <= 3 else 1),
                    round(unit * typography.CHAT_HEADING_SCALES.get(heading, typography.CHAT_HEADING_TAIL_SCALE)),
                )
                top_margin = (heading_lifts.get(heading)
                              or round(unit * typography.chat_heading_lift_ratio(heading))) if pos else 0
                bottom_margin = heading_drop
            else:
                size = unit
                top_margin = 0
                bottom_margin = para_bottom
            style.setTopMargin(top_margin)
            style.setBottomMargin(bottom_margin)
            style.setLineHeight(round(size * 1.6), min_height_mode)
            if heading:
                tier = priority_tier(text)
                if tier:
                    style.setProperty(PRIORITY_TIER_PROP, tier)
                    style.setLeftMargin(max(10, round(unit * .68)))
            if code:
                style.setTopMargin(code_top_margin if prev_code else 0)
                style.setBottomMargin(0)
                style.setLeftMargin(0)
                style.setRightMargin(0)
                # Proportional height adds leading after the final line too, making
                # the bottom inset visibly larger. Put spacing between lines only.
                style.setLineHeight(100, single_height_mode)
                # Wrap long lines inside fenced code blocks when the reading pane narrows
                # instead of clipping them at the right edge (matches desktop_chat_code.py).
                style.setNonBreakableLines(False)
            elif listing is not None:
                style.setBottomMargin(typography.list_item_bottom_margin(unit, block))
                identity = listing.objectIndex()
                if identity not in seen_lists:
                    seen_lists.add(identity)
                    list_fmt = listing.format()
                    if list_fmt.style() in unordered_styles:
                        list_fmt.setStyle(
                            QTextListFormat.Style.ListDisc
                            if list_fmt.indent() == 1
                            else QTextListFormat.Style.ListCircle
                        )
                    else:
                        list_fmt.setNumberSuffix(list_fmt.numberSuffix().rstrip() + "\u2002")
                    listing.setFormat(list_fmt)
            elif table is not None:
                style.setTopMargin(0)
                style.setBottomMargin(0)
                style.setLineHeight(100, single_height_mode)
                style.setNonBreakableLines(False)
            elif not text:
                # Frame boundary paragraphs must not create a blank prose line.
                style.setTopMargin(0)
                style.setBottomMargin(0)
                style.setLineHeight(1, fixed_height_mode)
                if style.boolProperty(RULE_BLOCK):
                    style.setTopMargin(12)
                    style.setBottomMargin(16)
            if quote_level:
                style.setLeftMargin(typography.quote_indent_width(unit) + (quote_level - 1) * 10)
                style.setRightMargin(0)
            cursor.setBlockFormat(style)
            if code and not text:
                empty = cursor.blockCharFormat()
                empty.setFont(mono)
                cursor.setBlockCharFormat(empty)
            table_hdr = table is not None and table.cellAt(cursor).row() == 0
            bold_block = bool(heading or table_hdr)
            runs = []
            iterator = block.begin()
            while not iterator.atEnd():
                fragment = iterator.fragment()
                if fragment.isValid():
                    runs.append((fragment.position(), fragment.length(), fragment.charFormat()))
                iterator += 1
            for frag_pos, frag_len, char in runs:
                fixed = code or char.fontFixedPitch()
                _apply_font_attrs(
                    char,
                    mono_attrs if fixed else body_attrs,
                    fixed,
                    mono_px if fixed else size,
                    bold=bold_block,
                )
                cursor.setPosition(frag_pos)
                cursor.setPosition(frag_pos + frag_len, QTextCursor.MoveMode.KeepAnchor)
                cursor.setCharFormat(char)
            prev_code = code
            block = block.next()
        refresh_markdown_frames(document.rootFrame())
    finally:
        cursor.endEditBlock()


def _refresh_markdown_frames_inner(frame, avail_width, border_color, border_style, pct_full):
    for child in frame.childFrames():
        if isinstance(child, QTextTable):
            style = child.format()
            cols = max(1, child.columns())
            padding = 8
            if avail_width is not None and avail_width > 0 and cols >= 5 and avail_width < cols * 72:
                padding = max(2, min(8, int(avail_width / (cols * 16))))
                target_width = QTextLength(QTextLength.Type.FixedLength, max(48.0, avail_width))
                target_constraints = [
                    QTextLength(QTextLength.Type.PercentageLength, 100.0 / cols)
                ] * cols
            else:
                target_width = pct_full
                target_constraints = []
            brush = style.borderBrush()
            changed = (
                style.border() != 1
                or style.borderStyle() != border_style
                or brush.style() != Qt.BrushStyle.SolidPattern
                or brush.color() != border_color
                or not style.borderCollapse()
                or style.cellPadding() != padding
                or style.cellSpacing() != 0
                or style.width() != target_width
                or style.columnWidthConstraints() != target_constraints
            )
            if changed:
                style.setBorder(1)
                # Qt defaults to an outset grid, whose bright edges nearly vanish
                # on white paper. Use one flat, theme-aware color on every edge.
                style.setBorderStyle(border_style)
                style.setBorderBrush(border_color)
                style.setBorderCollapse(True)
                style.setWidth(target_width)
                if target_constraints:
                    style.setColumnWidthConstraints(target_constraints)
                else:
                    style.clearColumnWidthConstraints()
                style.setCellPadding(padding)
                style.setCellSpacing(0)
                child.setFormat(style)
            for row in range(child.rows()):
                for column in range(child.columns()):
                    cell = child.cellAt(row, column)
                    cell_fmt = cell.format().toTableCellFormat()
                    if cell_fmt.verticalAlignment() != QTextCharFormat.VerticalAlignment.AlignMiddle:
                        cell_fmt.setVerticalAlignment(QTextCharFormat.VerticalAlignment.AlignMiddle)
                        cell.setFormat(cell_fmt)
        elif child.format().boolProperty(CODE_FRAME):
            style = child.frameFormat()
            if style.hasProperty(QTextFormat.Property.BackgroundBrush) or style.border() != 0:
                style.clearProperty(QTextFormat.Property.BackgroundBrush)
                style.setBorder(0)
                child.setFrameFormat(style)
        _refresh_markdown_frames_inner(child, avail_width, border_color, border_style, pct_full)


def refresh_markdown_frames(frame, avail_width=None):
    border_color = theme.token_color('border_strong')
    border_style = QTextFrameFormat.BorderStyle.BorderStyle_Solid
    pct_full = QTextLength(QTextLength.Type.PercentageLength, 100)
    # Batch every table/frame format update into a single QTextDocument edit
    # transaction so theme switches on multi-table documents trigger one relayout
    # instead of one full-document relayout per table.
    doc = frame.document() if hasattr(frame, 'document') else None
    cursor = QTextCursor(doc) if doc is not None else None
    if cursor is not None:
        cursor.beginEditBlock()
    try:
        _refresh_markdown_frames_inner(frame, avail_width, border_color, border_style, pct_full)
    finally:
        if cursor is not None:
            cursor.endEditBlock()


def markdown_code_frames(frame):
    for child in frame.childFrames():
        if child.frameFormat().boolProperty(CODE_FRAME):
            yield child
        yield from markdown_code_frames(child)


def markdown_selections(document):
    """Palette overlays keep theme changes from reparsing or losing selection."""
    result = []
    code_ranges = []
    _collect_frame_info(document.rootFrame(), code_ranges, [])
    code_ranges.sort()
    range_idx = 0
    quote_fmt = QTextCharFormat()
    quote_fmt.setForeground(theme.token_color('muted'))
    inline_fmt = QTextCharFormat()
    inline_fmt.setForeground(theme.token_color('inline_code'))
    inline_fmt.setBackground(theme.token_color('field'))
    base_cursor = QTextCursor(document)
    block = document.firstBlock()
    while block.isValid():
        pos = block.position()
        style = block.blockFormat()
        if style.intProperty(QTextFormat.Property.BlockQuoteLevel):
            selection = QTextEdit.ExtraSelection()
            selection.cursor = QTextCursor(block)
            selection.cursor.select(QTextCursor.SelectionType.BlockUnderCursor)
            selection.format = quote_fmt
            result.append(selection)
        in_frame, range_idx = _pos_in_ranges(pos, code_ranges, range_idx)
        if not in_frame and not _block_is_code_fast(block, style):
            iterator = block.begin()
            while not iterator.atEnd():
                fragment = iterator.fragment()
                if fragment.isValid() and fragment.charFormat().fontFixedPitch():
                    selection = QTextEdit.ExtraSelection()
                    cursor = QTextCursor(base_cursor)
                    frag_pos = fragment.position()
                    cursor.setPosition(frag_pos)
                    cursor.setPosition(frag_pos + fragment.length(), QTextCursor.MoveMode.KeepAnchor)
                    selection.cursor = cursor
                    # Refresh the text and its highlight as a theme-matched pair.
                    selection.format = inline_fmt
                    result.append(selection)
                iterator += 1
        block = block.next()
    return result
