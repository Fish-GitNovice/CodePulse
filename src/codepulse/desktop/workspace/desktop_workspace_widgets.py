"""Project workbench primitives shared by file and change views."""
import difflib
from math import ceil
import re

from PySide6.QtCore import QEvent, QPointF, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QFontMetricsF, QIcon, QKeySequence, QPainter, QPainterPath, QPalette, QPen, QShortcut, QTextOption
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidgetItem, QPlainTextDocumentLayout,
    QPlainTextEdit, QPushButton, QSizePolicy, QStyledItemDelegate, QStyle, QStyleOptionViewItem, QTreeView, QVBoxLayout,
    QWidget,
)

from codepulse.font_catalog import UI_FONT_STACK
from codepulse.desktop.workspace.desktop_file_preview import NumberedCode
from codepulse.desktop.theme.desktop_ui import KeyboardFocusMixin, SectionHeading, draw_chevron, enable_item_view_hover, navigation_font
from codepulse.desktop.theme.desktop_scrollbars import RevealListWidget, RevealScrollAreaMixin
from codepulse.desktop.theme.desktop_typography import (
    apply_font_weight, apply_workspace_code_font, draw_sidebar_text, draw_text_centred, text_font, ui_px,
)
from codepulse.desktop.theme import desktop_theme as theme


class _DiffDocumentLayout(QPlainTextDocumentLayout):
    """Reserve space between diff blocks while preserving the native text origin."""

    def __init__(self, doc, editor):
        super().__init__(doc)
        self._editor = editor
        self._extra_pad = 0.0

    def blockBoundingRect(self, block):
        rect = super().blockBoundingRect(block)
        pad = self._extra_pad
        if pad > 0.0 and block.isValid() and block.isVisible():
            rect.setHeight(rect.height() + pad)
        return rect


class WorkspaceCode(RevealScrollAreaMixin, NumberedCode):
    """Scrollable code with a native gutter; no fixed snippet height."""

    DIFF_CODE_LEFT_PAD = 8
    CODE_FONT_SIZE = 14
    DIFF_FONT_SIZE = 14
    CODE_WORD_WRAP = True
    DIFF_ROW_PAD_TOP = 2
    DIFF_ROW_PAD_BOTTOM = 2
    DIFF_BOTTOM_RADIUS = 12

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('workspaceCode')
        self._diff_bands = False
        self._round_diff_bottom = False
        self._raw_patch = None
        # 补丁自带的行号（来自 hunk 头）。文档重新排版时不能拿块序号覆盖它。
        self._diff_numbers = []
        self._line_kinds = []
        self._inline_ranges = {}
        self._unpaired_emphasis = set()
        self.highlighter.visible_blocks = (0, 0)
        self.apply_code_preferences()
        self.blockCountChanged.connect(self._sync_lines)
        # 只在构造时连一次：apply_code_preferences 每次换主题/改字号都会重跑，
        # 放在里面会让同一根滚动条接出 N 条同样的信号，滚动一次刷 N 遍。
        self.verticalScrollBar().valueChanged.connect(self.refresh_colors)
        # 行号位数按视口里看得见的行号算（见 `_diff_gutter_digits`），滚动跨位数边界时重算。
        self.verticalScrollBar().valueChanged.connect(self._sync_diff_gutter)
        self.updateRequest.connect(self._repaint_scrolled_diff_corner)

    def apply_code_preferences(self):
        """应用代码与 Diff 的字号及自动换行偏好。"""
        wrap = self.CODE_WORD_WRAP
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth if wrap else QPlainTextEdit.LineWrapMode.NoWrap)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff if wrap else Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        size = self.DIFF_FONT_SIZE if self._diff_bands else self.CODE_FONT_SIZE
        apply_workspace_code_font(self, size)
        self._sync_gutter_metrics()
        self.viewport().update()
        self._sync_lines()

    def set_diff_bands(self, enabled: bool, *, round_bottom: bool = True):
        self._diff_bands = bool(enabled)
        self._round_diff_bottom = self._diff_bands and round_bottom
        if not self._diff_bands:
            # 退出 Diff 模式后回到按块编号，避免沿用上一次补丁的行号。
            self._diff_numbers = []
            self.line_numbers = range(1, self.blockCount() + 1)
        layout = self.document().documentLayout()
        # 普通代码沿用 Qt 原生布局，避免滚动和改宽时每次测行高都回调 Python。
        if self._diff_bands and not isinstance(layout, _DiffDocumentLayout):
            layout = _DiffDocumentLayout(self.document(), self)
            self.document().setDocumentLayout(layout)
        if isinstance(layout, _DiffDocumentLayout):
            layout._extra_pad = (self.DIFF_ROW_PAD_TOP + self.DIFF_ROW_PAD_BOTTOM) if self._diff_bands else 0.0
        size = self.DIFF_FONT_SIZE if self._diff_bands else self.CODE_FONT_SIZE
        apply_workspace_code_font(self, size)
        self.document().setDocumentMargin(0.0 if self._diff_bands else 4.0)
        self._sync_gutter_metrics()
        self.viewport().update()

    _BAND_PALETTES = {
        True: {
            'added_base': QColor('#0d1e15'),
            'added_emph': QColor('#183a27'),
            'removed_base': QColor('#510709'),
            'removed_emph': QColor('#721216'),
            'hunk': QColor('#151821'),
            'added_bar': QColor('#19b27c'),
            'removed_bar': QColor('#eb2a57'),
            'hairline': QColor(0, 0, 0, 56),
            'context_hairline': QColor(255, 255, 255, 16),
        },
        False: {
            'added_base': QColor('#eefcf1'),
            'added_emph': QColor('#cff9d6'),
            'removed_base': QColor('#feeae6'),
            'removed_emph': QColor('#fad3cc'),
            'hunk': QColor('#f3f4f6'),
            'added_bar': QColor('#0ab778'),
            'removed_bar': QColor('#ef295e'),
            'hairline': QColor(255, 255, 255, 16),
            'context_hairline': QColor(0, 0, 0, 12),
        },
    }

    def _band_palette(self):
        return self._BAND_PALETTES[theme.is_dark()]

    def diff_row_band(self, text, block_number=None):
        pal = self._band_palette()
        kind = (
            self._line_kinds[block_number]
            if block_number is not None and 0 <= block_number < len(self._line_kinds)
            else None
        )
        if kind == '@' or text.startswith('@@'):
            return pal['hunk'], None
        if kind == '+' or (kind is None and text.startswith('+') and not text.startswith('+++ ')):
            fill = pal['added_emph'] if block_number in self._unpaired_emphasis else pal['added_base']
            return fill, pal['added_bar']
        if kind == '-' or (kind is None and text.startswith('-') and not text.startswith('--- ')):
            fill = pal['removed_emph'] if block_number in self._unpaired_emphasis else pal['removed_base']
            return fill, pal['removed_bar']
        return None, None

    def _compute_inline_diff(self, lines, kinds):
        self._inline_ranges = {}
        self._unpaired_emphasis = set()
        index = 0
        budget = 16000
        total = len(kinds)
        while index < total:
            if kinds[index] == '+':
                while index < total and kinds[index] == '+':
                    self._unpaired_emphasis.add(index)
                    index += 1
                continue
            if kinds[index] != '-':
                index += 1
                continue
            rem_start = index
            while index < total and kinds[index] == '-':
                index += 1
            rem_end = index
            add_start = index
            while index < total and kinds[index] == '+':
                index += 1
            add_end = index
            if add_start == add_end:
                self._unpaired_emphasis.update(range(rem_start, rem_end))
                continue
            pairs = list(zip(range(rem_start, rem_end), range(add_start, add_end)))
            paired_rem = {r for r, _ in pairs}
            paired_add = {a for _, a in pairs}
            for row in range(rem_start, rem_end):
                if row not in paired_rem:
                    self._unpaired_emphasis.add(row)
            for row in range(add_start, add_end):
                if row not in paired_add:
                    self._unpaired_emphasis.add(row)
            for old_idx, new_idx in pairs:
                old_s, new_s = lines[old_idx], lines[new_idx]
                budget -= len(old_s) + len(new_s)
                if budget < 0 or max(len(old_s), len(new_s)) > 2000:
                    self._unpaired_emphasis.add(old_idx)
                    self._unpaired_emphasis.add(new_idx)
                    continue
                old_stripped, new_stripped = old_s.strip(), new_s.strip()
                if not old_stripped or not new_stripped:
                    self._unpaired_emphasis.add(old_idx)
                    self._unpaired_emphasis.add(new_idx)
                    continue
                matcher = difflib.SequenceMatcher(None, old_s, new_s, autojunk=False)
                stripped_ratio = difflib.SequenceMatcher(None, old_stripped, new_stripped, autojunk=False).ratio()
                if matcher.ratio() < 0.35 or stripped_ratio < 0.45:
                    self._unpaired_emphasis.add(old_idx)
                    self._unpaired_emphasis.add(new_idx)
                    continue
                ranges = {old_idx: [], new_idx: []}
                for tag, i, j, a, b in matcher.get_opcodes():
                    if tag == 'equal':
                        continue
                    if j > i:
                        ranges[old_idx].append((i, j))
                    if b > a:
                        ranges[new_idx].append((a, b))
                for row_idx, text in ((old_idx, old_s), (new_idx, new_s)):
                    merged = []
                    for start, end in ranges[row_idx]:
                        while start > 0 and (text[start - 1].isalnum() or text[start - 1] == '_'):
                            start -= 1
                        while end < len(text) and (text[end].isalnum() or text[end] == '_'):
                            end += 1
                        if merged and start <= merged[-1][1] + 1:
                            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
                        else:
                            merged.append((start, end))
                    if merged:
                        self._inline_ranges[row_idx] = merged

    def _paint_inline_ranges(self, painter, block, band, color, ranges, corner):
        layout = block.layout()
        if layout is None or layout.lineCount() == 0:
            return
        line_count = layout.lineCount()
        text_len = max(0, block.length() - 1)
        for start, end in ranges:
            pos = max(0, min(start, text_len))
            stop = max(pos, min(end, text_len))
            while pos < stop:
                line = layout.lineForTextPosition(pos)
                if not line.isValid():
                    break
                line_end = min(stop, line.textStart() + line.textLength())
                x0 = line.cursorToX(pos)[0]
                x1 = line.cursorToX(line_end)[0]
                if x1 > x0:
                    rect_top = band.top() + line.y()
                    next_line = line.lineNumber() + 1
                    rect_bottom = band.top() + layout.lineAt(next_line).y() if next_line < line_count else band.bottom()
                    self._fill_diff_rect(painter, QRectF(x0, rect_top, x1 - x0, rect_bottom - rect_top), color, corner)
                pos = max(pos + 1, line_end)

    @staticmethod
    def _fill_diff_rect(painter, rect, color, corner):
        if corner is None or not rect.intersects(corner[0]):
            painter.fillRect(rect, color)
            return
        # Fill the intersected path to keep antialiasing at fractional display scales.
        path = QPainterPath()
        path.addRect(rect)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillPath(path.intersected(corner[1]), color)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)

    def _repaint_scrolled_diff_corner(self, _rect, dy):
        if self._round_diff_bottom and dy:
            viewport = self.viewport()
            radius = self.DIFF_BOTTOM_RADIUS + 1
            corner = QRect(viewport.width() - radius, viewport.height() - radius, radius, radius)
            # Qt moves already painted pixels during a scroll. Repaint the old arc and the new one.
            viewport.update(corner)
            viewport.update(corner.translated(0, dy))

    def paintEvent(self, event):
        if self._diff_bands:
            viewport = self.viewport()
            bounds = QRectF(viewport.rect())
            radius = min(self.DIFF_BOTTOM_RADIUS, bounds.width() / 2, bounds.height() / 2)
            corner_rect = QRectF(bounds.right() - radius, bounds.bottom() - radius, radius, radius)
            corner = None
            if self._round_diff_bottom and QRectF(event.rect()).intersects(corner_rect):
                shape = QPainterPath()
                # Extend the rounded rect past the top and left to round only the bottom right.
                shape.addRoundedRect(bounds.adjusted(-radius, -radius, 0, 0), radius, radius)
                corner = (corner_rect, shape)
            clip_top = event.rect().top()
            clip_bottom = event.rect().bottom()
            pal = self._band_palette()
            dpr = viewport.devicePixelRatioF() or 1.0
            inline_map = self._inline_ranges
            kinds = self._line_kinds
            paint_left_bar = self.DIFF_CODE_LEFT_PAD == 0
            width = bounds.width()
            with QPainter(viewport) as painter:
                run_fill = None
                run_top = 0.0
                run_bottom = 0.0
                pending_inline = []
                pending_bars = []
                for block, top, bottom in self.visible_block_spans(clip_top, clip_bottom):
                    y0 = round(top * dpr) / dpr
                    y1 = round(bottom * dpr) / dpr
                    h = y1 - y0
                    if h > 0.0:
                        num = block.blockNumber()
                        fill, bar = self.diff_row_band(block.text(), num)
                        if fill is run_fill and fill is not None and abs(y0 - run_bottom) <= 1.0 / dpr:
                            run_bottom = y1
                        else:
                            if run_fill is not None and run_bottom > run_top:
                                self._fill_diff_rect(
                                    painter, QRectF(0.0, run_top, width, run_bottom - run_top),
                                    run_fill, corner,
                                )
                            run_fill = fill
                            run_top = y0
                            run_bottom = y1
                        inline = inline_map.get(num)
                        if inline:
                            pending_inline.append((block, QRectF(0.0, y0, width, h), num, inline))
                        if paint_left_bar and bar is not None:
                            pending_bars.append((y0, h, bar))
                if run_fill is not None and run_bottom > run_top:
                    self._fill_diff_rect(
                        painter, QRectF(0.0, run_top, width, run_bottom - run_top),
                        run_fill, corner,
                    )
                for block_i, snapped_band, num, inline in pending_inline:
                    kind = kinds[num] if num < len(kinds) else ''
                    emph = pal['added_emph'] if kind == '+' else pal['removed_emph']
                    self._paint_inline_ranges(painter, block_i, snapped_band, emph, inline, corner)
                for y0, h, bar in pending_bars:
                    painter.fillRect(QRectF(0.0, y0, 2.0, h), bar)
        super().paintEvent(event)

    def content_height_hint(self) -> int:
        doc = self.document()
        total = 0.0
        block = doc.firstBlock()
        while block.isValid():
            if block.isVisible():
                total += self.blockBoundingRect(block).height()
            block = block.next()
        margins = self.contentsMargins()
        doc_margin = doc.documentMargin() * 2.0
        return max(28, round(total + doc_margin + margins.top() + margins.bottom() + 4))

    def _sync_highlighter_kinds(self):
        self.document().setProperty('_line_kinds', self._line_kinds)
        setter = getattr(self.highlighter, 'set_line_kinds', None)
        if callable(setter):
            setter(self._line_kinds)

    def clear(self):
        self._raw_patch = None
        self._diff_numbers = []
        self._line_kinds = []
        self._inline_ranges = {}
        self._unpaired_emphasis = set()
        self._sync_highlighter_kinds()
        super().clear()

    def toPlainText(self):
        if self._diff_bands and self._raw_patch is not None:
            return self._raw_patch
        return super().toPlainText()

    def _set_document_text(self, text):
        self._live_resize = False
        self.highlighter.visible_blocks = (0, 0)
        super().setPlainText(text)
        self.refresh_colors()

    def setPlainText(self, text):
        self._raw_patch = None
        self._diff_numbers = []
        self._line_kinds = []
        self._inline_ranges = {}
        self._unpaired_emphasis = set()
        self._sync_highlighter_kinds()
        self._set_document_text(text)

    def begin_live_resize(self):
        self._live_resize = True
        return True

    def end_live_resize(self):
        if not getattr(self, '_live_resize', False):
            return
        self._live_resize = False
        self.refresh_colors()

    def refresh_colors(self, *_):
        if getattr(self, '_live_resize', False):
            return
        if self.highlighter.document() is None or getattr(self, '_refreshing_colors', False):
            return
        self._refreshing_colors = True
        try:
            # Allow a little overscan; actual colors are refreshed on scroll.
            first = self.firstVisibleBlock().blockNumber()
            count = max(1, self.viewport().height() // max(1, self.fontMetrics().lineSpacing())) + 4
            self.highlighter.visible_blocks = (first, first + count)
            needs_rehighlight = getattr(self.highlighter, 'needs_rehighlight', None)
            mark_rehighlighted = getattr(self.highlighter, 'mark_rehighlighted', None)
            theme_state = int(theme.is_dark())
            for block, _, _ in self.visible_block_spans(0, self.viewport().height()):
                due = needs_rehighlight(block) if callable(needs_rehighlight) else block.userState() != theme_state
                if due:
                    self.highlighter.rehighlightBlock(block)
                    if callable(mark_rehighlighted):
                        mark_rehighlighted(block)
        finally:
            self._refreshing_colors = False

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh_colors()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, 'highlighter'):
            self.refresh_colors()
        if self._diff_bands:
            self._sync_gutter_metrics()
        overlay = getattr(self, '_scrollbar_overlay', None)
        if overlay is not None:
            overlay.sync()

    def _sync_diff_gutter(self, *_):
        if self._diff_bands:
            self._sync_gutter_metrics()

    def _diff_gutter_digits(self):
        """diff 行号栏按整份补丁的最大行号定宽，避免滚动跨 99↔100 / 999↔1000 时整页横跳。"""
        cached = getattr(self, '_diff_max_digits', None)
        if cached is not None:
            return cached
        highest = max((n for n in self.line_numbers if n is not None), default=1)
        digits = max(2, len(str(highest)))
        self._diff_max_digits = digits
        return digits

    def _sync_gutter_metrics(self):
        if getattr(self, '_diff_bands', False):
            digits = self._diff_gutter_digits()
            width = max(26, round(self.fontMetrics().horizontalAdvance('9') * digits + 12)) + self.DIFF_CODE_LEFT_PAD
        else:
            digits = len(str(max(1, self.blockCount())))
            width = max(48, self.fontMetrics().horizontalAdvance('9') * digits + 24)
        self.gutter_width = width
        if self.viewportMargins().left() != width:
            self.setViewportMargins(width, 0, 0, 0)
        tab_stop = self.fontMetrics().horizontalAdvance(' ') * 4
        if abs(self.tabStopDistance() - tab_stop) > 0.1:
            self.setTabStopDistance(tab_stop)
        self.place_gutter()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange) and hasattr(self, '_diff_bands'):
            self._sync_gutter_metrics()

    def _sync_lines(self, *_):
        # Diff 的行号来自补丁 hunk 头（+ 侧新行号 / - 侧旧行号），不是块序号。
        # 文档因为字号、换行偏好或主题重新排版时也会走到这里，如果无条件写成
        # range(1, N)，行号就会整体变成 1..N —— 同一份补丁在两种主题下显示
        # 两套行号，正是用户截图里那种“只是换了个主题”的漂移。
        if self._diff_bands and self._diff_numbers:
            count = self.blockCount()
            numbers = list(self._diff_numbers[:count])
            if len(numbers) < count:
                numbers.extend([None] * (count - len(numbers)))
            self.line_numbers = numbers
            self._diff_max_digits = max(2, len(str(max((n for n in numbers if n is not None), default=1))))
        else:
            self.line_numbers = range(1, self.blockCount() + 1)
            self._diff_max_digits = None
        self._sync_gutter_metrics()

    def set_patch(self, patch):
        # A terminal newline belongs to the patch, but it does not end with another diff row.
        display_patch = patch.removesuffix('\n') if self._diff_bands else patch
        lines = display_patch.split('\n')
        numbers, old, new = [], None, None
        kinds, display_lines, hidden_indices = [], [], []
        for index, line in enumerate(lines):
            hunk = re.match(r'^@@ -(\d+)(?:,\d+)? \+(\d+)', line)
            number = None
            kind = ''
            display_line = line
            if hunk:
                old, new = int(hunk[1]), int(hunk[2])
                kind = '@'
                if self._diff_bands:
                    hidden_indices.append(index)
            elif old is not None:
                if line.startswith('+'):
                    number, new = new, new + 1
                    kind = '+'
                    if self._diff_bands:
                        display_line = line[1:]
                elif line.startswith('-'):
                    number, old = old, old + 1
                    kind = '-'
                    if self._diff_bands:
                        display_line = line[1:]
                elif line.startswith(' '):
                    number, old, new = new, old + 1, new + 1
                    kind = ' '
                    if self._diff_bands:
                        display_line = line[1:]
            elif self._diff_bands and line.startswith(('--- ', '+++ ', 'diff --git ', 'index ')):
                kind = 'H'
                hidden_indices.append(index)
            numbers.append(number)
            kinds.append(kind)
            display_lines.append(display_line)
        self._raw_patch = patch if self._diff_bands else None
        self._diff_numbers = numbers if self._diff_bands else []
        self._line_kinds = kinds if self._diff_bands else []
        if self._diff_bands:
            self._compute_inline_diff(display_lines, kinds)
        else:
            self._inline_ranges = {}
            self._unpaired_emphasis = set()
        self._sync_highlighter_kinds()
        self._set_document_text('\n'.join(display_lines) if self._diff_bands else patch)
        doc = self.document()
        for index in hidden_indices:
            block = doc.findBlockByNumber(index)
            if block.isValid():
                block.setVisible(False)
                doc.markContentsDirty(block.position(), max(1, block.length()))
        self.line_numbers = numbers
        self._diff_max_digits = max(2, len(str(max((n for n in numbers if n is not None), default=1))))
        self._sync_gutter_metrics()


def drop_item_focus_ring(view):
    """去掉文件树 / 搜索结果选中行外面的焦点框。

    那一圈是样式用调色板的 Highlight 色画的；圆角选中底画在上面，四条直边被
    盖住，只剩四个角的蓝色小括号，看着像凭空多了个小方框。Highlight 置成透明
    就整圈消失——选中态本来就由 QSS 的 selected 底色表达。
    """
    palette = view.palette()
    if not palette.color(QPalette.ColorRole.Highlight).alpha():
        return
    palette.setColor(QPalette.ColorRole.Highlight, QColor(0, 0, 0, 0))
    view.setPalette(palette)


class _NoFocusRing:
    """QSS 抛光、换主题都会把调色板刷回默认值，所以这些时机之后要再补一刀。"""

    _PALETTE_EVENTS = (QEvent.Type.Polish, QEvent.Type.StyleChange, QEvent.Type.PaletteChange)

    def event(self, event):
        handled = super().event(event)
        if event.type() in self._PALETTE_EVENTS:
            drop_item_focus_ring(self)
        return handled


_ALIGN_LEFT_SINGLE = Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextSingleLine
_ALIGN_CENTER_SINGLE = Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextSingleLine


class CrispTextLabel(QLabel):
    """Single-line label painted onto an alpha layer for grayscale antialiasing."""

    def __init__(self, text='', parent=None, *, role='ink', elide_mode=Qt.TextElideMode.ElideRight):
        super().__init__(text, parent)
        self._color_role = role
        self._elide_mode = elide_mode

    def sizeHint(self):
        base = super().sizeHint()
        text = self.text()
        if not text:
            return base
        metrics = QFontMetricsF(self.font())
        margins = self.contentsMargins()
        width = round(metrics.horizontalAdvance(text)) + margins.left() + margins.right() + 2
        height = round(metrics.height()) + margins.top() + margins.bottom()
        return QSize(max(base.width(), width), max(base.height(), height))

    def paintEvent(self, event):
        text = self.text()
        if not text:
            return
        rect = QRectF(self.contentsRect())
        if rect.width() <= 1 or rect.height() <= 1:
            return
        with QPainter(self) as painter:
            font = self.font()
            painter.setFont(font)
            painter.setPen(theme.token_color(self._color_role if self.isEnabled() else 'faint'))
            fm = QFontMetricsF(font)
            elided = fm.elidedText(text, self._elide_mode, max(1.0, rect.width()))
            # Tighten the alpha layer width to the actual text advance so horizontal resizes
            # keep hitting _sidebar_text_layer cache whenever the elided string is unchanged.
            text_w = min(rect.width(), ceil(fm.horizontalAdvance(elided)) + 2.0)
            draw_sidebar_text(
                painter,
                QRectF(rect.x(), rect.y(), text_w, rect.height()),
                elided,
                _ALIGN_LEFT_SINGLE,
            )


class _WorkspaceTreeDelegate(QStyledItemDelegate):
    """Render tree labels via alpha compositing so Windows keeps grayscale AA."""

    def __init__(self, parent=None, *, row_height=27):
        super().__init__(parent)
        self._row_height = row_height

    def _resolved_font(self, option):
        widget = option.widget
        if widget is not None:
            font = widget.font()
            if font.families() and font.families()[0] == UI_FONT_STACK[0]:
                return font
        return navigation_font(13, 500)

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        font = self._resolved_font(option)
        option.font = font
        option.fontMetrics = QFontMetrics(font)

    def sizeHint(self, option, index):
        hint = super().sizeHint(option, index)
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        min_height = max(ui_px(self._row_height), opt.fontMetrics.height() + 8)
        hint.setHeight(max(hint.height(), min_height))
        return hint

    def refresh_typography(self):
        parent = self.parent()
        if parent is not None and hasattr(parent, 'viewport'):
            parent.viewport().update()

    def paint(self, painter, option, index):
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        text = opt.text
        style = opt.widget.style() if opt.widget is not None else QApplication.style()
        text_rect = QRectF(style.subElementRect(QStyle.SubElement.SE_ItemViewItemText, opt, opt.widget))

        base = QStyleOptionViewItem(opt)
        base.text = ''
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, base, painter, opt.widget)

        if not text or text_rect.width() <= 1:
            return
        painter.save()
        painter.setFont(opt.font)
        enabled = bool(opt.state & QStyle.StateFlag.State_Enabled)
        painter.setPen(theme.token_color('ink' if enabled else 'faint'))
        painter.setClipRect(text_rect, Qt.ClipOperation.IntersectClip)
        elided = QFontMetricsF(opt.font).elidedText(text, opt.textElideMode, max(1.0, text_rect.width()))
        draw_sidebar_text(
            painter,
            text_rect,
            elided,
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextSingleLine,
        )
        painter.restore()


class WorkspaceTree(_NoFocusRing, RevealScrollAreaMixin, QTreeView):
    def __init__(self, parent=None, *, row_height=27):
        super().__init__(parent)
        self.setDragEnabled(True)
        self.setDragDropMode(QTreeView.DragDropMode.DragOnly)
        self.setDefaultDropAction(Qt.DropAction.CopyAction)
        self.setEditTriggers(QTreeView.EditTrigger.NoEditTriggers)
        self._hover_row_index = None
        enable_item_view_hover(self)
        self.setFont(navigation_font(13, 500))
        self.setItemDelegate(_WorkspaceTreeDelegate(self, row_height=row_height))

    def _repaint_hover_row(self, index):
        if index is None or not index.isValid():
            return
        rect = self.visualRect(index)
        if rect.isValid():
            self.viewport().update(QRect(0, rect.y(), self.viewport().width(), rect.height()))

    def _set_hover_pos(self, pos):
        hovered = self.indexAt(pos)
        next_index = hovered if hovered.isValid() else None
        if next_index != self._hover_row_index:
            prev = self._hover_row_index
            self._hover_row_index = next_index
            self._repaint_hover_row(prev)
            self._repaint_hover_row(next_index)

    def viewportEvent(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            self._set_hover_pos(event.position().toPoint())
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            if self._hover_row_index is not None:
                prev = self._hover_row_index
                self._hover_row_index = None
                self._repaint_hover_row(prev)
        return super().viewportEvent(event)

    def mouseMoveEvent(self, event):
        self._set_hover_pos(event.pos())
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        if self._hover_row_index is not None:
            prev = self._hover_row_index
            self._hover_row_index = None
            self._repaint_hover_row(prev)
        super().leaveEvent(event)

    def drawRow(self, painter, option, index):
        selected = bool(option.state & QStyle.StateFlag.State_Selected) or bool(
            self.selectionModel() and self.selectionModel().isSelected(index)
        )
        hovered = not selected and self._hover_row_index is not None and index == self._hover_row_index
        if selected or hovered:
            row_rect = theme.sidebar_row_area(option.rect)
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            theme.paint_sidebar_row_background(painter, row_rect, selected=selected)
            painter.restore()
        opt = QStyleOptionViewItem(option)
        opt.state &= ~QStyle.StateFlag.State_HasFocus
        super().drawRow(painter, opt, index)

    def drawBranches(self, painter, rect, index):
        if rect.isEmpty() or not self.model().hasChildren(index):
            return
        rtl = self.layoutDirection() == Qt.LayoutDirection.RightToLeft
        x = rect.left() + self.indentation() / 2 if rtl else rect.right() + 1 - self.indentation() / 2
        y = rect.center().y() + 0.5
        selected = bool(self.selectionModel() and self.selectionModel().isSelected(index))
        hovered = self._hover_row_index is not None and index == self._hover_row_index
        draw_chevron(
            painter,
            QPointF(x, y),
            direction='down' if self.isExpanded(index) else ('left' if rtl else 'right'),
            size=3.0,
            color=theme.token('ink_soft' if (selected or hovered) else 'muted'),
        )


class WorkspaceResults(_NoFocusRing, RevealListWidget):
    pass


class ArtifactChipDelegate(QStyledItemDelegate):
    """与工作台入口同源的无描边全圆角胶囊产物行：与上方动作行严格等宽对齐，悬停加深并亮出右箭头。"""

    ROW_HEIGHT = 40
    PILL_HEIGHT = 36
    GLYPH = 16

    def sizeHint(self, option, index):
        return QSize(0, self.ROW_HEIGHT)

    def paint(self, painter, option, index):
        from codepulse.desktop.workspace.desktop_file_icons import file_icon_kind
        from codepulse.desktop.workspace.desktop_workspace import paint_icon

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        row = QRectF(option.rect).adjusted(0.0, 2.0, 0.0, -2.0)
        cy = row.center().y()
        pad_x = 14.0
        radius = row.height() / 2.0
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        active = selected or hovered

        if active:
            fill_token = 'selected' if selected else 'hover'
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color(fill_token))
            painter.drawRoundedRect(row, radius, radius)

        decoration = index.data(Qt.ItemDataRole.DecorationRole)
        path = index.data(Qt.ItemDataRole.UserRole)
        icon_rect = QRectF(row.left() + pad_x, cy - self.GLYPH * 0.5, float(self.GLYPH), float(self.GLYPH))
        if path is not None:
            paint_icon(painter, file_icon_kind(path), theme.token('ink' if active else 'muted'), icon_rect)
        elif isinstance(decoration, QIcon):
            decoration.paint(painter, icon_rect.toRect())

        chev_x = row.right() - pad_x - 3.0
        if active:
            draw_chevron(painter, QPointF(chev_x, cy), direction='right', size=3.0, color=theme.token('muted'))

        size_label = str(index.data(Qt.ItemDataRole.UserRole + 1) or '')
        size_w = 0.0
        size_right = (chev_x - 10.0) if active else (row.right() - pad_x)
        if size_label and row.width() > 210:
            size_font = workbench_ui_font(11.5, 400)
            size_w = QFontMetricsF(size_font).horizontalAdvance(size_label)
            painter.setFont(size_font)
            painter.setPen(theme.token_color('muted'))
            draw_text_centred(
                painter,
                QRectF(size_right - size_w - 2.0, row.top(), size_w + 4.0, row.height()),
                size_label,
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
            )

        title_left = icon_rect.right() + 12.0
        text_right = (size_right - size_w - 10.0) if size_w > 0.0 else size_right
        available = max(24.0, text_right - title_left)
        font = workbench_ui_font(13.5, 500)
        painter.setFont(font)
        text = QFontMetricsF(font).elidedText(index.data() or '', Qt.TextElideMode.ElideMiddle, available)
        painter.setPen(theme.token_color('ink'))
        draw_text_centred(painter, QRectF(title_left, row.top(), available, row.height()), text)
        painter.restore()


def workbench_ui_font(size=12.5, weight=500):
    font = navigation_font(size, int(weight))
    font.setFamilies(list(UI_FONT_STACK))
    return apply_font_weight(font, int(weight))


class WorkbenchChangeDelegate(QStyledItemDelegate):
    """One row per file with unified UI typography, optional inline stats, and soft status badge."""

    ROW_HEIGHT = 29
    _COMPACT_ICONS = {'python': 'change_python', 'markdown_color': 'change_markdown'}
    _STATUS_PALETTE = {
        False: {
            'A': (QColor('#008a42'), QColor(0, 174, 84, 28)),
            'M': (QColor('#9a6700'), QColor(180, 118, 0, 26)),
            'D': (QColor('#cf222e'), QColor(223, 38, 38, 26)),
        },
        True: {
            'A': (QColor('#4ade80'), QColor(63, 185, 80, 38)),
            'M': (QColor('#e5b94c'), QColor(226, 179, 64, 38)),
            'D': (QColor('#f87171'), QColor(248, 81, 73, 38)),
        },
    }

    def __init__(self, parent=None):
        super().__init__(parent)
        self._fonts_ready = False

    def refresh_typography(self):
        self._fonts_ready = False

    def _update_fonts(self):
        if self._fonts_ready:
            return
        from codepulse.font_catalog import WORKSPACE_MONO_FONT_STACK
        families = tuple(dict.fromkeys((UI_FONT_STACK[0], 'Segoe UI', 'Noto Sans SC', 'Microsoft YaHei UI', *UI_FONT_STACK)))
        # Keep the change list locked to the diff pane's fixed IDE density
        # (WorkspaceCode sets ABSOLUTE_TEXT in diff mode), sharing Inter + Noto Sans SC
        # with the diff header beside it so filenames match across the splitter.
        self._name_font = text_font(13, family=families[0], families=families, scaled=False)
        apply_font_weight(self._name_font, 500)
        self._dir_font = text_font(11.5, family=families[0], families=families, scaled=False)
        mono_head = WORKSPACE_MONO_FONT_STACK[0]
        self._status_font = text_font(10.5, family=mono_head, families=WORKSPACE_MONO_FONT_STACK, scaled=False)
        apply_font_weight(self._status_font, 700)
        self._stats_font = text_font(11, family=mono_head, families=WORKSPACE_MONO_FONT_STACK, scaled=False)
        apply_font_weight(self._stats_font, 500)
        try:
            self._stats_font.setFeature(self._stats_font.Tag.fromString('tnum'), 1)
        except Exception:
            pass
        for font in (self._name_font, self._dir_font, self._status_font, self._stats_font):
            font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        self._name_metrics = QFontMetricsF(self._name_font)
        self._dir_metrics = QFontMetricsF(self._dir_font)
        self._stats_metrics = QFontMetricsF(self._stats_font)
        self._fonts_ready = True

    def sizeHint(self, option, index):
        return QSize(0, self.ROW_HEIGHT)

    def paint(self, painter, option, index):
        from codepulse.desktop.workspace.desktop_diff import ADDED_COLOR, REMOVED_COLOR
        from codepulse.desktop.workspace.desktop_file_icons import file_icon_kind
        from codepulse.desktop.workspace.desktop_workspace import paint_icon

        self._update_fonts()
        row = QRectF(option.rect)
        dark = theme.is_dark()
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        painter.save()
        painter.setClipRect(row, Qt.ClipOperation.IntersectClip)
        if selected or hovered:
            role = 'selected' if selected else 'hover'
            card = row.adjusted(6.0, 1.0, -6.0, -1.0)
            border = QColor(255, 255, 255, 16) if (dark and selected) else None
            theme.paint_surface(painter, card, 7.0, fill=theme.token_color(role), border=border)

        raw_path = str(index.data() or '').replace('\\', '/')
        directory, _, name = raw_path.rpartition('/')
        icon_size = 16
        icon_rect = QRect(round(row.left()) + 14, round(row.center().y() - icon_size / 2),
                          icon_size, icon_size)
        kind = file_icon_kind(name)
        paint_icon(painter, self._COMPACT_ICONS.get(kind, kind), theme.token('muted'), icon_rect)

        data = index.data(Qt.ItemDataRole.UserRole)
        status = data[0] if data else 'M'
        added = int(data[1] or 0) if data and len(data) > 1 else 0
        removed = int(data[2] or 0) if data and len(data) > 2 else 0

        palette = self._STATUS_PALETTE[dark]
        badge_ink, badge_bg = palette.get(status, palette['M'])
        badge_size = 17.0
        badge_rect = QRectF(row.right() - 12.0 - badge_size, row.center().y() - badge_size * 0.5, badge_size, badge_size)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(badge_bg)
        painter.drawRoundedRect(badge_rect, 4.5, 4.5)
        painter.setFont(self._status_font)
        painter.setPen(badge_ink)
        draw_sidebar_text(painter, badge_rect, status, _ALIGN_CENTER_SINGLE)

        left = row.left() + 36.0
        right = badge_rect.left() - 6.0

        # Show compact per-file +/- counters before the status badge when they fit
        # without squeezing the filename itself.
        stat_parts = []
        if added > 0:
            stat_parts.append((f'+{added}', theme.color(ADDED_COLOR)))
        if removed > 0:
            stat_parts.append((f'-{removed}', theme.color(REMOVED_COLOR)))
        full_name_w = ceil(self._name_metrics.horizontalAdvance(name)) + 1
        if stat_parts and row.width() >= 210:
            stats_w = sum(self._stats_metrics.horizontalAdvance(t) for t, _ in stat_parts) + (5.0 if len(stat_parts) == 2 else 0.0)
            if right - left - (stats_w + 8.0) >= full_name_w:
                sx = right - stats_w
                painter.setFont(self._stats_font)
                for idx_part, (part_text, part_color) in enumerate(stat_parts):
                    pw = self._stats_metrics.horizontalAdvance(part_text)
                    painter.setPen(part_color)
                    draw_sidebar_text(painter, QRectF(sx, row.y(), pw + 1.0, row.height()), part_text, _ALIGN_LEFT_SINGLE)
                    sx += pw + (5.0 if idx_part == 0 else 0.0)
                right = right - stats_w - 8.0

        available = max(0.0, right - left)
        title = self._name_metrics.elidedText(name, Qt.TextElideMode.ElideMiddle, int(available))
        name_width = min(available, ceil(self._name_metrics.horizontalAdvance(title)) + 1)
        painter.setFont(self._name_font)
        painter.setPen(theme.token_color('ink' if (selected or hovered) else 'ink_soft'))
        draw_sidebar_text(painter, QRectF(left, row.y(), name_width, row.height()), title, _ALIGN_LEFT_SINGLE)

        dir_left = left + name_width + 6.0
        dir_width = right - dir_left
        if directory and directory != '.' and dir_width > self._dir_metrics.horizontalAdvance('…'):
            label = self._dir_metrics.elidedText(directory, Qt.TextElideMode.ElideLeft, int(dir_width))
            # Align the smaller directory text to the same visual baseline as the filename.
            baseline_shift = ((self._name_metrics.ascent() - self._name_metrics.descent())
                              - (self._dir_metrics.ascent() - self._dir_metrics.descent())) / 2
            painter.setFont(self._dir_font)
            painter.setPen(theme.token_color('muted'))
            draw_sidebar_text(painter, QRectF(dir_left, row.y() + baseline_shift, dir_width, row.height()),
                              label, _ALIGN_LEFT_SINGLE)
        painter.restore()


class WorkbenchAction(KeyboardFocusMixin, QPushButton):
    """极简无边框单行入口：单色线框图标 + 标题，悬停呈现柔和中性灰底。"""

    HEIGHT = 36
    GLYPH = 16

    def __init__(self, label, kind, pixmap_factory, parent=None, *, owner=None):
        super().__init__(label, parent)
        self.setObjectName('workbenchAction')
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(self.HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName(label)
        self.kind = kind
        self._owner = owner
        self._factory = pixmap_factory
        self._glyph = None
        self._hovered = False
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.sync_theme()

    def sync_theme(self):
        self._glyph = self._factory(self.kind)
        self.update()

    def _is_active(self):
        return self._hovered or self.underMouse() or self.isDown() or self.paints_keyboard_focus()

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        if not self._hovered and self.rect().contains(event.position().toPoint()):
            self._hovered = True
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._hovered = False
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            if not self._hovered:
                self._hovered = True
                self.update()
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            if self._hovered:
                self._hovered = False
                self.update()
        return super().event(event)

    def focusInEvent(self, event):
        self.update()
        super().focusInEvent(event)

    def focusOutEvent(self, event):
        self.update()
        super().focusOutEvent(event)

    def mousePressEvent(self, event):
        super().mousePressEvent(event)
        self.update()

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        self.update()

    def paintEvent(self, event):
        from codepulse.desktop.workspace.desktop_workspace import paint_icon

        active = self._is_active()
        pressed = self.isDown()
        rect = QRectF(self.rect())
        cy = rect.center().y()
        pad_x = 14.0
        radius = rect.height() / 2.0

        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

            if active:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color('selected' if pressed else 'hover'))
                painter.drawRoundedRect(rect, radius, radius)

            icon_rect = QRectF(pad_x, cy - self.GLYPH * 0.5, float(self.GLYPH), float(self.GLYPH))
            paint_icon(painter, self.kind, theme.token('ink' if active else 'muted'), icon_rect)

            chev_x = rect.right() - pad_x - 3.0
            if active:
                draw_chevron(painter, QPointF(chev_x, cy), direction='right', size=3.0, color=theme.token('muted'))

            title_left = icon_rect.right() + 12.0
            title_avail = max(24.0, (chev_x - 10.0) - title_left)
            title_font = workbench_ui_font(13.5, 500)
            title_elided = QFontMetricsF(title_font).elidedText(self.text(), Qt.TextElideMode.ElideRight, title_avail)
            painter.setFont(title_font)
            painter.setPen(theme.token_color('ink'))
            draw_text_centred(painter, QRectF(title_left, rect.top(), title_avail, rect.height()), title_elided)


class WorkbenchBlock(QFrame):
    """开放式无框单列入口容器。"""

    def paintEvent(self, event):
        super().paintEvent(event)


class WorkbenchHome(QFrame):
    """CodePulse 工作台首页：极简 4 行无框单列入口 + 会话产物。"""

    ACTIONS = (
        ('browser', '打开浏览器', 'open_in_browser'),
        ('folder', '查看工作空间', 'reveal_workspace'),
        ('history', '查看变更', 'show_changes'),
        ('terminal', '打开终端', 'open_terminal'),
    )
    WIDTH = 340

    def __init__(self, owner, pixmap_factory):
        super().__init__()
        self.setObjectName('workbenchHome')
        self.owner = owner
        # 保留隐藏占位以兼容外部对 home.header.update() 的调用。
        self.header = QWidget(self)
        self.header.setObjectName('workbenchHomeHeader')
        self.header.hide()
        outer = QVBoxLayout(self)
        self.outer = outer
        outer.setContentsMargins(20, 24, 20, 24)
        outer.setSpacing(0)
        outer.addStretch(1)
        self.block = WorkbenchBlock()
        self.block.setObjectName('workbenchActions')
        rows = QVBoxLayout(self.block)
        rows.setContentsMargins(0, 0, 0, 0)
        rows.setSpacing(4)
        self.actions = []
        for kind, label, method in self.ACTIONS:
            row = WorkbenchAction(label, kind, pixmap_factory, owner=owner)
            row.clicked.connect(getattr(owner, method))
            rows.addWidget(row)
            self.actions.append(row)
        outer.addWidget(self.block, 0, Qt.AlignmentFlag.AlignHCenter)
        self.artifact_section = QWidget()
        artifacts = QVBoxLayout(self.artifact_section)
        artifacts.setContentsMargins(0, 24, 0, 0)
        artifacts.setSpacing(6)
        heading_row = QHBoxLayout()
        heading_row.setContentsMargins(14, 0, 14, 0)
        heading_row.setSpacing(0)
        self.artifact_heading = SectionHeading()
        self.artifact_heading.setObjectName('workbenchArtifactHeading')
        self.artifact_heading.setChecked(True)
        self.artifact_heading.toggled.connect(self._toggle_artifacts)
        heading_row.addWidget(self.artifact_heading, 0, Qt.AlignmentFlag.AlignLeft)
        heading_row.addStretch(1)
        artifacts.addLayout(heading_row)
        self.artifact_list = WorkspaceResults()
        self.artifact_list.setObjectName('workbenchArtifacts')
        self.artifact_list.setFrameShape(QFrame.Shape.NoFrame)
        self.artifact_list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.artifact_list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.artifact_list.setCursor(Qt.CursorShape.PointingHandCursor)
        self.artifact_list.setItemDelegate(ArtifactChipDelegate(self.artifact_list))
        self.artifact_list.setIconSize(QSize(16, 16))
        self.artifact_list.setSpacing(0)
        self.artifact_list.setContentsMargins(0, 0, 0, 0)
        self.artifact_list.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.artifact_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.artifact_list.itemClicked.connect(self._open_artifact)
        artifacts.addWidget(self.artifact_list)
        outer.addWidget(self.artifact_section, 0, Qt.AlignmentFlag.AlignHCenter)
        self.artifact_section.hide()
        self.artifact_paths = []
        outer.addStretch(1)

    def _reset_artifact_state(self):
        self.artifact_list.clearSelection()
        self.artifact_list.setCurrentRow(-1)
        viewport = self.artifact_list.viewport()
        QApplication.sendEvent(viewport, QEvent(QEvent.Type.HoverLeave))
        QApplication.sendEvent(viewport, QEvent(QEvent.Type.Leave))
        viewport.update()

    def showEvent(self, event):
        super().showEvent(event)
        self._reset_artifact_state()
        for row in self.actions:
            row.update()

    def hideEvent(self, event):
        self._reset_artifact_state()
        super().hideEvent(event)

    def _open_artifact(self, item):
        from codepulse.desktop.workspace.desktop_artifacts import open_artifact
        self._reset_artifact_state()
        open_artifact(self, item.data(Qt.ItemDataRole.UserRole))

    def _toggle_artifacts(self, expanded):
        from codepulse.desktop.theme import desktop_ui as ui
        with ui.disclosure_batch(self.artifact_section):
            self.artifact_list.setVisible(expanded)
            self.artifact_heading.setText(f'产物 ({len(self.artifact_paths)})')

    def set_artifacts(self, paths):
        # 本地已删除的文件不再列出：产物列表反映“现在还能打开的东西”。
        paths = [p for p in dict.fromkeys(paths) if p.is_file()]
        if paths == self.artifact_paths:
            return
        from codepulse.desktop.workspace.desktop_artifacts import artifact_icon, file_size
        from codepulse.desktop.workspace.desktop_workspace import icon
        self.artifact_paths = paths
        self.artifact_list.clear()
        for path in paths:
            size_text = file_size(path)
            item = QListWidgetItem(icon(artifact_icon(path), theme.token('muted'), self.devicePixelRatioF(), 20), path.name)
            item.setSizeHint(QSize(0, ArtifactChipDelegate.ROW_HEIGHT))
            item.setData(Qt.ItemDataRole.UserRole, path)
            item.setData(Qt.ItemDataRole.UserRole + 1, size_text)
            item.setToolTip(f'{path.name} · {size_text}')
            self.artifact_list.addItem(item)
        row_spacing = self.artifact_list.spacing()
        list_h = len(paths) * (ArtifactChipDelegate.ROW_HEIGHT + row_spacing * 2) + 4
        self.artifact_list.setFixedHeight(min(240, max(44, list_h)))
        self.artifact_section.setVisible(bool(paths))
        self._toggle_artifacts(self.artifact_heading.isChecked())
        self._size_columns()

    def _size_columns(self):
        width = max(220, min(420 if self.artifact_paths else self.WIDTH, self.width() - 40))
        self.block.setFixedWidth(width)
        self.artifact_section.setFixedWidth(width)

    def sync_theme(self):
        for row in self.actions:
            row.sync_theme()
        self.artifact_list.viewport().update()
        self.update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._size_columns()


class WorkbenchEmptyIllustration(QWidget):
    """Minimalist geometric emblem shared by empty workbench views."""

    def __init__(self, kind='browser', parent=None):
        super().__init__(parent)
        self.kind = kind
        self.setFixedSize(56, 56)

    def paintEvent(self, event):
        dark = theme.is_dark()
        halo = QColor(theme.token_color('ink'))
        halo.setAlpha(11 if dark else 9)
        stroke = QColor(theme.token_color('muted'))
        stroke.setAlpha(185 if dark else 170)

        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            center = QPointF(self.width() / 2.0, self.height() / 2.0)

            # Soft borderless circular mist instead of a heavy boxed frame.
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(halo)
            painter.drawEllipse(center, 24.0, 24.0)

            pen = QPen(stroke, 1.35, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)

            if self.kind == 'browser':
                r = 12.5
                painter.drawEllipse(center, r, r)
                painter.drawLine(QPointF(center.x() - r, center.y()), QPointF(center.x() + r, center.y()))
                painter.drawEllipse(QRectF(center.x() - 5.4, center.y() - r, 10.8, r * 2.0))
            else:
                top_node = QPointF(center.x() - 6.5, center.y() - 9.0)
                bot_node = QPointF(center.x() - 6.5, center.y() + 9.0)
                branch_node = QPointF(center.x() + 6.5, center.y() - 3.5)
                painter.drawLine(QPointF(top_node.x(), top_node.y() + 3.0),
                                 QPointF(bot_node.x(), bot_node.y() - 3.0))
                branch = QPainterPath(QPointF(bot_node.x(), bot_node.y() - 3.5))
                branch.cubicTo(
                    QPointF(bot_node.x(), center.y() + 2.0),
                    QPointF(branch_node.x(), center.y() + 2.5),
                    QPointF(branch_node.x(), branch_node.y() + 3.0),
                )
                painter.drawPath(branch)
                for node in (top_node, bot_node, branch_node):
                    painter.drawEllipse(node, 3.0, 3.0)


class CodeFind(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.setObjectName('workspaceFindBar')
        row = QHBoxLayout(self)
        row.setContentsMargins(14, 6, 12, 6)
        row.setSpacing(6)
        self.query = QLineEdit()
        self.query.setObjectName('workspaceFindQuery')
        self.query.setPlaceholderText('在当前文件中查找…')
        self.query.setClearButtonEnabled(True)
        self.query.returnPressed.connect(self.find_next)
        row.addWidget(self.query, 1)
        next_button = QPushButton('下一处')
        next_button.setObjectName('workspaceFindNext')
        next_button.setCursor(Qt.CursorShape.PointingHandCursor)
        next_button.clicked.connect(self.find_next)
        row.addWidget(next_button)
        close = QPushButton()
        close.setObjectName('workspaceFindClose')
        close.setProperty('workspaceIcon', 'close')
        close.setFixedSize(26, 26)
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.setToolTip('关闭 · Esc')
        close.setAccessibleName('关闭查找')
        close.clicked.connect(self.close_find)
        row.addWidget(close)
        self.hide()
        self.shortcut = QShortcut(QKeySequence.StandardKey.Find, owner)
        self.shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.shortcut.activated.connect(self._activate_shortcut)

    def paintEvent(self, event):
        from codepulse.desktop.theme.desktop_ui import draw_hairline
        with QPainter(self) as painter:
            color = QColor(theme.token_color('sidebar_border'))
            color.setAlpha(175 if theme.is_dark() else 190)
            draw_hairline(painter, 0, self.height() - 1, self.width(), color=color)

    def _activate_shortcut(self):
        owner = self.owner
        if not owner.viewer.isHidden() and owner.pages.currentWidget() is getattr(owner, 'workspace_page', None):
            owner.workspace_page.find()
            return
        self.open()

    def open(self):
        owner = self.owner
        page = owner.pages.currentWidget()
        if page is getattr(owner, '_html_preview_page', None):
            # 网页预览里选不中文字（渲染结果不是文本）：切到「代码」再搜，
            # 命中高亮才看得见。否则这个按钮点了什么都不会发生。
            owner.view_modes.setCurrentIndex(1)
            page = owner.pages.currentWidget()
        if owner.viewer.isHidden() or page not in (
            owner.text, owner.document_preview, owner.document_text, owner.changes_page
        ):
            return
        self.show()
        self.query.setFocus()
        self.query.selectAll()

    def close_find(self):
        self.hide()
        editor = self.owner.active_editor()
        if editor is not None:
            editor.setFocus()

    def find_next(self):
        text = self.query.text()
        editor = self.owner.active_editor()
        if editor is None:
            return
        if not text:
            return
        start = editor.textCursor().selectionEnd()
        document = editor.document()
        match = document.find(text, start)
        if match.isNull() and start:
            match = document.find(text, 0)
        if not match.isNull():
            editor.setTextCursor(match)


class _ScopeSegmentButton(QPushButton):
    """Concentric capsule segment button aligned with CodePulse's usage-page segmented track."""

    def __init__(self, text: str, parent=None):
        super().__init__(text, parent)
        self._standalone = False
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setFont(navigation_font(12, 500))
        self.setFixedHeight(22)

    def set_standalone(self, standalone: bool):
        standalone = bool(standalone)
        if self._standalone != standalone:
            self._standalone = standalone
            self.setCursor(Qt.CursorShape.ArrowCursor if standalone else Qt.CursorShape.PointingHandCursor)
            self.updateGeometry()
            self.update()

    def sizeHint(self):
        fm = QFontMetricsF(self.font())
        pad = 4 if self._standalone else 20
        return QSize(round(fm.horizontalAdvance(self.text())) + pad, 22)

    def paintEvent(self, event):
        dark = theme.is_dark()
        checked = self.isChecked()
        enabled = self.isEnabled()
        hovered = self.underMouse() and enabled and not self._standalone
        pressed = self.isDown() and enabled and not self._standalone
        rect = QRectF(self.rect())
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            if not self._standalone:
                r = rect.height() * 0.5
                if checked:
                    pill_rect = rect.adjusted(0.5, 0.5, -0.5, -0.5)
                    if dark:
                        fill = QColor('#262933')
                        edge = QColor(255, 255, 255, 22)
                    else:
                        fill = QColor('#ffffff')
                        edge = QColor(0, 0, 0, 20)
                    painter.setBrush(fill)
                    painter.setPen(QPen(edge, 1.0))
                    painter.drawRoundedRect(pill_rect, r - 0.5, r - 0.5)
                elif hovered or pressed:
                    tint = (
                        QColor(255, 255, 255, 18 if pressed else 11)
                        if dark
                        else QColor(0, 0, 0, 14 if pressed else 8)
                    )
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(tint)
                    painter.drawRoundedRect(rect, r, r)

            if self._standalone or checked:
                ink = theme.token_color('ink')
            elif hovered or pressed:
                ink = theme.token_color('ink_soft')
            elif not enabled:
                ink = QColor(255, 255, 255, 72) if dark else QColor(0, 0, 0, 72)
            else:
                ink = theme.token_color('muted')

            font = QFont(self.font())
            apply_font_weight(font, 500)
            painter.setFont(font)
            painter.setPen(ink)
            align = (
                (Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextSingleLine)
                if self._standalone else
                (Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextSingleLine)
            )
            draw_sidebar_text(painter, rect.adjusted(0.0, -0.5, 0.0, -0.5), self.text(), align)


class ChangeScopeSegmentBar(QFrame):
    """Concentric pill segmented switcher for Changes scope (本会话 / 未提交 / 本轮)."""

    _SEGMENTS = (
        ('session', '本会话', '本会话变更'),
        ('git', '未提交', 'Git 未提交'),
        ('turn', '本轮', '本轮变更'),
    )

    def __init__(self, on_select, parent=None):
        super().__init__(parent)
        self._on_select = on_select
        self._scope = 'session'
        self._git_enabled = True
        self._turn_visible = False
        self._turn_title = ''
        self._segmented = True
        self.setObjectName('workspaceScopeBar')
        self.setFixedHeight(28)
        self._row = QHBoxLayout(self)
        self._row.setContentsMargins(3, 3, 3, 3)
        self._row.setSpacing(2)
        self.buttons = {}
        for key, label, tip in self._SEGMENTS:
            btn = _ScopeSegmentButton(label, self)
            btn.setObjectName('workspaceScopeSegment')
            btn.setProperty('scopeKey', key)
            btn.setToolTip(tip)
            btn.clicked.connect(lambda _checked=False, k=key: self._activate(k))
            self._row.addWidget(btn, 0, Qt.AlignmentFlag.AlignVCenter)
            self.buttons[key] = btn
        self.buttons['turn'].hide()
        self.sync_theme()
        self._sync_states()

    def _activate(self, scope: str):
        if scope == 'git' and not self._git_enabled:
            self._sync_states()
            return
        self.set_scope(scope)
        if callable(self._on_select):
            self._on_select(scope)

    def scope(self) -> str:
        return self._scope

    def set_scope(self, scope: str):
        if scope not in self.buttons:
            scope = 'session'
        self._scope = scope
        self._sync_states()

    def set_scope_tooltip(self, scope: str, tip: str):
        btn = self.buttons.get(scope)
        if btn is not None and tip:
            btn.setToolTip(tip)

    def set_git_enabled(self, enabled: bool, *, branch: str = ''):
        self._git_enabled = bool(enabled)
        btn = self.buttons['git']
        btn.setEnabled(self._git_enabled)
        btn.setVisible(self._git_enabled or self._scope == 'git')
        if self._git_enabled:
            tip = f'Git 未提交 · {branch}' if branch else 'Git 未提交'
        else:
            tip = '非 Git 仓库'
        btn.setToolTip(tip)
        btn.setCursor(Qt.CursorShape.PointingHandCursor if self._git_enabled else Qt.CursorShape.ArrowCursor)
        self._sync_layout_mode()

    def set_turn_state(self, visible: bool, title: str = ''):
        self._turn_visible = bool(visible)
        self._turn_title = title or ''
        btn = self.buttons['turn']
        btn.setVisible(self._turn_visible)
        btn.setToolTip(self._turn_title or '本轮变更')
        self._sync_layout_mode()

    def _sync_layout_mode(self):
        visible_btns = [btn for btn in self.buttons.values() if not btn.isHidden()]
        segmented = len(visible_btns) >= 2
        self._segmented = segmented
        margins = (3, 3, 3, 3) if segmented else (0, 3, 0, 3)
        if self._row.contentsMargins().left() != margins[0]:
            self._row.setContentsMargins(*margins)
        self._row.setSpacing(2 if segmented else 0)
        for btn in self.buttons.values():
            btn.set_standalone(not segmented)
        self.updateGeometry()
        self.update()

    def _sync_states(self):
        self.buttons['git'].setVisible(self._git_enabled or self._scope == 'git')
        for key, btn in self.buttons.items():
            checked = key == self._scope
            btn.blockSignals(True)
            btn.setChecked(checked)
            btn.blockSignals(False)
            btn.update()
        self._sync_layout_mode()

    def paintEvent(self, event):
        if not self._segmented:
            return
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            r = rect.height() * 0.5
            if theme.is_dark():
                fill, border = QColor('#131419'), QColor('#262933')
            else:
                fill, border = QColor('#f2f3f5'), QColor('#e4e5e8')
            painter.setBrush(fill)
            painter.setPen(QPen(border, 1.0))
            painter.drawRoundedRect(rect, r, r)

    def sync_theme(self):
        theme.style_widget(self, 'QFrame#workspaceScopeBar { background: transparent; border: 0; }')
        for btn in self.buttons.values():
            btn.update()
        self.update()


from codepulse.desktop.workspace.desktop_workspace_browser import WorkspaceBrowser as WorkspaceBrowser
from codepulse.desktop.workspace.desktop_workspace_terminal import WorkspaceTerminal as WorkspaceTerminal


