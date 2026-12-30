"""Card overlays, hover feedback and copy actions."""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF
from PySide6.QtGui import QCursor, QTextCursor, QTextFormat

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography

from codepulse.desktop.chat.markdown_blocks import CODE_VERTICAL_PADDING


def _copy_action(parent):
    """Late-bound MessageAction.

    The copy button is generic message chrome and still lives in
    desktop_chat; importing it at module scope would close the loop
    desktop_chat -> desktop_chat_code -> desktop_chat. This runs once per
    code block, not per frame.
    """
    from codepulse.desktop.chat.desktop_chat import MessageAction

    return MessageAction("copy", parent, ink="muted")


def apply_code_reveal(message_row, *, focused_button=None, unfocused_button=None):
    """Show a card's copy icon only while that card is hovered or focused."""
    for index, button in enumerate(message_row._code_buttons):
        if button is unfocused_button:
            focused = False
        elif button is focused_button:
            focused = True
        else:
            focused = button.hasFocus()
        button.set_revealed(index == message_row._hovered_code or focused)


def set_hovered_code(message_row, index):
    if message_row._hovered_code == index:
        return
    message_row._hovered_code = index
    message_row._apply_code_reveal()


def sync_code_hover(message_row, point):
    hovered = -1
    for index, card in enumerate(message_row.body._code_cards):
        if card.contains(QPointF(point)):
            hovered = index
            break
    message_row._set_hovered_code(hovered)


def sync_code_hover_from_cursor(message_row):
    body = getattr(message_row, "_body", None)
    if body is None:
        return
    message_row._sync_code_hover(body.viewport().mapFromGlobal(QCursor.pos()))


def pad_code_first_message(message_row):
    """Keep fence padding inside the document at either message edge.

        Qt ignores a first block's top margin at document start, so a code-only
        reply would otherwise paint its card above the viewport. Set the root
        frame's top margin instead; it only shifts vertically, leaving the
        code's left/right padding intact.
        """
    document = message_row.body.document()
    pad_key = (document.revision(), message_row._generating, message_row._code_bottom_inset)
    if getattr(message_row, "_pad_code_key", None) == pad_key:
        return
    message_row._pad_code_key = pad_key
    first = document.firstBlock()
    starts_with_code = (
        first.isValid()
        and bool(first.text().strip())
        and not first.blockFormat().headingLevel()
    )
    if starts_with_code:
        iterator = first.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if (fragment.isValid() and fragment.text().strip()
                    and not fragment.charFormat().fontFixedPitch()):
                starts_with_code = False
                break
            iterator += 1
    frame = document.rootFrame()
    fmt = frame.frameFormat()
    wanted = CODE_VERTICAL_PADDING if starts_with_code else 0
    # Qt 也会丢掉末段的底边距，没有根内边距时卡片圆角会被浏览器裁掉。
    # 但流式期间正文末尾在“代码/正文”之间反复切换，而根框架格式一变 Qt 就要
    # 重排整个文档：140 个代码块的回答实测每次 23 毫秒，每穿过一次围栏边界就
    # 抖一下。生成中一旦留出内边距就保持住，收尾时再按最终内容精确决定，
    # 整条回答最多两次。
    if message_row._generating:
        last = document.lastBlock().blockFormat()
        bottom = (
            CODE_VERTICAL_PADDING
            if (message_row._code_bottom_inset
                or last.hasProperty(QTextFormat.Property.BlockCodeLanguage)
                or last.hasProperty(QTextFormat.Property.BlockCodeFence))
            else 0
        )
    else:
        last = document.lastBlock().blockFormat()
        bottom = (CODE_VERTICAL_PADDING if (last.hasProperty(QTextFormat.Property.BlockCodeLanguage)
                                          or last.hasProperty(QTextFormat.Property.BlockCodeFence)) else 0)
    message_row._code_bottom_inset = bool(bottom)
    if round(fmt.topMargin()) != wanted or round(fmt.bottomMargin()) != bottom:
        fmt.setTopMargin(wanted)
        fmt.setBottomMargin(bottom)
        frame.setFrameFormat(fmt)


def refresh_code_overlays(message_row, *_):
    """维护每个代码块右上角的复制图标与卡片几何。"""
    if message_row._defer_depth or getattr(message_row, "_in_md_append", False):
        message_row._overlays_dirty = True
        return
    message_row._pad_code_first_message()
    key = (message_row.body.document().revision(), message_row.body.viewport().size(), message_row._md_pending,
           message_row.font_size, theme.is_dark(),
           tuple(button.copied for button in message_row._code_buttons))
    if getattr(message_row, '_overlay_key', None) == key:
        return
    message_row._overlay_key = key
    if ('`' not in message_row._md_text and '~~~' not in message_row._md_text
            and not message_row._sealed_md_sources and not message_row._code_buttons):
        message_row.body._code_cards = ()
        message_row.body._inline_codes = ()
        return
    blocks = message_row._framed_code_blocks(message_row._code_block_ranges())
    ranges = [(begin, finish) for begin, finish, _language in blocks]
    viewport = message_row.body.viewport()
    pending_position = message_row._markdown_stream.tail_position if message_row._markdown_stream else 0
    while len(message_row._code_buttons) < len(ranges):
        button = _copy_action(viewport)
        button.title = "复制代码"
        button.setToolTip("复制代码")
        button.setAccessibleName("复制代码")
        button.set_revealed(False)
        button.installEventFilter(message_row)
        button.clicked.connect(lambda _checked=False, b=button: message_row._copy_code_block(b))
        message_row._code_buttons.append(button)
    document = message_row.body.document()
    # 卡片几何只跟排版有关：视口宽度、字号、顶部内边距任一变化，行位置就
    # 不再可信，整份缓存作废。流式只在末尾追加，冻结区的行 y 不会动。
    layout_key = (viewport.width(), message_row.font_size, message_row.font_family,
                  round(document.rootFrame().frameFormat().topMargin()))
    cached = message_row._card_cache
    if cached is None or cached[0] is not document or cached[1] != layout_key:
        cached = message_row._card_cache = (document, layout_key, {})
    geometry = cached[2]
    cards = []
    pending_card = None
    for index, button in enumerate(message_row._code_buttons):
        if index >= len(blocks):
            button.hide()
            continue
        begin, finish, _language = blocks[index]
        pending = message_row._md_pending and begin >= pending_position
        button.setEnabled(not pending)
        # 整块 selectedText() 是每帧的大头：未闭合块（pending）按钮隐藏不可点，
        # 没必要每来一个 token 就拷贝整块文本；等闭合后再按范围缓存提取一次。
        if pending:
            button._code_range = None
        elif getattr(button, "_code_range", None) != (begin, finish):
            reader = QTextCursor(document)
            reader.setPosition(begin)
            reader.setPosition(finish - 1, QTextCursor.MoveMode.KeepAnchor)
            button._code_text = reader.selectedText().replace("\u2029", "\n")
            button._code_range = (begin, finish)
        card = geometry.get((begin, finish))
        if card is None:
            first = document.findBlock(begin)
            if not first.isValid():
                continue
            # 卡片底边按块尾（折行后的最后一行）算，末块折行时不缺高度。
            top_line = message_row.body.cursorRect(QTextCursor(first))
            tail = QTextCursor(document)
            tail.setPosition(finish - 1)
            bottom_line = message_row.body.cursorRect(tail)
            y0 = max(0, top_line.y() - CODE_VERTICAL_PADDING + 1)
            y1 = bottom_line.y() + bottom_line.height() + CODE_VERTICAL_PADDING
            width = max(1, viewport.width()-4)
            card = QRectF(2, y0, width, y1-y0)
            # 已冻结的块不会再重排，几何记下来；只给还在长的尾块每帧重算。
            if finish <= pending_position:
                geometry[(begin, finish)] = card
        cards.append(card)
        target = (max(4, round(card.right())-button.width()-10), round(card.top())+5)
        # 每次 move 都会派发移动事件、跑一趟事件过滤器：140 块的回答
        # 每帧白走 140 次。只在落位真的变化时动它。
        if (button.x(), button.y()) != target:
            button.move(*target)
        if pending:
            pending_card = card
            button.hide()
        else:
            if not button.isVisible():
                button.show()
                # 新露出的按钮要压在卡片之上；已显示的每帧抬升没有意义。
                button.raise_()
    if message_row._md_pending:
        pending_label = message_row._ensure_pending_code()
        if getattr(pending_label, "_sized_scale", None) != typography.ui_scale():
            pending_label.adjustSize()
            pending_label._sized_scale = typography.ui_scale()
        if pending_card is not None:
            pending_x = round(pending_card.right())-pending_label.width()-12
            pending_y = round(pending_card.top())+7
        else:
            anchor = QTextCursor(document)
            anchor.setPosition(pending_position)
            pending_x = max(10, viewport.width() - pending_label.width() - 14)
            pending_y = max(0, message_row.body.cursorRect(anchor).y() - CODE_VERTICAL_PADDING + 8)
        if (pending_label.x(), pending_label.y()) != (pending_x, pending_y):
            pending_label.move(pending_x, pending_y)
        if not pending_label.isVisible():
            pending_label.show()
            pending_label.raise_()
    elif message_row._pending_code is not None:
        message_row._pending_code.hide()
    message_row.body._code_cards = cards
    message_row._apply_code_reveal()
    # 行内代码芯片是文档字符区间，只随文档内容（revision / fenced）变；
    # 拖动改宽仅改变 viewport().size() 时直接复用，不再重扫全文段落。
    inline_key = (document, document.revision(), message_row._md_pending, tuple(ranges))
    cached_inline = getattr(message_row, "_inline_codes_cache", None)
    if cached_inline is not None and cached_inline[0] == inline_key:
        message_row.body._inline_codes = cached_inline[1]
        message_row.body.viewport().update()
        return
    # 冻结区的芯片判定不会变，只重扫活尾所在的块。逐块枚举全文档在 140 个
    # 代码块的回答里每帧要跑上万次 fragment 访问。
    checkpoint = 0
    if pending_position:
        probe = document.findBlock(pending_position)
        if probe.isValid():
            checkpoint = probe.position()
    scan = message_row._inline_scan
    if scan is not None and scan[0] is document and scan[1] <= checkpoint:
        start, inline = scan[1], list(scan[2])
    else:
        start, inline = 0, []
    # 卡片范围直接作为"不是行内代码"的判据：早前用文本回比围栏源，代码块
    # 多粘一行时判不出来，芯片会叠在卡片上。
    fenced = ranges
    # Fences are ordered, block-aligned, half-open ranges. Jump over the
    # entire card rather than walking every highlighted token inside it.
    fences = iter(fenced)
    fence = next(fences, None)
    block = document.findBlock(start)
    while block.isValid():
        position = block.position()
        while fence is not None and fence[1] <= position:
            fence = next(fences, None)
        if fence is not None and fence[0] <= position:
            block = document.findBlock(fence[1])
            continue
        # 语法高亮按 token 上色，会把一段行内代码切成多个相邻 fragment。
        # 逐个 fragment 画芯片会让 `manager.tools_of("x")` 变成 5 个碎块，
        # 所以同一段里首尾相接的等宽 fragment 要合回一个区间。
        span = None
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            inside = fragment.isValid() and fragment.charFormat().fontFixedPitch()
            if not inside:
                if span:
                    inline.append(span)
                    span = None
            else:
                begin, end = fragment.position(), fragment.position()+fragment.length()
                if span and span[1] == begin:
                    span = (span[0], end)
                else:
                    if span:
                        inline.append(span)
                    span = (begin, end)
            iterator += 1
        if span:
            inline.append(span)
        block = block.next()
    if checkpoint > start:
        message_row._inline_scan = (document, checkpoint,
                             [span for span in inline if span[1] <= checkpoint])
    message_row._inline_codes_cache = (inline_key, inline)
    message_row.body._inline_codes = inline
    message_row.body.viewport().update()


def copy_code_block(message_row, button):
    text = getattr(button, "_code_text", "")
    if not text:
        return
    from codepulse.glass.editors import set_clipboard_text
    set_clipboard_text(text)
    button.confirm_copy()
