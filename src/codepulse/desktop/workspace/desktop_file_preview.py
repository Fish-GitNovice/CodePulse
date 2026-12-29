"""Numbered, highlighted file snapshots for the conversation's tool history."""
import re
from pathlib import PurePosixPath

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QFont, QFontMetricsF, QPainter, QSyntaxHighlighter, QTextCharFormat
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_scrollbars import ContainWheelMixin
from codepulse.desktop.theme.desktop_typography import text_font


MAX_HIGHLIGHT_CHARS = 4000
_NEXT_NONSPACE = re.compile(r'\S')
_CJK_TEXT_RE = re.compile(r'[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef·]+')


def format_cjk_runs(text, apply_format, fmt, offset=0):
    """Apply a softer ink to plain CJK runs before syntax tokens overwrite strings/comments."""
    previous, utf16_position = 0, offset
    for match in _CJK_TEXT_RE.finditer(text[:MAX_HIGHLIGHT_CHARS]):
        utf16_position += len(text[previous:match.start()].encode('utf-16-le')) // 2
        length = len(match.group().encode('utf-16-le')) // 2
        apply_format(utf16_position, length, fmt)
        utf16_position += length
        previous = match.end()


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


def code_token_formats():
    mode = theme.current()
    formats = {}
    for kind in ('comment', 'string', 'key', 'number', 'keyword', 'method', 'type'):
        style = QTextCharFormat()
        style.setForeground(typography.text_brush(theme.token_color('code_' + kind)))
        formats[kind] = style
    return mode, formats


def tokenize_code_line(text, apply_format, formats, offset=0):
    from codepulse.desktop.chat.desktop_chat import CODE_KEYWORDS, CODE_TOKEN_RE
    text = text[:MAX_HIGHLIGHT_CHARS]
    previous, utf16_position = 0, offset
    for match in CODE_TOKEN_RE.finditer(text):
        kind = match.lastgroup
        following = _NEXT_NONSPACE.search(text, match.end()) if kind in {'string', 'word'} else None
        next_char = text[following.start()] if following is not None else ''
        if kind == 'string':
            kind = 'key' if next_char == ':' else 'string'
        elif kind == 'word':
            word = match.group()
            kind = ('keyword' if word in CODE_KEYWORDS or text[max(0, match.start()-1):match.start()] == '@'
                    else 'method' if next_char == '('
                    else 'type' if word[0].isupper() else None)
        if kind:
            # QTextDocument counts UTF-16 units, including supplementary characters.
            utf16_position += len(text[previous:match.start()].encode('utf-16-le')) // 2
            length = len(match.group().encode('utf-16-le')) // 2
            apply_format(utf16_position, length, formats[kind])
            utf16_position += length
            previous = match.end()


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
        if text.startswith('… 其余 '):
            self.setFormat(0, len(text), theme.token_color('muted'))
            return
        mode = theme.current()
        if getattr(self, '_format_theme', None) != mode:
            self._format_theme, self._formats = code_token_formats()
        if not theme.is_dark():
            format_cjk_runs(text, self.setFormat, self._formats['comment'])
        tokenize_code_line(text, self.setFormat, self._formats)


class LineNumbers(QWidget):
    # 行号栏与代码之间留的缝，绘制时由 `gutter_text_right - GUTTER_INSET` 决定。
    GUTTER_INSET = 10

    def __init__(self, editor):
        super().__init__(editor)
        self.editor = editor

    @staticmethod
    def _draw_number(painter, block, number, top, right, metrics):
        layout = block.layout()
        line = layout.lineAt(0) if layout is not None else None
        baseline = top + (line.y() + line.ascent() if line is not None and line.isValid() else metrics.ascent())
        label = str(number)
        painter.drawText(QPointF(right - metrics.horizontalAdvance(label), baseline), label)

    def paintEvent(self, event):
        editor = self.editor
        diff_bands = getattr(editor, '_diff_bands', False)
        code_font = editor.font()
        font_key = (code_font.key(), diff_bands)
        cached = getattr(self, '_font_metrics_cache', None)
        if cached is None or cached[0] != font_key:
            gutter_font = QFont(code_font)
            gutter_font.setWeight(QFont.Weight.Normal)
            pixel_size = gutter_font.pixelSize()
            if not diff_bands:
                if pixel_size >= 13:
                    gutter_font.setPixelSize(pixel_size - 1)
                elif pixel_size >= 11:
                    gutter_font.setPixelSize(pixel_size)
                elif gutter_font.pointSizeF() > 9:
                    gutter_font.setPointSizeF(max(9.0, gutter_font.pointSizeF() * 0.92))
            gutter_metrics = QFontMetricsF(gutter_font)
            cached = self._font_metrics_cache = (font_key, gutter_font, gutter_metrics)
        _, gutter_font, gutter_metrics = cached
        pad_after_stripe = getattr(editor, 'DIFF_CODE_LEFT_PAD', 0) if diff_bands else 0
        inset = 6 if diff_bands else self.GUTTER_INSET
        stripe_x = float(max(0, self.width() - pad_after_stripe))
        pal = editor._band_palette() if diff_bands and hasattr(editor, '_band_palette') else None
        dpr = self.devicePixelRatioF() or 1.0
        muted_color = theme.token_color('muted')
        inline_ranges = getattr(editor, '_inline_ranges', None) if diff_bands else None
        line_kinds = getattr(editor, '_line_kinds', ()) if diff_bands else ()
        line_numbers = editor.line_numbers
        with QPainter(self) as painter:
            band_lookup = getattr(editor, 'diff_row_band', None) if diff_bands else None
            painter.setFont(gutter_font)
            painter.setPen(muted_color)
            run_fill = None
            run_bar = None
            run_top = 0.0
            run_bottom = 0.0
            clip_top = event.rect().top()
            clip_bottom = event.rect().bottom()
            eps = 1.0 / dpr
            for block, top, bottom in editor.visible_block_spans(clip_top, clip_bottom):
                index = block.blockNumber()
                if band_lookup is not None and pad_after_stripe > 0:
                    fill, bar = band_lookup(block.text(), index)
                    if (
                        inline_ranges
                        and index in inline_ranges
                        and inline_ranges[index]
                        and inline_ranges[index][0][0] == 0
                    ):
                        emph_pal = pal or {}
                        kind = line_kinds[index] if index < len(line_kinds) else ''
                        if kind == '+' and 'added_emph' in emph_pal:
                            fill = emph_pal['added_emph']
                        elif kind == '-' and 'removed_emph' in emph_pal:
                            fill = emph_pal['removed_emph']
                    y0 = round(top * dpr) / dpr
                    y1 = round(bottom * dpr) / dpr
                    if y1 > y0:
                        if fill is run_fill and bar is run_bar and abs(y0 - run_bottom) <= eps:
                            run_bottom = y1
                        else:
                            if run_bottom > run_top:
                                if run_fill is not None:
                                    painter.fillRect(QRectF(stripe_x, run_top, pad_after_stripe, run_bottom - run_top), run_fill)
                                if run_bar is not None:
                                    painter.fillRect(QRectF(stripe_x, run_top, 2.0, run_bottom - run_top), run_bar)
                            run_fill, run_bar, run_top, run_bottom = fill, bar, y0, y1
                number = line_numbers[index] if index < len(line_numbers) else None
                if number is not None:
                    self._draw_number(painter, block, number, top, stripe_x - inset, gutter_metrics)
            if run_bottom > run_top:
                if run_fill is not None:
                    painter.fillRect(QRectF(stripe_x, run_top, pad_after_stripe, run_bottom - run_top), run_fill)
                if run_bar is not None:
                    painter.fillRect(QRectF(stripe_x, run_top, 2.0, run_bottom - run_top), run_bar)


class NumberedCode(ContainWheelMixin, QPlainTextEdit):
    def __init__(self, parent, *, max_height=420):
        super().__init__(parent)
        self.max_height = max_height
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

    def visible_block_spans(self, clip_top, clip_bottom):
        """按视口坐标顺序返回可见块及上下沿，保留折行、Diff 内边距和部分滚出的首行。"""
        block = self.firstVisibleBlock()
        # 逐块调用 blockBoundingGeometry 会反复累加从首个可见块到该块的高度。
        # 从同一个原点往下走一遍即可；只在绘制时按设备像素取整。
        top = self.contentOffset().y()
        while block.isValid() and top <= clip_bottom:
            if block.isVisible():
                bottom = top + self.blockBoundingRect(block).height()
                if bottom >= clip_top:
                    yield block, top, bottom
                top = bottom
            block = block.next()

    def place_gutter(self):
        """把行号栏挂在**视口**的左上角，而不是编辑器原点。

        `#fileWorkspace QPlainTextEdit { padding:12px }` 会让视口整体内缩，
        行号栏若仍钉在 (0, 0)，数字就比代码高出一整块内边距（用户截图里编号
        像早了一行）。视口左边距里已经含着 `gutter_width`，所以栏宽直接取
        `viewport.x()`：右缘仍与代码左缘相隔 `GUTTER_INSET`。
        """
        viewport = self.viewport()
        # 视口还没排过版时 x() 是 0，退回内边距宽（= 加边距前的旧值）。
        width = max(viewport.x(), self.gutter_width)
        self.gutter.setGeometry(0, viewport.y(), width, viewport.height())
        self.gutter.update()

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
        document = self.document()
        layout = document.documentLayout()
        doc_margin = document.documentMargin()
        extra = max(12.0, doc_margin * 2.0 + 4.0)
        total = 0.0
        block = document.firstBlock()
        while block.isValid() and total < self.max_height:
            if block.isVisible():
                layout.ensureBlockLayout(block)
                total += self.blockBoundingRect(block).height()
            block = block.next()
        min_height = self.fontMetrics().lineSpacing() + extra
        height = min(self.max_height, max(round(min_height), round(total + extra)))
        hbar = self.horizontalScrollBar()
        hbar_height = (
            0
            if (getattr(hbar, '_overlay', False)
                or self.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            else (hbar.height() if hbar.isVisible() else hbar.sizeHint().height())
        )
        self.setFixedHeight(height + hbar_height)
        self.place_gutter()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, 'gutter_width'):
            self.place_gutter()


class FileReadPreview(QFrame):
    changed = Signal()

    def __init__(self, arguments, output, parent=None):
        super().__init__(parent)
        from codepulse.desktop.chat.desktop_chat import MessageAction
        self.setObjectName('fileReadPreview')
        self.rows, self.truncated = snapshot_lines(output, arguments)
        self.path = str(arguments.get('path') or arguments.get('file_path') or '文件')
        suffix = PurePosixPath(self.path.replace('\\', '/')).suffix.lstrip('.').lower() or 'text'
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 4, 8)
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
        # Match the other inline file/text previews, with the workbench's
        # shared overlay bars instead of native arrows and a reserved bottom row.
        from codepulse.desktop.theme.desktop_scrollbars import install_reveal_scrollbars
        self.code = NumberedCode(self, max_height=280)
        install_reveal_scrollbars(self.code)
        self.code.setFont(text_font(typography.BODY_SIZE, mono=True))
        layout.addWidget(self.code)
        if self.truncated:
            note = QLabel('工具只返回了部分文件内容。')
            note.setFont(text_font(typography.BODY_SIZE, mono=True))
            theme.style_widget(note, 'color:@muted; background:transparent; border:0; '
                               f'font-family:{typography.font_css(mono=True)}; font-size:{typography.BODY_SIZE}px; font-weight:400;')
            layout.addWidget(note)
        self.apply_theme()
        self.code.set_rows(self.rows or [(None, '（空文件）')])

    def copy_source(self):
        QApplication.clipboard().setText('\n'.join(text for _, text in self.rows))
        self.copy_button.confirm_copy()

    def refresh_typography(self):
        self.code.sync_snapshot_metrics()
        self.changed.emit()

    def apply_theme(self):
        theme.style_widget(self, 'QFrame#fileReadPreview { background:@shell_bg; border:0; border-radius:12px; }')
        theme.style_widget(self.code, 'QPlainTextEdit { background:transparent; border:0; color:@code_ink; '
                           f'font-family:{typography.font_css(mono=True)}; font-size:{typography.BODY_SIZE}px; font-weight:400; }}')
        self.code.highlighter.rehighlight()
        self.code.gutter.update()
        from codepulse.desktop.chat.desktop_tool_style import apply_tool_detail_style
        apply_tool_detail_style(self)
