"""Inline code emphasis, font normalization and pill margins."""
from __future__ import annotations

import re

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QFont, QFontMetricsF, QTextCharFormat, QTextCursor, QTextFormat

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_typography import BODY_SIZE, text_brush, text_font
from codepulse.stream_markdown import _is_nested_fence_closer, _match_nested_fence_opener

from codepulse.desktop.chat.markdown_blocks import _is_between_code_fragments, _isolated_emphasis


def chat_font(size=BODY_SIZE, mono=False, *, family=None):
    font = text_font(size, mono=mono, family=family, scaled=False)
    font.setLetterSpacing(QFont.SpacingType.PercentageSpacing,
                          100. if mono else typography.CHAT_LETTER_SPACING)
    return font


_ORIG_CHAT_FONT = chat_font
_NORMALIZED_FORMAT_CACHE: dict[tuple, QTextCharFormat] = {}


def _normalized_char_format(size: int, code: bool, preserve_bold: bool, inline_code: bool, family,
                            body_size: int = 0) -> QTextCharFormat:
    key = (
        id(typography._USER_FONTS_LOADED),
        id(typography._BUNDLED_FONTS_LOADED),
        family,
        size,
        body_size if inline_code else 0,
        code,
        preserve_bold,
        inline_code,
        chat_font is _ORIG_CHAT_FONT,
    )
    cached = _NORMALIZED_FORMAT_CACHE.get(key)
    if cached is not None:
        return cached
    style = QTextCharFormat()
    style.setFontFamilies(typography.font_families(family, mono=code))
    style.setFontFixedPitch(code)
    # 导入器可能给芯片留了相对字号（FontSizeAdjustment / 点字号），
    # 它们会盖掉这里写的像素字号——标题那边已经踩过同一个坑。
    style.clearProperty(QTextFormat.Property.FontSizeAdjustment)
    style.clearProperty(QTextFormat.Property.FontPointSize)
    style.setProperty(QTextFormat.Property.FontPixelSize, size)
    font = chat_font(size, mono=code, family=family)
    if preserve_bold:
        font = typography.emphasis_font(size, family=family, scaled=False)
    style.setFontStyleName(font.styleName())
    style.setFontLetterSpacingType(font.letterSpacingType())
    style.setFontLetterSpacing(font.letterSpacing())
    if inline_code:
        # 行内代码使用 Google Sans Code，字重沿用正文字重，
        # 避免带底框的行内英文比同句普通英文更细。
        style.setFontWeight(typography.font_weight(family, mono=False))
        _, lift_pct = typography.inline_code_baseline_lift(body_size or size, size, family=family)
        style.setBaselineOffset(lift_pct)
    else:
        style.setFontWeight(font.weight())
        style.setBaselineOffset(0.0)
    style.setFontHintingPreference(font.hintingPreference())
    style.setFontStyleStrategy(font.styleStrategy())
    if len(_NORMALIZED_FORMAT_CACHE) > 256:
        _NORMALIZED_FORMAT_CACHE.clear()
    _NORMALIZED_FORMAT_CACHE[key] = style
    return style


def important_code_occurrences(text: str) -> set[tuple[str, int]]:
    """Return ``(code_text, occurrence_index)`` pairs enclosed in ``**...**`` / ``__...__``."""
    from codepulse.stream_markdown import (
        _MD_LINK_DEST_RE, _URL_SKIP_RE, _blockquote_depth, _code_span_ranges,
        _is_cjk_char, _is_md_punct,
    )

    result: set[tuple[str, int]] = set()
    counts: dict[str, int] = {}

    def _process_paragraph(chunk: str) -> None:
        if '`' not in chunk:
            return
        code_spans = _code_span_ranges(chunk)
        if not code_spans:
            return
        strong_ranges: list[tuple[int, int]] = []
        if '**' in chunk or '__' in chunk:
            n = len(chunk)
            skips = list(code_spans)
            for m in _MD_LINK_DEST_RE.finditer(chunk):
                skips.append((m.start(1), m.end(1)))
            for m in _URL_SKIP_RE.finditer(chunk):
                skips.append((m.start(), m.end()))
            skips.sort()
            merged_skips: list[tuple[int, int]] = []
            for s0, e0 in skips:
                if merged_skips and s0 <= merged_skips[-1][1]:
                    if e0 > merged_skips[-1][1]:
                        merged_skips[-1] = (merged_skips[-1][0], e0)
                else:
                    merged_skips.append((s0, e0))

            stack: list[tuple[str, int, int]] = []
            pos = 0
            skip_idx = 0
            skip_len = len(merged_skips)
            while pos < n:
                if skip_idx < skip_len and pos >= merged_skips[skip_idx][0]:
                    pos = max(pos, merged_skips[skip_idx][1])
                    skip_idx += 1
                    continue
                ch = chunk[pos]
                if ch == '\\' and pos + 1 < n:
                    pos += 2
                    continue
                if ch in ('*', '_'):
                    end = pos
                    while end < n and chunk[end] == ch:
                        end += 1
                    run = chunk[pos:end]
                    if (ch == '*' and 1 <= len(run) <= 3) or (ch == '_' and len(run) == 2):
                        before = chunk[pos - 1] if pos > 0 else ''
                        after = chunk[end] if end < n else ''
                        matched_idx = None
                        split_len = 0
                        if ch == '_':
                            right_blocked = (
                                bool(after) and not after.isspace()
                                and not _is_md_punct(after) and not _is_cjk_char(after)
                            )
                            if before and not before.isspace() and not right_blocked:
                                for idx in range(len(stack) - 1, -1, -1):
                                    if stack[idx][0] == '__':
                                        matched_idx = idx
                                        break
                        elif before and not before.isspace():
                            for idx in range(len(stack) - 1, -1, -1):
                                cand = stack[idx][0]
                                if cand == run:
                                    matched_idx = idx
                                    break
                                if (
                                    cand == '***' and len(run) < 3
                                    and (not after or after.isspace() or _is_md_punct(before) or not _is_md_punct(after))
                                ):
                                    matched_idx = idx
                                    split_len = 3 - len(run)
                                    break
                        if matched_idx is not None:
                            cand, os_, oe = stack[matched_idx]
                            inner = chunk[oe:pos]
                            if inner and not inner[0].isspace() and not inner[-1].isspace():
                                if len(run) >= 2:
                                    strong_ranges.append((oe, pos))
                                if split_len:
                                    stack[matched_idx] = (cand[:split_len], os_, os_ + split_len)
                                    del stack[matched_idx + 1:]
                                else:
                                    del stack[matched_idx:]
                                pos = end
                                continue
                        if after and not after.isspace():
                            if ch == '_':
                                left_blocked = (
                                    bool(before) and not before.isspace()
                                    and not _is_md_punct(before) and not _is_cjk_char(before)
                                )
                                if left_blocked:
                                    pos = end
                                    continue
                            stack.append((run, pos, end))
                    pos = end
                    continue
                pos += 1

        for s, e in code_spans:
            raw = chunk[s:e]
            ticks = len(raw) - len(raw.lstrip('`'))
            inner = raw[ticks:-ticks].strip()
            if not inner:
                continue
            idx = counts.get(inner, 0)
            counts[inner] = idx + 1
            if any(b0 <= s and e <= b1 for b0, b1 in strong_ranges):
                result.add((inner, idx))

    para_buf: list[str] = []
    fence: tuple[int, str] | None = None
    for line in text.splitlines(keepends=True):
        raw = line.rstrip('\r\n')
        if fence is not None:
            if fence[0] > 0 and _blockquote_depth(raw) < fence[0]:
                fence = None
            else:
                if _is_nested_fence_closer(raw, fence[0], fence[1]):
                    fence = None
                continue
        opened = _match_nested_fence_opener(raw)
        if opened is not None:
            if para_buf:
                _process_paragraph(''.join(para_buf))
                para_buf.clear()
            fence = (opened[0], opened[1])
            continue
        if not raw.strip():
            if para_buf:
                _process_paragraph(''.join(para_buf))
                para_buf.clear()
            continue
        para_buf.append(line)
    if para_buf:
        _process_paragraph(''.join(para_buf))
    return result


def style_inline_code(message_row, document, *, important=(), code_ranges=None):
    """Give a few reference points blue emphasis; keep ordinary code neutral."""
    spans = []
    occ_counts: dict[str, int] = {}
    fences = iter(code_ranges) if code_ranges is not None else None
    fence = next(fences, None) if fences is not None else None
    block = document.firstBlock()
    while block.isValid():
        fmt = block.blockFormat()
        is_fenced = (fmt.hasProperty(QTextFormat.Property.BlockCodeFence)
                     or fmt.hasProperty(QTextFormat.Property.BlockCodeLanguage))
        if is_fenced:
            if fences is not None:
                pos = block.position()
                while fence is not None and fence[1] <= pos:
                    fence = next(fences, None)
                if fence is not None and fence[0] == pos and fence[1] > pos:
                    end_block = document.findBlock(fence[1] - 1)
                    if end_block.isValid() and (
                        end_block.blockFormat().hasProperty(QTextFormat.Property.BlockCodeFence)
                        or end_block.blockFormat().hasProperty(QTextFormat.Property.BlockCodeLanguage)
                    ):
                        block = end_block.next()
                        continue
            block = block.next()
            continue
        if True:
            merged_chips = []
            iterator = block.begin()
            while not iterator.atEnd():
                fragment = iterator.fragment()
                if (fragment.isValid() and fragment.charFormat().fontFixedPitch()
                        and not fragment.charFormat().isAnchor()):
                    pos = fragment.position()
                    length = fragment.length()
                    ftext = fragment.text()
                    fbold = fragment.charFormat().fontWeight() >= 600 and not fmt.headingLevel()
                    if merged_chips and merged_chips[-1][0] + merged_chips[-1][1] == pos:
                        prev_pos, prev_len, prev_text, prev_bold = merged_chips[-1]
                        merged_chips[-1] = (prev_pos, prev_len + length, prev_text + ftext, prev_bold or fbold)
                    else:
                        merged_chips.append((pos, length, ftext, fbold))
                iterator += 1
            for pos, length, raw_text, is_bold_frag in merged_chips:
                text = raw_text.strip()
                occ_idx = occ_counts.get(text, 0)
                occ_counts[text] = occ_idx + 1
                weight = 0
                is_explicit = (
                    (text, occ_idx) in important
                    or text in important
                    or is_bold_frag
                )
                if is_explicit:
                    weight = 4
                elif re.search(r'(?:[/\\]|\.(?:py|java|js|jsx|ts|tsx|vue|html|css|json|ya?ml|toml|xml|md|sql|properties)\b)', text, re.I):
                    weight = 3
                elif re.search(r'^@[A-Za-z]|\b[A-Za-z_]\w*\([^\n]*\)$', text):
                    weight = 2
                spans.append((pos, length, text, weight, block.position()))
        block = block.next()
    if not spans:
        return
    # Limit emphasis to a quarter of code spans, one per paragraph and one
    # occurrence per identifier. Explicit emphasis takes priority over paths.
    highlighted, seen, paragraphs = set(), set(), set()
    previous_count, previous_highlights = 0, 0
    # Frozen Markdown is inserted in pieces. Count the already rendered
    # prefix so each new paragraph cannot restart its own blue allowance.
    if document is not message_row.body.document():
        body_doc = message_row.body.document()
        scan = getattr(message_row, "_inline_code_prefix_scan", None)
        if scan is not None and scan[0] is body_doc:
            anchor = body_doc.findBlock(scan[1])
            if anchor.isValid() and anchor.position() == scan[1] and anchor.text() == scan[2]:
                # `scan` captures totals inclusive of `anchor`; resume strictly after it.
                previous = anchor.next()
                previous_count, previous_highlights, seen = scan[3], scan[4], set(scan[5])
            else:
                previous = body_doc.firstBlock()
        else:
            previous = body_doc.firstBlock()
        tail_block = body_doc.lastBlock()
        checkpoint_saved = False
        while previous.isValid():
            if not checkpoint_saved and previous == tail_block:
                # `insertFragment` immediately populates `tail_block` after we return,
                # so anchor on its preceding frozen block instead of the empty tail.
                frozen_tail = previous.previous()
                if frozen_tail.isValid():
                    message_row._inline_code_prefix_scan = (
                        body_doc, frozen_tail.position(), frozen_tail.text(),
                        previous_count, previous_highlights, frozenset(seen),
                    )
                checkpoint_saved = True
            fmt = previous.blockFormat()
            if not (fmt.hasProperty(QTextFormat.Property.BlockCodeFence)
                    or fmt.hasProperty(QTextFormat.Property.BlockCodeLanguage)):
                prev_chips = []
                accent_col = theme.token_color('inline_code_accent')
                iterator = previous.begin()
                while not iterator.atEnd():
                    fragment = iterator.fragment()
                    if fragment.isValid() and fragment.charFormat().fontFixedPitch() and not fragment.charFormat().isAnchor():
                        pos = fragment.position()
                        length = fragment.length()
                        is_acc = fragment.charFormat().foreground().color() == accent_col
                        if prev_chips and prev_chips[-1][0] + prev_chips[-1][1] == pos:
                            p0, pl, pt, pa = prev_chips[-1]
                            prev_chips[-1] = (p0, pl + length, pt + fragment.text(), pa or is_acc)
                        else:
                            prev_chips.append((pos, length, fragment.text(), is_acc))
                    iterator += 1
                for _, _, chip_text, is_acc in prev_chips:
                    previous_count += 1
                    if is_acc:
                        previous_highlights += 1
                        seen.add(chip_text.strip())
            previous = previous.next()
    budget = max(1, (previous_count + len(spans)) // 4) - previous_highlights
    # Explicitly bolded inline code already lost its 700 weight during normalization;
    # always preserve its blue accent regardless of heuristic budget/paragraph/dedup caps.
    # Still record it in `seen`/`paragraphs`/`budget` so heuristic highlights stay sparse.
    for position, _, text, weight, paragraph in sorted(spans, key=lambda span: (-span[3], span[0])):
        if weight == 4:
            highlighted.add(position)
            seen.add(text)
            paragraphs.add(paragraph)
            budget -= 1
        elif budget > 0 and weight and text not in seen and paragraph not in paragraphs:
            highlighted.add(position)
            seen.add(text)
            paragraphs.add(paragraph)
            budget -= 1
    accent_style = QTextCharFormat()
    accent_style.setForeground(text_brush(theme.token_color("inline_code_accent")))
    accent_style.setBackground(QBrush(Qt.BrushStyle.NoBrush))
    normal_style = QTextCharFormat()
    normal_style.setForeground(text_brush(theme.token_color("inline_code")))
    normal_style.setBackground(QBrush(Qt.BrushStyle.NoBrush))
    cursor = QTextCursor(document)
    for position, length, _, _, _ in spans:
        cursor.setPosition(position)
        cursor.setPosition(position+length, QTextCursor.MoveMode.KeepAnchor)
        cursor.mergeCharFormat(accent_style if position in highlighted else normal_style)


def normalize_text_fonts(message_row, start, end, *, document=None, imported=False):
    """Give every imported run explicit families, including after code.

        A Markdown fragment doesn't carry its document's default font. Runs
        without a family can otherwise inherit the previous insertion format.
        Check code's requested fixed pitch rather than an installed font's
        resolved pitch, which varies with available platform fallbacks.
        """
    if document is None:
        document = message_row.body.document()
    ranges = []
    block = document.findBlock(start)
    while block.isValid() and block.position() <= end:
        block_style = block.blockFormat()
        # 围栏块整段都是代码，字号跟正文一致（卡片里是纯代码，缩小反而难读）；
        # 只有夹在正文里的行内芯片按 INLINE_CODE_SCALE 缩一档。
        fenced = (block_style.hasProperty(QTextFormat.Property.BlockCodeFence)
                  or block_style.hasProperty(QTextFormat.Property.BlockCodeLanguage))
        if imported and block_style.hasProperty(QTextFormat.Property.BlockCodeFence):
            # Imported fenced text uses one fixed-pitch font. Preserve the
            # paragraph marker's original format between consecutive lines.
            first = max(start, block.position())
            stop = min(end, block.position() + block.length() - 1)
            if first < stop:
                ranges.append((first, stop, True, 400, True, False, False, False, ''))
            block = block.next()
            continue
        in_quote = bool(block_style.intProperty(QTextFormat.Property.BlockQuoteLevel))
        block_frags = []
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid():
                fmt = fragment.charFormat()
                families = fmt.fontFamilies() or []
                code = fmt.fontFixedPitch() or any(
                    family.casefold() in {"consolas", "monospace", "courier", "courier new"}
                    for family in families)
                block_frags.append((
                    fragment.position(),
                    fragment.length(),
                    fragment.text(),
                    code,
                    fmt.fontWeight(),
                    in_quote,
                    fmt.isAnchor(),
                    fmt.hasProperty(QTextFormat.Property.ForegroundBrush),
                    fmt.foreground().color().name().lower(),
                ))
            iterator += 1
        frag_flags = [(txt, is_code) for _, _, txt, is_code, *_ in block_frags]
        block_text = block.text()
        for idx, (f_pos, f_len, f_txt, code, weight, frag_quote, is_anchor, has_fg, fg) in enumerate(block_frags):
            if (not code and weight >= 600
                    and _isolated_emphasis(
                        f_txt, block_text, between_code=_is_between_code_fragments(frag_flags, idx)
                    )):
                weight = 400
            ranges.append((max(start, f_pos), min(end, f_pos + f_len), code, weight, fenced,
                           frag_quote, is_anchor, has_fg, fg))
        block = block.next()
    inline_size = max(1, round(message_row.font_size * typography.INLINE_CODE_SCALE))
    family = message_row.font_family
    neutral_inks = {
        typography.LIGHT_INK, typography.DARK_INK,
        typography.LIGHT_STRONG_INK, typography.DARK_STRONG_INK,
    }
    strong_ink = theme.color(typography.STRONG_INK)
    strong_ink_hex = strong_ink.name().lower()
    strong_ranges: list[tuple[int, int]] = []
    merged: list[tuple[int, int, QTextCharFormat]] = []
    for begin, finish, code, weight, fenced, frag_quote, is_anchor, has_fg, fg in ranges:
        if finish <= begin:
            continue
        inline_code = code and not fenced
        size = inline_size if inline_code else message_row.font_size
        preserve_bold = not code and weight >= 600
        if (preserve_bold and not frag_quote and not is_anchor and getattr(message_row, "role", None) != "user"
                and (not has_fg or (fg in neutral_inks and fg != strong_ink_hex))):
            if strong_ranges and strong_ranges[-1][1] == begin:
                strong_ranges[-1] = (strong_ranges[-1][0], finish)
            else:
                strong_ranges.append((begin, finish))
        style = _normalized_char_format(size, code, preserve_bold, inline_code, family, body_size=message_row.font_size)
        if merged and merged[-1][1] == begin and merged[-1][2] is style:
            prev_b, _, prev_s = merged[-1]
            merged[-1] = (prev_b, finish, prev_s)
        else:
            merged.append((begin, finish, style))
    if not merged:
        return
    cursor = QTextCursor(document)
    for begin, finish, style in merged:
        cursor.setPosition(begin)
        cursor.setPosition(finish, QTextCursor.MoveMode.KeepAnchor)
        cursor.mergeCharFormat(style)
    if strong_ranges:
        strong_style = QTextCharFormat()
        strong_style.setForeground(text_brush(strong_ink))
        for begin, finish in strong_ranges:
            cursor.setPosition(begin)
            cursor.setPosition(finish, QTextCursor.MoveMode.KeepAnchor)
            cursor.mergeCharFormat(strong_style)


def apply_inline_code_margins(message_row, document, start, end, *, code_ranges=None):
    """Reserve real horizontal layout room around inline code pills next to tight neighbors.

        Without layout advance before tight punctuation/CJK (e.g. ``beta``、``dense``、``gamma``三个),
        Qt places ``、`` or ``三`` within ~1px of the last code glyph, forcing pill clamping to crush
        the right padding while the left side keeps full padding. Applying ``AbsoluteSpacing`` only
        on the boundary glyph adds exact physical breathing room without mutating document text.
        """
    from codepulse.desktop.chat.desktop_chat_widgets import ChatTextBrowser

    if document is None or end <= start:
        return
    block = document.findBlock(start)
    fences = iter(code_ranges) if code_ranges is not None else None
    fence = next(fences, None) if fences is not None else None
    default_font = document.defaultFont()
    cursor = QTextCursor(document)
    spacing_edits: list[tuple[int, float]] = []
    clearance = 1.8
    metrics_cache: dict[str, QFontMetricsF] = {}

    def _clean_metrics(font: QFont) -> QFontMetricsF:
        key = font.key()
        hit = metrics_cache.get(key)
        if hit is None:
            clean = QFont(font)
            clean.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 100.0)
            hit = QFontMetricsF(clean)
            metrics_cache[key] = hit
        return hit

    while block.isValid() and block.position() <= end:
        bfmt = block.blockFormat()
        if (bfmt.hasProperty(QTextFormat.Property.BlockCodeFence)
                or bfmt.hasProperty(QTextFormat.Property.BlockCodeLanguage)):
            if fences is not None:
                pos = block.position()
                while fence is not None and fence[1] <= pos:
                    fence = next(fences, None)
                if fence is not None and fence[0] == pos and fence[1] > pos:
                    end_block = document.findBlock(fence[1] - 1)
                    if end_block.isValid() and (
                        end_block.blockFormat().hasProperty(QTextFormat.Property.BlockCodeFence)
                        or end_block.blockFormat().hasProperty(QTextFormat.Property.BlockCodeLanguage)
                    ):
                        block = end_block.next()
                        continue
            block = block.next()
            continue
        block_text = block.text()
        if not block_text:
            block = block.next()
            continue
        block_pos = block.position()
        block_len = len(block_text)
        spans: list[tuple[int, int, QFont]] = []
        char_fonts: list[tuple[int, int, QFont]] = []
        iterator = block.begin()
        while not iterator.atEnd():
            frag = iterator.fragment()
            if frag.isValid() and frag.length():
                fpos = frag.position() - block_pos
                fend = min(block_len, fpos + frag.length())
                if fend > fpos:
                    ffmt = frag.charFormat()
                    ffont = ffmt.font().resolve(default_font)
                    char_fonts.append((fpos, fend, ffont))
                    if ffmt.fontFixedPitch():
                        if spans and spans[-1][1] == fpos:
                            spans[-1] = (spans[-1][0], fend, spans[-1][2])
                        else:
                            spans.append((fpos, fend, ffont))
            iterator += 1
        if not spans or (len(spans) == 1 and spans[0][0] == 0 and spans[0][1] == block_len):
            block = block.next()
            continue
        cursor.setPosition(block_pos)
        in_table = cursor.currentTable() is not None
        if not in_table and len(spans) >= typography.INLINE_CODE_DENSE_COUNT:
            # Dense inline code uses ink only, so it needs no pill padding.
            block = block.next()
            continue
        pad_x = (ChatTextBrowser.INLINE_PILL_TABLE_PAD[0] if in_table
                 else ChatTextBrowser.INLINE_PILL_PROSE_PAD[0])
        needed = pad_x + clearance
        code_indices = {idx for b, e, _ in spans for idx in range(b, e)}

        def _font_at(offset: int) -> QFont:
            for s0, s1, f in char_fonts:
                if s0 <= offset < s1:
                    return f
            return default_font

        for b, e, code_font in spans:
            cm = _clean_metrics(code_font)
            # Right boundary: give real advance after the last glyph of the code span
            # when immediately followed by a non-whitespace neighbor.
            if e < block_len:
                next_ch = block_text[e]
                if not next_ch.isspace():
                    last_ch = block_text[e - 1]
                    nm = _clean_metrics(_font_at(e))
                    code_rsb = cm.horizontalAdvance(last_ch) - cm.tightBoundingRect(last_ch).right()
                    next_lsb = nm.tightBoundingRect(next_ch).left()
                    extra_r = needed - (code_rsb + next_lsb)
                    if extra_r > 0.25:
                        spacing_edits.append((block_pos + e - 1, extra_r))
            # Left boundary: give real advance after the immediately preceding
            # non-whitespace, non-code glyph so the pill's left cap stays symmetric.
            if b > 0 and (b - 1) not in code_indices:
                prev_ch = block_text[b - 1]
                if not prev_ch.isspace():
                    first_ch = block_text[b]
                    pm = _clean_metrics(_font_at(b - 1))
                    prev_rsb = pm.horizontalAdvance(prev_ch) - pm.tightBoundingRect(prev_ch).right()
                    code_lsb = cm.tightBoundingRect(first_ch).left()
                    extra_l = needed - (prev_rsb + code_lsb)
                    if extra_l > 0.25:
                        spacing_edits.append((block_pos + b - 1, extra_l))
        block = block.next()
    if not spacing_edits:
        return
    # If the same boundary char sits between two spans, keep the larger spacing.
    by_pos: dict[int, float] = {}
    for pos, spacing in spacing_edits:
        if spacing > by_pos.get(pos, 0.0):
            by_pos[pos] = spacing
    for pos, spacing in by_pos.items():
        fmt = QTextCharFormat()
        fmt.setFontLetterSpacingType(QFont.SpacingType.AbsoluteSpacing)
        fmt.setFontLetterSpacing(spacing)
        cursor.setPosition(pos)
        cursor.setPosition(pos + 1, QTextCursor.MoveMode.KeepAnchor)
        cursor.mergeCharFormat(fmt)
