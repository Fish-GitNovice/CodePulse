"""Content-aware, selectable tables: descriptions, comparisons and numeric data."""
from __future__ import annotations

import math
import re
from html import escape
from dataclasses import dataclass

from PySide6.QtCore import QMimeData, QPointF, QRectF, Qt
from PySide6.QtGui import QBrush, QFontMetricsF, QPainterPath, QPen, QTextCursor, QTextFormat, QTextLength, QTextTable

from . import desktop_theme as theme

_ROUNDED_TABLE = QTextFormat.Property.UserProperty + 38
_TABLE_KIND = QTextFormat.Property.UserProperty + 39
_BASE_PADDING = QTextFormat.Property.UserProperty + 40
_NUMBER = re.compile(r'^[¥￥$€£]?[+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*(?:%|％|ms|s|秒|分|分钟|h|小时|天|元|万|亿|KB|MB|GB|TB|次|个|人)?$', re.I)


@dataclass(frozen=True)
class TableProfile:
    kind: str
    numeric_columns: tuple[int, ...]
    weights: tuple[float, ...]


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
    if table.columns() == 2:
        kind = 'description'
    elif len(numeric) >= max(1, table.columns() // 2):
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
    return TableProfile(kind, tuple(numeric), tuple(weights))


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
        total = sum(profile.weights)
        fmt = table.format()
        fmt.setProperty(_ROUNDED_TABLE, True)
        fmt.setProperty(_TABLE_KIND, profile.kind)
        padding = max(8, round(metrics.height() * (.4 if profile.kind == 'data' else .6)))
        fmt.setProperty(_BASE_PADDING, padding)
        fmt.setBorder(0)
        fmt.setCellSpacing(0)
        fmt.setCellPadding(padding)
        fmt.setTopMargin(max(12, round(metrics.height() * .7)))
        fmt.setBottomMargin(max(8, round(metrics.height() * .4)))
        fmt.setWidth(QTextLength(QTextLength.Type.PercentageLength, 100))
        fmt.setColumnWidthConstraints([
            QTextLength(QTextLength.Type.PercentageLength, weight / total * 100)
            for weight in profile.weights
        ])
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
                    if column in profile.numeric_columns:
                        if not layout.alignment() & Qt.AlignmentFlag.AlignHCenter:
                            layout.setAlignment(Qt.AlignmentFlag.AlignRight)
                    cursor.setBlockFormat(layout)
                    if not cursor.movePosition(QTextCursor.MoveOperation.NextBlock):
                        break


def reflow_tables(document, width, font):
    """Reduce padding, rather than font size, when columns have less room."""
    em = QFontMetricsF(font).height()
    for table in tables(document):
        fmt = table.format()
        if not fmt.property(_ROUNDED_TABLE):
            continue
        base = fmt.property(_BASE_PADDING)
        room = width / max(1, table.columns())
        padding = max(4, min(base, round((room - em * 3) / 2)))
        if fmt.cellPadding() != padding:
            fmt.setCellPadding(padding)
            table.setFormat(fmt)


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


def paint_tables(browser, painter):
    document = browser.document()
    offset = QPointF(-browser.horizontalScrollBar().value(), -browser.verticalScrollBar().value())
    for table in tables(document):
        if not table.format().property(_ROUNDED_TABLE):
            continue
        rect, columns, rows = table_geometry(document, table)
        rect.translate(offset)
        # A hidden scrollbar may still move by Qt's column-rounding overflow.
        # Inset both visible edges before stroking, including that tiny offset.
        rect.setLeft(max(rect.left(), 0.))
        rect.setRight(min(rect.right(), float(browser.viewport().width())))
        rect.adjust(.5, .5, -.5, -.5)
        if not rect.intersects(QRectF(browser.viewport().rect())):
            continue
        path = QPainterPath()
        kind = table_kind(table)
        radius = 8 if kind == 'data' else 14
        path.addRoundedRect(rect, radius, radius)
        painter.save()
        painter.setClipPath(path)
        painter.fillPath(path, theme.token_color('canvas'))
        header_bottom = rows[0] + offset.y() if rows else rect.bottom()
        if kind != 'description':
            painter.fillRect(QRectF(rect.left(), rect.top(), rect.width(), header_bottom - rect.top()), theme.token_color('sheet_alt'))
        if kind == 'data':
            boundaries = [header_bottom] + [y + offset.y() for y in rows[1:]] + [rect.bottom()]
            for index in range(1, len(boundaries) - 1, 2):
                painter.fillRect(QRectF(rect.left(), boundaries[index], rect.width(), boundaries[index + 1] - boundaries[index]), theme.token_color('sheet_alt'))
        painter.setPen(QPen(theme.token_color('border'), 1))
        if kind == 'comparison':
            for x in columns:
                painter.drawLine(QPointF(x + offset.x(), rect.top()), QPointF(x + offset.x(), rect.bottom()))
        for y in rows:
            painter.drawLine(QPointF(rect.left(), y + offset.y()), QPointF(rect.right(), y + offset.y()))
        painter.restore()
        painter.setPen(QPen(theme.token_color('border'), 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if kind != 'description':
            painter.drawPath(path)
