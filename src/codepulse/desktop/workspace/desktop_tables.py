"""Content-aware, selectable tables: descriptions, comparisons and numeric data."""
from __future__ import annotations

import math
import re
from bisect import bisect_left
from html import escape
from dataclasses import dataclass

from PySide6.QtCore import QMimeData, QObject, QPointF, QRectF, Qt
from PySide6.QtGui import (
    QBrush, QColor, QFont, QFontMetricsF, QPainter, QTextBlockFormat, QTextCharFormat,
    QTextCursor, QTextFormat, QTextLength, QTextTable,
)
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import BUNDLED_FAMILY, text_brush

_STYLED_TABLE = QTextFormat.Property.UserProperty + 38
_TABLE_KIND = QTextFormat.Property.UserProperty + 39
_BASE_PADDING = QTextFormat.Property.UserProperty + 40
_INDEX_TEXT_WIDTH = QTextFormat.Property.UserProperty + 41
_COLUMN_WEIGHTS = QTextFormat.Property.UserProperty + 42
TABLE_CELL_BLOCK = QTextFormat.Property.UserProperty + 43
_COLUMN_MAX_WIDTHS = QTextFormat.Property.UserProperty + 44
_EXTRA_RIGHT_COLUMNS = QTextFormat.Property.UserProperty + 45
_EXPLICIT_ALIGNMENTS = QTextFormat.Property.UserProperty + 46
_PROSE_WIDTHS = QTextFormat.Property.UserProperty + 47
_PROSE_INSETS = QTextFormat.Property.UserProperty + 48
_INDEX_HEADERS = {'#', '序号', '编号', '序', 'no', 'no.', 'index'}
_NUMBER = re.compile(
    r'[¥￥$€£]?[+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*'
    r'(?:%|％|fps|[kmg]?hz|[kmgt]?i?b(?:/s|ps)?|[nμµm]?s|秒|分|分钟|h|小时|天|元|万|亿|次|个|人)?',
    re.I,
)


def is_quantity(value: str) -> bool:
    return bool(_NUMBER.fullmatch(value.strip().replace('\u202f', '')))


@dataclass(frozen=True)
class TableProfile:
    kind: str
    numeric_columns: tuple[int, ...]
    weights: tuple[float, ...]
    index_text_width: float = 0
    max_widths: tuple[float, ...] = ()
    prose_widths: tuple[tuple[float, ...], ...] = ()


def cell_text(cell):
    cursor = cell.firstCursorPosition()
    cursor.setPosition(cell.lastCursorPosition().position(), QTextCursor.MoveMode.KeepAnchor)
    return cursor.selectedText()


def _cell_line_width(cell, metrics):
    """Measure the widest single line in a cell, including inline-code pill inset."""
    best = 0.0
    cursor = cell.firstCursorPosition()
    end = cell.lastCursorPosition().position()
    while cursor.position() <= end:
        block = cursor.block()
        line_w = 0.0
        it = block.begin()
        while not it.atEnd():
            frag = it.fragment()
            if frag.isValid():
                text = frag.text()
                cf = frag.charFormat()
                fm = QFontMetricsF(cf.font()) if cf.fontFixedPitch() else metrics
                parts = re.split(r'[\r\n\u2028\u2029]', text)
                for idx, part in enumerate(parts):
                    if idx > 0:
                        best = max(best, line_w)
                        line_w = 0.0
                    if part:
                        line_w += fm.horizontalAdvance(part)
                if cf.fontFixedPitch() and text.strip():
                    # Inline code pills paint a generous horizontal capsule (~6.8px per side).
                    line_w += 15.0
            it += 1
        best = max(best, line_w)
        if not cursor.movePosition(QTextCursor.MoveOperation.NextBlock):
            break
    return best


def table_profile(table, metrics):
    """Infer only presentation from actual cells; never invent labels or values."""
    columns = [[cell_text(table.cellAt(row, column)).strip()
                for row in range(table.rows())] for column in range(table.columns())]
    numeric = []
    weights = []
    max_widths = []
    column_widths = []
    for column, values in enumerate(columns):
        populated = [value for value in values[1:] if value not in {'', '-', '—', '–', 'N/A'}]
        if populated and sum(map(is_quantity, populated)) / len(populated) >= .8:
            numeric.append(column)
        advances = [_cell_line_width(table.cellAt(row, column), metrics) for row in range(table.rows())]
        max_widths.append(max(advances, default=0.0))
        column_widths.append(tuple(advances))
        lengths = sorted(advances)
        typical = lengths[min(len(lengths) - 1, round((len(lengths) - 1) * .8))]
        weights.append(math.sqrt(max(metrics.height() * 3, min(typical, metrics.height() * 28))))
    # A row number is navigation, not a quantitative data series. Do not let
    # it turn an issue/fix list into a numeric report or share prose widths.
    index_text_width = 0
    if (len(columns) > 1 and columns[0][0].casefold() in _INDEX_HEADERS
            and all(not value or re.fullmatch(r'\d+', value) for value in columns[0][1:])):
        index_text_width = math.ceil(max(metrics.horizontalAdvance(value) for value in columns[0])) + 2
    data_columns = [column for column in numeric if column != 0 or not index_text_width]
    content_columns = table.columns() - bool(index_text_width)
    if index_text_width and len(data_columns) * 2 < content_columns:
        kind = 'numbered'
    elif table.columns() == 2:
        kind = 'description'
    elif len(data_columns) * 2 >= content_columns:
        kind = 'data'
    else:
        kind = 'comparison'
    if kind == 'description':
        ratio = min(.34, max(.22, weights[0] ** 2 / sum(weight ** 2 for weight in weights)))
        weights = [ratio, 1 - ratio]
    elif kind == 'comparison':
        # Short dimension names must not consume a third of a comparison.
        if max(len(value) for value in columns[0]) <= 12:
            first = min(.22, max(.13, weights[0] / sum(weights)))
            rest = sum(weights[1:])
            weights = [first] + [(1 - first) * weight / rest for weight in weights[1:]]
    # Reuse measured advances for small prose tables. Keep large reports on
    # the linear allocation path and avoid caching their cells in the document.
    prose = (kind in ('comparison', 'description') and len(columns) <= 6 and table.rows() <= 40
             and any(re.search(r'[一-鿿]', value) for values in columns for value in values))
    return TableProfile(kind, tuple(numeric), tuple(weights), index_text_width, tuple(max_widths),
                        tuple(column_widths) if prose else ())


def _extra_right_padding(h_padding):
    return max(8, round(h_padding * .85)) if h_padding > 6 else max(4, round(h_padding * .5))


def _detect_explicit_alignments(table):
    """Capture explicit Markdown column alignments before auto-styling runs."""
    cols = table.columns()
    sample_row = 1 if table.rows() > 1 else 0
    explicit = []
    for col in range(cols):
        align = table.cellAt(sample_row, col).firstCursorPosition().blockFormat().alignment()
        if align & Qt.AlignmentFlag.AlignHCenter:
            explicit.append('center')
        elif align & Qt.AlignmentFlag.AlignRight:
            explicit.append('right')
        else:
            explicit.append('left')
    return tuple(explicit)


def _resolve_column_alignments(table, profile, explicit):
    """Keep tables uniformly left-aligned; only auto-right-align trailing numeric series in data tables."""
    cols = table.columns()
    numeric_set = set(profile.numeric_columns)
    trailing_numeric = set()
    if profile.kind == 'data':
        for col in range(cols - 1, -1, -1):
            if col == 0 and profile.index_text_width:
                break
            if col in numeric_set:
                trailing_numeric.add(col)
            elif explicit[col] == 'right':
                continue
            else:
                break
    alignments = []
    for col in range(cols):
        if col == 0 and profile.index_text_width:
            alignments.append('center')
        elif explicit[col] in {'center', 'right'}:
            alignments.append(explicit[col])
        elif col in trailing_numeric:
            alignments.append('right')
        else:
            alignments.append('left')
    extra_right = tuple(
        col for col in range(cols - 1)
        if alignments[col] == 'right' and alignments[col + 1] == 'left'
    )
    return tuple(alignments), extra_right


def _balance_prose_columns(alloc, wrapping, widths, padding, em):
    """Try one small width transfer to avoid short last lines in prose cells."""
    def cost(column, change):
        room = max(1, alloc[column] + change - 2 * padding - 1)
        score = 0
        for advance in widths[column]:
            if advance > room:
                wraps = math.ceil(advance / room) - 1
                score += wraps + .5 * (advance - wraps * room < 2 * em)
        return score

    baseline = {col: cost(col, 0) for col in wrapping}
    best, transfer = 0, None
    for delta in (em * .5, em, em * 1.5):
        savings = {col: baseline[col] - cost(col, delta) for col in wrapping}
        for donor in wrapping:
            if alloc[donor] - delta < 2 * padding + 8 * em:
                continue
            loss = cost(donor, -delta) - baseline[donor]
            for receiver in wrapping:
                if receiver == donor:
                    continue
                gain = savings[receiver] - loss
                if gain > best:
                    best, transfer = gain, (donor, receiver, delta)
    if transfer:
        donor, receiver, delta = transfer
        alloc[donor] -= delta
        alloc[receiver] += delta


def _prose_insets(table, widths, constraints, inner, padding, em, alignments):
    """Avoid wrapping a single CJK character without inserting spaces or line breaks."""
    insets = []
    for col, advances in enumerate(widths):
        left = padding if col else min(5, padding)
        room = round(inner * constraints[col].rawValue() / 100) - left - padding
        if room < 3.5 * em or alignments[col] == 'center':
            continue
        for row, advance in enumerate(advances[1:], 1):
            # CJK line breaks leave up to one unused glyph per full line.
            # Inline code measurements also reserve both sides of the pill.
            full = max(1, math.floor(room / em)) * em
            lines = 2 if advance > room * 1.9 else 1
            overflow = advance - (room if lines == 1 else full * lines)
            if not 0 < overflow <= 1.75 * em:
                continue
            cell = table.cellAt(row, col)
            if not re.search(r'[一-鿿]{2}$', cell_text(cell)):
                continue
            if lines == 1 and overflow > em:
                first = cell.firstCursorPosition().block().begin().fragment()
                if not first.charFormat().fontFixedPitch():
                    continue
            # Recover a few pixels when a line almost fits. Otherwise leave
            # a short phrase on line two and avoid creating a third line.
            need = math.ceil(overflow) + 1
            if need <= padding - 4:
                inset = -need
            else:
                inset = min(round(1.5 * em / lines), math.floor(room - advance / (lines + 1) - em * .5))
                if inset < em * .5:
                    continue
            insets.append((row, col, inset))
    return tuple(insets)


def _column_constraints(
    weights, index_text_width, width, padding, max_widths=None, extra_right_columns=(), kind=None,
    prose_widths=(), em=0,
):
    n = len(weights)
    if n <= 0:
        return []
    width = max(1.0, float(width))
    if not max_widths or len(max_widths) != n:
        if index_text_width and n > 1:
            index_percent = min(90, (index_text_width + padding * 2) / width * 100)
            rest = sum(weights[1:])
            percentages = [index_percent] + [(100 - index_percent) * weight / rest for weight in weights[1:]]
        else:
            total = sum(weights)
            percentages = [weight / total * 100 for weight in weights]
        return [QTextLength(QTextLength.Type.PercentageLength, value) for value in percentages]

    extra_set = set(extra_right_columns or ())
    extra_pad = _extra_right_padding(padding)
    alloc = {}
    if index_text_width and n > 1:
        # Qt percentages refer to the entire frame, not the space remaining
        # after a fixed column. Reserve the index first, then share the rest.
        index_px = min(width * .9, index_text_width + padding * 2)
        alloc[0] = index_px
        cols = list(range(1, n))
        avail = max(1.0, width - index_px)
    else:
        cols = list(range(n))
        avail = width

    desired = {
        col: max(0.0, float(max_widths[col])) + padding * 2 + (extra_pad if col in extra_set else 0.0) + 4.0
        for col in cols
    }
    desired_total = sum(desired.values())
    if desired_total <= avail:
        surplus = avail - desired_total
        # Equal surplus per column produces uniform inter-column visual gaps and right margin.
        share = surplus / len(cols)
        for col in cols:
            alloc[col] = desired[col] + share
        # Keep 2-column key-value description tables from stretching a short label across half the card.
        if kind == 'description' and len(cols) == 2:
            key_cap = max(desired[cols[0]], avail * .32)
            if alloc[cols[0]] > key_cap:
                excess = alloc[cols[0]] - key_cap
                alloc[cols[0]] = key_cap
                alloc[cols[1]] += excess
    else:
        # Water-fill short columns at their natural single-line width so compact
        # metadata/counts never bloat or wrap, and share remaining space among wrapping prose.
        remaining = list(cols)
        budget = avail
        while remaining:
            fair = budget / len(remaining)
            settled = [col for col in remaining if desired[col] <= fair]
            if not settled:
                break
            for col in settled:
                alloc[col] = desired[col]
                budget -= desired[col]
            remaining = [col for col in remaining if col not in alloc]
        if remaining:
            rem_weight = sum(weights[col] for col in remaining)
            for col in remaining:
                alloc[col] = budget * weights[col] / rem_weight if rem_weight > 0 else budget / len(remaining)
            if prose_widths and len(remaining) > 1 and not extra_set:
                _balance_prose_columns(alloc, remaining, prose_widths, padding, em)

    px_widths = [max(1.0, alloc[col]) for col in range(n)]
    total_px = sum(px_widths)
    percentages = [px / total_px * 100.0 for px in px_widths]
    return [QTextLength(QTextLength.Type.PercentageLength, value) for value in percentages]


def table_kind(table):
    return table.format().property(_TABLE_KIND) or 'comparison'


def table_clipboard(table):
    """Offer both plain TSV and an HTML table for spreadsheet/document paste."""
    values = [[cell_text(table.cellAt(row, column)).replace('\u2029', '\n').replace('\u2028', '\n')
               for column in range(table.columns())] for row in range(table.rows())]
    mime = QMimeData()
    mime.setText('\n'.join('\t'.join(value.replace('\t', ' ').replace('\n', ' ') for value in row)
                           for row in values))
    rows = []
    for index, row in enumerate(values):
        tag = 'th' if index == 0 else 'td'
        rows.append('<tr>' + ''.join(f'<{tag}>' + escape(value).replace('\n', '<br>') + f'</{tag}>' for value in row) + '</tr>')
    mime.setHtml('<table>' + ''.join(rows) + '</table>')
    return mime


def strip_leading_empty_header_blocks(document):
    """Drop the spare empty block Qt's Markdown importer can inject into header cells after a fence."""
    for table in reversed(list(tables(document))):
        if table.rows() <= 0 or table.columns() <= 0:
            continue
        for column in reversed(range(table.columns())):
            cell = table.cellAt(0, column)
            cell_cursor = cell.firstCursorPosition()
            first_block = cell_cursor.block()
            if (not first_block.text()
                    and first_block.next().isValid()
                    and first_block.next().position() <= cell.lastCursorPosition().position()):
                cell_cursor.deleteChar()


def tables(document):
    pending = list(document.rootFrame().childFrames())
    while pending:
        frame = pending.pop(0)
        if isinstance(frame, QTextTable):
            yield frame
        pending.extend(frame.childFrames())


def _horizontal_padding(padding):
    return padding + (max(3, round(padding * .28)) if padding > 6 else 0)


def _apply_cell_padding(cell, v_padding, l_padding, r_padding=None):
    if r_padding is None:
        r_padding = l_padding
    cell_fmt = cell.format().toTableCellFormat()
    changed = (
        cell_fmt.topPadding() != v_padding
        or cell_fmt.bottomPadding() != v_padding
        or cell_fmt.leftPadding() != l_padding
        or cell_fmt.rightPadding() != r_padding
    )
    if changed:
        cell_fmt.setTopPadding(v_padding)
        cell_fmt.setBottomPadding(v_padding)
        cell_fmt.setLeftPadding(l_padding)
        cell_fmt.setRightPadding(r_padding)
        cell.setFormat(cell_fmt)


def style_tables(document, font, width=None):
    """Keep Qt's text layout, selection and wrapping; replace its default grid."""
    metrics = QFontMetricsF(font)
    base_px = font.pixelSize() if font.pixelSize() > 0 else max(12, round(metrics.height() * .7))
    # A secondary reading scale, independent of the number of columns and
    # viewport. Explicit code spans retain their own monospace metrics.
    cell_px = max(12, round(base_px * .90))
    cell_font = QFont(font)
    cell_font.setPixelSize(cell_px)
    cell_metrics = QFontMetricsF(cell_font)
    body_style = QTextCharFormat()
    body_style.setProperty(QTextFormat.Property.FontPixelSize, cell_px)
    # Windows NotoSansSC-VF renders weight 600 as Thin (100); always pin native Bold (700).
    header_style = QTextCharFormat(body_style)
    header_style.setForeground(text_brush(theme.token_color('ink_soft')))
    header_style.setFontStyleName('')
    header_style.setFontWeight(700)
    align_map = {
        'left': Qt.AlignmentFlag.AlignLeft,
        'center': Qt.AlignmentFlag.AlignHCenter,
        'right': Qt.AlignmentFlag.AlignRight,
    }
    target_width = float(width) if (width is not None and width > 0) else document.textWidth()
    for table in tables(document):
        profile = table_profile(table, cell_metrics)
        fmt = table.format()
        stored_explicit = fmt.property(_EXPLICIT_ALIGNMENTS)
        if fmt.property(_STYLED_TABLE) and stored_explicit and len(stored_explicit) == table.columns():
            explicit = tuple(stored_explicit)
        else:
            explicit = _detect_explicit_alignments(table)
        col_alignments, extra_right_columns = _resolve_column_alignments(table, profile, explicit)
        extra_right_set = set(extra_right_columns)
        fmt.setProperty(_STYLED_TABLE, True)
        fmt.setProperty(_TABLE_KIND, profile.kind)
        fmt.setProperty(_INDEX_TEXT_WIDTH, profile.index_text_width)
        fmt.setProperty(_COLUMN_WEIGHTS, profile.weights)
        fmt.setProperty(_COLUMN_MAX_WIDTHS, profile.max_widths)
        fmt.setProperty(_PROSE_WIDTHS, profile.prose_widths)
        fmt.setProperty(_PROSE_INSETS, ())
        fmt.setProperty(_EXTRA_RIGHT_COLUMNS, extra_right_columns)
        fmt.setProperty(_EXPLICIT_ALIGNMENTS, explicit)
        # CJK faces already include more leading in the line box. Keep the
        # surrounding padding tied to the chosen size across font changes.
        base_padding = max(11, round(base_px * .82))
        padding = base_padding
        h_padding = _horizontal_padding(padding)
        inner_width = target_width - document.documentMargin() * 2 if target_width > 0 else 640
        if target_width > 0:
            room = target_width / max(1, table.columns())
            padding = max(4, min(base_padding, round((room - metrics.height() * 3) / 2)))
            h_padding = _horizontal_padding(padding)
            if profile.max_widths and profile.kind in ('comparison', 'description'):
                spare = (inner_width - sum(profile.max_widths)) / len(profile.max_widths) - 4
                gutter = max(5, min(round(base_padding * .75), round(room / 14)))
                h_padding = min(h_padding, max(gutter, math.floor(spare / 2)))
        extra_right = _extra_right_padding(h_padding)
        fmt.setProperty(_BASE_PADDING, base_padding)
        fmt.setBorder(0)
        fmt.setCellSpacing(0)
        fmt.setCellPadding(padding)
        fmt.setTopMargin(max(14, round(metrics.height() * .75)))
        fmt.setBottomMargin(max(10, round(metrics.height() * .5)))
        fmt.setWidth(QTextLength(QTextLength.Type.PercentageLength, 100))
        fmt.setColumnWidthConstraints(_column_constraints(
            profile.weights, profile.index_text_width, inner_width if inner_width > 0 else 640, h_padding,
            profile.max_widths, extra_right_columns, profile.kind, profile.prose_widths, cell_px))
        fmt.setHeaderRowCount(1)
        fmt.setBackground(QBrush(Qt.BrushStyle.NoBrush))
        table.setFormat(fmt)
        for row in range(table.rows()):
            for column in range(table.columns()):
                cell = table.cellAt(row, column)
                cell_fmt = cell.format().toTableCellFormat()
                cell_fmt.setBorder(0)
                cell_fmt.setBackground(QBrush(Qt.BrushStyle.NoBrush))
                cell_fmt.setVerticalAlignment(QTextCharFormat.VerticalAlignment.AlignMiddle)
                cell_fmt.setTopPadding(padding)
                cell_fmt.setBottomPadding(padding)
                cell_fmt.setLeftPadding(min(5, h_padding) if column == 0 and not profile.index_text_width else h_padding)
                cell_fmt.setRightPadding(h_padding + (extra_right if column in extra_right_set else 0))
                cell.setFormat(cell_fmt)
                target_align = align_map[col_alignments[column]]
                cursor = cell.firstCursorPosition()
                while cursor.position() <= cell.lastCursorPosition().position():
                    block = cursor.block()
                    layout = block.blockFormat()
                    layout.setTopMargin(0)
                    layout.setBottomMargin(0)
                    # MinimumHeight places extra leading strictly above glyphs, pushing
                    # short labels toward the bottom border of each row.
                    if row and (len(block.text()) >= 18 or '\u2028' in block.text()):
                        layout.setLineHeight(116, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
                    else:
                        layout.setLineHeight(100, QTextBlockFormat.LineHeightTypes.SingleHeight.value)
                    layout.setNonBreakableLines(False)
                    layout.setProperty(TABLE_CELL_BLOCK, True)
                    v_align = layout.alignment() & Qt.AlignmentFlag.AlignVertical_Mask
                    layout.setAlignment(target_align | v_align)
                    cursor.setBlockFormat(layout)
                    # Merge only size/heading attributes. Preserve anchors, emphasis
                    # and the special spacing used by monospace code runs.
                    runs = []
                    it = block.begin()
                    while not it.atEnd():
                        frag = it.fragment()
                        if frag.isValid() and not frag.charFormat().fontFixedPitch():
                            style = body_style if row or frag.charFormat().isAnchor() else header_style
                            runs.append((frag.position(), frag.length(), style))
                        it += 1
                    span = QTextCursor(block)
                    for pos, length, style in runs:
                        span.setPosition(pos)
                        span.setPosition(pos + length, QTextCursor.MoveMode.KeepAnchor)
                        span.mergeCharFormat(style)
                    if not cursor.movePosition(QTextCursor.MoveOperation.NextBlock):
                        break
    if target_width > 0:
        reflow_tables(document, target_width, font)


def reflow_tables(document, width, font):
    """Reduce padding, rather than font size, when columns have less room."""
    if getattr(document, '_codepulse_live_resize', False):
        return
    cache = getattr(document, '_codepulse_table_paint_geometry', None)
    if cache is not None and cache.frames == []:
        return
    key = (document.revision(), width, font.key())
    if getattr(document, '_codepulse_reflow_key', None) == key:
        return
    if not document.rootFrame().childFrames():
        document._codepulse_reflow_key = key
        return
    em = QFontMetricsF(font).height()
    for table in tables(document):
        fmt = table.format()
        if not fmt.property(_STYLED_TABLE):
            continue
        base = fmt.property(_BASE_PADDING)
        room = width / max(1, table.columns())
        padding = max(4, min(base, round((room - em * 3) / 2)))
        h_padding = _horizontal_padding(padding)
        max_widths = fmt.property(_COLUMN_MAX_WIDTHS)
        if max_widths and fmt.property(_TABLE_KIND) in ('comparison', 'description'):
            # Reclaim horizontal space before wrapping prose. Keep vertical
            # breathing room even when the window is too narrow for one line.
            inner = width - document.documentMargin() * 2
            spare = (inner - sum(max_widths)) / len(max_widths) - 4
            gutter = max(5, min(round(base * .75), round(room / 14)))
            h_padding = min(h_padding, max(gutter, math.floor(spare / 2)))
        extra_right_columns = tuple(fmt.property(_EXTRA_RIGHT_COLUMNS) or ())
        extra_right_set = set(extra_right_columns)
        extra_right = _extra_right_padding(h_padding)
        right_mismatch = any(
            table.cellAt(0, col).format().toTableCellFormat().rightPadding()
            != h_padding + (extra_right if col in extra_right_set else 0)
            for col in range(table.columns())
        )
        changed = fmt.cellPadding() != padding or right_mismatch
        repad = changed
        insets = ()
        alignments = fmt.property(_EXPLICIT_ALIGNMENTS)
        if fmt.property(_INDEX_TEXT_WIDTH) or max_widths:
            inner = width - document.documentMargin() * 2
            prose = fmt.property(_PROSE_WIDTHS)
            base_px = font.pixelSize() if font.pixelSize() > 0 else max(12, round(QFontMetricsF(font).height() * .7))
            cell_px = max(12, round(base_px * .90))
            constraints = _column_constraints(
                fmt.property(_COLUMN_WEIGHTS), fmt.property(_INDEX_TEXT_WIDTH),
                inner, h_padding, max_widths, extra_right_columns, fmt.property(_TABLE_KIND), prose, cell_px)
            existing = fmt.columnWidthConstraints()
            if (len(existing) != len(constraints)
                    or any(abs(a.rawValue() - b.rawValue()) * max(1.0, width) / 100.0 >= 1.0
                           for a, b in zip(existing, constraints))):
                fmt.setColumnWidthConstraints(constraints)
                changed = True
            if prose and not extra_right_columns:
                insets = _prose_insets(table, prose, fmt.columnWidthConstraints(), inner,
                                       h_padding, cell_px, alignments)
        if repad or insets != (fmt.property(_PROSE_INSETS) or ()):
            fmt.setCellPadding(padding)
            fmt.setProperty(_PROSE_INSETS, insets)
            adjust = {(i, j): delta for i, j, delta in insets}
            for row in range(table.rows()):
                for column in range(table.columns()):
                    delta = adjust.get((row, column), 0)
                    left = min(5, h_padding) if column == 0 and not fmt.property(_INDEX_TEXT_WIDTH) else h_padding
                    right = h_padding + (extra_right if column in extra_right_set else 0)
                    if delta and alignments[column] == 'right':
                        left += delta
                    else:
                        right += delta
                    _apply_cell_padding(
                        table.cellAt(row, column), padding, left, right,
                    )
            changed = True
        if changed:
            table.setFormat(fmt)
    document._codepulse_reflow_key = (document.revision(), width, font.key())


def table_geometry(document, table):
    """Use laid-out cell bounds so font and viewport changes need no fixed sizes."""
    layout = document.documentLayout()
    padding = table.format().cellPadding()
    h_padding = _horizontal_padding(padding)
    xs, ys, right, bottom = [], [], 0., 0.
    for column in range(table.columns()):
        cell_fmt = table.cellAt(0, column).format().toTableCellFormat()
        l_pad = cell_fmt.leftPadding() if cell_fmt.hasProperty(QTextFormat.Property.TableCellLeftPadding) else h_padding
        r_pad = cell_fmt.rightPadding() if cell_fmt.hasProperty(QTextFormat.Property.TableCellRightPadding) else h_padding
        rect = layout.blockBoundingRect(table.cellAt(0, column).firstCursorPosition().block())
        xs.append(rect.left() - l_pad)
        right = max(right, rect.right() + r_pad)
    for row in range(table.rows()):
        top = float('inf')
        for column in range(table.columns()):
            cell = table.cellAt(row, column)
            first = layout.blockBoundingRect(cell.firstCursorPosition().block())
            last = layout.blockBoundingRect(cell.lastCursorPosition().block())
            top = min(top, first.top() - padding)
            bottom = max(bottom, last.bottom() + padding)
        ys.append(top)
    # blockBoundingRect excludes the leading of MinimumHeight text lines.
    # The frame size includes that space, especially below the final row.
    frame = layout.frameBoundingRect(table)
    content_height = frame.height() - table.format().topMargin() - table.format().bottomMargin()
    right = max(right, xs[0] + frame.width())
    # Qt rounds percentage column widths individually, so their sum can exceed
    # the text column by a pixel. Keep the horizontal separators inside that column.
    if document.textWidth() > 0:
        right = min(right, document.textWidth() - document.documentMargin())
    return QRectF(xs[0], ys[0], max(0, right - xs[0]),
                  max(bottom - ys[0], content_height)), xs[1:], ys[1:]


class _TablePaintGeometry(QObject):
    """Cache cell measurements for painting, owned and invalidated by the document."""

    def __init__(self, document):
        super().__init__(document)
        self.entries = {}
        self.key = None
        self.layout = None
        self.frames = None
        document.contentsChanged.connect(self.invalidate)
        document.documentLayoutChanged.connect(self.bind_layout)
        self.bind_layout()

    def invalidate(self, *_):
        self.entries.clear()
        self.key = None
        self.frames = None

    def bind_layout(self):
        if self.layout is not None and isValid(self.layout):
            self.layout.documentSizeChanged.disconnect(self.invalidate)
            self.layout.updateBlock.disconnect(self.invalidate)
        self.layout = self.parent().documentLayout()
        self.layout.documentSizeChanged.connect(self.invalidate)
        self.layout.updateBlock.connect(self.invalidate)
        self.invalidate()

    def prepare(self, document):
        # Width/default font can change without editing document contents.
        key = (document.revision(), document.textWidth(), document.documentMargin(),
               document.pageSize(), document.defaultFont().key())
        if key != self.key:
            self.invalidate()
            self.key = key
        return key

    def visible_tables(self, document, clip):
        self.prepare(document)
        if self.frames is None:
            frames = []
            for table in tables(document):
                if table.format().property(_STYLED_TABLE):
                    fmt = table.format()
                    pad = fmt.cellPadding() + 4
                    rows = table.rows()
                    cols = table.columns()
                    if rows > 0 and cols > 0:
                        top_y = min(
                            self.layout.blockBoundingRect(
                                table.cellAt(0, col).firstCursorPosition().block()
                            ).top()
                            for col in range(cols)
                        )
                        bottom_y = max(
                            self.layout.blockBoundingRect(
                                table.cellAt(rows - 1, col).lastCursorPosition().block()
                            ).bottom()
                            for col in range(cols)
                        )
                        bounds = QRectF(
                            0.0,
                            top_y - pad - fmt.topMargin(),
                            max(1.0, document.textWidth() if document.textWidth() > 0 else 10000.0),
                            max(1.0, bottom_y - top_y + pad * 2 + fmt.topMargin() + fmt.bottomMargin()),
                        )
                    else:
                        bounds = self.layout.frameBoundingRect(table).adjusted(-pad, -pad, pad, pad)
                    frames.append((bounds, table))
            frames.sort(key=lambda item: item[0].top())
            # Prefix maxima also handle nested tables whose vertical ranges
            # overlap; sorting only by their bottoms would lose parent tables.
            bottoms, end = [], float('-inf')
            for bounds, _ in frames:
                end = max(end, bounds.bottom())
                bottoms.append(end)
            self.frames, self.bottoms = frames, bottoms
        first = bisect_left(self.bottoms, clip.top())
        for index in range(first, len(self.frames)):
            bounds, table = self.frames[index]
            if bounds.top() > clip.bottom():
                break
            if bounds.intersects(clip):
                yield table

    def geometry(self, document, table):
        key = self.prepare(document)
        position = table.firstPosition()
        if position not in self.entries:
            result = table_geometry(document, table)
            self.entries[position] = result
            self.key = key
        rect, columns, rows = self.entries[position]
        return QRectF(rect), columns, rows


def paint_tables(browser, painter, clip=None):
    document = browser.document()
    cache = getattr(document, '_codepulse_table_paint_geometry', None)
    if cache is None:
        cache = document._codepulse_table_paint_geometry = _TablePaintGeometry(document)
    offset = QPointF(-browser.horizontalScrollBar().value(), -browser.verticalScrollBar().value())
    clip = QRectF(browser.viewport().rect() if clip is None else clip)
    # A reply spans its whole document; the paint event (including QWidget.grab)
    # supplies the real damaged slice, unlike the huge inner viewport rect.
    for table in cache.visible_tables(document, clip.translated(-offset)):
        rect, columns, rows = cache.geometry(document, table)
        rect.translate(offset)
        # A hidden scrollbar may still move by Qt's column-rounding overflow.
        # Clamp only when no horizontal scroll is active; otherwise preserve the
        # scrolled geometry so Qt's clip hides off-screen borders cleanly.
        if (browser.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
                or browser.horizontalScrollBar().maximum() == 0):
            rect.setLeft(max(rect.left(), 0.))
            rect.setRight(min(rect.right(), float(browser.viewport().width())))
        if not rect.intersects(clip):
            continue
        card_rect, ratio = theme._snapped_surface_rect(painter, rect)
        painter.save()
        # The rectangular background is already device-aligned. Subpixel
        # coverage otherwise varies by one alpha level with scroll position.
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        body_token = 'table_bg' if theme.animation_enabled() else 'canvas'
        painter.fillRect(card_rect, theme.token_color(body_token))
        hairline = 1.0 / ratio
        header_rule = QColor(theme.token_color('border'))
        header_rule.setAlpha(215 if theme.animation_enabled() else 220)
        row_rule = QColor(theme.token_color('border'))
        row_rule.setAlpha(180 if theme.is_dark() else 145)
        painter.setPen(Qt.PenStyle.NoPen)
        for index, y in enumerate(rows):
            rule_y = round((y + offset.y()) * ratio) / ratio
            painter.fillRect(QRectF(card_rect.left(), rule_y, card_rect.width(), hairline),
                             header_rule if index == 0 else row_rule)
        painter.restore()
