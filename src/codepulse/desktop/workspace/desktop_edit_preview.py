"""Inline snapshots of the exact text changed by a file tool call."""
import difflib
import math
from pathlib import PurePosixPath

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFontMetricsF, QPainter, QTextCursor, QTextFormat, QTextOption
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QSizePolicy, QTextEdit, QVBoxLayout

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.workspace.desktop_diff import DiffStatsLabel
from codepulse.desktop.workspace.desktop_file_preview import LineNumbers, NumberedCode
from codepulse.desktop.theme.desktop_scrollbars import install_reveal_scrollbars
from codepulse.desktop.theme.desktop_typography import text_font


PREVIEW_FONT_SIZE = 13
PREVIEW_STATS_SIZE = 11


def diff_background(kind, *, emphasis=False):
    palette = ({'added': ('#193127', '#2c5140'), 'removed': ('#352126', '#603038')}
               if theme.is_dark() else
               {'added': ('#eef8f1', '#cfead8'), 'removed': ('#fff0f0', '#f5d1d3')})
    return QColor(palette[kind][int(emphasis)])


def inline_changes(rows, kinds):
    """Bound character comparisons to replacement lines, never entire files."""
    index = 0
    budget = 16000
    while index < len(rows):
        if kinds[index] != 'removed':
            index += 1
            continue
        first = index
        while index < len(rows) and kinds[index] == 'removed':
            index += 1
        inserted = index
        while index < len(rows) and kinds[index] == 'added':
            index += 1
        for old_index, new_index in zip(range(first, inserted), range(inserted, index)):
            old, new = rows[old_index][1], rows[new_index][1]
            budget -= len(old) + len(new)
            if budget < 0:
                return
            if max(len(old), len(new)) > 2000:
                continue
            ranges = {old_index: [], new_index: []}
            for tag, i, j, a, b in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
                if tag == 'equal':
                    continue
                if j > i:
                    ranges[old_index].append((i, j))
                if b > a:
                    ranges[new_index].append((a, b))
            for row_index, text in ((old_index, old), (new_index, new)):
                merged = []
                for start, end in ranges[row_index]:
                    while start > 0 and (text[start-1].isalnum() or text[start-1] == '_'):
                        start -= 1
                    while end < len(text) and (text[end].isalnum() or text[end] == '_'):
                        end += 1
                    if merged and start <= merged[-1][1] + 1:
                        merged[-1] = (merged[-1][0], max(merged[-1][1], end))
                    else:
                        merged.append((start, end))
                for start, end in merged:
                    yield row_index, start, end


class PreviewFilename(QLabel):
    def __init__(self, path, parent=None):
        super().__init__(parent)
        self.filename = PurePosixPath(path.replace('\\', '/')).name
        self.setText(self.filename)
        self.setToolTip(path)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(0)

    def minimumSizeHint(self):
        size = super().minimumSizeHint()
        size.setWidth(0)
        return size

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.setText(self.fontMetrics().elidedText(self.filename, Qt.TextElideMode.ElideMiddle, self.width()))


def edit_rows(name, arguments):
    if name == 'edit' and isinstance(arguments.get('edits'), list) and arguments['edits']:
        pairs = [
            (str(item.get('old_string') or ''), str(item.get('new_string') or ''))
            for item in arguments['edits']
            if isinstance(item, dict)
        ]
        after = '\n'.join(new_text for _, new_text in pairs if new_text)
    else:
        before = str(arguments.get('old_string') or '') if name == 'edit' else ''
        after = str(arguments.get('new_string') or '') if name == 'edit' else str(arguments.get('content') or '')
        pairs = [(before, after)]
    rows, kinds = [], []
    added = removed = 0
    for before, part_after in pairs:
        old, new = before.splitlines(), part_after.splitlines()
        groups = difflib.SequenceMatcher(None, old, new).get_grouped_opcodes(3)
        for group in groups:
            if rows:
                rows.append((None, '…'))
                kinds.append('context')
            for tag, i, j, a, b in group:
                if tag in {'delete', 'replace'}:
                    removed += j - i
                    rows.extend((index + 1, old[index]) for index in range(i, j))
                    kinds.extend(['removed'] * (j - i))
                if tag in {'insert', 'replace'}:
                    added += b - a
                    rows.extend((index + 1, new[index]) for index in range(a, b))
                    kinds.extend(['added'] * (b - a))
                if tag == 'equal':
                    rows.extend((index + 1, new[index]) for index in range(a, b))
                    kinds.extend(['context'] * (b - a))
    return rows, kinds, added, removed, after


class DiffLineNumbers(LineNumbers):
    def paintEvent(self, event):
        editor = self.editor
        font = editor.font()
        metrics = QFontMetricsF(font)
        with QPainter(self) as painter:
            painter.fillRect(event.rect(), theme.token_color('shell_bg'))
            painter.setFont(font)
            block = editor.firstVisibleBlock()
            while block.isValid():
                area = editor.blockBoundingGeometry(block).translated(editor.contentOffset())
                if area.top() > event.rect().bottom():
                    break
                index = block.blockNumber()
                if block.isVisible() and area.bottom() >= event.rect().top() and index < len(editor.line_numbers):
                    kind = editor.kinds[index] if index < len(editor.kinds) else 'context'
                    rect = QRectF(0, area.top(), self.width(), area.height())
                    if kind != 'context':
                        painter.fillRect(rect, diff_background(kind))
                        painter.fillRect(QRectF(0, rect.top(), 3, rect.height()),
                                         theme.token_color('positive' if kind == 'added' else 'danger'))
                    painter.setPen(theme.token_color('positive' if kind == 'added' else 'danger' if kind == 'removed' else 'muted'))
                    number = editor.line_numbers[index]
                    if number is not None:
                        self._draw_number(painter, block, number, area.top(), self.width() - 12, metrics)
                block = block.next()


class EditCode(NumberedCode):
    def __init__(self, parent):
        super().__init__(parent)
        self.highlighter.visible_blocks = (0, 0)
        self.diff_rows = []
        self._inline_ranges = {}
        self._decoration_key = None
        self.kinds = []
        self.gutter.hide()
        self.gutter.deleteLater()
        self.gutter = DiffLineNumbers(self)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.document().setDocumentMargin(0)
        install_reveal_scrollbars(self, width=14, handle_width=9, always_visible_vertical=True)
        self.verticalScrollBar().valueChanged.connect(self.refresh_colors)

    def paintEvent(self, event):
        # Clear unoccupied space below the final block on the card's surface.
        with QPainter(self.viewport()) as painter:
            painter.fillRect(event.rect(), theme.token_color('shell_bg'))
        super().paintEvent(event)

    def scrollContentsBy(self, dx, dy):
        super().scrollContentsBy(dx, dy)
        self.viewport().update()
        self.gutter.update()

    def set_diff(self, rows, kinds):
        self.diff_rows, self.kinds = rows, kinds
        self._inline_ranges = {}
        for index, start, end in inline_changes(rows, kinds):
            self._inline_ranges.setdefault(index, []).append((start, end))
        self._decoration_key = None
        self.set_rows(rows or [(None, '（内容无变化）')])

    def refresh_colors(self, *_, force=False):
        """Decorate the viewport instead of formatting every changed line."""
        if not self.diff_rows or getattr(self, '_refreshing_colors', False):
            return
        self._refreshing_colors = True
        try:
            block = self.firstVisibleBlock()
            first = block.blockNumber()
            blocks = []
            while block.isValid():
                blocks.append(block)
                area = self.blockBoundingGeometry(block).translated(self.contentOffset())
                if area.top() > self.viewport().height() + self.fontMetrics().lineSpacing() * 2:
                    break
                block = block.next()
            last = blocks[-1].blockNumber() if blocks else first
            key = theme.current(), first, last
            if key == self._decoration_key and not force:
                return
            self.highlighter.visible_blocks = (first, last)
            selections = []
            cursor = QTextCursor(self.document())
            cursor.beginEditBlock()
            try:
                for block in blocks:
                    index = block.blockNumber()
                    if index >= len(self.kinds):
                        continue
                    kind = self.kinds[index]
                    if kind == 'context':
                        continue
                    selection = QTextEdit.ExtraSelection()
                    selection.cursor = QTextCursor(block)
                    background = diff_background(kind)
                    block_format = block.blockFormat()
                    if block_format.background().color() != background:
                        block_format.setBackground(background)
                        selection.cursor.setBlockFormat(block_format)
                    selection.format.setProperty(QTextFormat.Property.FullWidthSelection, True)
                    selection.format.setBackground(background)
                    selections.append(selection)
            finally:
                cursor.endEditBlock()
            for block in blocks:
                index = block.blockNumber()
                if force or block.userState() != int(theme.is_dark()):
                    self.highlighter.rehighlightBlock(block)
                for start, end in self._inline_ranges.get(index, ()):
                    text = self.diff_rows[index][1]
                    offset = len(text[:start].encode('utf-16-le')) // 2
                    length = len(text[start:end].encode('utf-16-le')) // 2
                    selection = QTextEdit.ExtraSelection()
                    selection.cursor = QTextCursor(block)
                    selection.cursor.setPosition(block.position()+offset)
                    selection.cursor.setPosition(block.position()+offset+length, QTextCursor.MoveMode.KeepAnchor)
                    selection.format.setBackground(diff_background(self.kinds[index], emphasis=True))
                    selections.append(selection)
            self.setExtraSelections(selections)
            self._decoration_key = key
            self.gutter.update()
        finally:
            self._refreshing_colors = False

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh_colors()

    def sync_snapshot_metrics(self):
        metrics = self.fontMetrics()
        digits = len(str(max((n for n in self.line_numbers if n is not None), default=1)))
        self.gutter_width = max(42, metrics.horizontalAdvance('9') * digits + 22)
        self.setViewportMargins(self.gutter_width, 0, 0, 0)
        self.setTabStopDistance(metrics.horizontalAdvance(' ') * 4)
        margin = self.document().documentMargin()
        height = margin * 2
        block = self.document().firstBlock()
        while block.isValid() and height <= 280:
            height += self.blockBoundingRect(block).height()
            block = block.next()
        if height > 280:
            # Walk backward from the last block using actual block heights (handling
            # taller CJK/wrapped lines) + 1px so QPlainTextEdit's strict `< viewport`
            # scroll-bar check leaves <= 1px below the final diff band.
            tail = margin * 2
            walker = self.document().lastBlock()
            while walker.isValid():
                bh = self.blockBoundingRect(walker).height()
                if tail > margin * 2 and tail + bh > 279:
                    break
                tail += bh
                walker = walker.previous()
            target = min(280, math.ceil(tail) + 1) if tail > margin * 2 else 280
        else:
            target = min(280, max(1, math.floor(height) + 1))
        self.setFixedHeight(target)
        self.place_gutter()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, 'line_numbers'):
            self.sync_snapshot_metrics()
        if hasattr(self, 'diff_rows'):
            self.refresh_colors()


class FileEditPreview(QFrame):
    def __init__(self, name, arguments, parent=None):
        super().__init__(parent)
        from codepulse.desktop.chat.desktop_chat import MessageAction

        self.setObjectName('fileEditPreview')
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.rows, self.kinds, added, removed, self.after = edit_rows(name, arguments)
        path = str(arguments.get('path') or arguments.get('file_path') or '文件')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 3, 4, 4)
        layout.setSpacing(0)
        header = QFrame(self)
        header.setObjectName('editPreviewHeader')
        header.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        line = QHBoxLayout(header)
        line.setContentsMargins(8, 2, 4, 3)
        line.setSpacing(8)
        filename = PreviewFilename(path)
        filename.setFont(text_font(PREVIEW_FONT_SIZE))
        theme.style_widget(filename, 'background:transparent; border:0; color:@ink_soft;')
        line.addWidget(filename)
        self.stats = DiffStatsLabel(f'+{added} -{removed}')
        self.stats.setFont(text_font(PREVIEW_STATS_SIZE))
        theme.style_widget(self.stats, 'background:transparent; border:0; '
                           f'font-size:{PREVIEW_STATS_SIZE}px;')
        line.addWidget(self.stats)
        line.addStretch()
        self.copy_button = MessageAction('copy', self, ink='muted')
        self.copy_button.setFixedSize(22, 22)
        self.copy_button.setAccessibleName('复制修改后的内容')
        self.copy_button.setToolTip('复制')
        self.copy_button.clicked.connect(self.copy_source)
        line.addWidget(self.copy_button)
        layout.addWidget(header)
        self.code = EditCode(self)
        self.code.setObjectName('fileEditCode')
        self.code.setFont(text_font(PREVIEW_FONT_SIZE, mono=True))
        self.code.set_diff(self.rows, self.kinds)
        layout.addWidget(self.code)
        self.apply_theme()

    def copy_source(self):
        QApplication.clipboard().setText(self.after)
        self.copy_button.confirm_copy()

    def refresh_typography(self):
        self.code.sync_snapshot_metrics()

    def apply_theme(self):
        theme.style_widget(self, 'QFrame#fileEditPreview { background:@canvas; border:1px solid @border; border-radius:14px; }')
        theme.style_widget(self.findChild(QFrame, 'editPreviewHeader'),
                           'QFrame#editPreviewHeader { background:@sheet_alt; border:0; border-bottom:1px solid @border; border-top-left-radius:13px; border-top-right-radius:13px; }')
        theme.style_widget(self.code, 'QPlainTextEdit { background:transparent; border:0; color:@code_ink; '
                           f'font-family:{typography.font_css(mono=True)}; font-size:{PREVIEW_FONT_SIZE}px; font-weight:400; }}')
        self.code.refresh_colors(force=True)
        from codepulse.desktop.chat.desktop_tool_style import apply_tool_detail_style
        apply_tool_detail_style(self)
        if self.layout() is not None:
            self.layout().setContentsMargins(6, 3, 4, 4)
        self.code.sync_snapshot_metrics()

