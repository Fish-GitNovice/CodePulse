"""Content-aware, selectable tables: descriptions, comparisons and numeric data."""
from __future__ import annotations

import math
import re
from bisect import bisect_left
from html import escape
from dataclasses import dataclass

from PySide6.QtCore import QMimeData, QObject, QPointF, QRectF, Qt
from PySide6.QtGui import QBrush, QFontMetricsF, QPainterPath, QPen, QTextCursor, QTextFormat, QTextLength, QTextTable
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_theme as theme

_ROUNDED_TABLE = QTextFormat.Property.UserProperty + 38
_TABLE_KIND = QTextFormat.Property.UserProperty + 39
_BASE_PADDING = QTextFormat.Property.UserProperty + 40
_INDEX_TEXT_WIDTH = QTextFormat.Property.UserProperty + 41
_COLUMN_WEIGHTS = QTextFormat.Property.UserProperty + 42
_INDEX_HEADERS = {'#', '序号', '编号', '序', 'no', 'no.', 'index'}
_NUMBER = re.compile(r'^[¥￥$€£]?[+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*(?:%|％|ms|s|秒|分|分钟|h|小时|天|元|万|亿|KB|MB|GB|TB|次|个|人)?$', re.I)


@dataclass(frozen=True)
class TableProfile:
    kind: str
    numeric_columns: tuple[int, ...]
    weights: tuple[float, ...]
    index_text_width: float = 0


def cell_text(cell):
    cursor = cell.firstCursorPosition()
    cursor.setPosition(cell.lastCursorPosition().position(), QTextCursor.MoveMode.KeepAnchor)
    return cursor.selectedText()


def table_profile(table, metrics):
    """Infer only presentation from actual cells; never invent labels or values."""
    columns = [[cell_text(table.cellAt(row, column)).strip()
                for row in range(table.rows())] for column in range(table.columns())]
    numeric = []
    weights = []
    for column, values in enumerate(columns):
        populated = [value for value in values[1:] if value not in {'', '-', '—', '–', 'N/A'}]
        if populated and sum(bool(_NUMBER.fullmatch(value.replace('\u202f', ''))) for value in populated) / len(populated) >= .8:
            numeric.append(column)
        lengths = sorted(metrics.horizontalAdvance(value) for value in values)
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
    return TableProfile(kind, tuple(numeric), tuple(weights), index_text_width)


def _column_constraints(weights, index_text_width, width, padding):
    if index_text_width:
        # Qt percentages refer to the entire frame, not the space remaining
        # after a fixed column. Reserve the index first, then share the rest.
        index_percent = min(90, (index_text_width + padding * 2) / max(1, width) * 100)
        rest = sum(weights[1:])
        percentages = [index_percent] + [(100 - index_percent) * weight / rest for weight in weights[1:]]
    else:
        total = sum(weights)
        percentages = [weight / total * 100 for weight in weights]
    return [QTextLength(QTextLength.Type.PercentageLength, value) for value in percentages]


def table_kind(table):
    return table.format().property(_TABLE_KIND) or 'comparison'


def table_clipboard(table):
    """Offer both plain TSV and an HTML table for spreadsheet/document paste."""
    values = [[cell_text(table.cellAt(row, column)).replace('\u2029', '\n')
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


def tables(document):
    pending = list(document.rootFrame().childFrames())
    while pending:
        frame = pending.pop(0)
        if isinstance(frame, QTextTable):
            yield frame
        pending.extend(frame.childFrames())


def style_tables(document, font):
    """Keep Qt's text layout, selection and wrapping; replace its default grid."""
    metrics = QFontMetricsF(font)
    for table in tables(document):
        profile = table_profile(table, metrics)
        fmt = table.format()
        fmt.setProperty(_ROUNDED_TABLE, True)
        fmt.setProperty(_TABLE_KIND, profile.kind)
        fmt.setProperty(_INDEX_TEXT_WIDTH, profile.index_text_width)
        fmt.setProperty(_COLUMN_WEIGHTS, profile.weights)
        padding = max(8, round(metrics.height() * (.4 if profile.kind == 'data' else .6)))
        fmt.setProperty(_BASE_PADDING, padding)
        fmt.setBorder(0)
        fmt.setCellSpacing(0)
        fmt.setCellPadding(padding)
        fmt.setTopMargin(max(12, round(metrics.height() * .7)))
        fmt.setBottomMargin(max(8, round(metrics.height() * .4)))
        fmt.setWidth(QTextLength(QTextLength.Type.PercentageLength, 100))
        width = document.textWidth() - document.documentMargin() * 2
        fmt.setColumnWidthConstraints(_column_constraints(
            profile.weights, profile.index_text_width, width if width > 0 else 640, padding))
        fmt.setHeaderRowCount(1)
        fmt.setBackground(QBrush(Qt.BrushStyle.NoBrush))
        table.setFormat(fmt)
        for row in range(table.rows()):
            for column in range(table.columns()):
                cell = table.cellAt(row, column)
                cell_fmt = cell.format().toTableCellFormat()
                cell_fmt.setBorder(0)
                cell_fmt.setBackground(QBrush(Qt.BrushStyle.NoBrush))
                cell.setFormat(cell_fmt)
                cursor = cell.firstCursorPosition()
                while cursor.position() <= cell.lastCursorPosition().position():
                    block = cursor.block()
                    layout = block.blockFormat()
                    layout.setTopMargin(0)
                    layout.setBottomMargin(0)
                    layout.setNonBreakableLines(False)
                    if column == 0 and profile.index_text_width:
                        layout.setAlignment(Qt.AlignmentFlag.AlignHCenter)
                    elif column in profile.numeric_columns:
                        if not layout.alignment() & Qt.AlignmentFlag.AlignHCenter:
                            layout.setAlignment(Qt.AlignmentFlag.AlignRight)
                    cursor.setBlockFormat(layout)
                    if not cursor.movePosition(QTextCursor.MoveOperation.NextBlock):
                        break
    if document.textWidth() > 0:
        reflow_tables(document, document.textWidth(), font)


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
        if not fmt.property(_ROUNDED_TABLE):
            continue
        base = fmt.property(_BASE_PADDING)
        room = width / max(1, table.columns())
        padding = max(4, min(base, round((room - em * 3) / 2)))
        changed = fmt.cellPadding() != padding
        if changed:
            fmt.setCellPadding(padding)
        if fmt.property(_INDEX_TEXT_WIDTH):
            constraints = _column_constraints(
                fmt.property(_COLUMN_WEIGHTS), fmt.property(_INDEX_TEXT_WIDTH),
                width - document.documentMargin() * 2, padding)
            existing = fmt.columnWidthConstraints()
            if (len(existing) != len(constraints)
                    or any(abs(a.rawValue() - b.rawValue()) * max(1.0, width) / 100.0 >= 1.0
                           for a, b in zip(existing, constraints))):
                fmt.setColumnWidthConstraints(constraints)
                changed = True
        if changed:
            table.setFormat(fmt)
    document._codepulse_reflow_key = (document.revision(), width, font.key())


def table_geometry(document, table):
    """Use laid-out cell bounds so font and viewport changes need no fixed sizes."""
    layout = document.documentLayout()
    padding = table.format().cellPadding()
    xs, ys, right, bottom = [], [], 0., 0.
    for column in range(table.columns()):
        rect = layout.blockBoundingRect(table.cellAt(0, column).firstCursorPosition().block())
        xs.append(rect.left() - padding)
        right = max(right, rect.right() + padding)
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
    # the text column by a pixel. Keep the outer stroke inside that column.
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
                if table.format().property(_ROUNDED_TABLE):
                    fmt = table.format()
                    pad = fmt.cellPadding() + 4
                    rows = table.rows()
                    cols = table.columns()
                    if rows > 0 and cols > 0:
                        first_b = table.cellAt(0, 0).firstCursorPosition().block()
                        last_b = table.cellAt(rows - 1, cols - 1).lastCursorPosition().block()
                        r0 = self.layout.blockBoundingRect(first_b)
                        r1 = self.layout.blockBoundingRect(last_b)
                        bounds = QRectF(
                            0.0,
                            r0.top() - pad - fmt.topMargin(),
                            max(1.0, document.textWidth() if document.textWidth() > 0 else 10000.0),
                            max(1.0, r1.bottom() - r0.top() + pad * 2 + fmt.topMargin() + fmt.bottomMargin()),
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
        # Inset both visible edges before stroking, including that tiny offset.
        rect.setLeft(max(rect.left(), 0.))
        rect.setRight(min(rect.right(), float(browser.viewport().width())))
        rect.adjust(.5, .5, -.5, -.5)
        if not rect.intersects(clip):
            continue
        path = QPainterPath()
        kind = table_kind(table)
        radius = 8 if kind == 'data' else 14
        path.addRoundedRect(rect, radius, radius)
        painter.save()
        painter.setClipPath(path)
        painter.fillPath(path, theme.token_color('table_bg' if theme.animation_enabled() else 'canvas'))
        header_bottom = rows[0] + offset.y() if rows else rect.bottom()
        if kind != 'description':
            painter.fillRect(QRectF(rect.left(), rect.top(), rect.width(), header_bottom - rect.top()), theme.token_color('table_header' if theme.animation_enabled() else 'sheet_alt'))
        if kind == 'data':
            boundaries = [header_bottom] + [y + offset.y() for y in rows[1:]] + [rect.bottom()]
            for index in range(1, len(boundaries) - 1, 2):
                painter.fillRect(QRectF(rect.left(), boundaries[index], rect.width(), boundaries[index + 1] - boundaries[index]), theme.token_color('table_header' if theme.animation_enabled() else 'sheet_alt'))
        painter.setPen(theme.border_pen('border_strong'))
        if kind == 'comparison':
            for x in columns:
                painter.drawLine(QPointF(x + offset.x(), rect.top()), QPointF(x + offset.x(), rect.bottom()))
        for y in rows:
            painter.drawLine(QPointF(rect.left(), y + offset.y()), QPointF(rect.right(), y + offset.y()))
        painter.restore()
        if kind != 'description' or theme.animation_enabled():
            # 框线走内侧：填充与裁剪用 path（含 .5 内缩的版面），描边单独吸到
            # 设备像素网格上，1 物理像素整格落在表格里侧。
            theme.paint_outline(painter, rect, radius, "border_strong")
