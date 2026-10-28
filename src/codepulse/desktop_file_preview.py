"""Numbered, highlighted file snapshots for the conversation's tool history."""
import re
from pathlib import PurePosixPath

from PySide6.QtCore import QRect, Qt, Signal
from PySide6.QtGui import QPainter, QSyntaxHighlighter, QTextCharFormat
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QVBoxLayout, QWidget

from . import desktop_theme as theme
from . import desktop_typography as typography
from .desktop_typography import text_font


MAX_HIGHLIGHT_CHARS = 4000
_NEXT_NONSPACE = re.compile(r'\S')


def snapshot_lines(output, arguments):
    lines = str(output).splitlines()
    truncated = bool(lines and lines[-1].startswith('[truncated]'))
    if truncated:
        lines.pop()
    if lines in (['（空文件）'], ['（空文件或已到文件末尾）']):
        return [], truncated
    start = arguments.get('offset', arguments.get('start_line', 1))
    start = start if isinstance(start, int) and start > 0 else 1
    rows = []
    for index, line in enumerate(lines):
        match = re.match(r'^\s*(\d+)\t(.*)$', line)
        rows.append((int(match[1]), match[2]) if match else (start + index, line))
    return rows, truncated


class CodeHighlighter(QSyntaxHighlighter):
    # Read-only workbench editors restrict tokenization to their viewport.
    # Inline tool snapshots retain the default whole-snippet behavior.
    visible_blocks = None

    def highlightBlock(self, text):
        if self.visible_blocks is not None:
            first, last = self.visible_blocks
            if not first <= self.currentBlock().blockNumber() <= last:
                return
        self.setCurrentBlockState(int(theme.is_dark()))
        from .desktop_chat import CODE_KEYWORDS, CODE_TOKEN_RE
        if text.startswith('… 其余 '):
            self.setFormat(0, len(text), theme.token_color('muted'))
            return
        # Old tool history can contain minified lines far larger than current
        # read pages. Keep the full text, but bound the work spent coloring it.
        text = text[:MAX_HIGHLIGHT_CHARS]
        mode = theme.current()
        if getattr(self, '_format_theme', None) != mode:
            self._format_theme = mode
            self._formats = {}
            for kind in ('comment', 'string', 'key', 'number', 'keyword', 'method', 'type'):
                style = QTextCharFormat()
                style.setForeground(theme.token_color('code_' + kind))
                self._formats[kind] = style
        previous, utf16_position = 0, 0
        for match in CODE_TOKEN_RE.finditer(text):
            kind = match.lastgroup
            following = _NEXT_NONSPACE.search(text, match.end()) if kind in {'string', 'word'} else None
            next_char = text[following.start()] if following is not None else ''
            if kind == 'string':
                kind = 'key' if next_char == ':' else 'string'
            elif kind == 'word':
                word = match.group()
                kind = ('keyword' if word in CODE_KEYWORDS or text[max(0, match.start()-1):match.start()] == '@' else 'method' if next_char == '('
                        else 'type' if word[0].isupper() else None)
            if kind:
                # QTextDocument counts UTF-16 units, including supplementary characters.
                # Advance once through the line instead of encoding every prefix.
                utf16_position += len(text[previous:match.start()].encode('utf-16-le')) // 2
                length = len(match.group().encode('utf-16-le')) // 2
                self.setFormat(utf16_position, length, self._formats[kind])
                utf16_position += length
                previous = match.end()


class LineNumbers(QWidget):
    def __init__(self, editor):
        super().__init__(editor)
        self.editor = editor

    def paintEvent(self, event):
        editor = self.editor
        with QPainter(self) as painter:
            painter.setPen(theme.token_color('muted'))
            painter.setFont(editor.font())
            block = editor.firstVisibleBlock()
            while block.isValid():
                area = editor.blockBoundingGeometry(block).translated(editor.contentOffset())
                if area.top() > event.rect().bottom():
                    break
                index = block.blockNumber()
                number = editor.line_numbers[index] if index < len(editor.line_numbers) else None
                if block.isVisible() and area.bottom() >= event.rect().top() and number is not None:
                    painter.drawText(QRect(0, round(area.top()), self.width() - 14, round(area.height())),
                                     Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, str(number))
                block = block.next()


class NumberedCode(QPlainTextEdit):
    def __init__(self, parent):
        super().__init__(parent)
        self.line_numbers = []
        self.gutter = LineNumbers(self)
        self.setObjectName('fileSnapshotCode')
        self.setReadOnly(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setFont(text_font(13, mono=True))
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.document().setDocumentMargin(4)
        self.viewport().setAutoFillBackground(False)
        self.highlighter = CodeHighlighter(self.document())
        self.updateRequest.connect(lambda *_: self.gutter.update())
        self.setTabStopDistance(self.fontMetrics().horizontalAdvance(' ') * 4)

    def set_rows(self, rows):
        self.line_numbers = [number for number, _ in rows]
        self.setPlainText('\n'.join(text for _, text in rows))
        self.sync_snapshot_metrics()
        self.verticalScrollBar().setValue(0)
        self.horizontalScrollBar().setValue(0)

    def sync_snapshot_metrics(self):
        digits = len(str(max((number for number in self.line_numbers if number is not None), default=1)))
        self.gutter_width = max(48, self.fontMetrics().horizontalAdvance('9') * digits + 22)
        self.setViewportMargins(self.gutter_width, 0, 0, 0)
        self.setTabStopDistance(self.fontMetrics().horizontalAdvance(' ') * 4)
        height = min(420, max(self.fontMetrics().lineSpacing() + 12, len(self.line_numbers) * self.fontMetrics().lineSpacing() + 12))
        self.setFixedHeight(height + self.horizontalScrollBar().sizeHint().height())
        self.gutter.setGeometry(0, 0, self.gutter_width, self.viewport().height())
        self.gutter.update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, 'gutter_width'):
            self.gutter.setGeometry(0, 0, self.gutter_width, self.viewport().height())


class FileReadPreview(QFrame):
    changed = Signal()
    EDGE_LINES = 4

    def __init__(self, arguments, output, parent=None):
        super().__init__(parent)
        from .desktop_chat import MessageAction
        self.setObjectName('fileReadPreview')
        self.rows, self.truncated = snapshot_lines(output, arguments)
        self.expanded = False
        self.path = str(arguments.get('path') or arguments.get('file_path') or '文件')
        suffix = PurePosixPath(self.path.replace('\\', '/')).suffix.lstrip('.').lower() or 'text'
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(10)
        header = QHBoxLayout()
        header.setSpacing(14)
        self.language = QLabel(suffix)
        self.path_label = QLabel(self.path)
        self.path_label.setTextFormat(Qt.TextFormat.PlainText)
        self.path_label.setWordWrap(True)
        self.path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        for widget in (self.language, self.path_label):
            widget.setFont(text_font(typography.BODY_SIZE, mono=True))
            theme.style_widget(widget, 'QLabel { background:transparent; border:0; color:@muted; '
                               f'font-family:{typography.font_css(mono=True)}; font-size:{typography.BODY_SIZE}px; font-weight:400; }}')
        header.addWidget(self.language, 0, Qt.AlignmentFlag.AlignTop)
        header.addWidget(self.path_label, 1)
        self.copy_button = MessageAction('copy', self, ink='muted')
        self.copy_button.title = '复制文件内容'
        self.copy_button.setAccessibleName(self.copy_button.title)
        self.copy_button.setToolTip(self.copy_button.title)
        self.copy_button.clicked.connect(self.copy_source)
        header.addWidget(self.copy_button)
        layout.addLayout(header)
        self.code = NumberedCode(self)
        self.code.setFont(text_font(typography.BODY_SIZE, mono=True))
        layout.addWidget(self.code)
        self.expand_button = QPushButton(self)
        self.expand_button.setFont(text_font(typography.BODY_SIZE, mono=True))
        self.expand_button.setCursor(Qt.CursorShape.PointingHandCursor)
        theme.style_widget(self.expand_button, 'QPushButton { background:transparent; border:0; color:@muted; text-align:left; padding:2px 0; '
                           f'font-family:{typography.font_css(mono=True)}; font-size:{typography.BODY_SIZE}px; font-weight:400; }} '
                           'QPushButton:hover { color:@ink; }')
        self.expand_button.clicked.connect(self.toggle_expanded)
        layout.addWidget(self.expand_button)
        if self.truncated:
            note = QLabel('工具只返回了部分文件内容。')
            note.setFont(text_font(typography.BODY_SIZE, mono=True))
            theme.style_widget(note, 'color:@muted; background:transparent; border:0; '
                               f'font-family:{typography.font_css(mono=True)}; font-size:{typography.BODY_SIZE}px; font-weight:400;')
            layout.addWidget(note)
        self.apply_theme()
        self.render_rows()

    def render_rows(self):
        rows = self.rows
        folded = len(rows) > self.EDGE_LINES * 2 + 2
        if folded and not self.expanded:
            count = len(rows) - self.EDGE_LINES * 2
            rows = rows[:self.EDGE_LINES] + [(None, f'… 其余 {count} 行')] + rows[-self.EDGE_LINES:]
        self.code.set_rows(rows or [(None, '（空文件）')])
        self.expand_button.setVisible(folded)
        self.expand_button.setText('收起中间行' if self.expanded else f'展开全部 {len(self.rows)} 行')

    def toggle_expanded(self):
        self.expanded = not self.expanded
        self.render_rows()
        self.changed.emit()

    def copy_source(self):
        QApplication.clipboard().setText('\n'.join(text for _, text in self.rows))
        self.copy_button.confirm_copy()

    def refresh_typography(self):
        self.code.sync_snapshot_metrics()
        self.changed.emit()

    def apply_theme(self):
        theme.style_widget(self, 'QFrame#fileReadPreview { background:@sheet_alt; border:0; border-radius:12px; }')
        theme.style_widget(self.code, 'QPlainTextEdit { background:transparent; border:0; color:@code_ink; '
                           f'font-family:{typography.font_css(mono=True)}; font-size:{typography.BODY_SIZE}px; font-weight:400; }}')
        self.code.highlighter.rehighlight()
        self.code.gutter.update()
