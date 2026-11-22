"""Native Markdown reading layout, with an independent source view."""
import re
from PySide6.QtCore import Qt
from PySide6.QtGui import QTextBlockFormat, QTextCursor, QTextFormat, QTextFrameFormat, QTextLength, QTextListFormat, QTextTable
from PySide6.QtWidgets import QTextEdit

from codepulse.desktop.chat.desktop_chat_code import PRIORITY_TIER_PROP, _standalone_bold, priority_tier
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_typography import text_font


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


def frame_code_blocks(document):
    groups = []
    block = document.firstBlock()
    while block.isValid():
        if not code_block(block):
            block = block.next()
            continue
        start = block.position()
        while block.next().isValid() and code_block(block.next()):
            block = block.next()
        groups.append((start, block.position() + block.length() - 1))
        block = block.next()
    for start, end in reversed(groups):
        cursor = QTextCursor(document)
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
    block = document.firstBlock()
    while block.isValid():
        cursor = QTextCursor(block)
        if not block.text() and not cursor.currentFrame().frameFormat().boolProperty(CODE_FRAME):
            style = block.blockFormat()
            style.clearProperty(QTextFormat.Property.BlockCodeFence)
            style.clearProperty(QTextFormat.Property.BlockCodeLanguage)
            cursor.setBlockFormat(style)
        block = block.next()


def code_block(block):
    if not block.isValid():
        return False
    style = block.blockFormat()
    return (style.hasProperty(QTextFormat.Property.BlockCodeFence)
            or style.hasProperty(QTextFormat.Property.BlockCodeLanguage)
            or QTextCursor(block).currentFrame().frameFormat().boolProperty(CODE_FRAME))


def style_markdown(document):
    """Qt's Markdown importer ignores CSS for code and relative heading sizes."""
    document.setIndentWidth(typography.list_indent_width(16))
    # The native importer can leave a spare paragraph in the first header cell
    # after a fenced block. It shifts that heading below the rest of the row.
    for frame in document.rootFrame().childFrames():
        if isinstance(frame, QTextTable):
            cell = frame.cellAt(0, 0)
            cursor = cell.firstCursorPosition()
            if not cursor.block().text() and cursor.block().next().position() <= cell.lastCursorPosition().position():
                cursor.deleteChar()
    frame_code_blocks(document)
    refresh_markdown_typography(document)


def refresh_markdown_typography(document):
    """Reflow existing native blocks without reparsing or nesting code frames."""
    body, mono = text_font(16), text_font(15, mono=True)
    document.setDefaultFont(body)
    seen_lists = set()
    block = document.firstBlock()
    while block.isValid():
        cursor = QTextCursor(block)
        style = block.blockFormat()
        heading, code = style.headingLevel(), code_block(block)
        quote_level = style.intProperty(QTextFormat.Property.BlockQuoteLevel)
        listing = block.textList()
        if not heading and listing is None and not code and not quote_level and _standalone_bold(block):
            heading = 3
        style.clearProperty(PRIORITY_TIER_PROP)
        style.setLeftMargin(0)
        style.setRightMargin(0)
        ruler = style.hasProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth)
        if ruler:
            style.clearProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth)
            style.setProperty(RULE_BLOCK, True)
        table = cursor.currentTable()
        unit = body.pixelSize()
        # 与聊天气泡同一条阶梯（`typography.CHAT_HEADING_SCALES`）：同一份文档
        # 在对话里和文档预览里必须一个样。这里以前自带一套 {1: 1.85, 2: 1.5,
        # 3: 1.25}——两处各调各的，用户改字号时两个面互相对不上。
        size = (max(unit + (2 if heading <= 3 else 1),
                    round(unit * typography.CHAT_HEADING_SCALES.get(heading, typography.CHAT_HEADING_TAIL_SCALE)))
                if heading else unit)
        # 与聊天正文同一套阅读节奏（`CHAT_*_RATIO`）：段落要分开，标题要"起块"。
        style.setTopMargin(round(unit * typography.chat_heading_lift_ratio(heading))
                           if heading and block.position() else 0)
        style.setBottomMargin(round(unit * (typography.CHAT_HEADING_DROP_RATIO if heading
                                            else typography.CHAT_PARAGRAPH_GAP_RATIO)))
        style.setLineHeight(round(size * 1.6), QTextBlockFormat.LineHeightTypes.MinimumHeight.value)
        if heading:
            tier = priority_tier(block.text())
            if tier:
                style.setProperty(PRIORITY_TIER_PROP, tier)
                style.setLeftMargin(max(10, round(unit * .68)))
        if code:
            style.setTopMargin(round(mono.pixelSize() * .45) if code_block(block.previous()) else 0)
            style.setBottomMargin(0)
            style.setLeftMargin(0)
            style.setRightMargin(0)
            # Proportional height adds leading after the final line too, making
            # the bottom inset visibly larger. Put spacing between lines only.
            style.setLineHeight(100, QTextBlockFormat.LineHeightTypes.SingleHeight.value)
            # Wrap long lines inside fenced code blocks when the reading pane narrows
            # instead of clipping them at the right edge (matches desktop_chat_code.py).
            style.setNonBreakableLines(False)
        elif listing is not None:
            style.setBottomMargin(typography.list_item_bottom_margin(unit, block))
            identity = listing.objectIndex()
            if identity not in seen_lists:
                seen_lists.add(identity)
                list_fmt = listing.format()
                unordered = list_fmt.style() in {
                    QTextListFormat.Style.ListDisc,
                    QTextListFormat.Style.ListCircle,
                    QTextListFormat.Style.ListSquare,
                }
                if unordered:
                    list_fmt.setStyle(
                        QTextListFormat.Style.ListDisc
                        if list_fmt.indent() == 1
                        else QTextListFormat.Style.ListCircle
                    )
                else:
                    list_fmt.setNumberSuffix(list_fmt.numberSuffix().rstrip() + "\u2002")
                listing.setFormat(list_fmt)
        elif table:
            style.setTopMargin(0)
            style.setBottomMargin(0)
            style.setNonBreakableLines(False)
        elif not block.text():
            # Frame boundary paragraphs must not create a blank prose line.
            style.setTopMargin(0)
            style.setBottomMargin(0)
            style.setLineHeight(1, QTextBlockFormat.LineHeightTypes.FixedHeight.value)
            if style.boolProperty(RULE_BLOCK):
                style.setTopMargin(12)
                style.setBottomMargin(16)
        if quote_level:
            style.setLeftMargin(typography.quote_indent_width(unit) + (quote_level - 1) * 10)
            style.setRightMargin(0)
        cursor.setBlockFormat(style)
        if code and not block.text():
            empty = cursor.blockCharFormat()
            empty.setFont(mono)
            cursor.setBlockCharFormat(empty)
        runs = []
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid():
                runs.append((fragment.position(), fragment.length(), fragment.charFormat()))
            iterator += 1
        for position, length, char in runs:
            fixed = code or char.fontFixedPitch()
            font = mono if fixed else body
            char.setFontFamilies(font.families())
            # The importer gives code a Courier hint and default raster flags;
            # changing families alone leaves those overrides active.
            char.setFontStyleHint(font.styleHint(), font.styleStrategy())
            char.setFontHintingPreference(font.hintingPreference())
            char.setFontFixedPitch(fixed)
            char.setFontLetterSpacingType(font.letterSpacingType())
            char.setFontLetterSpacing(font.letterSpacing())
            char.setFontKerning(font.kerning())
            char.clearProperty(QTextFormat.Property.FontPointSize)
            char.clearProperty(QTextFormat.Property.FontSizeAdjustment)
            char.setProperty(QTextFormat.Property.FontPixelSize, mono.pixelSize() if fixed else size)
            if heading or (table and table.cellAt(cursor).row() == 0):
                char.setFontWeight(700)
            cursor.setPosition(position)
            cursor.setPosition(position + length, QTextCursor.MoveMode.KeepAnchor)
            cursor.setCharFormat(char)
        block = block.next()
    refresh_markdown_frames(document.rootFrame())


def refresh_markdown_frames(frame, avail_width=None):
    border_color = theme.token_color('border_strong')
    border_style = QTextFrameFormat.BorderStyle.BorderStyle_Solid
    pct_full = QTextLength(QTextLength.Type.PercentageLength, 100)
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
        elif child.format().boolProperty(CODE_FRAME):
            style = child.frameFormat()
            if style.hasProperty(QTextFormat.Property.BackgroundBrush) or style.border() != 0:
                style.clearProperty(QTextFormat.Property.BackgroundBrush)
                style.setBorder(0)
                child.setFrameFormat(style)
        refresh_markdown_frames(child, avail_width=avail_width)


def markdown_code_frames(frame):
    for child in frame.childFrames():
        if child.frameFormat().boolProperty(CODE_FRAME):
            yield child
        yield from markdown_code_frames(child)


def markdown_selections(document):
    """Palette overlays keep theme changes from reparsing or losing selection."""
    result = []
    block = document.firstBlock()
    while block.isValid():
        if block.blockFormat().intProperty(QTextFormat.Property.BlockQuoteLevel):
            selection = QTextEdit.ExtraSelection()
            selection.cursor = QTextCursor(block)
            selection.cursor.select(QTextCursor.SelectionType.BlockUnderCursor)
            selection.format.setForeground(theme.token_color('muted'))
            result.append(selection)
        if code_block(block):
            pass  # The browser paints one padded, rounded code surface.
        else:
            iterator = block.begin()
            while not iterator.atEnd():
                fragment = iterator.fragment()
                if fragment.isValid() and fragment.charFormat().fontFixedPitch():
                    selection = QTextEdit.ExtraSelection()
                    selection.cursor = QTextCursor(document)
                    selection.cursor.setPosition(fragment.position())
                    selection.cursor.setPosition(fragment.position() + fragment.length(), QTextCursor.MoveMode.KeepAnchor)
                    # Refresh the text and its highlight as a theme-matched pair.
                    selection.format.setForeground(theme.token_color('inline_code'))
                    selection.format.setBackground(theme.token_color('field'))
                    result.append(selection)
                iterator += 1
        block = block.next()
    return result
