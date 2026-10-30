"""Native chat rows with inline elapsed time and observable tool activity."""
from __future__ import annotations

import json
import math
import re
import time
import weakref
from shiboken6 import isValid
from contextlib import contextmanager, nullcontext
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSignalBlocker, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QBrush, QColor, QCursor, QFont, QFontMetrics, QFontMetricsF, QKeySequence, QLinearGradient, QPainter, QPainterPath, QPen, QTextBlockFormat, QTextCharFormat, QTextCursor, QTextListFormat
from PySide6.QtWidgets import (
    QApplication, QFrame, QGraphicsOpacityEffect, QGridLayout, QHBoxLayout, QLabel, QLayout, QLineEdit, QPlainTextEdit, QPushButton,
    QScrollArea, QSizePolicy, QStyle, QTextBrowser, QToolButton, QToolTip, QVBoxLayout, QWidget, QMessageBox,
)
from PySide6.QtGui import QTextDocument, QTextFormat, QTextLayout, QTextOption

from .agent import Phase
# 行数增减估算与终端版共用（终端也要在工具行 / 回合汇总里显示 +A -D）；
# 放在独立模块避免终端为了一个纯函数把 PySide6 拖进来。
from .editstat import EDIT_TOOLS, edit_stats
from .failure_visibility import failure_state, recovered_tool_failures
from .desktop_tools import failure_reason, quiet_tool_activity, tool_activity_title, tool_display, tool_icon, tool_summary
from .toolnames import canonical_tool_name
from .desktop_diff import DiffStatsLabel
from .desktop_scaling import ABSOLUTE_TEXT
from .desktop_tables import paint_tables, reflow_tables, style_tables, table_clipboard
from .desktop_thinking import ThinkingLabel
from .desktop_stream import MarkdownStream, ReasoningMarkdown, StreamRenderer, regular_process_text
from .desktop_scrollbars import ReasoningScrollBar, RevealScrollBar, reveal_scrollbar_style
from .stream_widgets import PlanCard, PhaseBar, TurnFailureCard, span_text
from .stream_markdown import fence_blocks, plain_response_labels
from . import desktop_theme as theme
from . import desktop_scrim
from . import desktop_typography as typography
from . import desktop_ui as ui
from .desktop_typography import BODY_SIZE, FONT_STACK, UI_SIZE, text_font
from .desktop_popup import POPUP_INK, POPUP_MARGIN, POPUP_MUTED, POPUP_RULE, WhitePopup


# 会真正改变**每条消息**长相的外观字段。其余字段（玻璃层不透明度、滚动条宽度）
# 只影响对话区这个容器，改动它们时不必遍历消息树逐条重排富文本。
MESSAGE_APPEARANCE_FIELDS = frozenset(
    {"theme", "chat_font_size", "chat_font_family", "stream_animation"}
)


def _isolated_emphasis(text, paragraph):
    """A lone CJK connector between code spans should not become a bold island."""
    text = text.strip()
    return bool(text != paragraph.strip() and re.fullmatch(r'[\u3400-\u9fff]', text))


def chat_font(size=BODY_SIZE, mono=False, *, family=None):
    font = text_font(size, mono=mono, family=family, scaled=False)
    font.setWeight(QFont.Weight.Normal)
    font.setLetterSpacing(QFont.SpacingType.PercentageSpacing,
                          100. if mono else typography.CHAT_LETTER_SPACING)
    return font


def natural_text_width(browser):
    """Measure formatted content without reflowing the visible document."""
    document = browser.document()
    key = (document.revision(), document.defaultFont().toString(), document.documentMargin())
    cached = getattr(browser, "_natural_width_cache", None)
    if cached is None or cached[0] != key:
        measured = document.clone()
        measured.setTextWidth(-1)
        width = math.ceil(measured.idealWidth())
        browser._natural_width_cache = (key, width)
    return browser._natural_width_cache[1]


def message_clock(created_at=None, heading=None, *, historical=False):
    """Keep original timestamps; missing history must not look newly sent.

    时间始终带日期（如 ``10月19日 11:05``），这样跨天阅读时不用回头找上下文。
    """
    if created_at is not None:
        try:
            moment = datetime.fromtimestamp(created_at)
            return f"{moment.month}月{moment.day}日 {moment:%H:%M}"
        except (TypeError, ValueError, OverflowError, OSError):
            return "--:--"
    clock = re.search(r"\b(?:[01]\d|2[0-3]):[0-5]\d\b", heading or "")
    if clock:
        return clock.group()
    if historical:
        return "--:--"
    moment = datetime.now()
    return f"{moment.month}月{moment.day}日 {moment:%H:%M}"


def duration(seconds):
    return span_text(seconds)


def short_duration(seconds):
    """整轮耗时文案；口径与过程区里每段的小时数保持一致。"""
    return span_text(seconds)


# Fallback status offset while a fence has not yet grown into a card.
CODE_HEADER_HEIGHT = 22
CODE_VERTICAL_PADDING = 12

# 代码块语法高亮底色（对应 VS Code Light 风格，参考用户提供的截图）。
# 这里是"浅色档的字面量"，实际取色必须在绘制时过一遍 theme.color()——
# 写成模块级常量会在导入期冻死，主题切换时不会跟着变。
CODE_COLORS = {
    "keyword": "#a626a4",   # 关键字：紫
    "type": "#c18401",      # 类型/类名：橙
    "method": "#4078f2",    # 方法调用：蓝
    "number": "#2e7d32",    # 数字：绿
    "string": "#2e7d32",    # 字符串：绿
    "key": "#d6336c",       # JSON / dict 键：玫红
    "comment": "#9da5b4",   # 注释：灰（斜体）
}

# 常见语言关键字并集（Java/Python/JS/C），聊天里的代码片段够用了。
CODE_KEYWORDS = {
    "public", "private", "protected", "class", "interface", "static", "final", "void",
    "return", "new", "if", "else", "for", "while", "import", "package", "extends",
    "implements", "this", "super", "try", "catch", "throw", "throws", "finally",
    "abstract", "synchronized", "enum", "null", "true", "false", "break", "continue",
    "case", "switch", "default", "do", "instanceof", "assert", "def", "elif", "lambda",
    "pass", "with", "as", "from", "yield", "async", "await", "let", "const", "var",
    "function", "not", "and", "or", "is", "in", "of", "del", "global", "raise", "except",
}

CODE_TOKEN_RE = re.compile(
    r'(?P<comment>//[^\n]*|#[^\n]*|/\*(?:[^*]|\*(?!/))*\*/)'
    r'|(?P<string>"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\')'
    r'|(?P<number>\b\d+(?:\.\d+)?\b)'
    r'|(?P<word>[A-Za-z_]\w*)'
)

# 少于这个行数的围栏块（比如 `javac xxx` 两行命令提示）不上框。


class TextContextRow(QPushButton):
    def __init__(self, title, shortcut, parent):
        super().__init__(parent)
        self.title, self.shortcut = title, shortcut
        self.setAccessibleName(title)
        typography.set_ui_height(self, 30)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self.isEnabled() and (self.underMouse() or self.hasFocus()):
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover"))
                painter.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 7, 7)
            painter.setFont(ui.ui_font(13, 400))
            painter.setPen(theme.token_color("ink" if self.isEnabled() else "faint"))
            painter.drawText(QRectF(12, 0, self.width()-24, self.height()),
                             Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.title)
            if self.shortcut:
                painter.setFont(ui.mono_font(10.5, 500))
                painter.setPen(theme.token_color("muted" if self.isEnabled() else "faint"))
                painter.drawText(QRectF(12, 0, self.width()-24, self.height()),
                                 Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, self.shortcut)


class TextContextPopup(WhitePopup):
    """A readable context menu on the translucent desktop surface."""

    def __init__(self, owner, actions):
        super().__init__(owner, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.setFixedWidth(typography.ui_px(220))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(POPUP_MARGIN+7, POPUP_MARGIN+7, POPUP_MARGIN+7, POPUP_MARGIN+7)
        layout.setSpacing(2)
        self.rows = []
        for title, shortcut, callback, enabled in actions:
            if self.rows and title in {"剪切", "全选"}:
                rule = QFrame(self)
                rule.setFixedHeight(1)
                theme.style_widget(rule, "background:@hairline; border:none;")
                layout.addWidget(rule)
            row = TextContextRow(title, shortcut, self)
            row.setEnabled(enabled)
            row.setCursor(Qt.CursorShape.PointingHandCursor if enabled else Qt.CursorShape.ArrowCursor)
            row.clicked.connect(lambda _checked=False, action=callback: self._choose(action))
            layout.addWidget(row)
            self.rows.append(row)
        self.adjustSize()

    def _choose(self, action):
        self.close()
        action()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            return
        for shortcut, title in ((QKeySequence.StandardKey.Copy, "复制"),
                                (QKeySequence.StandardKey.Cut, "剪切"),
                                (QKeySequence.StandardKey.Paste, "粘贴"),
                                (QKeySequence.StandardKey.SelectAll, "全选"),
                                (QKeySequence.StandardKey.Undo, "撤销"),
                                (QKeySequence.StandardKey.Redo, "重做")):
            if event.matches(shortcut):
                row = next((row for row in self.rows if row.title == title and row.isEnabled()), None)
                if row is not None:
                    row.click()
                return
        if event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            enabled = [row for row in self.rows if row.isEnabled()]
            if enabled:
                current = next((i for i, row in enumerate(enabled) if row.hasFocus()), 0)
                enabled[(current + (1 if event.key() == Qt.Key.Key_Down else -1)) % len(enabled)].setFocus()
            return
        super().keyPressEvent(event)


def show_text_context_popup(editor, event, *, link=""):
    """Offer localized text actions without Qt's unreadable native popup."""
    line_edit = isinstance(editor, QLineEdit)
    text = editor.text() if line_edit else editor.toPlainText()
    selected = editor.hasSelectedText() if line_edit else editor.textCursor().hasSelection()
    writable = not editor.isReadOnly()
    actions = []
    if writable:
        actions.extend([
            ("撤销", "Ctrl+Z", editor.undo, editor.isUndoAvailable() if line_edit else editor.document().isUndoAvailable()),
            ("重做", "Ctrl+Y", editor.redo, editor.isRedoAvailable() if line_edit else editor.document().isRedoAvailable()),
            ("剪切", "Ctrl+X", editor.cut, selected),
        ])
    actions.append(("复制", "Ctrl+C", lambda: editor.copy() if selected else QApplication.clipboard().setText(text), bool(text)))
    if isinstance(editor, ChatTextBrowser):
        table = editor.cursorForPosition(event.pos()).currentTable()
        if table is not None:
            # Capture data now: a streaming tail may be replaced while the
            # context menu is open, invalidating its original QTextTable.
            data = table_clipboard(table)
            actions.append(("复制表格", "", lambda: QApplication.clipboard().setMimeData(data), True))
    if link:
        actions.append(("复制链接地址", "", lambda: QApplication.clipboard().setText(link), True))
    if writable:
        can_paste = bool(QApplication.clipboard().text()) if line_edit else editor.canPaste()
        actions.append(("粘贴", "Ctrl+V", editor.paste, can_paste))
    actions.append(("全选", "Ctrl+A", editor.selectAll, bool(text)))
    for title, callback, enabled in getattr(editor, "message_actions", lambda: [])():
        actions.append((title, "", callback, enabled))
    popup = TextContextPopup(editor, actions)
    editor._text_context_popup = popup
    position = event.globalPos()
    screen = QApplication.screenAt(position) or editor.screen()
    bounds = screen.availableGeometry()
    popup.move(max(bounds.left(), min(position.x(), bounds.right()-popup.width())),
               max(bounds.top(), min(position.y(), bounds.bottom()-popup.height())))
    popup.show()
    for row in popup.rows:
        if row.isEnabled():
            row.setFocus()
            break
    event.accept()


# 点击编辑器外面时要被清掉选区的编辑器。用 WeakSet：控件销毁自动出列，而查询
# 只遍历"当前真的有选区"的那几个——原先的实现在每次鼠标左键按下时对全窗口做
# 三遍 findChildren，长会话（上万个控件）下单次点击要 ~10ms。
_EDITORS_WITH_SELECTION = weakref.WeakSet()


def editors_with_selection():
    """当前存在且有选区的编辑器集合（供窗口的事件过滤器使用）。"""
    return _EDITORS_WITH_SELECTION


def open_workspace_link(widget, url):
    """Use the containing desktop's browser for web and local file links."""
    parent = widget
    while parent is not None:
        workspace = getattr(parent, 'file_workspace', None)
        if workspace is not None:
            workspace.open_url(url.toString() if isinstance(url, QUrl) else str(url))
            return
        parent = parent.parentWidget()
    from PySide6.QtGui import QDesktopServices
    QDesktopServices.openUrl(url if isinstance(url, QUrl) else QUrl(str(url)))


class _SelectableEditor:
    """把"有选区"这个状态登记到 WeakSet 里，供 eventFilter 精确查找。

    三个可选中文本的编辑器共用：子类只需要实现 `_has_selection()` 和
    `clear_selection()`——文本编辑框与单行输入框的选区 API 不同。
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _EDITORS_WITH_SELECTION.discard(self)
        self.selectionChanged.connect(self._track_selection)

    def _track_selection(self):
        if self._has_selection():
            _EDITORS_WITH_SELECTION.add(self)
        else:
            _EDITORS_WITH_SELECTION.discard(self)

    def _has_selection(self):  # pragma: no cover - 由子类实现
        raise NotImplementedError

    def clear_selection(self):  # pragma: no cover - 由子类实现
        raise NotImplementedError


class ChatTextBrowser(_SelectableEditor, QTextBrowser):
    """聊天正文编辑器；代码块的圆角卡片画在文字**下面**。"""

    resized = Signal()
    _code_cards = ()
    _inline_codes = ()
    # 右键菜单开关：用户消息把它关掉（复制/编辑在页脚常驻），助手正文保留
    # 复制/全选/链接这些纯文本操作。
    suppress_context_menu = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Conversation output is read-only. Neither Qt's focus caret nor a
        # second, manually painted caret belongs in the streamed answer.
        self.setCursorWidth(0)
        self.anchorClicked.connect(lambda url: open_workspace_link(self, url))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        reflow_tables(self.document(), self.viewport().width(), self.font())
        self.resized.emit()

    def createMimeDataFromSelection(self):
        mime = super().createMimeDataFromSelection()
        cursor = self.textCursor()
        start, end = cursor.selectionStart(), cursor.selectionEnd()
        previous = self.document().findBlock(start)
        following = previous.next()
        # Selecting a list row from its left margin can include the preceding
        # paragraph terminator, although that terminator has no selected ink.
        # Drop only this boundary, never strip user whitespace or code lines.
        if (start < end and previous.text() and following.isValid()
                and following.textList() is not None
                and start == following.position() - 1 and end > following.position()):
            cursor.setPosition(end)
            cursor.setPosition(following.position(), QTextCursor.MoveMode.KeepAnchor)
        first = self.document().findBlock(cursor.selectionStart())
        if cursor.hasSelection() and first.textList() is not None:
            if (mime.text().startswith('\n')
                    and not cursor.selectedText().startswith(('\n', '\u2029', '\u2028'))):
                # Qt's fragment export can itself prepend an empty paragraph
                # to a list item, even when the cursor starts at its first glyph.
                rich = QTextDocument()
                target = QTextCursor(rich)
                target.insertFragment(cursor.selection())
                if not rich.firstBlock().text() and rich.firstBlock().next().textList() is not None:
                    target.setPosition(0)
                    target.deleteChar()
                # Export the normalized document, not selectedText(): the
                # latter exposes internal frame markers inside table selections.
                mime.setText(rich.toPlainText())
                mime.setHtml(rich.toHtml())
        return mime

    def paintEvent(self, event):
        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        paint_tables(self, painter)
        painter.end()
        # Each code range has its own full-column surface under the text.
        if self._code_cards:
            painter = QPainter(self.viewport())
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(theme.border_pen("code_border"))
            painter.setBrush(theme.token_color("code_bg"))
            for rect in self._code_cards:
                painter.drawRoundedRect(rect, 8, 8)
            painter.end()
        super().paintEvent(event)

    def inline_code_rects(self):
        """Diagnostic glyph bounds for wrapped inline code, without painted boxes."""
        document = self.document()
        result = []
        for begin, end in self._inline_codes:
            cursor = QTextCursor(document)
            cursor.setPosition(begin)
            cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
            metrics = QFontMetricsF(cursor.charFormat().font().resolve(document.defaultFont()))
            block = document.findBlock(begin)
            layout = block.layout()
            origin = document.documentLayout().blockBoundingRect(block).topLeft()
            for index in range(layout.lineCount()):
                line = layout.lineAt(index)
                first = max(begin-block.position(), line.textStart())
                last = min(end-block.position(), line.textStart()+line.textLength())
                if last <= first:
                    continue
                # cursorToX 返回的是"笔位"：末位已含字体右侧边距，直接拿它做
                # 右边界会让右边比左边宽一个 rsb（实测 1~2px），左右看着不对
                # 称。取整段墨迹的真实左右沿再统一加内边距。
                x0 = line.cursorToX(first)[0]
                x1 = line.cursorToX(last)[0]
                cursor.setPosition(block.position()+first)
                cursor.setPosition(block.position()+last, QTextCursor.MoveMode.KeepAnchor)
                ink = metrics.tightBoundingRect(cursor.selectedText())
                pad_x, pad_y = 4., 2.
                anchor_x = origin.x()+min(x0, x1)
                left = anchor_x+ink.left()-pad_x
                width = max(1., ink.width()+pad_x*2)
                # 垂直：以墨迹自己的中线为锚，芯片上下各留 pad_y。
                # 不能用行盒居中——行盒比拉丁字形高出一大截，会把芯片顶到
                # 中文字缝里去。所以先算墨迹在文档坐标里的上下沿，再对称外扩。
                baseline = origin.y()+line.y()+line.ascent()
                ink_top = baseline+ink.top()
                top = ink_top-pad_y
                height = max(1., ink.height()+pad_y*2)
                result.append(QRectF(left, top, width, height))
        return result

    def contextMenuEvent(self, event):
        if self.suppress_context_menu:
            # 用户消息的复制/编辑都已经在页脚常驻，右键再弹一层只是重复，
            # 还会盖住正文。这里直接吞掉，不弹任何菜单。
            event.accept()
            return
        show_text_context_popup(self, event, link=self.anchorAt(event.pos()))

    def _has_selection(self):
        return self.textCursor().hasSelection()

    def clear_selection(self):
        cursor = self.textCursor()
        if cursor.hasSelection():
            cursor.clearSelection()
            self.setTextCursor(cursor)


class ChatPlainTextEdit(_SelectableEditor, QPlainTextEdit):
    def contextMenuEvent(self, event):
        show_text_context_popup(self, event)

    def _has_selection(self):
        return self.textCursor().hasSelection()

    def clear_selection(self):
        cursor = self.textCursor()
        if cursor.hasSelection():
            cursor.clearSelection()
            self.setTextCursor(cursor)


class ChatLineEdit(_SelectableEditor, QLineEdit):
    def contextMenuEvent(self, event):
        show_text_context_popup(self, event)

    def _has_selection(self):
        return self.hasSelectedText()

    def clear_selection(self):
        if self.hasSelectedText():
            self.deselect()


class ContentHitButton(ui.KeyboardFocusMixin, QPushButton):
    """A full-width layout slot whose painted content alone is interactive."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._content_hover = False
        self.setMouseTracking(True)

    def interactive_rect(self):
        return self.rect()

    def tooltip_anchor_rect(self):
        return self.interactive_rect()

    def hitButton(self, position):
        return self.isEnabled() and self.interactive_rect().contains(position)

    def nextCheckState(self):
        # User activation (mouse, keyboard or click()) changes nested content
        # synchronously. Publish that layout with its final scroll position;
        # otherwise hiding details paints once before bottom-follow catches up.
        # setChecked() from streamed updates bypasses this hook, so automatic
        # thought expansion keeps its normal following behavior.
        completed_activities = False
        transcript = self.parentWidget()
        while transcript is not None and not isinstance(transcript, ChatTranscript):
            if isinstance(transcript, ActivityPanel) and transcript._finished:
                completed_activities = True
            transcript = transcript.parentWidget()
        if self.isCheckable() and transcript is not None and self.isVisible():
            # 锚点按**方向**区分（nextCheckState 在状态翻转前调用，isChecked()
            # 还是旧值：未选中 = 这次点击是展开）：收起（或本来就在静止阅读）把
            # 披露行钉在指针下，免得底跟计时器把用户正在看的位置拖走；**执行中展开且
            # 正在跟底则保持跟随**——展开时详情卡往下长，若钉在旧行上，用户
            # 正盯着的直播状态（正在执行工具…的计时、随后落地的结果）会被顶出
            # 视野且不再自动滚动，等他手动滚下去才看到，感知上就是"对话闪了
            # 一下"。锚点一旦显式传入，relayout_batch 会把 follow_bottom 一并
            # 关掉，所以这里必须传 None 让 batch 走 following 分支。
            # Archived lists and their children are reading interactions even
            # when the restored page still follows its bottom. First expansion
            # materializes many rows; following would scroll the clicked entry
            # out of view and override _toggle_activities' nested anchor.
            expanding_while_following = not self.isChecked() and transcript.follow_bottom and not completed_activities
            if expanding_while_following:
                anchor = None
            else:
                anchor = self, None, self.mapTo(transcript.viewport(), QPoint()).y()
            with transcript.relayout_batch(anchor=anchor):
                super().nextCheckState()
                # Hiding a grandchild leaves cached layout hints on each
                # container above it until Qt's later LayoutRequest delivery.
                widget = self.parentWidget()
                while widget is not None and widget is not transcript.content:
                    layout = widget.layout()
                    if layout is not None:
                        layout.invalidate()
                        layout.activate()
                    widget.updateGeometry()
                    widget = widget.parentWidget()
        else:
            super().nextCheckState()

    def _sync_content_hover(self, position):
        hovered = self.hitButton(position)
        if not hovered:
            QToolTip.hideText()
        if self._content_hover != hovered:
            self._content_hover = hovered
            self.update()
        self.setCursor(Qt.CursorShape.PointingHandCursor if hovered else Qt.CursorShape.ArrowCursor)

    def enterEvent(self, event):
        super().enterEvent(event)
        self._sync_content_hover(event.position().toPoint())

    def mouseMoveEvent(self, event):
        super().mouseMoveEvent(event)
        self._sync_content_hover(event.position().toPoint())

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self._sync_content_hover(QPoint(-1, -1))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.isVisible():
            self._sync_content_hover(self.mapFromGlobal(QCursor.pos()))

    def event(self, event):
        if event.type() == QEvent.Type.ToolTip:
            rect = self.interactive_rect()
            if self.hitButton(event.pos()) and self.toolTip():
                QToolTip.showText(event.globalPos(), self.toolTip(), self, rect)
            else:
                QToolTip.hideText()
                event.ignore()
            return True
        return super().event(event)


class RowTitle(ContentHitButton):
    """工具行标题：统一中性灰，文件链接和统计紧跟动作。

    整行自绘；`setText()` 仍然写完整文案，供读屏、工具提示与测试使用。
    箭头画在文字尾部而不是行尾：行宽可能上千像素，箭头飘到最右边就和这一行
    脱开了。
    """

    CHEVRON_ROOM = 16
    fileActivated = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.verb = ""
        self.arguments = ""
        self.opened = False
        self._inline_suffix = False
        self.file_path = ""
        self._file_pressed = False
        self.suffix = None
        # Set font metrics and compact row height together after global scaling.
        self.setProperty(ABSOLUTE_TEXT, True)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.refresh_typography()

    def refresh_typography(self):
        # Timeline sentences use proportional UI text; monospace belongs in
        # the expanded command/code output, not in compact activity labels.
        owner = self.parentWidget()
        while owner is not None and not isinstance(owner, ChatMessage):
            owner = owner.parentWidget()
        family = owner.font_family if owner is not None else typography.FONT_FAMILY
        size = owner.font_size if owner is not None else typography.ui_px(BODY_SIZE)
        self.verb_font = chat_font(size, family=family)
        self.verb_font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 100.)
        self.argument_font = QFont(self.verb_font)
        self.setFont(self.verb_font)
        # Archived and cached transcripts acquire window button rules when
        # polished. Keep their native metrics aligned with the painted text.
        theme.style_widget(self,
            "QPushButton { text-align:left; padding:0; border:none; background:transparent;"
            f" font-family:{typography.font_css(family)}; font-size:{size}px; font-weight:400; }}")
        self.setFixedHeight(max(20, self.fontMetrics().height() + 2))
        self._fit_inline_suffix()
        self._sync_tooltip()
        self.updateGeometry()
        self.update()

    def set_row(self, verb, arguments="", opened=False):
        self.verb, self.arguments = verb, arguments or ""
        self.opened = bool(opened)
        self.setText(verb + ("  " + self.arguments if self.arguments else ""))
        self._fit_inline_suffix()
        self._sync_tooltip()
        if self.underMouse():
            self._sync_content_hover(self.mapFromGlobal(QCursor.pos()))
        self.update()

    def set_inline_suffix(self, enabled):
        self._inline_suffix = enabled
        self._fit_inline_suffix()

    def set_file_path(self, path):
        self.file_path = path
        self._fit_inline_suffix()
        self._sync_tooltip()
        self.update()

    def set_suffix(self, label):
        self.suffix = label
        label.setParent(self)
        label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def _suffix_room(self):
        return self.suffix.sizeHint().width() + 6 if self.suffix is not None and not self.suffix.isHidden() else 0

    def _argument_gap(self):
        return 4 if self.file_path else 8

    def _fit_inline_suffix(self):
        width = 16777215
        if self._inline_suffix:
            width = QFontMetrics(self.verb_font).horizontalAdvance(self.verb) + self.CHEVRON_ROOM + self._suffix_room()
            if self.arguments:
                width += self._argument_gap() + QFontMetrics(self.argument_font).horizontalAdvance(self.arguments)
        self.setMaximumWidth(width)
        self._position_suffix()

    def _position_suffix(self):
        if self._suffix_room():
            self.suffix.setGeometry(self._text_layout()[-1] + 6, 0,
                                    self.suffix.sizeHint().width(), self.height())

    def _shown_verb(self):
        return QFontMetrics(self.verb_font).elidedText(
            self.verb, Qt.TextElideMode.ElideRight,
            max(0, self.width() - self.CHEVRON_ROOM - self._suffix_room()))

    def _text_layout(self):
        verb_width = QFontMetrics(self.verb_font).horizontalAdvance(self._shown_verb())
        left, tail, shown = verb_width+self._argument_gap(), verb_width, ''
        room = max(0, self.width()-left-self.CHEVRON_ROOM-self._suffix_room())
        if self.arguments and room > 12:
            metrics = QFontMetrics(self.argument_font)
            shown = metrics.elidedText(self.arguments, Qt.TextElideMode.ElideRight, room)
            tail = left+metrics.horizontalAdvance(shown)
        return verb_width, left, room, shown, tail

    def interactive_rect(self):
        tail = self._text_layout()[-1] + self._suffix_room()
        return QRect(0, 0, min(self.width(), tail+self.CHEVRON_ROOM), self.height())

    def file_rect(self):
        _, left, _, shown, tail = self._text_layout()
        return QRect(left, 0, max(0, tail-left) if shown and self.file_path else 0, self.height())

    def mousePressEvent(self, event):
        self._file_pressed = (event.button() == Qt.MouseButton.LeftButton
                              and self.file_rect().contains(event.position().toPoint()))
        if self._file_pressed:
            self.setFocus(Qt.FocusReason.MouseFocusReason)
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if self._file_pressed:
            self._file_pressed = False
            if event.button() == Qt.MouseButton.LeftButton and self.file_rect().contains(event.position().toPoint()):
                self.fileActivated.emit(self.file_path)
            event.accept()
        else:
            super().mouseReleaseEvent(event)

    def _sync_tooltip(self):
        # Fully visible labels already explain themselves. Only elided content
        # needs a preview; the full command stays in the click-to-open details.
        from .desktop_tooltip import TIP_MAX_WIDTH, wrap_tip_text
        shown = self._text_layout()[3]
        verb_clipped = self._shown_verb() != self.verb
        clipped = verb_clipped or shown != self.arguments
        text = ""
        if self.file_path:
            text = self.file_path
        elif clipped and not self.opened:
            width = max(1, min(typography.ui_px(TIP_MAX_WIDTH) - 24, self.width()))
            text = wrap_tip_text(self.verb if verb_clipped else self.arguments, ui.ui_font(13), width, max_lines=2)
        self.setToolTip(text)

    def resizeEvent(self, event):
        self._position_suffix()
        self._sync_tooltip()
        super().resizeEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        verb_width, left, room, shown, tail = self._text_layout()
        painter.setFont(self.verb_font)
        hover = self._content_hover
        ink = theme.token_color('activity_hover' if hover else 'activity_ink')
        painter.setPen(ink)
        painter.drawText(QRect(0, 0, verb_width + 2, self.height()),
                         Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self._shown_verb())
        if shown:
            painter.setFont(self.argument_font)
            painter.setPen(ink)
            painter.drawText(QRect(left, 0, room, self.height()),
                             Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, shown)
        if self.property('persistentDisclosure') or self._content_hover or self.paints_keyboard_focus():
            ui.draw_chevron(painter, QPointF(min(tail + self._suffix_room() + 10, self.width()-6), self.height()/2), size=3.2,
                            color=ink,
                            direction="down" if self.opened else "right")


def card_label(text, *, color="@muted", size=13, weight=400):
    """结果卡片里的一行文字；用模板登记，切主题时自动换色。"""
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    theme.style_widget(label, f"QLabel {{ background:transparent; border:0; color:{color};"
                              f" font-size:{size}px; font-weight:{weight}; }}")
    return label


class ToolResultCard(QFrame):
    """工具结果的结构化视图，使用工具详情共用的底色和字体。

    和"把原始文本塞进等宽代码框"的区别在于：这里按工具语义排版（天气成表、
    检索成列表），界面不提供参数 JSON 或技术日志入口。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("toolResultCard")
        theme.style_widget(self, "QFrame#toolResultCard { background:transparent; border:0; }")
        self.rows = QVBoxLayout(self)
        self.rows.setContentsMargins(0, 0, 0, 0)
        self.rows.setSpacing(7)


def weather_card(data, parent=None):
    """把 get_weather 的 JSON 排成「日期 / 天气 / 气温 / 降水」四列。"""
    days = [day for day in data.get("未来7天") or [] if isinstance(day, dict)]
    if not days:
        return None
    card = ToolResultCard(parent)
    place = str(data.get("地点") or "").strip()
    if place:
        card.rows.addWidget(card_label(place, size=13))
    grid = QGridLayout()
    grid.setContentsMargins(0, 0, 0, 0)
    grid.setHorizontalSpacing(18)
    grid.setVerticalSpacing(6)
    for row, day in enumerate(days):
        date = card_label(str(day.get("日期") or ""), size=13)
        date.setMinimumWidth(88)
        grid.addWidget(date, row, 0)
        grid.addWidget(card_label(str(day.get("天气") or "—"), color="@ink_soft", size=13), row, 1)
        low, high = day.get("最低气温°C", "—"), day.get("最高气温°C", "—")
        grid.addWidget(card_label(f"{low}–{high} °C", color="@ink_soft", size=13), row, 2)
        rain = day.get("降水概率%", "—")
        grid.addWidget(card_label(f"降水 {rain}%", size=13), row, 3)
    grid.setColumnStretch(4, 1)
    card.rows.addLayout(grid)
    return card


class ResultLink(QLabel):
    """来源标题：纯文本标签 + 点击开浏览器。

    不用富文本 `<a>`：链接色只能写死成字面色值，切主题后不会跟着换，
    深色档的浅灰链接落到浅色底上几乎看不见。
    """

    def __init__(self, text, url="", parent=None):
        super().__init__(text, parent)
        self.url = url
        self._pressed_on_text = False
        self._text_layout_cache = None
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setWordWrap(True)
        self.setMargin(0)
        self.setIndent(0)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.setFont(chat_font(ReasoningMarkdown.font_size))
        theme.style_widget(self, f"QLabel {{ background:transparent; border:0; color:@muted;"
                           f" font-size:{ReasoningMarkdown.font_size}px; font-weight:400; }}")
        if url:
            self.setToolTip(url)

    def _text_layout(self, width=None):
        width = max(1, self.contentsRect().width() if width is None else width)
        key = (self.text(), self.font().toString(), width)
        if self._text_layout_cache is None or self._text_layout_cache[0] != key:
            layout = QTextLayout(self.text(), self.font())
            option = QTextOption()
            option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
            layout.setTextOption(option)
            layout.beginLayout()
            y = 0.
            while True:
                line = layout.createLine()
                if not line.isValid():
                    break
                line.setLineWidth(width)
                line.setPosition(QPointF(0, y))
                y += line.height()
            layout.endLayout()
            self._text_layout_cache = key, layout
        return self._text_layout_cache[1]

    def heightForWidth(self, width):
        margins = self.contentsMargins()
        layout = self._text_layout(max(1, width - margins.left() - margins.right()))
        return math.ceil(layout.boundingRect().height()) + margins.top() + margins.bottom()

    def _over_title(self, point):
        if not self.url:
            return False
        local = QPointF(point) - QPointF(self.contentsRect().topLeft())
        layout = self._text_layout()
        return any(layout.lineAt(index).naturalTextRect().contains(local)
                   for index in range(layout.lineCount()))

    def paintEvent(self, event):
        # Draw and hit-test the same shaped lines, including wrapped titles.
        with QPainter(self) as painter:
            painter.setPen(self.palette().color(self.foregroundRole()))
            self._text_layout().draw(painter, QPointF(self.contentsRect().topLeft()))

    def mouseMoveEvent(self, event):
        self.setCursor(Qt.CursorShape.PointingHandCursor if self._over_title(event.position())
                       else Qt.CursorShape.ArrowCursor)
        super().mouseMoveEvent(event)

    def enterEvent(self, event):
        self.setCursor(Qt.CursorShape.PointingHandCursor if self._over_title(event.position())
                       else Qt.CursorShape.ArrowCursor)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self._pressed_on_text = False
        super().leaveEvent(event)

    def event(self, event):
        if event.type() == QEvent.Type.ToolTip and not self._over_title(event.pos()):
            QToolTip.hideText()
            event.ignore()
            return True
        return super().event(event)

    def mousePressEvent(self, event):
        self._pressed_on_text = event.button() == Qt.MouseButton.LeftButton and self._over_title(event.position())
        if self._pressed_on_text:
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        activate = self._pressed_on_text and event.button() == Qt.MouseButton.LeftButton and self._over_title(event.position())
        self._pressed_on_text = False
        if activate:
            open_workspace_link(self, self.url)
            event.accept()
            return
        super().mouseReleaseEvent(event)


class SourceMark(QWidget):
    """Paint a globe at native screen resolution, aligned with the first line."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAccessibleName('网页来源')
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFixedSize(16, max(16, math.ceil(QFontMetricsF(chat_font(ReasoningMarkdown.font_size)).height())))

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(theme.color(typography.MUTED), 1.4)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        center = QPointF(self.width() / 2, self.height() / 2)
        painter.drawEllipse(center, 6.5, 6.5)
        painter.drawEllipse(center, 2.8, 6.5)
        painter.drawLine(QPointF(center.x() - 6.5, center.y()),
                         QPointF(center.x() + 6.5, center.y()))


def source_mark(parent=None):
    return SourceMark(parent)


# 来源卡片默认展示条数：超过就收成「另 N 个来源」，避免过程区被链接铺满。
MAX_SOURCE_ROWS = 3


def search_card(data, parent=None):
    """把 web_search / web_fetch 的结果排成来源列表。

    默认只列前 ``MAX_SOURCE_ROWS`` 条：一次检索常有八九条结果，逐条铺开会把
    过程区撑成半屏，而用户通常只需要头几条。其余收成一行「另 N 个来源」，
    完整清单仍可从详情文本里查。
    """
    results = [item for item in data.get("results") or [] if isinstance(item, dict)]
    if not results:
        return None
    card = ToolResultCard(parent)
    header = QHBoxLayout()
    header.setContentsMargins(0, 0, 0, 0)
    header.setSpacing(6)
    count = card_label(f"{len(results)} 个来源", size=ReasoningMarkdown.font_size)
    count.setFont(chat_font(ReasoningMarkdown.font_size))
    header.addWidget(count)
    header.addStretch()
    card.rows.addLayout(header)
    shown = 0
    for item in results[:MAX_SOURCE_ROWS]:
        title = str(item.get("title") or "").strip()
        url = str(item.get("url") or "").strip()
        if not title:
            title = url
        if not title:
            continue
        line = QHBoxLayout()
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(8)
        line.addWidget(source_mark(), 0, Qt.AlignmentFlag.AlignTop)
        line.addWidget(ResultLink(title, url), 1)
        card.rows.addLayout(line)
        shown += 1
    if len(results) > shown:
        more = card_label(f"另 {len(results) - shown} 个来源", color="@muted", size=ReasoningMarkdown.font_size)
        card.rows.addWidget(more)
    return card


class ToolGlyph(QLabel):
    """工具行的矢量图标；执行中做一次呼吸明暗。

    只改透明度：不换图标、不插控件、不动布局，每 40ms 重绘一块 18×18 的
    pixmap，比给整行挂动画便宜得多。`pixmap()` 仍然是标准 QLabel 语义，
    测试与既有调用点不用改。
    """

    PULSE_MS = 1200

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(18, 18)
        self._symbol = None
        self._icon_role = 'activity_ink'
        self._icon_key = None
        self._pulsing = False
        self._origin = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(40)
        self._timer.timeout.connect(self.update)

    def set_symbol(self, symbol, role):
        self._symbol, self._icon_role = symbol, role
        self._refresh_pixmap()

    def _refresh_pixmap(self):
        if self._symbol is None:
            return
        key = self._symbol, theme.token(self._icon_role), self.devicePixelRatioF()
        if key != self._icon_key:
            from .desktop_workspace import icon
            self.setPixmap(icon(*key).pixmap(QSize(18, 18)))
            self._icon_key = key

    def set_pulsing(self, on):
        on = bool(on)
        if on == self._pulsing:
            return
        self._pulsing = on
        if on:
            self._origin = time.monotonic()
            self._timer.start()
        else:
            self._timer.stop()
        self.update()

    def paintEvent(self, event):
        self._refresh_pixmap()
        pixmap = self.pixmap()
        if not self._pulsing or pixmap is None or pixmap.isNull():
            super().paintEvent(event)
            return
        phase = ((time.monotonic()-self._origin)*1000 % self.PULSE_MS)/self.PULSE_MS
        with QPainter(self) as painter:
            painter.setOpacity(0.35+0.65*(0.5-0.5*math.cos(phase*2*math.pi)))
            painter.drawPixmap(self.rect(), pixmap)


class ToolRecord(QFrame):
    changed = Signal()

    def __init__(self, event, parent=None):
        super().__init__(parent)
        self.tool_id, self.name = event.tool_id, canonical_tool_name(event.name)
        self.arguments = {}
        self.output = ""
        self.source_count = None
        self._deferred_content = None
        self.state = "requested"
        self.failed = False
        self.quiet_failure = False
        self._recovered_failure = False
        self.result = None
        self.execution_status = ''
        self._failure_reason_output = None
        self._failure_reason = ''
        self.user_toggled = False
        self.added = 0
        self.removed = 0
        self._stats_deferred = False
        self._card = None
        self._card_dirty = True
        self._card_output = ""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(8)
        self.setObjectName('streamToolRow')
        theme.style_widget(self, 'QFrame#streamToolRow { border:0; background:transparent; }')
        # One quiet icon and sentence; details open below the chronological row.
        # 只保留一枚矢量图标：早前这里还会再叠一个 emoji（🌐/☀），
        # 两个图标并排且基线不齐，是最刺眼的一处。
        self.dot = ToolGlyph(self)
        header.addWidget(self.dot, 0)
        self.toggle = RowTitle(self)
        self.toggle.setCheckable(True)
        self.toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggle.toggled.connect(self._toggle)
        self.toggle.clicked.connect(self._user_toggle)
        self.toggle.fileActivated.connect(self._open_edited_file)
        header.addWidget(self.toggle, 1)
        self.stats = DiffStatsLabel()
        self.stats.setTextFormat(Qt.TextFormat.PlainText)
        theme.style_widget(self.stats, "background:transparent; border:none; color:@muted; font-size:13px;")
        self.stats.hide()
        self.toggle.set_suffix(self.stats)
        layout.addLayout(header)
        self.details = QFrame()
        self.details.setObjectName("streamToolDetail")
        theme.style_widget(self.details,
            "QFrame#streamToolDetail { background:transparent; border:0; }")
        detail = self._detail_layout = QVBoxLayout(self.details)
        detail.setContentsMargins(14, 10, 14, 10)
        detail.setSpacing(6)
        self.kind = QLabel(tool_display(self.name)[1])
        self.kind.setStyleSheet(f"background:transparent; border:none; color:{typography.MUTED}; font-size:13px;")
        header.addWidget(self.kind, 0)
        header.addStretch()
        # Retain the diagnostic buffer for internal consumers, outside the UI.
        self.content = ChatPlainTextEdit(self)
        self.content.setReadOnly(True)
        self.content.setFont(chat_font(14, mono=True))
        theme.style_widget(self.content,
            "background:transparent; border:none; color:@ink_soft;"
            f" font-family:{typography.font_css(mono=True)};"
            f" font-weight:{typography.font_weight(mono=True)}; font-size:14px;")
        self.content.viewport().setAutoFillBackground(False)
        self.content.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.content.hide()
        layout.addWidget(self.details)
        self.details.hide()
        self.update_event(event)

    def _toggle(self, checked):
        if checked and self._stats_deferred:
            self.added, self.removed = edit_stats(self.name, self.arguments)
            self._stats_deferred = False
        if checked and self._deferred_content is not None:
            output = self._deferred_content
            self._deferred_content = None
            # _set_content 结尾已经同步过卡片，这里不再重复构建。
            self._set_content(self._format_arguments(), output)
        else:
            self._sync_card()
        self.details.setVisible(checked)
        self._render_title()
        self.changed.emit()

    def _user_toggle(self):
        self.user_toggled = True

    def _open_edited_file(self, name):
        from .desktop_artifacts import open_artifact, workspace_for
        workspace = workspace_for(self)
        if workspace is None:
            return
        path = Path(name).expanduser()
        if not path.is_absolute():
            path = Path(workspace.host.project) / path
        open_artifact(self, path)

    def summary(self):
        return tool_summary(self.arguments)

    def failure_reason(self):
        if not self.failed or self.state not in {'failed', 'notice', 'uncertain'}:
            return ''
        # Resize, hover and folding redraw the title; decode each result once.
        if self._failure_reason_output is not self.output:
            self._failure_reason_output = self.output
            self._failure_reason = failure_reason(self.output)
        return self._failure_reason

    @staticmethod
    def _arguments_are_large(arguments):
        """Stop inspecting nested arguments once their display budget is spent."""
        pending = [arguments]
        budget = 30_000
        while pending and budget > 0:
            value = pending.pop()
            if isinstance(value, str):
                budget -= len(value)
            elif isinstance(value, dict):
                budget -= len(value)
                if len(value) > 1000:
                    return True
                pending.extend(value.values())
            elif isinstance(value, (list, tuple)):
                budget -= len(value)
                if len(value) > 1000:
                    return True
                pending.extend(value)
            else:
                budget -= 32
        return budget <= 0

    def _format_arguments(self):
        command = self.arguments.get("command")
        return "$ "+str(command) if command is not None else json.dumps(self.arguments, ensure_ascii=False, indent=2) if self.arguments else "等待工具参数…"

    def _render_title(self):
        symbol = tool_icon(self.name)
        self.dot.setStyleSheet("background:transparent; border:0;")
        self.dot.set_symbol(symbol, 'danger' if self.failed and not self.quiet_failure else 'activity_ink')
        # 执行中让图标自己呼吸，替代原来"一行蓝点 + 静态图标"的双重状态提示。
        self.dot.set_pulsing(self.state in {"requested", "start", "waiting"})
        self.kind.hide()
        reason = self.failure_reason()
        title = tool_activity_title(self.name, self.state, reason)
        summary = self.summary()
        file_path = str(self.arguments.get('path') or '') if self.name in EDIT_TOOLS else ''
        if file_path:
            summary = file_path.replace('\\', '/').rsplit('/', 1)[-1]
        if self.name in EDIT_TOOLS and self.state == 'end' and self.toggle.isChecked():
            title, summary, file_path = '已编辑的文件', '', ''
        # Keep each operation identifiable in the timeline without opening its
        # arguments: paths, queries, commands, and locations stay in the row.
        # 动作与参数分成两段画（中间不插「·」），参数由 RowTitle 自己省略。
        if hasattr(self, 'canonical_title') and tool_display(self.name)[1] == '工具':
            title, summary = self.canonical_title, ""
            file_path = ''
            if self.state in {'failed', 'notice', 'uncertain'}:
                title = {'failed': '执行失败', 'notice': '未完成', 'uncertain': '结果不确定'}[self.state] + ' · ' + title
            if reason:
                title += f' · {reason}'
        self.toggle.set_file_path(file_path)
        self.toggle.set_row(title, summary, self.toggle.isChecked())
        self.toggle.setAccessibleName(title+(" · "+summary if summary else ""))
        self.toggle.setAccessibleDescription("展开操作详情" if not self.toggle.isChecked() else "收起操作详情")
        self._render_stats()
        quiet = self._recovered_failure or quiet_tool_activity(self.name, self.arguments, self.state, failed=self.failed)
        if quiet or getattr(self, '_quiet_activity', False):
            self.setVisible(not quiet)
        self._quiet_activity = quiet

    def _render_stats(self):
        """Keep the line delta immediately after the edited filename."""
        if (self.state != 'end' or self.failed or (not self.added and not self.removed)
                or (self.name in EDIT_TOOLS and self.toggle.isChecked())):
            self.stats.hide()
            self.toggle.set_inline_suffix(False)
            return
        parts = []
        if self.added:
            parts.append(f'+{self.added}')
        if self.removed:
            parts.append(f'-{self.removed}')
        self.stats.setText(" ".join(parts))
        self.stats.setToolTip(f"本次编辑片段：新增 {self.added} 行 / 删除 {self.removed} 行")
        self.stats.show()
        self.toggle.set_inline_suffix(True)

    def update_event(self, event):
        self._card_dirty = True
        if event.arguments:
            self.arguments = event.arguments
        self.state = event.phase.value
        result = event.result
        self.result = result
        self.execution_status = event.execution_status
        self.failed = result is not None and result.is_error
        self.quiet_failure = False
        if result is not None:
            self.output = result.content
            state = failure_state(result.is_error, result.code, self.execution_status)
            self.quiet_failure = state == 'notice'
            self.state = state
            # Counting line breaks is cheap even for large files. Keep collapsed
            # historical rows identical to the live row; defer only the details.
            self._stats_deferred = False
            self.added, self.removed = edit_stats(self.name, self.arguments)
        output = self.output if result is not None else "等待执行结果…"
        if not self.toggle.isChecked() and (len(output) > 30_000 or self._arguments_are_large(self.arguments)):
            # Restored tool details are collapsed. Avoid parsing and laying out
            # a huge result until the reader opens this particular record.
            self._deferred_content = output
            self.content.setPlainText("内容较长，展开后加载")
            self.content.setFixedHeight(62)
        else:
            self._deferred_content = None
            self._set_content(self._format_arguments(), output)
        self._render_title()
        self.changed.emit()

    def _set_content(self, arguments, output):
        self._card_dirty = True
        if self.name == "generate_video":
            try:
                data = json.loads(output)
                if isinstance(data, dict) and data.get("status") == "ok":
                    duration = data.get('duration_seconds')
                    timing = f" · {duration:g} 秒" if type(duration) in (int, float) else ""
                    output = (f"视频已保存：{data.get('path', '')}\n"
                              f"格式：{str(data.get('format', '')).upper()} · {data.get('bytes', 0) / 1_000_000:.1f} MB{timing}\n"
                              "可点击视频产物卡片预览，或打开所在文件夹。")
            except (ValueError, TypeError):
                pass
        if self.name == "generate_image":
            try:
                data = json.loads(output)
                if isinstance(data, dict) and data.get("status") == "ok":
                    output = (f"图片已保存：{data.get('path', '')}\n"
                              f"尺寸：{data.get('width', '')} × {data.get('height', '')}\n"
                              f"生图模型：{data.get('model', '')}\n"
                              "可在右侧文件预览中查看，并在页面中引用此素材。")
            except (ValueError, TypeError):
                pass
        if self.name == "get_weather" and output != "等待执行结果…":
            try:
                data = json.loads(output)
                if isinstance(data, dict) and data.get("status") == "ok":
                    output = str(data.get("地点", ""))+"\n\n"+"\n".join(
                        f"{day.get('日期', '')}  {day.get('天气', '')}  "
                        f"{day.get('最低气温°C', '—')}–{day.get('最高气温°C', '—')} °C  "
                        f"降水概率 {day.get('降水概率%', '—')}%" for day in data.get("未来7天", []) if isinstance(day, dict))
                    output += "\n\n"+"\n".join(str(item.get('url', '')) for item in data.get('sources', []) if isinstance(item, dict))
            except (ValueError, TypeError):
                pass
        if self.name in {"web_search", "web_fetch"} and output != "等待执行结果…":
            try:
                data = json.loads(output)
                if isinstance(data, dict) and isinstance(data.get("results"), list):
                    results = data["results"]
                    self.source_count = len(results)
                    self.kind.setText(f"{len(results)} 个来源")
                    output = f"{data.get('provider', '')} · 检索于 {data.get('retrieved_at', '')}\n\n" + "\n\n".join(
                        f"{index}. {item.get('title', '')}\n{item.get('url', '')}\n{item.get('snippet', '')}"
                        + (f"\n来源日期：{item['published_at']}" if item.get('published_at') else "")
                        for index, item in enumerate(results, 1) if isinstance(item, dict))
                    if data.get('attempts'):
                        labels = {'matched':'找到相关结果','irrelevant':'结果不相关，已过滤','empty':'无可用结果','error':'请求失败','timeout':'超时'}
                        output += '\n\n检索记录：\n'+'\n'.join(
                            f"{item.get('provider', '')} · {item.get('query', '')} · "
                            f"{labels.get(item.get('status'), item.get('status', ''))}"
                            for item in data['attempts'] if isinstance(item, dict))
                    if data.get('status') == 'insufficient_evidence':
                        output += '\n\n'+str(data.get('message', ''))
                    if data.get('sources'):
                        output += '\n\n已自动读取正文：\n'+'\n'.join(
                            f"{item.get('url', '')} · {len(str(item.get('excerpt', '')))} 字"
                            for item in data['sources'] if isinstance(item, dict))
                elif isinstance(data, dict) and "content" in data:
                    output = f"{data.get('title', '')}\n{data.get('url', '')}\n\n{data['content']}"
            except (ValueError, TypeError):
                pass
        if self.name == "run" and output != "等待执行结果…":
            try:
                shell = json.loads(output)
                if isinstance(shell, dict) and "stdout" in shell:
                    output = str(shell.get("stdout", ""))
                    if shell.get("stderr"):
                        output += "\n"+str(shell["stderr"])
                    output += f"\n退出码：{shell.get('exit_code', '未知')}"
            except (ValueError, TypeError):
                pass
        content = arguments+"\n\n"+output
        if len(content) > 30_000:
            content = content[:30_000]+"\n\n[输出较长，界面显示前 30000 字符]"
        self.content.setPlainText(content)
        self.content.setFixedHeight(min(180, max(62, (content.count("\n")+1)*21+6)))
        # Internal text consumers keep the result; the UI uses readable cards.
        self._card_output = self.output if self.output else output
        self._sync_card()

    def _build_card(self, output):
        """Every operation exposes only its readable result view."""
        if self.name in {'browser', 'browser_snapshot', 'open_preview', 'start_preview'}:
            from .desktop_browser_detail import BrowserToolDetail
            card = BrowserToolDetail(self.name, self.arguments, output,
                                     failed=self.failed and not self.quiet_failure,
                                     quiet_failure=self.quiet_failure, state=self.state, parent=self.details)
            card.changed.connect(self.changed)
            return card
        if self.name in EDIT_TOOLS and not self.failed and self.state == 'end':
            from .desktop_edit_preview import FileEditPreview
            return FileEditPreview(self.name, self.arguments, self.details)
        if self.name == 'run':
            from .desktop_tool_details import shell_tool_card
            return shell_tool_card(self.arguments, output, failed=self.failed and not self.quiet_failure,
                                   state=self.state, parent=self.details)
        if self.name == 'read' and not self.failed and self.state == 'end':
            from .desktop_file_preview import FileReadPreview
            card = FileReadPreview(self.arguments, output, self.details)
            card.changed.connect(self.changed)
            return card
        try:
            data = json.loads(output)
        except (ValueError, TypeError):
            data = None
        if isinstance(data, dict) and not self.failed:
            if self.name == "get_weather" and data.get("status") == "ok":
                card = weather_card(data, self.details)
                if card is not None:
                    return card
            if self.name in {"web_search", "web_fetch"} and isinstance(data.get("results"), list):
                card = search_card(data, self.details)
                if card is not None:
                    return card
        from .desktop_tool_details import readable_tool_card
        return readable_tool_card(self.arguments, output, failed=self.failed and not self.quiet_failure,
                                  state=self.state, parent=self.details,
                                  compact_result=self.name in {'search', 'find'})

    def _sync_card(self):
        """Build on first opening or changed data; folding keeps the reading state."""
        if not self.toggle.isChecked() or (self._card is not None and not self._card_dirty):
            return
        card = self._build_card(self._card_output)
        if card is not None:
            from .desktop_tool_style import apply_tool_detail_style
            apply_tool_detail_style(card)
        if self._card is not None:
            self._card.hide()
            self._card.setParent(None)
            self._card.deleteLater()
            self._card = None
        if card is not None:
            self._detail_layout.insertWidget(0, card)
            self._card = card
            card.show()
        self._card_dirty = False
        has_card = card is not None
        self.layout().setAlignment(Qt.AlignmentFlag.AlignTop)
        self._detail_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        margin = 0 if has_card else 14
        self._detail_layout.setContentsMargins(margin, 0 if has_card else 10, margin, 0 if has_card else 10)
        theme.style_widget(self.details, 'QFrame#streamToolDetail { border:0; '
                           + ('background:transparent;' if has_card else
                              'background:@shell_bg; border-radius:10px;') + ' }')
        self.content.hide()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._render_title()


class ProcessSummary(ui.KeyboardFocusMixin, QPushButton):
    """收尾行：「已完成，用时 N」+ 展开箭头。过程区的展开入口就是它本身。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.expanded = False
        self.has_details = False
        self.setFont(ui.ui_font(14, 400))
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.has_details and (self.underMouse() or self.paints_keyboard_focus()):
            with QPainter(self) as painter:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                ui.draw_chevron(painter, QPointF(self.width()-11, self.height()/2),
                                size=3.5, color=theme.token_color("muted"),
                                direction="down" if self.expanded else "right")


class ProcessHeader(QWidget):
    """The persistent completion disclosure, above the collapsible turn."""

    def paintEvent(self, event):
        if self.property('completed'):
            with QPainter(self) as painter:
                ui.draw_hairline(painter, 0, self.height() - 1, self.width())


class ActivityDisclosure(ContentHitButton):
    """Single-line disclosure with its chevron after the visible text."""

    CHEVRON_ROOM = 16

    def __init__(self, parent=None):
        super().__init__(parent)
        self.leading_symbol = None
        # 紧跟标题的小字（这一段用了多久）。不拼进 text()：读屏和测试拿到的
        # 仍是「思考过程」这句，耗时不污染可访问名。
        self.trailing = ''
        self.setCheckable(True)
        self.setFixedHeight(28)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.label_font = ui.ui_font(14, 500, tracking=0)
        self.setFont(self.label_font)
        theme.style_widget(self, "QPushButton { background:transparent; border:0; color:@muted; text-align:left; }")

    def _text_left(self):
        # A trailing chevron leaves no leading slot. Only actual icons need one.
        return 26 if self.leading_symbol else 0

    def _display_text(self):
        room = self.width()-self._text_left()-self.CHEVRON_ROOM-4
        if self.trailing:
            room -= QFontMetrics(self.label_font).horizontalAdvance(self.trailing)+20
        return QFontMetrics(self.label_font).elidedText(self.text(), Qt.TextElideMode.ElideRight, max(0, room))

    def set_trailing(self, text):
        text = text or ''
        if text != self.trailing:
            self.trailing = text
            self.update()

    def _trailing_rect(self):
        metrics = QFontMetrics(self.label_font)
        left = self._text_left()+metrics.horizontalAdvance(self._display_text())+20
        return QRect(left, 0, max(0, self.width()-left-self.CHEVRON_ROOM-4), self.height())

    def _content_end(self):
        metrics = QFontMetrics(self.label_font)
        end = self._text_left()+metrics.horizontalAdvance(self._display_text())
        if self.trailing:
            end += 20+metrics.horizontalAdvance(self.trailing)
        return end

    def interactive_rect(self):
        return QRect(0, 0, min(self.width(), self._content_end()+self.CHEVRON_ROOM), self.height())

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            ink = theme.token_color('activity_hover' if self._content_hover else 'activity_ink')
            if self.leading_symbol:
                from .desktop_workspace import ICONS, icon
                ICONS.setdefault('thought', '<ellipse cx="12" cy="12" rx="10" ry="4" transform="rotate(45 12 12)"/><ellipse cx="12" cy="12" rx="10" ry="4" transform="rotate(-45 12 12)"/><circle cx="12" cy="12" r="1"/>')
                icon(self.leading_symbol, ink.name(), self.devicePixelRatioF()).paint(painter, 0, (self.height()-18)//2, 18, 18)
            if self.property('persistentDisclosure') or self._content_hover or self.paints_keyboard_focus():
                ui.draw_chevron(painter, QPointF(min(self._content_end()+10, self.width()-6), self.height()/2), size=3,
                                color=ink, direction="down" if self.isChecked() else "right")
            painter.setPen(ink)
            painter.setFont(self.label_font)
            text = self._display_text()
            painter.drawText(self.rect().adjusted(self._text_left(), 0, -self.CHEVRON_ROOM-4, 0), Qt.AlignmentFlag.AlignVCenter, text)
            if self.trailing:
                trailing = self._trailing_rect()
                painter.save()
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(ink)
                painter.drawEllipse(QPointF(trailing.left()-10, self.height()/2), 1.9, 1.9)
                painter.restore()
                painter.drawText(trailing,
                                 Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.trailing)
            # 键盘焦点不再画虚线框：那圈点线读起来像"选中了一个调试面板"，
            # 也让整块过程区看起来有边框。焦点只提亮文字颜色。


class ActivityThought(QFrame):
    """Show the active thought, then collapse it at its timeline position."""
    changed = Signal()
    # Both live and completed reasoning stay inside the same bounded viewport.
    LIVE_HEIGHT = 240

    def __init__(self, parent=None, *, font=chat_font):
        super().__init__(parent)
        self._font = font
        self.text = ""
        self.shown = ""
        self.completed = False
        self.streaming = False
        self.browser = None
        self.markdown = None
        self._more_button = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 4)
        layout.setSpacing(4)
        self.toggle = ActivityDisclosure(self)
        self.toggle.setProperty('persistentDisclosure', True)
        self.toggle.label_font = ui.ui_font(14, 400, tracking=0)
        self.toggle.setFont(self.toggle.label_font)
        # 不再叠一枚「思考」图标：它画出来是个方框叉，和矢量图标混排时最像
        # 缺字形；标题行只留文字和尾部折叠箭头，与工具行共用同一条基线。
        self.toggle.leading_symbol = None
        self.toggle.toggled.connect(self._toggle)
        layout.addWidget(self.toggle)
        self._sync_label()
        self.hide()

    def _sync_label(self):
        self.toggle.setText("深度思考" if self.completed else "思考过程")
        self.toggle.setAccessibleDescription(
            f"{len(self.text)} 字 · 点击" + ("收起思考" if self.toggle.isChecked() else "展开完整思考"))

    def set_completed(self):
        if self.completed:
            return
        self.completed = True
        self.toggle.setChecked(False)
        self.set_streaming(False)
        if self.markdown is not None:
            self.markdown.append(done=True, live=False)
            self.browser.moveCursor(QTextCursor.MoveOperation.Start)
            self.browser.verticalScrollBar().setValue(0)
        self._sync_label()
        self.changed.emit()

    def set_streaming(self, streaming):
        """Only live reasoning follows new output; every state stays scrollable."""
        streaming = bool(streaming)
        if streaming == self.streaming:
            return
        self.streaming = streaming
        if self.browser is not None:
            self.browser.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._fit()

    def append(self, text, *, live=False, allow=None):
        """就地追加一段；``allow`` 是本块还能上屏多少字符（历史首屏预算）。"""
        if not text:
            return
        self.text += text
        piece = text if allow is None else text[:max(0, allow)]
        self.shown += piece
        self._sync_label()
        if live and not self.completed and self.browser is None:
            self.toggle.setChecked(True)
            return
        if self.browser is not None and piece:
            follow = self._follows_bottom()
            self.markdown.append(piece, live=live)
            self._fit()
            if follow:
                self._scroll_to_bottom()
        if len(self.shown) < len(self.text):
            self._show_more()
        self.changed.emit()

    def _follows_bottom(self):
        bar = self.browser.verticalScrollBar()
        return bar.value() >= bar.maximum()-8

    def _scroll_to_bottom(self):
        bar = self.browser.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _show_more(self):
        if self._more_button is None:
            button = QPushButton("查看完整思考", self)
            button.setObjectName("expandHistoricalReasoning")
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(self._expand)
            self.layout().addWidget(button)
            self._more_button = button
        self._more_button.setVisible(self.toggle.isChecked() and len(self.shown) < len(self.text))

    def _expand(self):
        self.shown = self.text
        if self.browser is None:
            self.toggle.setChecked(True)
        else:
            self.browser.clear()
            self.markdown = ReasoningMarkdown(self.browser, self._font(), theme.color(typography.MUTED))
            self.markdown.append(self.text, done=not self.streaming, live=self.streaming)
            self._fit()
        if self._more_button is not None:
            self._more_button.hide()
        self.changed.emit()

    def _toggle(self, checked):
        if checked and self.browser is None:
            browser = self.browser = ChatTextBrowser(self)
            browser.setProperty("codepulseAbsoluteTypography", True)
            browser.setFrameShape(QFrame.Shape.NoFrame)
            browser.setFont(self._font())
            browser.setOpenLinks(False)
            browser.setOpenExternalLinks(False)
            browser.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            browser.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            browser.setVerticalScrollBar(ReasoningScrollBar(browser))
            browser.viewport().setAutoFillBackground(False)
            browser.document().setDocumentMargin(0)
            browser.document().documentLayout().documentSizeChanged.connect(self._fit)
            # 「查看完整思考」可能先于浏览器建出来，插在它前面别让按钮跑到内容上方。
            index = self.layout().indexOf(self._more_button) if self._more_button is not None else -1
            if index >= 0:
                self.layout().insertWidget(index, browser)
            else:
                self.layout().addWidget(browser)
            self.markdown = ReasoningMarkdown(browser, self._font(), theme.color(typography.MUTED))
            self.markdown.append(self.shown, done=not self.streaming, live=self.streaming)
            self.apply_layout()
            if self.streaming:
                self._scroll_to_bottom()
            else:
                browser.moveCursor(QTextCursor.MoveOperation.Start)
                browser.verticalScrollBar().setValue(0)
        if self.browser is not None:
            self.browser.setVisible(checked)
            self._fit()
        if self._more_button is not None:
            self._more_button.setVisible(checked and len(self.shown) < len(self.text))
        self.changed.emit()

    def apply_layout(self):
        self.toggle.update()
        if self.browser is not None:
            font = self._font()
            self.markdown.set_font(font)
            # The quote edge and capped viewport keep long reasoning contained.
            theme.style_widget(self.browser,
                "QTextBrowser { background:transparent; border:0; border-left:3px solid @border;"
                " padding:4px 8px 6px 12px; color:@muted;"
                f" font-family:{typography.font_css(font.families()[0])};"
                f" font-size:{font.pixelSize()}px; font-weight:400; font-style:normal; }}")
            self.markdown.set_ink(theme.color(typography.MUTED))
            self._fit()

    def _fit(self, *_):
        if self.browser is not None:
            # +12：引用条的上下内边距（4 + 6）不进 document 高度。
            height = max(24, math.ceil(self.browser.document().size().height())+12)
            height = min(self.LIVE_HEIGHT, height)
            if height != self.browser.height():
                self.browser.setFixedHeight(height)


class ActivityPanel(QWidget):
    changed = Signal()
    elapsedChanged = Signal(str)
    # 这些内部阶段对用户是同一件事：模型在想。统一读作「思考中」，
    # 不再把「等待模型响应」每请求一次就念一遍。
    _THINKING_STAGES = frozenset({'等待模型响应', '正在思考'})

    def __init__(self, started=None, parent=None):
        super().__init__(parent)
        self.started = started
        self.running = started is not None
        self._finished = False
        self._history_expanded = False
        self._history_choice = False
        self._outcome = "已完成"
        self._waiting_for_response = self.running
        self._streaming_response = False
        self._response_iteration = 0
        self._response_kind = None
        self._answer_started = False
        self.elapsed = 0
        # 设置里的「显示耗时」开关（`Preferences.show_elapsed`）。计时口径只剩
        # 顶部这一份（运行中的「已处理 X」和收尾行的「用时 X」）；过程区内部
        # 不再各自报秒数。关掉后**展开过程区的入口必须留着**，否则工具记录点不开。
        self.show_elapsed = True
        self._records = {}
        self._deferred_stream = None
        self._thought_rows = {}
        self._active_thought = None
        self.notices = {}
        self._notices_label = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 14)
        layout.setSpacing(7)
        self.elapsed_label = QLabel(self)
        self.elapsed_label.setObjectName('liveProcessingTime')
        self.elapsed_label.setFixedHeight(26)
        self.elapsed_label.setFont(ui.ui_font(14, 400))
        theme.style_widget(self.elapsed_label, 'QLabel { color:@muted; background:transparent; border:0; font-size:14px; }')
        self.elapsed_label.hide()
        self.header = ProcessHeader(self)
        heading = QHBoxLayout(self.header)
        heading.setContentsMargins(0, 0, 0, 12)
        heading.setSpacing(12)
        self.phase_label = PhaseBar('', self.header)
        self.phase_label.show_elapsed = False
        self.phase_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.phase_label.dismissed.connect(self.changed)
        self.summary_toggle = ProcessSummary(self.header)
        self.summary_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self._style_summary_toggle()
        self.summary_toggle.clicked.connect(self._toggle_history)
        self.summary_toggle.setVisible(self.running)
        heading.addWidget(self.elapsed_label)
        heading.addWidget(self.summary_toggle)
        heading.addStretch()
        layout.addWidget(self.header)
        self.apply_layout()
        self.activities_toggle = ActivityDisclosure(self)
        self.activities_toggle.label_font = ui.ui_font(14, 400, tracking=0)
        self.activities_toggle.setFont(self.activities_toggle.label_font)
        self.activities_toggle.toggled.connect(self._toggle_activities)
        self.activities_toggle.hide()
        layout.addWidget(self.activities_toggle)
        self.process_content = QWidget(self)
        process_layout = self._process_layout = QVBoxLayout(self.process_content)
        process_layout.setContentsMargins(0, 0, 0, 0)
        process_layout.setSpacing(7)
        self.tools = QVBoxLayout()
        self.tools.setSpacing(0)
        # 过程组在正文之前，内部严格按发生顺序排列：思考块、工具行、封存叙述
        # 都进同一个 `tools` 布局，读到的是「想了什么 → 做了什么 → …」。
        # 不再有顶部「思考过程」总块——思考就长在它发生的位置上。
        process_layout.addLayout(self.tools)
        self._reasoning = ""
        # 过程流里的叙述段落：工具调用前写下的正文封存成一段，与工具胶囊按
        # 发生顺序交错排列——读到的就是「文字 → 做了什么 → 文字 → …」。
        self._runs = []
        self._runs_visible_length = 0
        if self.running:
            self.phase_label.start("正在连接模型…")
        else:
            self.phase_label.show_status('')
        layout.addWidget(self.process_content)
        layout.addWidget(self.phase_label)
        self.process_content.hide()
        self.tick()

    # ── 过程区的重控件：第一次用到才建 ────────────────────────

    @property
    def records(self):
        self.ensure_history_details()
        return self._records

    def ensure_history_details(self):
        if self._deferred_stream is not None:
            self._deferred_stream.materialize_history()

    def _history_tool_names(self):
        if self._deferred_stream is not None:
            recovered = recovered_tool_failures(self._deferred_stream.native_tools.values())
            return [event.name for event in self._deferred_stream.native_tools.values()
                    if event.tool_id not in recovered
                    and not quiet_tool_activity(event.name, event.arguments, event.phase.value,
                                               failed=bool(event.result and event.result.is_error))]
        return [record.name for record in self._records.values()
                if not record._recovered_failure
                and not quiet_tool_activity(record.name, record.arguments, record.state, failed=record.failed)]

    def _reasoning_font(self):
        owner = getattr(self, '_stream_owner', None)
        return owner._body_font() if owner is not None else typography.text_font()

    def _wrap_runs(self):
        """封存段落跟随过程区宽度换行（与正文同一套规则，只是宽度取面板的）。"""
        for run in self._runs:
            browser = run["browser"]
            browser.setLineWrapMode(QTextBrowser.LineWrapMode.FixedPixelWidth)
            browser.setLineWrapColumnOrWidth(max(100, self.width()-4))

    def _toggle_history(self):
        if not self.has_details():
            return
        expanded = not self._history_expanded
        self._history_choice = True
        self._history_expanded = expanded
        self._change_disclosure(self.header, lambda: self.setVisible(expanded))

    def _toggle_activities(self, checked):
        self.set_activities_expanded(checked)

    def _sync_activities_expansion(self, expanded):
        # Completion and cache restoration must update the same pair of states
        # as a user click. Hiding only the content leaves a checked/down arrow.
        with QSignalBlocker(self.activities_toggle):
            self.activities_toggle.setChecked(expanded)
        self.process_content.setVisible(expanded)

    def set_activities_expanded(self, expanded):
        expanded = bool(expanded)
        def change():
            try:
                if expanded:
                    self.ensure_history_details()
            except Exception:
                self._sync_activities_expansion(not self.process_content.isHidden())
                raise
            self._sync_activities_expansion(expanded)
        self._change_disclosure(self.activities_toggle, change)

    def _change_disclosure(self, control, change):
        transcript = self.parentWidget()
        while transcript is not None and not isinstance(transcript, ChatTranscript):
            transcript = transcript.parentWidget()
        # Opening a long process should leave its disclosure under the pointer,
        # rather than let the ordinary bottom-follow timer hide its beginning.
        anchor = ((control, None, control.mapTo(transcript.viewport(), QPoint()).y())
                  if transcript is not None else None)
        with transcript.relayout_batch(anchor=anchor) if transcript is not None else nullcontext():
            change()
            self._refresh_summary()
            # Lazy history creates nested layouts for the first time. Commit
            # their height before the outer transcript measures this row, also
            # for programmatic/cache opens that bypass nextCheckState().
            self.tools.invalidate()
            self.tools.activate()
            self._process_layout.invalidate()
            self._process_layout.activate()
            widget = self
            while widget is not None and (transcript is None or widget is not transcript.content):
                layout = widget.layout()
                if layout is not None:
                    layout.invalidate()
                    layout.activate()
                widget.updateGeometry()
                widget = widget.parentWidget()
            self.changed.emit()

    def _style_summary_toggle(self):
        self.summary_toggle.setFixedHeight(26)
        theme.style_widget(self.summary_toggle,
            "QPushButton { text-align:left; padding:2px 24px 2px 0; border:1px solid transparent;"
            " border-radius:3px; color:@muted; background:transparent; font-size:14px; font-weight:400; }"
            "QPushButton:hover { color:@ink; }"
            "QPushButton:disabled { color:@muted; }")

    def apply_layout(self):
        self._style_summary_toggle()
        self.header.update()
        self.layout().setSpacing(4 if theme.is_dark() else 7)
        self.phase_label.setStyleSheet(f"color:{typography.MUTED}; font-size:14px; background:transparent;")
        for record in self._records.values():
            record._render_title()
            if record._card is not None and hasattr(record._card, 'apply_theme'):
                record._card.apply_theme()
        for thought in self._thought_rows.values():
            thought.apply_layout()
        if hasattr(self, 'activities_toggle'):
            self.activities_toggle.update()

    def set_show_elapsed(self, enabled) -> None:
        """设置里的「显示耗时」：只管「已处理 / 已完成，用时 N」这两句总耗时。

        过程区内部（思考块、工具行、底部的段计时）不再各自报秒数——那是
        用户明确要求删掉的；计时口径只剩顶部这一份。
        """
        enabled = bool(enabled)
        if enabled == self.show_elapsed:
            return
        self.show_elapsed = enabled
        self._refresh_summary(not self.process_content.isHidden())
        self.changed.emit()

    def _refresh_summary(self, expanded=False):
        tool_count = len(self._history_tool_names())
        count = f"{tool_count}次操作" if tool_count else ""
        details = self.has_details()
        # Late results may add details, but must never open a completed turn.
        if self._finished:
            self.setVisible(details and self._history_expanded)
        timed = self.show_elapsed and self.elapsed >= 1
        text = self._outcome + (f"，用时 {short_duration(self.elapsed)}" if timed else "")
        visible = self._finished and (details or timed or self._outcome != "已完成")
        self.summary_toggle.expanded = self._history_expanded
        self.summary_toggle.has_details = details
        self.summary_toggle.setEnabled(details)
        self.summary_toggle.setCursor(Qt.CursorShape.PointingHandCursor if details else Qt.CursorShape.ArrowCursor)
        self.summary_toggle.setText(text)
        self.summary_toggle.setVisible(visible)
        live = self.running and not self._finished and self.show_elapsed
        self.elapsed_label.setVisible(live)
        self.header.setProperty('completed', self._finished)
        self.header.setVisible(live or visible)
        self.header.update()
        action = "收起过程" if self._history_expanded else "展开过程"
        self.summary_toggle.setAccessibleName(text + (f"，{action}" if details else ""))
        self.summary_toggle.setAccessibleDescription(
            (f"{action} · {count}" if count else action) if details else text)
        self.summary_toggle.update()
        self._refresh_activities()

    def _refresh_activities(self):
        labels = {
            'run': '运行了命令', 'edit': '编辑了文件', 'write': '创建了文件',
            'read': '已读取文件', 'read_image': '查看了图像', 'generate_image': '生成了图片', 'generate_video': '生成了视频', 'search': '搜索了文件内容',
            'find': '查找了文件', 'web_search': '搜索了网页', 'web_fetch': '读取了网页',
            'get_weather': '查询了天气',
        }
        parts = list(dict.fromkeys(labels.get(name, '调用了'+tool_display(name)[0])
                                   for name in self._history_tool_names()))
        if self.has_reasoning() and not parts:
            parts.append('进行了思考')
        if self._runs and not parts:
            parts.append('查看执行过程')
        if self.notices and not parts:
            parts.append('查看运行记录')
        text = '，'.join(parts[:3])+('等' if len(parts) > 3 else '')
        self.activities_toggle.setText(text)
        self.activities_toggle.setAccessibleDescription(
            '收起活动列表' if self.activities_toggle.isChecked() else '展开活动列表')
        self.activities_toggle.setVisible(self._finished and self.has_details())

    def has_details(self):
        names = self._history_tool_names()
        deferred = self._deferred_stream
        deferred_details = bool(deferred)
        if deferred is not None and deferred.native_tools and not names:
            # A cold history containing only routine operations must not expose an
            # empty disclosure, but keep any preceding commentary or reasoning.
            blocks = deferred.state.blocks
            last_tool = max((i for i, block in enumerate(blocks)
                             if block.kind in {'tool', 'tool_use'}), default=-1)
            deferred_details = any(block.kind == 'thinking' and block.buf
                                   or block.kind == 'text' and i < last_tool and block.buf
                                   for i, block in enumerate(blocks))
        return bool(deferred_details or names or self._reasoning or self._runs or self.notices)

    def add_notice(self, text, *, key=None):
        """Keep operational notices inspectable without creating answer rows."""
        if not text.strip():
            return
        self.notices[key if key is not None else len(self.notices)] = text.strip()
        if self._notices_label is None:
            self._notices_label = QLabel(self.process_content)
            self._notices_label.setTextFormat(Qt.TextFormat.PlainText)
            self._notices_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self._notices_label.setWordWrap(True)
            theme.style_widget(self._notices_label, 'color:@activity_ink; font-size:14px; background:transparent;')
            self._process_layout.insertWidget(0, self._notices_label)
        self._notices_label.setText('\n'.join(self.notices.values()))
        self._notices_label.setVisible(not self.running)
        self._refresh_summary(not self.process_content.isHidden())
        self.changed.emit()

    def seal_run(self, text, *, preview_limit=None, document=None):
        """把一段叙述封存进过程流，排在此刻已就位的工具记录之前。

        保留完整富文本，后续工具和回答接在它后面。
        """
        if not text:
            return
        browser = ChatTextBrowser(self.process_content)
        browser.setProperty("codepulseAbsoluteTypography", True)
        browser.setFrameShape(QFrame.Shape.NoFrame)
        font = self._reasoning_font()
        browser.setFont(font)
        browser.setProperty('processTopGap', 12 if self.tools.count() else 0)
        self._style_run(browser)
        browser.setOpenExternalLinks(False)
        browser.setOpenLinks(False)
        browser.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        browser.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        browser.viewport().setAutoFillBackground(False)
        browser.document().setDocumentMargin(0)
        run = {"browser": browser, "button": None, "text": text}
        browser.document().documentLayout().documentSizeChanged.connect(lambda *_, run=run: self._fit_run(run))
        visible = text if preview_limit is None else text[:max(0, preview_limit-self._runs_visible_length)]
        self._runs_visible_length += len(visible)
        if len(visible) < len(text):
            button = QPushButton("查看完整过程说明", self.process_content)
            button.setObjectName("expandHistoricalCommentary")
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(lambda *_, run=run: self._expand_run(run))
            button.hide()
            run["button"] = button
        self.tools.addWidget(browser)
        if run["button"] is not None:
            self.tools.addWidget(run["button"])
        self._runs.append(run)
        if visible:
            cursor = browser.textCursor()
            style = QTextCharFormat()
            style.setFont(font)
            style.setForeground(theme.color(typography.INK))
            block = QTextBlockFormat()
            block.setLineHeight(typography.chat_line_height(font.pixelSize()), QTextBlockFormat.LineHeightTypes.MinimumHeight.value)
            cursor.setBlockFormat(block)
            if document is not None:
                document.setParent(browser)
                browser.setDocument(document)
            else:
                cursor.insertText(visible, style)
            regular_process_text(browser.document())
            browser.show()
            self._wrap_runs()
            self._fit_run(run)
        else:
            browser.hide()
            if run["button"] is not None:
                run["button"].show()
        self.changed.emit()

    def sealed_text(self):
        """过程流里所有封存段落的原始文本，按发生顺序拼接。"""
        self.ensure_history_details()
        return "\n\n".join(run["text"] for run in self._runs)

    def _expand_run(self, run):
        browser = run["browser"]
        browser.clear()
        cursor = browser.textCursor()
        style = QTextCharFormat()
        style.setFont(self._reasoning_font())
        style.setForeground(theme.color(typography.INK))
        cursor.insertText(run["text"], style)
        if run["button"] is not None:
            run["button"].hide()
        browser.show()
        self._wrap_runs()
        self._fit_run(run)
        self.changed.emit()

    def _fit_run(self, run):
        browser = run["browser"]
        # Paragraphs breathe above/below each compact group of tool rows.
        height = max(22, math.ceil(browser.document().size().height())
                     + int(browser.property('processTopGap') or 0) + 16)
        if height != browser.height():
            browser.setFixedHeight(height)

    def _style_run(self, browser):
        font = self._reasoning_font()
        top = int(browser.property('processTopGap') or 0)
        browser.setStyleSheet(
            f'font-family:{typography.font_css(font.families()[0])}; '
            f'font-size:{font.pixelSize()}px; font-weight:400; '
            f'color:{typography.INK}; background:transparent; border:0; padding:{top}px 0 14px 0;')

    def add_reasoning(self, text, *, preview_limit=None):
        owner = getattr(self, '_stream_owner', None)
        if owner is not None:
            self._stream_preview_limit = preview_limit
            owner.stream.thinking(text)
            if not owner._generating:
                owner.stream.flush()
            return
        self._render_reasoning(text, preview_limit=preview_limit)

    def _render_reasoning(self, text, *, preview_limit=None, block_id=None):
        """追加一段模型推理，就地长在时间线里；增量插入，避免每帧全量重排。

        每个 thinking 块各占一个 ``ActivityThought``，插进 ``self.tools`` 的
        当前位置——读到的顺序就是「思考 → 工具 → 思考 → …」。当前思考展开，
        该块结束后收起；已经结束的块仍可由用户主动展开。
        """
        if not text:
            return
        self.response_started('reasoning')
        self._reasoning += text
        key = block_id if block_id is not None else self._active_thought
        thought = self._thought_rows.get(key)
        if thought is None:
            self.complete_active_thought()
            key = block_id if block_id is not None else object()
            thought = ActivityThought(self.process_content, font=self._reasoning_font)
            thought.changed.connect(self.changed)
            self._thought_rows[key] = thought
            self.tools.addWidget(thought)
        self._active_thought = key
        thought.setVisible(True)
        thought.set_streaming(self.running and not thought.completed)
        # 首屏预算按「每块」计：恢复长会话时每个思考块各自截断，不会出现前几块
        # 吃光总预算、后面全部空着的情况。
        allow = None if preview_limit is None else max(0, preview_limit-len(thought.shown))
        thought.append(text, live=self.running and not self._finished, allow=allow)
        if self.running:
            self.process_content.show()
            self.show()
        self._refresh_summary(not self.process_content.isHidden())
        self.changed.emit()

    def _reasoning_format(self):
        """Keep streamed reasoning readable and visually separate from the answer."""
        style = QTextCharFormat()
        style.setForeground(theme.color(typography.MUTED))
        style.setFont(self._reasoning_font())
        style.setFontWeight(400)
        style.setFontItalic(False)
        return style

    def reset_reasoning(self):
        """流式重试（Event.reset_text）时清掉已渲染的推理，避免与重试后的思考重复。"""
        if not self._reasoning:
            return
        self._reasoning = ""
        for thought in self._thought_rows.values():
            self.tools.removeWidget(thought)
            thought.hide()
            thought.deleteLater()
        self._thought_rows.clear()
        self._active_thought = None
        self.changed.emit()

    def has_reasoning(self):
        return bool(self._reasoning or self._deferred_stream is not None and any(
            block.kind == 'thinking' and block.buf for block in self._deferred_stream.state.blocks))

    def complete_active_thought(self):
        thought = self._thought_rows.get(self._active_thought)
        if thought is not None:
            thought.set_completed()
        self._active_thought = None

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._wrap_runs()
        for run in self._runs:
            self._fit_run(run)

    def tick(self):
        if self.running:
            self.elapsed = time.monotonic()-self.started
        text = f"已处理 {span_text(self.elapsed)}" if self.running else self._outcome+" "+duration(self.elapsed)
        if text != self.elapsed_label.text():
            self.elapsed_label.setText(text)
            self._refresh_summary(not self.process_content.isHidden())
            self.elapsedChanged.emit(text)

    def begin_waiting(self, iteration=None):
        """A new model request (or retry) can wait again after tool output."""
        if not self.running or (iteration is not None and iteration <= self._response_iteration):
            return
        if iteration is not None:
            self._response_iteration = iteration
        self._waiting_for_response = True
        self._streaming_response = False
        self._answer_started = False
        self._text_complete = False
        self._response_kind = None
        self.set_phase("等待模型响应")

    def response_started(self, kind='text'):
        if self.running:
            self._waiting_for_response = False
            self._streaming_response = not (kind == 'text' and getattr(self, '_text_complete', False))
            self._response_kind = kind
            self.phase_label.phase = 'model_streaming'
            if kind == 'text':
                self.complete_active_thought()
                self._answer_started = True
            if kind == 'text':
                self.phase_label.show_status('')
            else:
                self.phase_label.start('思考中…')

    def response_text_done(self):
        """文字块已结束，后续仍需等待协议最终状态，不能提前判为成功。"""
        if self.running:
            self._text_complete = True
            self._waiting_for_response = self._streaming_response = False
            self._response_kind = 'text'
            self.phase_label.show_status('')
            self.changed.emit()

    def set_phase(self, phase):
        if self.phase_label.retry is not None:
            return
        if self._response_kind == 'text' and not self._waiting_for_response:
            return
        # 「等待模型响应」是内部阶段：每多打一次模型就翻一次这块牌，用户看到的
        # 就是同一句话反复出现。等响应、重连、想，在用户眼里都是「思考中」。
        if phase in self._THINKING_STAGES:
            phase = '思考中'
        if self.running and not self._streaming_response:
            text = phase+"…" if not phase.endswith(("…", "。")) else phase
            if text != self.phase_label.text() or self.phase_label.isHidden():
                if self._waiting_for_response:
                    self.phase_label.start(text)
                else:
                    self.phase_label.show_status(text)
                self.changed.emit()

    def tool_event(self, event):
        owner = getattr(self, '_stream_owner', None)
        if owner is not None:
            owner.stream.tool(event)
        else:
            self._render_tool_event(event)

    def _render_tool_event(self, event):
        if self.running:
            self._waiting_for_response = False
            self._streaming_response = False
            self._response_kind = 'tool'
            self.phase_label.start("正在执行工具…")
        if event.phase == Phase.START:
            for previous in self._records.values():
                if previous.tool_id != event.tool_id and previous.state in {"end", "failed", "notice", "uncertain"} and not previous.user_toggled:
                    previous.toggle.setChecked(False)
        record = self._records.get(event.tool_id)
        if record is None:
            self.complete_active_thought()
            record = ToolRecord(event, self)
            self._records[event.tool_id] = record
            self.tools.addWidget(record)
            record.changed.connect(self.changed)
        else:
            record.update_event(event)
        recovered = recovered_tool_failures(self._records.values())
        for previous in self._records.values():
            hidden = previous.tool_id in recovered
            if previous._recovered_failure != hidden:
                previous._recovered_failure = hidden
                previous._render_title()
        if self.running:
            self.process_content.show()
            self.show()
        self._refresh_summary(not self.process_content.isHidden())
        self.changed.emit()

    def waiting(self, name):
        self._waiting_for_response = False
        self._streaming_response = False
        for record in reversed(list(self._records.values())):
            if record.name == name and record.state == "start":
                record.state = "waiting"
                record._render_title()
                break
        self.set_phase("等待工具授权")

    def finish(self, error="", stopped=False, elapsed_seconds=None, *, needs_input=False):
        was_finished = self._finished
        self._finished = True
        self._outcome = "请求失败" if error else "已停止" if stopped else "等待你回答" if needs_input else "已完成"
        owner = getattr(self, '_stream_owner', None)
        if owner is not None:
            owner.stream.finish('error' if error else 'cancel' if stopped else 'end',
                                {'code': 'request_error', 'message': str(error)} if error else None)
        self.tick()
        self.running = False
        self._waiting_for_response = self._streaming_response = False
        if elapsed_seconds is not None:
            self.elapsed = max(0, elapsed_seconds)
        self.tick()
        self.phase_label.show_status("请求失败" if error else "已停止" if stopped else "")
        for record in self._records.values():
            if record.state in {"requested", "start", "waiting"}:
                record.state = "stopped" if stopped else "failed"
                record._card_dirty = True
                record.content.setPlainText(record.content.toPlainText().replace("等待执行结果…", "已停止，未收到执行结果" if stopped else "本轮结束，未收到执行结果"))
                record._render_title()
        if not was_finished:
            self._history_expanded = False
            self._sync_activities_expansion(False)
        self.setVisible(self._history_expanded)
        self._refresh_summary()
        if self._notices_label is not None:
            self._notices_label.show()
        for thought in self._thought_rows.values():
            thought.set_completed()
            thought.show()
        for record in self._records.values():
            if not record.user_toggled:
                record.toggle.setChecked(False)
        self.changed.emit()

    def edited_files(self):
        """[(path, added, removed)] for this turn's edits, in call order."""
        found = []
        for record in self.records.values():
            if record.name in EDIT_TOOLS and record.state in {"end", "failed"}:
                path = record.arguments.get("path") or record.arguments.get("file_path")
                if path:
                    found.append((str(path), record.added, record.removed))
        return found

    def toPlainText(self):
        self.ensure_history_details()
        return "\n".join([self.elapsed_label.text() if self.started is not None else "", self._reasoning, self.sealed_text(), self.phase_label.text(), *self.notices.values()]+[record.name+"\n"+record.content.toPlainText() for record in self.records.values()])


class MessageAction(QPushButton):
    """Quiet vector actions, with clipboard confirmation while hovered."""
    def __init__(self, action, parent=None, *, ink="ink"):
        super().__init__(parent)
        self.action = action
        self.ink = ink
        self.copied = False
        self.revealed = True
        self.setFixedSize(28, 28)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        title = {"edit": "编辑消息", "pin": "标记消息"}.get(action, "复制消息")
        self.title = title
        self.setToolTip(title)
        self.setAccessibleName(title)
        self._confirmation = QTimer(self)
        self._confirmation.setSingleShot(True)
        self._confirmation.timeout.connect(self._reset)

    def _reset(self):
        self.copied = False
        self.setToolTip(self.title)
        self.update()

    def confirm_copy(self):
        self.copied = True
        self.setToolTip("已复制")
        self._confirmation.start(1600)
        self.update()

    def set_revealed(self, revealed):
        # Keep the hit area and tab order stable; entering the message or
        # focusing this action reveals it before it can be activated.
        if self.revealed != revealed:
            self.revealed = revealed
            self.update()

    def paintEvent(self, event):
        if not self.revealed:
            return
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self.underMouse() and self.isEnabled():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover"))
                painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 5, 5)
            painter.translate(14, 14)
            scale = .6 if self.action == "pin" else .65
            painter.scale(scale, scale)
            painter.translate(-14, -14)
            painter.setPen(QPen(theme.token_color(self.ink if self.isEnabled() else "faint"), 1.15))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            if self.copied:
                painter.drawLine(QPointF(7, 14), QPointF(12, 19))
                painter.drawLine(QPointF(12, 19), QPointF(22, 9))
            elif self.action == "copy":
                painter.drawRoundedRect(QRectF(10, 10, 12, 12), 2, 2)
                painter.drawLine(QPointF(16, 6), QPointF(7, 6))
                painter.drawLine(QPointF(7, 6), QPointF(6, 7))
                painter.drawLine(QPointF(6, 7), QPointF(6, 16))
            elif self.action == "pin":
                if self.isChecked():
                    painter.setBrush(theme.color(typography.INK))
                path = QPainterPath()
                path.moveTo(10, 5); path.lineTo(19, 5); path.lineTo(17, 8)
                path.lineTo(17, 13); path.lineTo(20, 16); path.lineTo(9, 16)
                path.lineTo(12, 13); path.lineTo(12, 8); path.closeSubpath()
                painter.drawPath(path)
                painter.drawLine(QPointF(14, 16), QPointF(14, 23))
            else:
                path = QPainterPath()
                path.moveTo(7, 18); path.lineTo(8, 14)
                path.lineTo(18, 4); path.lineTo(22, 8)
                path.lineTo(12, 18); path.closeSubpath()
                painter.drawPath(path)
                painter.drawLine(QPointF(16, 6), QPointF(20, 10))
                painter.drawLine(QPointF(6, 23), QPointF(22, 23))


class ImageThumbnail(QPushButton):
    """Clickable image with rounded pixels and no surrounding surface."""

    def __init__(self, pixmap):
        super().__init__()
        self._pixmap = pixmap
        self.setFixedSize(64, 52)

    def paintEvent(self, event):
        if self._pixmap.isNull():
            return
        size = self._pixmap.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio)
        target = QRectF((self.width()-size.width())/2, (self.height()-size.height())/2,
                        size.width(), size.height())
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            path = QPainterPath()
            path.addRoundedRect(target, 8, 8)
            painter.setClipPath(path)
            painter.drawPixmap(target, self._pixmap, QRectF(self._pixmap.rect()))


class UserBubble(QWidget):
    """Content-sized user bubble: pale blue by day and charcoal by night."""

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color('user_bg'))
            radius = min(22, self.height() / 2)
            painter.drawRoundedRect(QRectF(self.rect()), radius, radius)


class MessageSurface(QWidget):
    """Readable message card that still lets the chosen backdrop show around it."""

    # 固定浅色面：置 True 后无论深浅色档都按浅色卡绘制（变更卡专用）。
    stays_light = False

    def __init__(self, role):
        super().__init__()
        self.role = role

    def surface_colors(self):
        """(渐变起色, 渐变终色, 描边色)；分量形式交给 `theme.color` 做主题映射。"""
        if self.role == "user":
            return (235, 246, 255, 246), (218, 235, 253, 239), (138, 181, 227, 205)
        return (255, 255, 255, 249), (246, 251, 255, 245), (176, 202, 227, 210)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            area = QRectF(self.rect()).adjusted(1, 1, -1, -1)
            if self.stays_light:
                fill, border = QColor("#ffffff"), QColor("#d9dde0")
            else:
                fill, border = theme.token_color("sheet"), theme.token_color("border")
            painter.setBrush(fill)
            painter.setPen(theme.outline_pen(border))
            painter.drawRoundedRect(area, 10, 10)


class TurnSummaryCard(MessageSurface):
    """Post-turn change summary: 已编辑 N 个文件 +A -D, with 撤销 / 查看变更."""

    undoRequested = Signal()
    diffRequested = Signal(object)
    stays_light = False

    def __init__(self, files, parent=None):
        super().__init__("assistant")
        self.files = list(files)
        added = sum(item[1] for item in self.files)
        removed = sum(item[2] for item in self.files)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 9, 12, 9)
        layout.setSpacing(10)
        self.heading = QLabel(f"已编辑 {len(self.files)} 个文件")
        theme.style_widget(self.heading, "background:transparent; border:none; color:@ink; font-size:15px;")
        layout.addWidget(self.heading)
        self.stats = DiffStatsLabel()
        self.stats.setTextFormat(Qt.TextFormat.PlainText)
        parts = []
        if added:
            parts.append(f"+{added}")
        if removed:
            parts.append(f"−{removed}")
        self.stats.setText(" ".join(parts))
        theme.style_widget(self.stats, "background:transparent; border:none; color:@muted; font-size:14px;")
        self.stats.setToolTip(self._tooltip())
        layout.addWidget(self.stats)
        layout.addStretch()
        self.undo_button = summary_button("撤销", self.undoRequested.emit)
        self.diff_button = summary_button("查看变更", lambda: self.diffRequested.emit(self.files))
        layout.addWidget(self.undo_button)
        layout.addWidget(self.diff_button)

    def _tooltip(self):
        lines = [f"{Path(item[0]).name}  +{item[1]} -{item[2]}" for item in self.files]
        return "\n".join(lines)

    def totals(self):
        return (sum(item[1] for item in self.files), sum(item[2] for item in self.files))


def summary_button(text, callback):
    button = QPushButton(text)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setFixedHeight(26)
    theme.style_widget(
        button,
        "QPushButton { border: 1px solid rgba(150,175,200,150); border-radius: 8px; padding: 0 12px;"
        " font-size:14px; color: #2b3444; background: rgba(255,255,255,190); }"
        "QPushButton:hover { background: #ffffff; }"
    )
    button.clicked.connect(callback)
    return button


class ChatMessage(QWidget):
    changed = Signal()
    editRequested = Signal(object)
    undoRequested = Signal()
    diffRequested = Signal(object)
    retryRequested = Signal(object)

    # 流式动效开关（设置里的「流式显示动效」）：默认开，窗口 `_restore_preferences`
    # 之后由 `apply_appearance` 覆盖。放在类属性上，构造完还没落外观的行也安全。
    stream_animation = True

    def __init__(self, role, heading, parent=None, *, created_at=None, history_index=None, historical=False, literal=False):
        super().__init__(parent)
        self.role = role
        self._historical = historical
        self._generating = False
        # Command output and notices must keep literal columns, so they skip
        # Markdown rendering even though they share this row type.
        self.literal = literal
        self.history_index = history_index
        # Streaming Markdown run: raw text plus the document range it occupies.
        self._md_text = ""
        self._sealed_md_sources = []
        self._md_start = None
        self._md_end = None
        self._markdown_stream = None
        self._md_pending = False
        self._full_body_text = None
        self.body_expand_button = None
        self.clock = message_clock(created_at, heading, historical=historical)
        self.activity = None
        self.summary_card = None
        self.artifacts = None
        self.artifact_root = Path.cwd()
        self._show_elapsed = True
        self._available_width = 0
        # 恢复历史时置位：`ChatTranscript.restore_batch` 结束时会对整页做一次
        # 完整宽度计算，中途每次 `changed` 都重算一遍纯属浪费（实测恢复一页
        # 48 条会白算 500 多次 `set_width`）。
        self.defer_width = False
        self.font_size = BODY_SIZE
        self.font_family = typography.FONT_FAMILY
        self.image_strip = None
        self.image_thumbnails = []
        self._image_columns = 0
        row = QHBoxLayout(self)
        self.row_layout = row
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        self.column = QWidget()
        self.column_layout = QVBoxLayout(self.column)
        margins = (0, 0, 0, 0) if role == "user" else (8, 10, 8, 8)
        self.column_layout.setContentsMargins(*margins)
        self.column_layout.setSpacing(6)
        self.heading = QLabel("你" if role == "user" else "CodePulse", self.column)
        self.heading.setTextFormat(Qt.TextFormat.PlainText)
        self.heading.setFont(ui.ui_font(12, 500))
        theme.style_widget(self.heading, "color:@muted; font-size:12px; padding:2px 0;")
        self.heading.setAlignment(Qt.AlignmentFlag.AlignLeft)
        self.column_layout.addWidget(self.heading)
        self.heading.hide()
        self.body = ChatTextBrowser()
        self.body.suppress_context_menu = role == "user"
        self.body.setFrameShape(QFrame.Shape.NoFrame)
        self.body.setOpenExternalLinks(False)
        self.body.setOpenLinks(False)
        self.body.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.body.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.body.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.body.setMinimumWidth(0)
        self.body.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.body.viewport().setAutoFillBackground(False)
        self.body.document().setDocumentMargin(0)
        self.body.document().setIndentWidth(max(24, round(self.font_size * 1.8)))
        self.body.setFont(chat_font())
        self.body.setProperty("codepulseAbsoluteTypography", True)
        self.body.setStyleSheet(self._body_stylesheet())
        cursor = self.body.textCursor()
        block = QTextBlockFormat()
        block.setAlignment(Qt.AlignmentFlag.AlignLeft)
        block.setLineHeight(typography.chat_line_height(self.font_size), QTextBlockFormat.LineHeightTypes.MinimumHeight.value)
        cursor.setBlockFormat(block)
        self.body.setTextCursor(cursor)
        self.body.document().documentLayout().documentSizeChanged.connect(self._fit_body)
        self._code_buttons = []
        self._hovered_code = -1
        self._pending_code = QLabel('输入中', self.body.viewport())
        self._pending_code.setStyleSheet(f'background:transparent; color:{typography.MUTED}; font-size:13px;')
        self._pending_code.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._pending_code.hide()
        self.body.viewport().setMouseTracking(True)
        self.body.viewport().installEventFilter(self)
        # 一段 Markdown 的样式是逐片段 merge 出来的，而每次 merge 都会让
        # `documentSizeChanged`/`resized` 触发一次：`_fit_body` 强制整份文档重排、
        # `_refresh_code_overlays` 重新丈量每个代码块。长代码块于是把一次 append
        # 放大成几百次整文档遍历（实测图书馆那条约 355 次、占 6.0s 建页里的 4.4s，
        # 用户看到的就是"无响应"）。围栏内两个处理器只记脏标记，围栏关闭时各跑一次。
        self._defer_depth = 0
        self._body_fit_dirty = False
        self._overlays_dirty = False
        self.body.document().documentLayout().documentSizeChanged.connect(self._refresh_code_overlays)
        self.body.resized.connect(self._refresh_code_overlays)
        self.user_bubble = UserBubble() if role == "user" else None
        if self.user_bubble is not None:
            bubble_layout = QVBoxLayout(self.user_bubble)
            bubble_layout.setContentsMargins(16, 8, 16, 8)
            bubble_layout.addWidget(self.body)
            # 气泡按内容收缩；列宽可能由日期页脚撑开，气泡仍贴右边缘。
            self.column_layout.addWidget(self.user_bubble, 0, Qt.AlignmentFlag.AlignRight)
        else:
            self.column_layout.addWidget(self.body)
        self.body.hide()
        # A stable footer follows the message content in both themes.
        self.footer_slot = QWidget()
        typography.set_ui_height(self.footer_slot, 28)
        slot = QVBoxLayout(self.footer_slot)
        slot.setContentsMargins(0, 0, 0, 0)
        self.footer = QWidget()
        footer = QHBoxLayout(self.footer)
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(4)
        self.time_label = QLabel(self.clock)
        self.time_label.setTextFormat(Qt.TextFormat.PlainText)
        self.time_label.setFont(ui.ui_font(12))
        policy = self.time_label.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.time_label.setSizePolicy(policy)
        theme.style_widget(self.time_label,
            "QLabel { color:@muted; font-size:12px; background:transparent; border:none; }")
        self.time_label.setToolTip("时间未记录" if self.clock == "--:--" else "消息时间")
        if role == "user":
            footer.addStretch()
        footer.setSpacing(0 if role == "user" else 8)
        if role == "user":
            footer.addWidget(self.time_label)
            footer.addSpacing(2)
        self.edit_button = MessageAction("edit") if role == "user" else None
        if self.edit_button is not None:
            # 编辑入口常驻页脚，夹在时间与复制之间：用户消息的右键菜单已经关掉，
            # 这是唯一的编辑入口（2026-10-21 用户要求）。
            self.edit_button.clicked.connect(lambda: self.editRequested.emit(self))
            self.edit_button.setParent(self.footer)
            footer.addWidget(self.edit_button)
        self.copy_button = MessageAction("copy")
        self.copy_button.clicked.connect(self._copy)
        footer.addWidget(self.copy_button)
        if role != "user":
            footer.addWidget(self.time_label)
            footer.addStretch()
        slot.addWidget(self.footer)
        self.footer.show()
        self.column_layout.addWidget(self.footer_slot)
        row.addWidget(self.column)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self._apply_layout()
        self.stream = StreamRenderer(self)

    def _apply_layout(self):
        margins = (0, 0, 0, 0)
        self.column_layout.setContentsMargins(*margins)
        self.column_layout.setSpacing(6)
        self._refresh_footer()
        self.row_layout.setAlignment(Qt.AlignmentFlag.AlignTop | (Qt.AlignmentFlag.AlignRight if self.role == "user" else Qt.AlignmentFlag.AlignLeft))
        if self.user_bubble:
            self.user_bubble.layout().setContentsMargins(16, 8, 16, 8)
            self.user_bubble.update()
        if self.activity:
            self.activity.apply_layout()

    def set_images(self, images):
        if not images:
            return
        from .desktop_attachments import image_pixmap, preview_image
        self.image_strip = QWidget()
        layout = QGridLayout(self.image_strip)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop | (
            Qt.AlignmentFlag.AlignRight if self.role == "user" else Qt.AlignmentFlag.AlignLeft))
        for image in images:
            thumbnail = ImageThumbnail(image_pixmap(image))
            thumbnail.setToolTip(image.name + " · 点击预览")
            thumbnail.setCursor(Qt.CursorShape.PointingHandCursor)
            theme.style_widget(thumbnail, "border:none; padding:0; background:transparent;")
            thumbnail.clicked.connect(lambda _checked=False, image=image: preview_image(image, self))
            self.image_thumbnails.append(thumbnail)
            layout.addWidget(thumbnail, 0, len(self.image_thumbnails)-1)
        self.column_layout.insertWidget(0, self.image_strip)
        if self.user_bubble is not None:
            self.user_bubble.setVisible(not self.body.document().isEmpty())
        if self._available_width:
            self.set_width(self._available_width)
        self.changed.emit()

    def _body_font(self):
        return chat_font(self.font_size, family=self.font_family)

    def _ink(self) -> str:
        """正文墨色：浅色档近黑、深色档近白——始终与主题底色相反。

        只有这一个来源。气泡底框去掉以后，用户消息和助手消息的正文必须是同一个
        取色口径，否则切主题时两条消息会一深一浅。
        """
        return theme.color(typography.INK).name()

    def _body_stylesheet(self) -> str:
        return (
            f"font-family:{typography.font_css(self.font_family)};"
            " font-weight:400;"
            f" font-size:{self.font_size}px; color:{self._ink()};"
            " background:transparent; border:none;"
        )

    def _recolor_text(self):
        """Move every rendered text colour to the current theme.

        Markdown fragments carry explicit foregrounds (plain ink, syntax
        tokens, muted meta, error lines). They do **not** follow the body
        stylesheet after a theme switch, so an assistant reply rendered in
        dark mode used to stay nearly white on the light canvas. Re-map both
        palettes' known text colours to the current one, preserving emphasis
        and syntax colours.
        """
        mapping = {}
        for literal, dark_value in theme._TEXT_DARK.items():
            target = dark_value if theme.is_dark() else literal
            mapping[literal.lower()] = target
            mapping[dark_value.lower()] = target
        mapping[typography.LIGHT_INK] = typography.INK
        mapping[typography.DARK_INK] = typography.INK
        mapping[typography.LIGHT_MUTED] = typography.MUTED
        mapping[typography.DARK_MUTED] = typography.MUTED
        mapping[typography.LIGHT_ERROR] = typography.ERROR
        mapping[typography.DARK_ERROR] = typography.ERROR
        for name in ("inline_code", "inline_code_accent", "code_ink", "code_comment", "code_key", "code_string", "code_number", "code_keyword", "code_method", "code_type"):
            for mode in (theme.LIGHT, theme.DARK):
                mapping[theme.DESIGN_TOKENS[mode][name]] = theme.token(name)
        mapping["#e1e8f3"] = theme.token("code_ink")
        if self.role == "user":
            # 用户消息使用主题正文墨色。整份映射
            # 压到当前主题墨色上：旧版本按 user_ink 渲染的 #ffffff / #111827
            # 也一并收进来，历史会话切主题后不会留一片白字或黑字。
            ink = self._ink()
            mapping = {key: ink for key in mapping}
            mapping.update({"#ffffff": ink, "#111827": ink})

        browsers = [self.body]
        if self.activity is not None:
            browsers += [run["browser"] for run in self.activity._runs]
        for browser in browsers:
            document = browser.document()
            replacements = []
            markers = []
            marker_ink = QColor(self._ink())
            block = document.begin()
            while block.isValid():
                # Native list numbers/bullets use the block's character format,
                # not the text fragments recolored below. Keep its font/gutter.
                if block.textList() is not None and block.charFormat().foreground().color() != marker_ink:
                    markers.append(block.position())
                iterator = block.begin()
                while not iterator.atEnd():
                    fragment = iterator.fragment()
                    if fragment.isValid():
                        current = fragment.charFormat().foreground().color().name().lower()
                        target = mapping.get(current)
                        if target and target.lower() != current:
                            replacements.append((fragment.position(), fragment.length(), target))
                    iterator += 1
                block = block.next()
            if not replacements and not markers:
                continue
            cursor = browser.textCursor()
            position, anchor = cursor.position(), cursor.anchor()
            merge = QTextCursor(document)
            merge.beginEditBlock()
            try:
                marker_style = QTextCharFormat()
                marker_style.setForeground(marker_ink)
                for start in markers:
                    merge.setPosition(start)
                    merge.mergeBlockCharFormat(marker_style)
                for start, length, target in replacements:
                    merge.setPosition(start)
                    merge.setPosition(start + length, QTextCursor.MoveMode.KeepAnchor)
                    style = QTextCharFormat()
                    style.setForeground(QColor(target))
                    merge.mergeCharFormat(style)
            finally:
                merge.endEditBlock()
            cursor.setPosition(anchor)
            cursor.setPosition(position, QTextCursor.MoveMode.KeepAnchor)
            browser.setTextCursor(cursor)

    def apply_appearance(self, preferences, fields=None):
        """把一份外观落到这条消息上。

        `fields` = 本次**真正改动**的外观字段（`None` / 含 `theme` = 全部重来）。
        以前无条件走完整路径：布局 + 字号重排——于是"拖玻璃不透明度"这种跟消息
        毫不相干的调节，也会把每条消息的富文本重排一遍，这才是滑动卡顿的根。
        现在分档：只有字体类字段才碰文本，其余直接返回。
        """
        previous_signature = getattr(self, '_appearance_signature', None)
        signature = (theme.current(), preferences.chat_font_size,
                     preferences.chat_font_family, preferences.show_elapsed,
                     getattr(preferences, 'stream_animation', True))
        if getattr(self, '_appearance_signature', None) == signature:
            return
        self._appearance_signature = signature
        # 「流式显示动效」不属于外观排版，但它必须在下面那些 early-return 之前
        # 落到消息上：StreamRenderer 每帧都读它决定要不要逐字揭示。
        self.stream_animation = getattr(preferences, 'stream_animation', True)
        full = fields is None or "theme" in fields or previous_signature is None or previous_signature[0] != signature[0]
        fonts = fields is None or bool(fields & {"chat_font_size", "chat_font_family"})
        if full:
            # Each row owns the generic color rules that used to live on the
            # window, so only visible rows need stylesheet polishing.
            from .glass.surface import STYLE
            theme.style_widget(self, STYLE)
            # 布局只跟主题（深浅档的边距）有关，非主题改动不必重算。
            self._apply_layout()
            # 已有富文本片段带显式前景色；必须逐段换色，样式表本身不会
            # 改写它们。否则深色档渲染的回复切回浅色后仍是浅墨。
            # 用户消息走同一条路径，目标色是当前主题墨色（见 `_recolor_text`）。
            self.body.setStyleSheet(self._body_stylesheet())
            self._recolor_text()
        self._show_elapsed = preferences.show_elapsed
        if self.activity is not None:
            self.activity.set_show_elapsed(self._show_elapsed)
        if not fonts:
            return
        if self.font_size == preferences.chat_font_size and self.font_family == preferences.chat_font_family:
            return
        self.font_size = preferences.chat_font_size
        self.font_family = preferences.chat_font_family
        with self._defer_document_work():
            self.body.setFont(self._body_font())
            self.body.setStyleSheet(self._body_stylesheet())
            cursor = QTextCursor(self.body.document())
            cursor.select(QTextCursor.SelectionType.Document)
            style = QTextCharFormat()
            style.setProperty(QTextFormat.Property.FontPixelSize, self.font_size)
            cursor.mergeCharFormat(style)
            # Keep code spans monospace and existing bold/italic/error colours.
            self._normalize_text_fonts(0, self.body.document().characterCount()-1)
            self.body.document().setIndentWidth(max(24, round(self.font_size * 1.8)))
            if self._md_start is not None:
                self._format_markdown_blocks(self.body.document(), 0, self.body.document().characterCount()-1)
                self._style_markdown(0, self.body.document().characterCount()-1)
            else:
                cursor.select(QTextCursor.SelectionType.Document)
                line = QTextBlockFormat()
                line.setLineHeight(typography.chat_line_height(self.font_size), QTextBlockFormat.LineHeightTypes.MinimumHeight.value)
                cursor.mergeBlockFormat(line)
            if self.activity is not None:
                for record in self.activity.records.values():
                    record.toggle.refresh_typography()
                for thought in self.activity._thought_rows.values():
                    thought.apply_layout()
                for run in self.activity._runs:
                    browser = run["browser"]
                    browser.setFont(self._body_font())
                    self.activity._style_run(browser)
                    document = browser.document()
                    self._normalize_text_fonts(0, document.characterCount()-1, document=document)
                    self._format_markdown_blocks(document, 0, document.characterCount()-1)
                    regular_process_text(document)
                    self.activity._fit_run(run)
        if self._available_width:
            self.set_width(self._available_width)
        self._fit_body()

    def copy_text(self):
        if self._full_body_text is not None:
            return (plain_response_labels(self._full_body_text)
                    if self.role == 'assistant' else self._full_body_text)
        parts = [self.activity.sealed_text() if self.activity else "", self.body.toPlainText()]
        return "\n\n".join(part for part in parts if part)

    def set_body_preview(self, full_text):
        """Keep a long historical answer available without laying it out on open."""
        self._full_body_text = full_text
        if self.body_expand_button is None:
            button = QPushButton("查看全文", self.column)
            button.setObjectName("expandHistoricalMessage")
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            theme.style_widget(button, "QPushButton { border:0; color:#397bb6; text-align:left; padding:4px 0; background:transparent; }")
            button.clicked.connect(self.expand_body)
            body_widget = self.user_bubble if self.user_bubble is not None else self.body
            self.column_layout.insertWidget(self.column_layout.indexOf(body_widget)+1, button)
            self.body_expand_button = button
        self._refresh_footer()
        self.changed.emit()

    def expand_body(self):
        if self._full_body_text is None:
            return
        if self.activity is not None:
            self.activity.ensure_history_details()
        full_text = self._full_body_text
        self.reset_body()
        self.append(full_text)
        self.stream.finish()
        self._full_body_text = full_text
        if self.body_expand_button is not None:
            self.body_expand_button.hide()
        self.changed.emit()

    def _copy(self):
        text = self.copy_text()
        if text:
            QApplication.clipboard().setText(text)
            self.copy_button.confirm_copy()

    def _refresh_footer(self, *_):
        generating = self.role == "assistant" and (
            self._generating or (self.activity is not None and self.activity.running))
        self.time_label.setText(self.clock)
        self.time_label.setToolTip("时间未记录" if self.clock == "--:--" else "消息时间")
        # 时间和复制入口都是消息的一部分，不再要求悬停或键盘聚焦。
        self.time_label.setVisible(True)
        self.copy_button.set_revealed(True)
        if self.edit_button is not None:
            self.edit_button.set_revealed(True)
        # Keep footer_slot's height, but reveal its contents only at turn end.
        # A theme change, timestamp sync or a retry must not reveal them early.
        self.footer.setVisible(not generating)
        if self.activity is not None:
            self.activity.phase_label.setVisible(generating and self.activity._response_kind != 'text'
                                                 and bool(self.activity.phase_label.text()))
        deferred = self.activity._deferred_stream if self.activity is not None else None
        # Updating a footer must not construct the hidden process just to ask
        # whether its Copy action should be enabled.
        copyable = (any(block.kind == 'text' and block.buf for block in deferred.state.blocks)
                    if deferred is not None else bool(self.copy_text()))
        self.copy_button.setEnabled(not generating and copyable)

    def set_generating(self, generating):
        if self._generating != generating:
            self._generating = generating
            if not generating and hasattr(self, 'stream'):
                self.stream.finish()
            self._refresh_footer()

    def set_timestamp(self, created_at):
        self.clock = message_clock(created_at, historical=True)
        self._refresh_footer()
        if self._available_width:
            self.set_width(self._available_width)

    def render_presentation(self, state):
        if state.phase == 'error':
            self.show_failure(state.error or {'code': 'request_error', 'message': '请求失败'})
        if state.plan:
            if not hasattr(self, 'plan_card'):
                self.plan_card = PlanCard(self.column)
                self.column_layout.insertWidget(0, self.plan_card)
            self.plan_card.set_steps(state.plan)
        elif hasattr(self, 'plan_card'):
            self.plan_card.set_steps(())
        if self.activity is not None:
            bar = self.activity.phase_label
            # Existing provider phase descriptions remain available, while
            # the canonical pipeline drives the same native phase component.
            if state.phase == 'streaming' and self.activity._response_kind not in {'text', 'reasoning', 'tool'}:
                bar.set_phase(state.agent_phase)
            if state.phase == 'streaming' and state.error:
                bar.show_status('连接错误 · 等待重试：'+state.error['message'])
            elif not self.activity.running:
                bar.set_phase('idle')
        self.context_usage = state.usage
        if state.title:
            self.setAccessibleName(state.title)

    def show_failure(self, error):
        if not hasattr(self, 'failure_card'):
            self.failure_card = TurnFailureCard(self.column)
            self.column_layout.insertWidget(self.column_layout.indexOf(self.footer_slot), self.failure_card)
            self.failure_card.changed.connect(self._refresh_content_width)
            self.failure_card.retryRequested.connect(lambda: self.retryRequested.emit(self))
        self.failure_card.set_error(error)
        transcript = getattr(self, 'artifact_transcript', None)
        if transcript is not None:
            self.failure_card.retry_button.setEnabled(not transcript.busy and transcript.messages[-1] is self)

    def set_width(self, available):
        self._available_width = available
        self.row_layout.setContentsMargins(0, 0, 0, 0)
        # The row spans the composer; the content column only takes what it
        # needs. Keep long user bubbles narrower while retaining right alignment.
        available = max(1, available)
        user_limit = max(1, int(available * .60))
        # The date and both actions must fit even when the prompt is short or
        # the reading lane is narrow. A wider footer must not expand the bubble.
        limit = (min(available, max(user_limit, self.footer.minimumSizeHint().width()))
                 if self.role == "user" else available)
        column_margins = self.column_layout.contentsMargins()
        padding = column_margins.left()+column_margins.right()
        if self.user_bubble is not None:
            bubble_margins = self.user_bubble.layout().contentsMargins()
            padding += bubble_margins.left()+bubble_margins.right()
        # Keep the text's full advance width so punctuation never wraps merely
        # because its ink is narrower. Balance its visible margins below.
        # Assistant columns already occupy the full reading lane. Measuring
        # their documents clones and lays out tool output for no width change.
        width = (limit if self._generating or self.role == 'assistant' else
                 max(40, natural_text_width(self.body)+padding+(0 if self.role == "user" else 4)))
        if self.activity is not None and self.role != 'assistant':
            width = max(width, self._activity_width()+column_margins.left()+column_margins.right())
            if self.activity.has_reasoning():
                width = limit
        if self.summary_card is not None:
            width = max(width, self.summary_card.sizeHint().width())
        if hasattr(self, 'plan_card') and not self.plan_card.isHidden():
            width = limit
        for button in self._code_buttons:
            if not button.isHidden():
                width = max(width, button.sizeHint().width()+60+padding)
        # 页脚常驻日期后可能比短消息本身更宽。页脚只决定列的可用宽度，
        # 不能把用户气泡一起撑大，否则短句两侧会留下不对称的空白。
        content_width = width
        if self.image_strip is not None:
            count = len(self.image_thumbnails)
            width = max(width, count*64+max(0, count-1)*6
                        + column_margins.left()+column_margins.right())
        width = max(width, self.footer.sizeHint().width())
        width = min(limit, width) if self.role == "user" else limit
        bubble_width = min(content_width, width, user_limit) if self.user_bubble is not None else width
        self.column.setFixedWidth(width)
        if self.user_bubble is not None:
            self.user_bubble.setFixedWidth(max(1, bubble_width))
        if self.image_strip is not None:
            self._reflow_images(max(1, width-column_margins.left()-column_margins.right()))
        self.body.setLineWrapMode(QTextBrowser.LineWrapMode.FixedPixelWidth)
        wrap_width = max(1, bubble_width-padding)
        if self.body.lineWrapColumnOrWidth() != wrap_width:
            self.body.setLineWrapColumnOrWidth(wrap_width)
        self._fit_body()


    def _reflow_images(self, width):
        columns = max(1, min(len(self.image_thumbnails), (width+6)//70))
        if columns == self._image_columns:
            return
        layout = self.image_strip.layout()
        for thumbnail in self.image_thumbnails:
            layout.removeWidget(thumbnail)
        for index, thumbnail in enumerate(self.image_thumbnails):
            layout.addWidget(thumbnail, index//columns, index%columns)
        self._image_columns = columns
        layout.invalidate()

    def _activity_width(self):
        activity = self.activity
        width = activity.header.sizeHint().width() if not activity.header.isHidden() else 0
        for widget in (activity.elapsed_label, activity.summary_toggle, activity.phase_label):
            if not widget.isHidden():
                width = max(width, widget.sizeHint().width())
        if not activity.process_content.isHidden():
            if not activity.phase_label.isHidden():
                width = max(width, activity.phase_label.sizeHint().width())
            for thought in activity._thought_rows.values():
                if thought.isHidden():
                    continue
                width = max(width, thought.toggle.fontMetrics().horizontalAdvance(thought.toggle.text())+30)
                browser = thought.browser
                if browser is not None and not browser.isHidden():
                    width = max(width, natural_text_width(browser)+4)
            # 直接看惰性控件本身：没建出来就是没内容，别为了量宽度把它们造出来。
            for browser in [run["browser"] for run in activity._runs]:
                if browser is not None and not browser.isHidden():
                    width = max(width, natural_text_width(browser)+4)
            for record in activity.records.values():
                width = max(width, record.toggle.sizeHint().width()+record.stats.sizeHint().width()+6)
                if not record.details.isHidden():
                    width = max(width, natural_text_width(record.content)+24)
        return width

    def _refresh_content_width(self, *_):
        if self._available_width and not self.defer_width:
            self.set_width(self._available_width)
        self.changed.emit()

    def _fit_body(self, *_):
        if self._defer_depth:
            self._body_fit_dirty = True
            return
        if self.user_bubble is not None and self.image_strip is not None:
            self.user_bubble.setVisible(not self.body.document().isEmpty())
        height = max(20, math.ceil(self.body.document().size().height())+4)
        if height != self.body.height():
            self.body.setFixedHeight(height)
            self.changed.emit()

    @contextmanager
    def _stream_frame(self):
        """Commit document, nested layouts and scroll as one visible frame."""
        transcript = self.parentWidget()
        while transcript is not None and not isinstance(transcript, ChatTranscript):
            transcript = transcript.parentWidget()
        if transcript is None or transcript._restore_depth:
            yield
            return
        following = transcript.follow_bottom
        anchor = None if following else transcript._reading_anchor()
        sealed_runs = len(self.activity._runs) if self.activity is not None else 0
        transcript._scroll_timer.stop()
        transcript._restore_depth += 1
        try:
            yield
        finally:
            try:
                if self.activity is not None:
                    self.activity.tools.activate()
                    self.activity.process_content.layout().activate()
                    self.activity.layout().activate()
                self.column_layout.activate()
                self.row_layout.activate()
                transcript._relayout_rows()
                if following:
                    bar = transcript.verticalScrollBar()
                    bar.setValue(bar.maximum())
                else:
                    # A preamble moves to a sealed process browser at a tool
                    # boundary. Follow its cloned text, not the cleared body.
                    if (anchor is not None and anchor[0] is self.body and self.activity is not None
                            and len(self.activity._runs) > sealed_runs):
                        browser = self.activity._runs[sealed_runs]['browser']
                        anchor = browser, anchor[1], anchor[2]
                        transcript._reading_position = weakref.ref(browser), anchor[1], anchor[2]
                    transcript._restore_reading_anchor(anchor)
                transcript.follow_bottom = following
            finally:
                transcript._restore_depth -= 1
                transcript._update_edge_fade()

    @contextmanager
    def _defer_document_work(self):
        """Consolidate the handler storm one styling pass produces (see __init__)."""
        self._defer_depth += 1
        try:
            yield
        finally:
            self._defer_depth -= 1
            if self._defer_depth == 0:
                if self._body_fit_dirty:
                    self._body_fit_dirty = False
                    self._fit_body()
                if self._overlays_dirty:
                    self._overlays_dirty = False
                    self._refresh_code_overlays()

    def append(self, text, tag="assistant"):
        if not text:
            return
        if not self.literal and tag == 'assistant' and self.role == 'assistant':
            if self.activity is not None:
                self.activity._text_complete = False
            self.stream.text(text)
            return
        if not self.literal and self.role == 'assistant':
            self.stream.notice(text, tag)
            return
        if self.role == 'assistant' and hasattr(self, 'stream'):
            self.stream.feed(self.stream.adapter.close('text'), immediate=True)
        self._append_plain(text, tag)
        self.body.show()
        if self._available_width:
            self.set_width(self._available_width)
        self._fit_body()
        self._refresh_footer()
        self.changed.emit()

    def _render_text(self, text, *, done=False, live=False):
        if self.activity is not None and text:
            self.activity.response_started()
        with self._defer_document_work():
            self._append_markdown(text, done=done, live=live)
        self.body.show()

    def reset_body(self, *, keep_stream=False):
        """Drop the rendered text and the Markdown run it belonged to."""
        self.body.clear()
        self._full_body_text = None
        self._md_text = ""
        self._sealed_md_sources.clear()
        self._md_start = None
        self._md_end = None
        self._markdown_stream = None
        self._md_pending = False
        self._pending_code.hide()
        if not keep_stream and hasattr(self, 'stream'):
            self.stream.reset()
        for button in self._code_buttons:
            button.hide()
        self.body._inline_codes = ()
        self.body._code_cards = ()

    def _cursor_at_end(self, *, right=False):
        cursor = self.body.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        block = QTextBlockFormat()
        block.setAlignment(Qt.AlignmentFlag.AlignRight if right else Qt.AlignmentFlag.AlignLeft)
        block.setLineHeight(typography.chat_line_height(self.font_size), QTextBlockFormat.LineHeightTypes.MinimumHeight.value)
        cursor.setBlockFormat(block)
        return cursor

    def _append_plain(self, text, tag):
        # Appending nothing must not end the Markdown run. A `command` / `error`
        # block is flushed again when its `done` flag flips, and that second
        # flush carries an empty delta; tearing the run down there orphaned the
        # reply's pending tail, leaving the model's `**bold**`, `##` and `- `
        # markers on screen as literal characters.
        if not text:
            return
        # Notices and command output keep literal columns, so they end any
        # Markdown run that was streaming above them.
        if self._md_text:
            self._sealed_md_sources.append(self._md_text)
        self._md_text = ""
        self._md_start = None
        self._md_end = None
        self._markdown_stream = None
        cursor = self._cursor_at_end()
        style = QTextCharFormat()
        if tag == "command":
            style.setFont(chat_font(UI_SIZE, mono=True))
            style.setForeground(theme.color(typography.INK))
        elif tag == "meta":
            style.setFont(chat_font(UI_SIZE))
            style.setForeground(theme.color(typography.MUTED))
        else:
            style.setFont(self._body_font())
            style.setForeground(theme.color(typography.INK))
        cursor.insertText(text, style)
        self.body.setTextCursor(cursor)

    def _plain_stream_format(self, *, code=False):
        style = QTextCharFormat()
        style.setFont(chat_font(self.font_size, mono=code, family=self.font_family))
        # 用户消息里代码片段也跟随主题墨色：底框已经去掉，code_ink 是给
        # 代码卡片（自带深/浅底）用的，压在画布上反而与正文对不齐。
        if code and self.role != "user":
            style.setForeground(theme.token_color("code_ink"))
        else:
            style.setForeground(theme.color(typography.INK))
        style.setFontFixedPitch(code)
        return style

    def _append_markdown(self, text, *, done=False, live=False):
        """Append to the unfinished tail; never reparse frozen document ranges."""
        if self._markdown_stream is None:
            self._markdown_stream = MarkdownStream(self)
            self._markdown_stream.end = self.body.document().characterCount()-1
        self._md_text += text
        cursor = QTextCursor(self.body.document())
        # Replacing the live tail involves removal, insertion and block
        # formatting. Publish them together so Qt never lays out the temporary
        # empty paragraph and leaves the final text with no paintable lines.
        cursor.beginEditBlock()
        try:
            source = (plain_response_labels(self._md_text)
                      if self.role == 'assistant' else self._md_text)
            self._markdown_stream.render(source, done=done, live=live)
            reflow_tables(self.body.document(), self.body.lineWrapColumnOrWidth(), self._body_font())
            self._style_markdown(self._md_start, self._md_end)
        finally:
            cursor.endEditBlock()
        cursor.setPosition(self._md_end)
        self.body.setTextCursor(cursor)

    @staticmethod
    def _with_hard_breaks(text):
        """CommonMark folds a soft break into a space; keep the model's own lines.

        Two trailing spaces are CommonMark's hard-break syntax, which renders as
        a real line break instead of a space. Fenced code keeps its literal text.
        """
        lines = text.split("\n")
        out = []
        in_fence = False
        for index, line in enumerate(lines):
            stripped = line.lstrip()
            if stripped.startswith("```") or stripped.startswith("~~~"):
                in_fence = not in_fence
                out.append(line)
                continue
            following = lines[index + 1] if index + 1 < len(lines) else ""
            if not in_fence and line.strip() and following.strip():
                out.append(line.rstrip() + "  ")
            else:
                out.append(line)
        return "\n".join(out)

    def _markdown_fragment(self, text, *, highlight=True, with_formats=False):
        scratch = QTextDocument()
        scratch.setDefaultFont(self._body_font())
        scratch.setIndentWidth(max(24, round(self.font_size * 1.8)))
        scratch.setMarkdown(text, QTextDocument.MarkdownFeature.MarkdownDialectGitHub
                            | QTextDocument.MarkdownFeature.MarkdownNoHTML)
        # Raw HTML is disabled; additionally strip executable link schemes.
        block = scratch.firstBlock()
        unsafe = []
        while block.isValid():
            it = block.begin()
            while not it.atEnd():
                fragment = it.fragment()
                href = fragment.charFormat().anchorHref() if fragment.isValid() else ''
                if re.match(r'\s*(?:javascript|vbscript|data):', href, re.I):
                    unsafe.append((fragment.position(), fragment.length()))
                it += 1
            block = block.next()
        for position, length in unsafe:
            cursor = QTextCursor(scratch)
            cursor.setPosition(position)
            cursor.setPosition(position+length, QTextCursor.MoveMode.KeepAnchor)
            fmt = QTextCharFormat()
            fmt.setAnchor(False)
            fmt.setAnchorHref('')
            cursor.mergeCharFormat(fmt)
        # Everything per-run happens on this throwaway document: ink colour,
        # explicit font families and syntax colours. Merging formats run by run
        # into the *live* document makes Qt re-shape the text on each merge, and
        # every later merge pays for the dirty layout too (measured: the library
        # session spent ~0.9 s of a 1.3 s page build styling one code block —
        # 905 colour merges at 0.6 ms each; the same merges cost ~4 ms here,
        # because this document is never laid out).
        end = max(0, scratch.characterCount()-1)
        cursor = QTextCursor(scratch)
        cursor.setPosition(0)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        ink = QTextCharFormat()
        ink.setForeground(theme.color(typography.INK))
        cursor.mergeCharFormat(ink)
        self._normalize_text_fonts(0, end, document=scratch)
        self._format_markdown_blocks(scratch, 0, end)
        if highlight:
            self._highlight_code_blocks(self._code_block_ranges(document=scratch), document=scratch)
        important_code = {match[1].strip() for match in re.findall(
            r'(?:\*\*|__)(`+)([^\n]+?)\1(?:\*\*|__)', text)}
        self._style_inline_code(scratch, important=important_code)
        source = QTextCursor(scratch)
        source.select(QTextCursor.SelectionType.Document)
        if with_formats:
            first = scratch.firstBlock()
            return source.selection(), first.blockFormat(), first.charFormat()
        return source.selection()

    def _style_markdown(self, start, end):
        """Use the selected text face without losing Markdown emphasis or code."""
        if end <= start:
            return
        # Text colour, families and syntax colours already arrived with the
        # fragment, including semantic paragraph/list/heading spacing. Applying
        # one fixed line height here used to squash the larger headings.
        ranges = self._code_block_ranges()
        framed = self._framed_ranges(ranges)
        # Even short fences imported as <pre> must wrap instead of clipping.
        # 是否已关由首块代表：markdown 导入时整段一起带 <pre>，这里的合并也是
        # 整段一次（或上次 _wrap_code_blocks 整段处理过），不会出现段内不一致。
        for begin, finish in ranges:
            cursor = QTextCursor(self.body.document())
            cursor.setPosition(begin)
            if cursor.block().isValid() and cursor.block().blockFormat().nonBreakableLines():
                cursor.setPosition(finish-1, QTextCursor.MoveMode.KeepAnchor)
                wrapping = QTextBlockFormat()
                wrapping.setNonBreakableLines(False)
                cursor.mergeBlockFormat(wrapping)
        # 缩进/防裁折行只给真围栏块；行内代码独占行不上框也不动布局。
        self._wrap_code_blocks(framed)
        self._refresh_code_overlays()

    def _format_markdown_blocks(self, document, start, end):
        """A shared reading rhythm for paragraphs, headings and native lists.

        Run on the scratch document during streaming, before it is laid out;
        changing font preferences also reapplies these styles to existing text.
        """
        document.setIndentWidth(max(24, round(self.font_size * 1.8)))
        seen_lists = set()
        number_gutters = {}
        code_ranges = self._code_block_ranges(document=document)
        block = document.findBlock(start)
        while block.isValid() and block.position() <= end:
            cursor = QTextCursor(block)
            layout = block.blockFormat()
            # Hidden thematic breaks and their empty separator blocks must not
            # retain body-height lines. Keep blank lines inside fences intact.
            in_code = any(begin <= block.position() < finish for begin, finish in code_ranges)
            separator = (not block.text() and cursor.currentTable() is None
                         and block.textList() is None and not in_code)
            layout.clearProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth)
            if separator:
                layout.setTopMargin(0)
                layout.setBottomMargin(0)
                layout.setLineHeight(1, QTextBlockFormat.LineHeightTypes.FixedHeight.value)
                cursor.setBlockFormat(layout)
                block = block.next()
                continue
            level = layout.headingLevel()
            listing = block.textList()
            if cursor.currentTable() is None:
                layout.setAlignment(Qt.AlignmentFlag.AlignLeft)
            layout.setTopMargin(0)
            layout.setBottomMargin(typography.CHAT_PARAGRAPH_GAP)
            line_height = typography.chat_line_height(self.font_size)
            if in_code:
                line_height = self.font_size+10
            if level:
                size = self.font_size + {1: 8, 2: 5, 3: 3}.get(level, 1)
                gap = round(self.font_size * (.6 if level <= 2 else .4))
                layout.setTopMargin(0 if block.position() == start else gap)
                layout.setBottomMargin(round(self.font_size * .45))
                line_height = typography.chat_line_height(size)
                # Markdown's relative FontSizeAdjustment wins over pixel size.
                # Remove it from each run, preserving links and inline emphasis.
                runs = []
                iterator = block.begin()
                while not iterator.atEnd():
                    fragment = iterator.fragment()
                    if fragment.isValid():
                        runs.append((fragment.position(), fragment.length(), fragment.charFormat(), fragment.text()))
                    iterator += 1
                for position, length, emphasis, fragment_text in runs:
                    emphasis.clearProperty(QTextFormat.Property.FontSizeAdjustment)
                    emphasis.clearProperty(QTextFormat.Property.FontPointSize)
                    emphasis.setProperty(QTextFormat.Property.FontPixelSize, size)
                    emphasis.setFontWeight(400 if _isolated_emphasis(fragment_text, block.text()) else 700)
                    cursor.setPosition(position)
                    cursor.setPosition(position+length, QTextCursor.MoveMode.KeepAnchor)
                    cursor.setCharFormat(emphasis)
            elif listing is not None:
                layout.setTopMargin(1)
                following = block.next()
                layout.setBottomMargin(2 if following.isValid() and following.textList() else round(self.font_size * .45))
                # Qt measures a single space glyph for its marker gap, ignoring
                # word/letter spacing. Stretch the marker-only space advance;
                # disc/circle geometry uses line height and stays circular.
                marker = block.charFormat()
                identity = listing.objectIndex()
                list_style = listing.format().style()
                unordered = list_style in {QTextListFormat.Style.ListDisc, QTextListFormat.Style.ListCircle, QTextListFormat.Style.ListSquare}
                marker_font = self._body_font()
                if unordered:
                    space = QFontMetricsF(marker_font).horizontalAdvance(" ")
                    marker_font.setStretch(round(100 * max(10, self.font_size * .7) / max(1, space)))
                marker.setFont(marker_font)
                marker.setForeground(theme.color(typography.INK))
                cursor.setBlockCharFormat(marker)
                if identity not in seen_lists:
                    seen_lists.add(identity)
                    style = listing.format()
                    if unordered:
                        style.setStyle(QTextListFormat.Style.ListDisc if style.indent() == 1 else QTextListFormat.Style.ListCircle)
                    else:
                        style.setNumberSuffix(style.numberSuffix().rstrip() + "\u2002")
                    listing.setFormat(style)
                    if not unordered:
                        metrics = QFontMetricsF(marker_font)
                        widest = max(metrics.horizontalAdvance(listing.itemText(listing.item(index)))
                                     for index in range(listing.count()))
                        number_gutters[identity] = max(0, widest+metrics.horizontalAdvance(" ")+4
                                                       - document.indentWidth()*style.indent())
                if not unordered:
                    layout.setLeftMargin(number_gutters[identity])
            layout.setLineHeight(line_height, QTextBlockFormat.LineHeightTypes.MinimumHeight.value)
            cursor.clearSelection()
            cursor.setPosition(block.position())
            cursor.setBlockFormat(layout)
            block = block.next()

        style_tables(document, self._body_font())

    def _style_inline_code(self, document, *, important=()):
        """Give a few reference points blue emphasis; keep ordinary code neutral."""
        spans = []
        block = document.firstBlock()
        while block.isValid():
            fmt = block.blockFormat()
            if not (fmt.hasProperty(QTextFormat.Property.BlockCodeFence)
                    or fmt.hasProperty(QTextFormat.Property.BlockCodeLanguage)):
                iterator = block.begin()
                while not iterator.atEnd():
                    fragment = iterator.fragment()
                    if (fragment.isValid() and fragment.charFormat().fontFixedPitch()
                            and not fragment.charFormat().isAnchor()):
                        text = fragment.text().strip()
                        weight = 0
                        if text in important or (fragment.charFormat().fontWeight() >= 600 and not fmt.headingLevel()):
                            weight = 4
                        elif re.search(r'(?:[/\\]|\.(?:py|java|js|jsx|ts|tsx|vue|html|css|json|ya?ml|toml|xml|md|sql|properties)\b)', text, re.I):
                            weight = 3
                        elif re.search(r'^@[A-Za-z]|\b[A-Za-z_]\w*\([^\n]*\)$', text):
                            weight = 2
                        spans.append((fragment.position(), fragment.length(), text, weight, block.position()))
                    iterator += 1
            block = block.next()
        # Limit emphasis to a quarter of code spans, one per paragraph and one
        # occurrence per identifier. Explicit emphasis takes priority over paths.
        highlighted, seen, paragraphs = set(), set(), set()
        previous_count, previous_highlights = 0, 0
        # Frozen Markdown is inserted in pieces. Count the already rendered
        # prefix so each new paragraph cannot restart its own blue allowance.
        if document is not self.body.document():
            previous = self.body.document().firstBlock()
            while previous.isValid():
                fmt = previous.blockFormat()
                if not (fmt.hasProperty(QTextFormat.Property.BlockCodeFence)
                        or fmt.hasProperty(QTextFormat.Property.BlockCodeLanguage)):
                    iterator = previous.begin()
                    while not iterator.atEnd():
                        fragment = iterator.fragment()
                        if fragment.isValid() and fragment.charFormat().fontFixedPitch() and not fragment.charFormat().isAnchor():
                            previous_count += 1
                            if fragment.charFormat().foreground().color() == theme.token_color('inline_code_accent'):
                                previous_highlights += 1
                                seen.add(fragment.text().strip())
                        iterator += 1
                previous = previous.next()
        budget = max(1, (previous_count + len(spans)) // 4) - previous_highlights
        for position, _, text, weight, paragraph in sorted(spans, key=lambda span: (-span[3], span[0])):
            if budget > 0 and weight and text not in seen and paragraph not in paragraphs:
                highlighted.add(position)
                seen.add(text)
                paragraphs.add(paragraph)
                if len(highlighted) >= budget:
                    break
        for position, length, _, _, _ in spans:
            style = QTextCharFormat()
            style.setForeground(theme.token_color("inline_code_accent" if position in highlighted else "inline_code"))
            style.setBackground(QBrush(Qt.BrushStyle.NoBrush))
            cursor = QTextCursor(document)
            cursor.setPosition(position)
            cursor.setPosition(position+length, QTextCursor.MoveMode.KeepAnchor)
            cursor.mergeCharFormat(style)

    def _normalize_text_fonts(self, start, end, *, document=None):
        """Give every imported run explicit families, including after code.

        A Markdown fragment doesn't carry its document's default font. Runs
        without a family can otherwise inherit the previous insertion format.
        Check code's requested fixed pitch rather than an installed font's
        resolved pitch, which varies with available platform fallbacks.
        """
        if document is None:
            document = self.body.document()
        ranges = []
        block = document.findBlock(start)
        while block.isValid() and block.position() <= end:
            iterator = block.begin()
            while not iterator.atEnd():
                fragment = iterator.fragment()
                if fragment.isValid():
                    fmt = fragment.charFormat()
                    families = fmt.fontFamilies() or []
                    code = fmt.fontFixedPitch() or any(
                        family.casefold() in {"consolas", "monospace", "courier", "courier new"}
                        for family in families)
                    weight = fmt.fontWeight()
                    if not code and weight >= 600 and _isolated_emphasis(fragment.text(), block.text()):
                        weight = 400
                    ranges.append((max(start, fragment.position()),
                                   min(end, fragment.position()+fragment.length()),
                                   code, weight))
                iterator += 1
            block = block.next()
        for begin, finish, code, weight in ranges:
            if finish <= begin:
                continue
            cursor = QTextCursor(document)
            cursor.setPosition(begin)
            cursor.setPosition(finish, QTextCursor.MoveMode.KeepAnchor)
            style = QTextCharFormat()
            style.setFontFamilies(["Consolas", *FONT_STACK] if code else [self.font_family, *FONT_STACK])
            style.setFontFixedPitch(code)
            style.setProperty(QTextFormat.Property.FontPixelSize, self.font_size)
            font = chat_font(self.font_size, mono=code, family=self.font_family)
            if not code and weight >= 600:
                font = typography.emphasis_font(self.font_size, family=self.font_family, scaled=False)
            style.setFontStyleName(font.styleName())
            style.setFontLetterSpacingType(font.letterSpacingType())
            style.setFontLetterSpacing(font.letterSpacing())
            if code or weight < 600:
                style.setFontWeight(font.weight())
            style.setFontHintingPreference(font.hintingPreference())
            style.setFontStyleStrategy(font.styleStrategy())
            cursor.mergeCharFormat(style)

    def _code_block_ranges(self, *, document=None):
        """找出围栏代码块：连续整行都是等宽字体的段落。

        行内 code span 会和正文混在同一行，只有整段等宽的连续行才可能是
        ``` 包起来的块——这正是要加卡片和复制按钮的对象。
        """
        if document is None:
            document = self.body.document()
        # 同一帧里 _style_markdown 与 _refresh_code_overlays（defer 出口）各调
        # 一次；文档没变（revision 相同）就直接复用上一次的全量扫描——流式期间
        # 这是每帧最大的固定开销（约 150 万次 fragment 访问/45KB 正文）。
        cache = getattr(self, "_code_ranges_cache", None)
        revision = document.revision()
        if cache is not None and cache[0] is document and cache[1] == revision:
            return cache[2]
        runs, current = [], None
        block = document.firstBlock()
        while block.isValid():
            text = block.text()
            end = block.position() + block.length()
            if not text.strip():
                # 空行在代码块内部很常见：跟着当前 run 走，别把它当分隔符。
                if current:
                    current = (current[0], end)
                block = block.next()
                continue
            # 标题永远不是围栏里的代码行，哪怕它整行只有一个 code span：
            # `#### \`disconnect(name)\`` 曾因此被粘进上一个代码块，围栏内容
            # 对不上源文本，卡片整块丢失。
            code_line = not block.blockFormat().headingLevel()
            iterator = block.begin()
            while code_line and not iterator.atEnd():
                fragment = iterator.fragment()
                if (fragment.isValid() and fragment.text().strip()
                        and not fragment.charFormat().fontFixedPitch()):
                    code_line = False
                iterator += 1
            if code_line:
                if current and current[1] == block.position():
                    current = (current[0], end)
                else:
                    if current:
                        runs.append(current)
                    current = (block.position(), end)
            elif current:
                runs.append(current)
                current = None
            block = block.next()
        if current:
            runs.append(current)
        self._code_ranges_cache = (document, revision, runs)
        return runs

    def _fence_blocks(self, *, include_open=False):
        """从 markdown 源里取出 ``` 围栏的 (语言, 内容行)，按出现顺序返回。

        流式期间每帧都会调用（_style_markdown 与 _refresh_code_overlays 各一
        次），而 sealed 源一旦封存就不再改动、_md_text 只追加——长度不变内容
        就不变，所以按长度做备忘，避免每帧对全文重新 splitlines。
        """
        key = (include_open, len(self._md_text),
               tuple(len(source) for source in self._sealed_md_sources))
        cache = getattr(self, "_fence_blocks_cache", None)
        if cache is not None and cache[0] == key:
            return cache[1]
        blocks = []
        for source in [*self._sealed_md_sources, self._md_text]:
            blocks.extend(fence_blocks(source, include_open=include_open))
        self._fence_blocks_cache = (key, blocks)
        return blocks

    def _fence_contents(self, *, include_open=False):
        """从 markdown 源里取出 ``` 围栏的内容行，按出现顺序返回。

        只有闭合的围栏才算：尾部未闭合的（流式进行中）不返回。
        """
        return [lines for _language, lines in self._fence_blocks(include_open=include_open)]

    def _framed_code_blocks(self, ranges=None):
        """围栏块 → (起点, 终点, 语言)，只给多行围栏配卡片。

        单行围栏（`manager.tools_of("server_name")` 这种一句示例）如果也配
        整块卡片和复制图标，一篇讲解下来就是十几个空荡荡的框。它按行内
        代码渲染成一枚芯片即可，复制整条消息本来就够用。
        """
        if ranges is None:
            ranges = self._code_block_ranges()
        document = self.body.document()
        blocks = self._fence_blocks(include_open=True)
        used = [False] * len(blocks)
        framed = []
        for begin, finish in ranges:
            lines = []
            block = document.findBlock(begin)
            while block.isValid() and block.position() < finish:
                lines.append(block.text().rstrip())
                block = block.next()
            for index, (language, content) in enumerate(blocks):
                if used[index] or len([line for line in content if line.strip()]) <= 1:
                    continue
                # 行数不等必然不匹配，先挡掉再建比较列表：流式期间每个代码块
                # 每帧都会走到这里，逐块建全量行列表是大头。
                if len(content) != len(lines):
                    continue
                if [line.rstrip() for line in content] == lines:
                    used[index] = True
                    framed.append((begin, finish, language or 'text'))
                    break
        return framed

    def _framed_ranges(self, ranges=None):
        """Only genuine multi-line fences get a card, from their first line onward.

        Inline code occupying a whole paragraph remains an inline annotation.
        Keeping short and pending fences framed prevents height jumps at EOF.
        """
        return [(begin, finish) for begin, finish, _language in self._framed_code_blocks(ranges)]

    def _wrap_code_blocks(self, ranges):
        """代码块留出卡片内边距；圆角底色由 ChatTextBrowser.paintEvent 绘制。

        markdown 导入的代码块带 nonBreakableLines（<pre> 语义），长行不会折、
        直接被右边界裁掉——这里显式关掉，让它按正文宽度折行。

        流式期间每帧都带着全部围栏块走到这里。早年逐行 merge 让文档每行重排
        一次（图书馆会话 652 行 ≈ 344ms），改成整段 merge 后仍有残留：每帧对
        从未变化的块重复 merge，文档每帧都标脏重排，逐帧耗时随正文长度线性
        上涨（基准实测 45KB 回答 1.7ms → 23ms）。现在逐块比对期望格式，只回写
        真正变化的块——冻结区一旦排好就不再动，尾部增长只碰它自己。
        """
        document = self.body.document()
        for begin, finish in ranges:
            blocks = []
            probe = document.findBlock(begin)
            while probe.isValid() and probe.position() < finish:
                blocks.append(probe)
                probe = probe.next()
            if not blocks:
                continue
            last = len(blocks) - 1
            for index, block in enumerate(blocks):
                # Qt imports empty fenced lines without a font run. Give the
                # empty paragraph the same metrics it had while streaming.
                if not block.text() and not block.charFormat().fontFixedPitch():
                    QTextCursor(block).mergeBlockCharFormat(self._plain_stream_format(code=True))
                layout = block.blockFormat()
                layout.setLeftMargin(14)
                # Reserve the copy action beside the first paragraph instead
                # of adding an otherwise empty toolbar above the content.
                layout.setRightMargin(48 if index == 0 else 14)
                layout.setTopMargin(CODE_VERTICAL_PADDING if index == 0 else 0)
                layout.setBottomMargin(CODE_VERTICAL_PADDING if index == last else 0)
                layout.setNonBreakableLines(False)
                current = block.blockFormat()
                if (round(current.leftMargin()) != round(layout.leftMargin())
                        or round(current.rightMargin()) != round(layout.rightMargin())
                        or round(current.topMargin()) != round(layout.topMargin())
                        or round(current.bottomMargin()) != round(layout.bottomMargin())
                        or bool(current.nonBreakableLines())):
                    QTextCursor(block).mergeBlockFormat(layout)

    def _highlight_code_blocks(self, ranges, *, document=None):
        """轻量语法高亮：关键字/类型/方法/数字/字符串/键/注释，按块逐行上色。"""
        if document is None:
            document = self.body.document()
        # 每次绘制都重新取色：主题可能在两次渲染之间被切换过。
        palette = {kind: theme.token_color("code_" + kind)
                   for kind in ("comment", "key", "string", "number", "keyword", "method", "type")}
        for begin, finish in ranges:
            base = QTextCursor(document)
            base.setPosition(begin)
            base.setPosition(finish-1, QTextCursor.MoveMode.KeepAnchor)
            ink = QTextCharFormat()
            ink.setForeground(theme.token_color("code_ink"))
            base.mergeCharFormat(ink)
            block = document.findBlock(begin)
            while block.isValid() and block.position() < finish:
                text = block.text()
                offset = block.position()
                for match in CODE_TOKEN_RE.finditer(text):
                    kind = match.lastgroup
                    color = None
                    if kind == "comment":
                        color = palette["comment"]
                    elif kind == "string":
                        # A quoted token followed by ':' is a JSON / dict key;
                        # keep values green and keys rose, as in the reference.
                        rest = text[match.end():].lstrip()
                        color = palette["key"] if rest.startswith(":") else palette["string"]
                    elif kind == "number":
                        color = palette["number"]
                    else:
                        word = match.group("word")
                        rest = text[match.end():].lstrip()
                        if word in CODE_KEYWORDS:
                            color = palette["keyword"]
                        elif rest.startswith("("):
                            color = palette["method"]
                        elif word[0].isupper():
                            color = palette["type"]
                    if color is None:
                        continue
                    cursor = QTextCursor(document)
                    cursor.setPosition(offset + match.start())
                    cursor.setPosition(offset + match.end(), QTextCursor.MoveMode.KeepAnchor)
                    style = QTextCharFormat()
                    style.setForeground(color)
                    cursor.mergeCharFormat(style)
                block = block.next()

    def _apply_code_reveal(self):
        """Show a card's copy icon only while that card is hovered or focused."""
        for index, button in enumerate(self._code_buttons):
            button.set_revealed(index == self._hovered_code or button.hasFocus())

    def _set_hovered_code(self, index):
        if self._hovered_code == index:
            return
        self._hovered_code = index
        self._apply_code_reveal()

    def _sync_code_hover(self, point):
        hovered = -1
        for index, card in enumerate(self.body._code_cards):
            if card.contains(QPointF(point)):
                hovered = index
                break
        self._set_hovered_code(hovered)

    def _sync_code_hover_from_cursor(self):
        self._sync_code_hover(self.body.viewport().mapFromGlobal(QCursor.pos()))

    def eventFilter(self, obj, event):
        if obj is self.body.viewport():
            if event.type() == QEvent.Type.MouseMove:
                self._sync_code_hover(event.position().toPoint())
            elif event.type() in (QEvent.Type.Leave, QEvent.Type.Hide):
                self._set_hovered_code(-1)
        elif obj in self._code_buttons and event.type() in (
            QEvent.Type.Enter, QEvent.Type.Leave,
            QEvent.Type.FocusIn, QEvent.Type.FocusOut,
        ):
            self._sync_code_hover_from_cursor()
        return super().eventFilter(obj, event)

    def _pad_code_first_message(self):
        """Keep fence padding inside the document at either message edge.

        Qt ignores a first block's top margin at document start, so a code-only
        reply would otherwise paint its card above the viewport. Set the root
        frame's top margin instead; it only shifts vertically, leaving the
        code's left/right padding intact.
        """
        document = self.body.document()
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
        last = document.lastBlock().blockFormat()
        # Qt also omits the final paragraph's bottom margin. Without a root
        # inset the rounded card extends beyond the browser and gets cut off.
        bottom = CODE_VERTICAL_PADDING if (last.hasProperty(QTextFormat.Property.BlockCodeLanguage)
                                          or last.hasProperty(QTextFormat.Property.BlockCodeFence)) else 0
        if round(fmt.topMargin()) != wanted or round(fmt.bottomMargin()) != bottom:
            fmt.setTopMargin(wanted)
            fmt.setBottomMargin(bottom)
            frame.setFrameFormat(fmt)

    def _refresh_code_overlays(self, *_):
        """维护每个代码块右上角的复制图标与卡片几何。"""
        if self._defer_depth:
            self._overlays_dirty = True
            return
        self._pad_code_first_message()
        key = (self.body.document().revision(), self.body.viewport().size(), self._md_pending,
               self.font_size, theme.is_dark(),
               tuple(button.copied for button in self._code_buttons))
        if getattr(self, '_overlay_key', None) == key:
            return
        self._overlay_key = key
        if ('`' not in self._md_text and '~~~' not in self._md_text
                and not self._sealed_md_sources and not self._code_buttons):
            self.body._code_cards = ()
            self.body._inline_codes = ()
            return
        blocks = self._framed_code_blocks(self._code_block_ranges())
        ranges = [(begin, finish) for begin, finish, _language in blocks]
        viewport = self.body.viewport()
        pending_position = self._markdown_stream.tail_position if self._markdown_stream else 0
        while len(self._code_buttons) < len(ranges):
            button = MessageAction("copy", viewport, ink="muted")
            button.title = "复制代码"
            button.setToolTip("复制代码")
            button.setAccessibleName("复制代码")
            button.set_revealed(False)
            button.installEventFilter(self)
            button.clicked.connect(lambda _checked=False, b=button: self._copy_code_block(b))
            self._code_buttons.append(button)
        document = self.body.document()
        cards = []
        pending_card = None
        for index, button in enumerate(self._code_buttons):
            if index >= len(blocks):
                button.hide()
                continue
            begin, finish, _language = blocks[index]
            pending = self._md_pending and begin >= pending_position
            button.setEnabled(not pending)
            # 整块 selectedText() 是每帧的大头：流式期间已闭合的块范围不变、
            # 内容也不变（变化只会伴随块结构重排，范围必然跟着变），按范围
            # 缓存，尾部块每帧照常刷新。
            if getattr(button, "_code_range", None) != (begin, finish):
                reader = QTextCursor(document)
                reader.setPosition(begin)
                reader.setPosition(finish - 1, QTextCursor.MoveMode.KeepAnchor)
                button._code_text = reader.selectedText().replace("\u2029", "\n")
                button._code_range = (begin, finish)
            first = document.findBlock(begin)
            if first.isValid():
                # 卡片底边按块尾（折行后的最后一行）算，末块折行时不缺高度。
                top_line = self.body.cursorRect(QTextCursor(first))
                tail = QTextCursor(document)
                tail.setPosition(finish - 1)
                bottom_line = self.body.cursorRect(tail)
                y0 = max(0, top_line.y() - CODE_VERTICAL_PADDING + 1)
                y1 = bottom_line.y() + bottom_line.height() + CODE_VERTICAL_PADDING
                width = max(1, viewport.width()-4)
                card = QRectF(2, y0, width, y1-y0)
                cards.append(card)
                button.move(max(4, round(card.right())-button.width()-10),
                            round(card.top())+5)
                if pending:
                    pending_card = card
                    button.hide()
                else:
                    if not button.isVisible():
                        button.show()
                    button.raise_()
        if self._md_pending:
            self._pending_code.adjustSize()
            if pending_card is not None:
                pending_x = round(pending_card.right())-self._pending_code.width()-12
                pending_y = round(pending_card.top())+7
            else:
                anchor = QTextCursor(document)
                anchor.setPosition(pending_position)
                pending_x = max(10, viewport.width()-self._pending_code.width()-16)
                pending_y = max(0, self.body.cursorRect(anchor).y()-CODE_HEADER_HEIGHT)
            self._pending_code.move(pending_x, pending_y)
            self._pending_code.show()
            self._pending_code.raise_()
        else:
            self._pending_code.hide()
        self.body._code_cards = cards
        self._apply_code_reveal()
        inline = []
        # 卡片范围直接作为"不是行内代码"的判据：早前用文本回比围栏源，代码块
        # 多粘一行时判不出来，芯片会叠在卡片上。
        fenced = ranges
        # 围栏范围与块对齐：先把落在围栏里的块位置收集成集合，逐块判一次归属，
        # 不再对每个等宽 fragment 跑线性 any()（45KB 正文每帧百万次级）。
        fenced_blocks = set()
        for first, last in fenced:
            walker = document.findBlock(first)
            while walker.isValid() and walker.position() < last:
                fenced_blocks.add(walker.position())
                walker = walker.next()
        block = document.firstBlock()
        while block.isValid():
            # 语法高亮按 token 上色，会把一段行内代码切成多个相邻 fragment。
            # 逐个 fragment 画芯片会让 `manager.tools_of("x")` 变成 5 个碎块，
            # 所以同一段里首尾相接的等宽 fragment 要合回一个区间。
            in_fenced = block.position() in fenced_blocks
            span = None
            iterator = block.begin()
            while not iterator.atEnd():
                fragment = iterator.fragment()
                inside = (fragment.isValid() and fragment.charFormat().fontFixedPitch()
                          and not in_fenced)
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
        self.body._inline_codes = inline
        self.body.viewport().update()

    def _copy_code_block(self, button):
        text = getattr(button, "_code_text", "")
        if not text:
            return
        QApplication.clipboard().setText(text)
        button.confirm_copy()

    def seal_before_tool(self):
        if not self.body.toPlainText().strip():
            return
        self._append_markdown("", done=True)
        document = self.body.document().clone()
        text = self.body.toPlainText()
        self.add_activity().seal_run(text, document=document)
        self.reset_body(keep_stream=True)
        self.body.hide()

    def add_activity(self, started=None):
        if self.activity is None:
            self.activity = ActivityPanel(started, self.column)
            self.activity._stream_owner = self
            self.activity.set_show_elapsed(self._show_elapsed)
            self.activity.changed.connect(self._refresh_content_width)
            self.activity.changed.connect(self._refresh_footer)
            self.activity.elapsedChanged.connect(self._refresh_footer)
            self.activity.elapsedChanged.connect(self._refresh_content_width)
            # Live elapsed time and completion controls sit above the reply;
            # the phase spinner stays in its stable footer slot.
            self.activity.layout().removeWidget(self.activity.header)
            self.column_layout.insertWidget(0, self.activity.header)
            self.activity.layout().removeWidget(self.activity.phase_label)
            self.footer_slot.layout().addWidget(self.activity.phase_label)
            self.activity._refresh_summary(not self.activity.process_content.isHidden())
            self.column_layout.insertWidget(1, self.activity)
            self.activity.hide()
            self._refresh_footer()
            if self._available_width and not self.defer_width:
                self.set_width(self._available_width)
        return self.activity

    def _artifact_slot(self):
        """产物卡片排在回复正文之后、页脚之前：成果是这条回复的落点。"""
        return self.column_layout.indexOf(self.footer_slot)

    def _tail_slot(self):
        """正文之后的普通尾卡（已编辑 N 个文件）落在产物卡片之前。"""
        if self.artifacts is not None and self.column_layout.indexOf(self.artifacts) >= 0:
            return self.column_layout.indexOf(self.artifacts)
        return self._artifact_slot()

    def observe_artifact(self, event):
        from .artifacts import validation_updates
        from .desktop_artifacts import ArtifactPanel, artifact_note, event_artifact
        if self.role == 'assistant' and event.phase == Phase.END and event.result is not None:
            updates = validation_updates(event.name, event.arguments, event.result.content, self.artifact_root)
            for update in updates:
                owner = getattr(self, 'artifact_transcript', None)
                for row in reversed(owner.messages if owner is not None else [self]):
                    if row.artifacts is not None and update[0] in row.artifacts.paths:
                        row.artifacts.add_path(*update)
                        break
            if updates:
                return
        path = event_artifact(event, self.artifact_root)
        if self.role != 'assistant' or path is None:
            return
        if self.artifacts is None:
            self.artifacts = ArtifactPanel(self.column)
            # 产物是用户要的成果，排在正文之后（对话最后），不插在回复上方。
            self.column_layout.insertWidget(self._artifact_slot(), self.artifacts)
            self.artifacts.changed.connect(self.changed)
        self.artifacts.add_path(path, artifact_note(event))

    def set_artifacts(self, entries):
        """用已存下的 (路径, 标注) 重建产物区。

        定时任务的历史执行没有实时事件流：路径是跟着执行记录一起存下来的，
        但卡片必须是同一个组件，用户在这两处看到的东西才一致。
        """
        from .desktop_artifacts import ArtifactPanel
        entries = [(Path(path), note) for path, note in entries if Path(path).is_file()]
        if self.artifacts is not None:
            self.artifacts.reset()
        if not entries:
            if self.artifacts is not None:
                self.artifacts.hide()
            return
        if self.artifacts is None:
            self.artifacts = ArtifactPanel(self.column)
            self.column_layout.insertWidget(self._artifact_slot(), self.artifacts)
            self.artifacts.changed.connect(self.changed)
        self.artifacts.show()
        for path, note in entries:
            self.artifacts.add_path(path, note)

    def add_change_summary(self, files):
        """Append the post-turn 已编辑 N 个文件 card below the answer."""
        card = TurnSummaryCard(files, self.column)
        card.undoRequested.connect(self.undoRequested)
        card.diffRequested.connect(self.diffRequested)
        self.column_layout.insertWidget(self._tail_slot(), card)
        self.summary_card = card
        card.show()
        if self._available_width and not self.defer_width:
            self.set_width(self._available_width)
        self.changed.emit()
        return card


class TranscriptStage(QWidget):
    """对话区舞台：消息列表的父级，阅读栏薄纱画在这一层。

    `ChatTranscript` 自己收不到 `paintEvent`——它整块都被视口盖住，Qt 会跳过被
    不透明子级完全覆盖的绘制（见 `desktop_scrim.paint_reading_lane`）。舞台先画
    底板，子级再把消息画上去，壁纸在正文两侧照常透出。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.transcript = None
        self.composer = None

    def paintEvent(self, event):
        super().paintEvent(event)
        transcript = self.transcript
        with QPainter(self) as painter:
            if transcript is not None and transcript.isVisible():
                desktop_scrim.paint_reading_lane(transcript, painter)
            # The stage owns the outer halo so the card's layout cannot clip it.
            # Painting it here also avoids rasterizing the editor and its text.
            if self.composer is not None and self.composer.isVisible():
                origin = self.composer.mapTo(self, QPoint())
                self.composer.paint_composer_glow(painter, QRect(origin, self.composer.size()))


class ChatTranscript(QScrollArea):
    SCROLL_GAP = 16
    editRequested = Signal(object)
    undoRequested = Signal()
    diffRequested = Signal(object)
    retryRequested = Signal(object)
    loadEarlierRequested = Signal()
    # The right-edge message navigator follows user prompts only. This fires
    # when that set changes, not for every streamed assistant token.
    navigationChanged = Signal()

    # 可见把手固定这个宽度：跟参考界面一样，是一条贴着窗口右缘的细灰线，
    # 不是一条能看出厚度的"轨道"。把手右沿与滚动条右缘（即窗口右缘）之间
    # 留这条缝，圆角不至于顶到窗口边框上。
    HANDLE_WIDTH = 5
    HANDLE_RIGHT_GAP = 2

    @staticmethod
    def _scrollbar_style(width: int) -> str:
        return reveal_scrollbar_style(width)

    def set_reading_inset(self, left: int, right: int) -> None:
        """Place the message viewport inside a wider scroll area.

        The application stretches the scroll area to the stage edge so the
        scrollbar lives against the window edge, while these viewport margins
        keep the text column aligned with the centered composer.
        """
        inset = (max(0, int(left)), max(0, int(right)))
        # Qt defers hidden-widget resize events. Equal margins still need to
        # relayout the scroll area when the welcome screen changes its width.
        if inset == self._reading_inset and self.isVisible():
            return
        self._reading_inset = inset
        self.setViewportMargins(inset[0], 0, inset[1], 0)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.messages = []
        self.appearance = None
        self.current = None
        self.busy = False
        self.follow_bottom = True
        self._restore_depth = 0
        self._laid_out_width = None
        self._reading_position = None
        self._reading_inset = None
        self._scroll_timer = QTimer(self)
        self._scroll_timer.setSingleShot(True)
        self._scroll_timer.timeout.connect(self._scroll_bottom)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.set_reading_inset(0, self.SCROLL_GAP)
        # 常驻透明滚动槽：无论是否出现滚动内容，气泡可用宽度都保持不变。
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        # 把手默认隐身，悬停淡入、移开淡出（RevealScrollBar）。
        self.setVerticalScrollBar(RevealScrollBar(self))
        theme.style_widget(self.verticalScrollBar(), self._scrollbar_style(10))
        self.viewport().setAutoFillBackground(False)
        self.edge_fade = QGraphicsOpacityEffect(self.viewport())
        self.edge_fade.setOpacity(1.)
        self.edge_fade.setEnabled(False)
        self.viewport().setGraphicsEffect(self.edge_fade)
        self.content = QWidget()
        self.content.setProperty('_codepulseDeferredTheme', True)
        self.rows = QVBoxLayout(self.content)
        self.rows.setContentsMargins(0, 16, 0, 10)
        self.rows.setSpacing(14)
        self.rows.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.rows.setSizeConstraint(QLayout.SizeConstraint.SetMinAndMaxSize)
        self._earlier_count = 0
        self._earlier_scheduled = False
        self.setWidget(self.content)
        self.content.setAutoFillBackground(False)
        self.verticalScrollBar().valueChanged.connect(self._scroll_changed)
        self.verticalScrollBar().rangeChanged.connect(self._schedule_scroll)
        self._apply_layout()

    def _apply_layout(self):
        self.rows.setContentsMargins(0, 16, 0, 10)
        self.rows.setSpacing(14)

    def _scroll_changed(self, value):
        if self._restore_depth:
            return
        self._reading_position = None
        self.follow_bottom = value >= self.verticalScrollBar().maximum()-24
        self._sync_visible_appearance()
        self._update_edge_fade()
        self._check_earlier_history()

    def _check_earlier_history(self):
        bar = self.verticalScrollBar()
        if (self._restore_depth or not self.isVisible() or not self._earlier_count
                or self._earlier_scheduled or self.follow_bottom and bar.maximum() > 0
                or bar.value() > max(600, self.viewport().height())):
            return
        self._earlier_scheduled = True
        QTimer.singleShot(0, self, self._request_earlier_history)

    def _request_earlier_history(self):
        self._earlier_scheduled = False
        if self.isVisible() and self._earlier_count:
            self.loadEarlierRequested.emit()

    def event(self, event):
        if event.type() == QEvent.Type.Wheel:
            point = event.position().toPoint()
            if self.rect().contains(point) and not self.viewport().geometry().contains(point):
                # Reading insets belong to the frame, outside Qt's viewport
                # event remapping. Use the same native wheel path there, while
                # leaving child editors and nested result scrollers alone.
                self.wheelEvent(event)
                return True
        return super().event(event)

    def wheelEvent(self, event):
        super().wheelEvent(event)
        if event.angleDelta().y() > 0:
            self._check_earlier_history()

    def _sync_visible_appearance(self):
        if self.appearance is None or self._restore_depth or getattr(self, '_syncing_appearance', False):
            return
        self._syncing_appearance = True
        try:
            bar = self.verticalScrollBar()
            top, bottom = bar.value(), bar.value() + self.viewport().height()
            for message in self.messages:
                if message.y() + message.height() < top or message.y() > bottom:
                    continue
                signature = (theme.current(), self.appearance.chat_font_size,
                             self.appearance.chat_font_family, self.appearance.show_elapsed)
                if getattr(message, '_appearance_signature', None) != signature:
                    theme.refresh_widgets(message)
                    message.apply_appearance(self.appearance, {'theme'})
        finally:
            self._syncing_appearance = False

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_visible_appearance()
        self._check_earlier_history()

    def bind_codex(self, client, thread_id):
        """Bind one app-server thread to this existing native message list.

        Provider selection/execution stays owned by the host. The transport's
        signal boundary is also suitable for an external app-server backend.
        """
        old = getattr(self, '_codex_binding', None)
        if old:
            previous, handlers, old_dialogs = old
            for dialog in list(old_dialogs.values()):
                dialog.close()
            for signal, handler in zip((previous.notificationReceived, previous.failed, previous.requestReceived), handlers):
                signal.disconnect(handler)
        dialogs = {}

        def notification(message):
            p = message.get('params', {})
            if p.get('threadId', thread_id) != thread_id:
                return
            method = message['method']
            if method == 'turn/started':
                self.set_busy(True)
                if self.current is None or self.current.role != 'assistant' or self.current.stream.state.phase in {'done', 'error', 'cancelled'}:
                    self.start_message('assistant')
                self.current._codex_turn_id = p['turn']['id']
                self.start_activity(time.monotonic())
            if self.current is None:
                self.start_message('assistant')
            active = getattr(self.current, '_codex_turn_id', None)
            incoming = p.get('turnId') or (p.get('turn', {}).get('id') if method == 'turn/completed' else None)
            if active and incoming and incoming != active:
                return
            if method == 'serverRequest/resolved':
                dialog = dialogs.pop(p['requestId'], None)
                if dialog:
                    dialog.close()
            try:
                self.current.stream.notification(message)
            except (ValueError, KeyError, TypeError) as exc:
                self.current.stream.transport_error(f'Codex 通知无效：{exc}')
            if method == 'turn/completed' or (method == 'error' and not p['willRetry']):
                self.set_busy(False)
                activity = self.current.activity
                if activity:
                    error = self.current.stream.state.error
                    activity.finish(error['message'] if error else '', self.current.stream.state.phase == 'cancelled')

        def failure(message):
            for dialog in list(dialogs.values()):
                dialog.close()
            if self.current is None or self.current.role != 'assistant':
                self.start_message('assistant')
            self.current.stream.transport_error(message)
            self.set_busy(False)

        def approval(message):
            from .transport.codex_client import decline_result
            method, p = message['method'], message.get('params', {})
            fallback = decline_result(method)
            if p.get('threadId', thread_id) != thread_id:
                client.respond(message['id'], fallback)
                return
            if method not in {'item/commandExecution/requestApproval', 'item/fileChange/requestApproval',
                              'applyPatchApproval', 'execCommandApproval'}:
                # No fabricated answers to user-input/forms or permission
                # grants. Respond negatively so unsupported UI cannot hang.
                client.respond(message['id'], fallback)
                return
            dialog = QMessageBox(self)
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            dialog.setWindowTitle('Codex 操作审批')
            dialog.setTextFormat(Qt.TextFormat.PlainText)
            dialog.setText(str(p.get('command') or p.get('reason') or '允许本次文件修改？'))
            dialog.setInformativeText(str(p.get('cwd') or ''))
            dialog.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            dialog.setDefaultButton(QMessageBox.StandardButton.No)
            key = message['id']
            dialogs[key] = dialog

            def answered(result):
                dialogs.pop(key, None)
                accepted = result == QMessageBox.StandardButton.Yes.value
                decision = ('approved' if method in {'applyPatchApproval', 'execCommandApproval'} else 'accept')
                client.respond(key, {'decision': decision} if accepted else fallback)

            dialog.finished.connect(answered)
            dialog.open()

        handlers = (notification, failure, approval)
        for signal, handler in zip((client.notificationReceived, client.failed, client.requestReceived), handlers):
            signal.connect(handler)
        self._codex_binding = client, handlers, dialogs

    def _update_edge_fade(self):
        """Fade only edges with hidden content, leaving the wallpaper visible."""
        bar = self.verticalScrollBar()
        height = max(1, self.viewport().height())
        top = bar.value() > bar.minimum()
        bottom = bar.value() < bar.maximum()
        self.edge_fade.setEnabled(top or bottom)
        if not (top or bottom):
            return
        # Keep the middle fully opaque, including in a short viewport.
        band = min(28., height/3)
        mask = QLinearGradient(0, 0, 0, height)
        mask.setColorAt(0, Qt.GlobalColor.transparent if top else Qt.GlobalColor.black)
        mask.setColorAt(band/height, Qt.GlobalColor.black)
        mask.setColorAt(1-band/height, Qt.GlobalColor.black)
        mask.setColorAt(1, Qt.GlobalColor.transparent if bottom else Qt.GlobalColor.black)
        self.edge_fade.setOpacityMask(QBrush(mask))

    def _schedule_scroll(self, *_):
        if self._restore_depth:
            return
        self._update_edge_fade()
        if self.follow_bottom and not self._scroll_timer.isActive():
            self._scroll_timer.start(0)

    def follow_latest(self):
        """Follow the newest message, including after an asynchronous page swap."""
        self.follow_bottom = True
        self._scroll_timer.stop()
        self._update_edge_fade()
        # Let a pending layout settle before asking for the new maximum.  The
        # timer call is also what streaming uses, so it stays correct while a
        # response is still growing.
        self._scroll_timer.start(0)

    def _scroll_bottom(self):
        if self.follow_bottom:
            self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())

    def _relayout_rows(self, *, force=False):
        """Commit wrapped row heights and the scroll range before painting.

        A QTextBrowser can update its document height immediately while its
        parent QLayouts still have a posted LayoutRequest. Letting that state
        paint exposes the old content height, then a second scroll correction.
        """
        for _ in range(2):
            available = max(150, self.viewport().width())
            reflow_all = force or available != self._laid_out_width
            for message in self.messages:
                # Older rows arrive from an offscreen page with its own viewport
                # width. Reflow them even when this viewport has not resized.
                if reflow_all or message._available_width != available:
                    message.set_width(available)
                    # Commit the column/browser viewport width before measuring
                    # row heights; these nested layouts otherwise update later.
                    message.row_layout.activate()
                    message.column_layout.activate()
                    if message.user_bubble is not None:
                        message.user_bubble.layout().activate()
                    message._fit_body()
                # Rich documents can grow during the inner width/layout pass.
                # Invalidate cached QWidgetItem hints from the column outward,
                # even on the second pass where the width is already correct.
                message.column_layout.invalidate()
                message.column_layout.activate()
                message.column.updateGeometry()
                message.row_layout.invalidate()
                message.row_layout.activate()
                message.updateGeometry()
            self._laid_out_width = available
            force = False
            self.rows.invalidate()
            self.rows.activate()
            minimum = self.rows.minimumSize()
            self.content.resize(max(self.viewport().width(), minimum.width()),
                                max(self.viewport().height(), minimum.height()))
            self.rows.activate()

    def _reading_anchor(self):
        """Keep the visible text, rather than a stale pixel scroll value."""
        if self._reading_position is not None:
            reference, position, offset = self._reading_position
            widget = reference()
            if widget is not None and isValid(widget) and widget.isVisible():
                return widget, position, offset
            self._reading_position = None
        for message in self.messages:
            top = message.mapTo(self.viewport(), QPoint()).y()
            if top + message.height() <= 0:
                continue
            browsers = message.findChildren(QTextBrowser) + message.findChildren(QPlainTextEdit)
            browsers = [browser for browser in browsers if browser.isVisible()]
            browsers.sort(key=lambda browser: browser.viewport().mapTo(self.viewport(), QPoint()).y())
            for browser in browsers:
                origin = browser.viewport().mapTo(self.viewport(), QPoint()).y()
                if origin + browser.viewport().height() <= 0:
                    continue
                cursor = browser.cursorForPosition(QPoint(0, max(0, -origin)))
                offset = origin + browser.cursorRect(cursor).y()
                self._reading_position = weakref.ref(browser), cursor.position(), offset
                return browser, cursor.position(), offset
            self._reading_position = weakref.ref(message), None, top
            return message, None, top
        return None

    def _restore_reading_anchor(self, anchor):
        if anchor is None:
            return
        widget, position, offset = anchor
        if position is None:
            y = widget.mapTo(self.content, QPoint()).y()
        else:
            cursor = QTextCursor(widget.document())
            cursor.setPosition(min(position, widget.document().characterCount()-1))
            y = widget.viewport().mapTo(self.content, QPoint()).y() + widget.cursorRect(cursor).y()
        self.verticalScrollBar().setValue(y-offset)

    @contextmanager
    def relayout_batch(self, *, anchor=None):
        """Publish a container resize with wrapped content and scroll together."""
        if self._restore_depth:
            yield
            return
        explicit_anchor = anchor is not None
        following = self.follow_bottom and not explicit_anchor
        if not explicit_anchor:
            anchor = None if following else self._reading_anchor()
        else:
            self._reading_position = None
        updates = self.updatesEnabled()
        self._scroll_timer.stop()
        if updates:
            self.setUpdatesEnabled(False)
        self._restore_depth += 1
        try:
            yield
        finally:
            try:
                self._relayout_rows(force=explicit_anchor)
                if following:
                    self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())
                else:
                    self._restore_reading_anchor(anchor)
                self.follow_bottom = following
            finally:
                self._restore_depth -= 1
                self._update_edge_fade()
                if updates:
                    self.setUpdatesEnabled(True)

    @contextmanager
    def restore_batch(self, *, preserve_scroll=False):
        """Show restored history only after its geometry and scroll position settle.

        Streaming updates keep their ordinary deferred scrolling. A history
        replacement, however, must not paint its empty rows or first messages
        before the complete conversation has been laid out at the bottom.
        Nested callers can include the surrounding chat-mode geometry change.
        """
        outermost = self._restore_depth == 0
        updates_enabled = self.updatesEnabled()
        bar = self.verticalScrollBar()
        old_value, old_maximum = bar.value(), bar.maximum()
        if outermost:
            self._scroll_timer.stop()
            # A page switch may already have suspended the parent stage.
            # Do not turn that inherited state into an explicit disable on
            # this page: enabling the stage would then leave it blank.
            if updates_enabled:
                self.setUpdatesEnabled(False)
        self._restore_depth += 1
        try:
            yield
        finally:
            try:
                if outermost:
                    self.follow_bottom = not preserve_scroll
                    # QLayout normally posts the show for newly added children.
                    # Make them participate in this synchronous layout pass.
                    for message in self.messages:
                        message.show()
                    # Showing the vertical scrollbar can reduce the available
                    # width. Reflow once more at that final viewport width.
                    self._relayout_rows(force=True)
                    if preserve_scroll:
                        bar.setValue(max(0, old_value + bar.maximum() - old_maximum))
                    else:
                        self._scroll_bottom()
                    # 宽度定下来之后才放开逐条重算：上面的 `set_width` 会经信号
                    # 回流到邻居的 `_refresh_content_width`，早放开就会把刚省下的
                    # 那几百次重算又还回来。
                    for message in self.messages:
                        message.defer_width = False
            finally:
                self._restore_depth -= 1
                if outermost:
                    try:
                        self._update_edge_fade()
                    finally:
                        if updates_enabled:
                            self.setUpdatesEnabled(True)
                    self.navigationChanged.emit()

    def start_message(self, role, text="", heading=None, **metadata):
        message = ChatMessage(role, heading, self.content, **metadata)
        message.artifact_transcript = self
        root = getattr(self, 'artifact_root', None) if self._restore_depth > 0 else None
        owner = self
        while root is None and owner is not None:
            root = getattr(owner, 'project', None)
            owner = owner.parentWidget()
        message.artifact_root = Path(root or Path.cwd()).resolve()
        if self.busy and role == "assistant" and not message._historical and not message.literal:
            message.set_generating(True)
        # 恢复批次里的行不必逐条重算宽度：批次收尾会对整页算一次。
        message.defer_width = self._restore_depth > 0
        message.editRequested.connect(self.editRequested)
        message.undoRequested.connect(self.undoRequested)
        message.diffRequested.connect(self.diffRequested)
        message.retryRequested.connect(self.retryRequested)
        if self.messages and hasattr(self.messages[-1], 'failure_card'):
            self.messages[-1].failure_card.retry_button.setEnabled(False)
        if message.edit_button:
            message.edit_button.setEnabled(not self.busy and message.history_index is not None)
        self.messages.append(message)
        self.current = message
        self.rows.addWidget(message)
        message.changed.connect(self._schedule_scroll)
        # 外观先落、正文后写：`apply_appearance` 的完整档会遍历整份文档重新上色
        # （`_recolor_text`），放在 `append` 之后等于把刚排好的富文本再扫一遍。
        # 先落外观还有一个好处——正文从一开始就按用户字号排版，不用事后重排。
        if self.appearance is not None:
            message.apply_appearance(self.appearance)
        message.append(text)
        if not message.defer_width:
            message.set_width(max(150, self.viewport().width()))
        if role == 'user':
            self.follow_bottom = True
        self._schedule_scroll()
        if role == 'user' and self._restore_depth == 0:
            self.navigationChanged.emit()
        return message

    def apply_appearance(self, preferences, fields=None, *, live=False):
        """`fields` 见 :meth:`ChatMessage.apply_appearance`。

        只有"消息真的会变"的字段才值得遍历消息树（每条消息都要重排一次富文本，
        消息一多就是 O(消息数 × 文档长度)）；像玻璃层不透明度这种只影响容器本身的
        调节，遍历一遍纯属白跑。

        `live=True` 是"用户正按着调节控件"的中间态：容器部分（滚动条、边距）照常
        当场生效——那是常量级的；但逐条重排消息整块跳过，留到松手后的完整落账。
        拖动时设置页正盖在对话区上，这些重排本来就看不见。
        """
        previous = self.appearance
        self.appearance = preferences
        full = fields is None or "theme" in fields
        if full:
            self._apply_layout()
        width = preferences.scrollbar_width
        if getattr(self, "_scrollbar_width", None) != width:
            self._scrollbar_width = width
            theme.style_widget(self.verticalScrollBar(), self._scrollbar_style(width))
        if live:
            # 拖动中：容器已经跟着变了，消息树留给松手后的那次完整落账。
            self._schedule_scroll()
            return
        if fields is None or (fields & MESSAGE_APPEARANCE_FIELDS):
            fonts_changed = previous is None or any(
                getattr(previous, name) != getattr(preferences, name)
                for name in ('chat_font_size', 'chat_font_family'))
            if fonts_changed or fields is not None and 'theme' not in fields:
                for message in self.messages:
                    message.apply_appearance(preferences, None if full else fields)
            else:
                self._sync_visible_appearance()
        self._schedule_scroll()

    def set_busy(self, busy):
        self.busy = busy
        for message in self.messages:
            if not busy:
                if message.activity is not None and message.activity.running:
                    message.activity.finish()
                message.set_generating(False)
            elif (message is self.current and message.role == "assistant"
                  and not message._historical and not message.literal):
                message.set_generating(True)
            if message.edit_button:
                message.edit_button.setEnabled(not busy and message.history_index is not None)
            if hasattr(message, 'failure_card'):
                message.failure_card.retry_button.setEnabled(not busy and message is self.messages[-1])

    def append_text(self, text, tag="assistant"):
        if self.current is None or (tag == 'assistant' and self.current.literal):
            self.start_message("assistant")
        self.current.append(text, tag)
        if not getattr(self, '_stream_batch', False) and not self.current._generating:
            self.current.stream.flush()

    def start_activity(self, started):
        self.current.stream.feed(self.current.stream.adapter.start(started))
        self.current.add_activity(started)
        self._schedule_scroll()

    def activity(self):
        return self.current.activity if self.current is not None else None

    def tool_event(self, event):
        if self.current is None or self.current.role != "assistant" or self.current.literal:
            self.start_message("assistant")
        self.current.stream.tool(event, immediate=not getattr(self, '_stream_batch', False) and not self.current._generating)
        self._schedule_scroll()

    def reasoning(self, text):
        """模型推理增量 → 当前回合过程区的"思考过程"栏。"""
        if self.current is None or self.current.role != "assistant" or self.current.literal:
            self.start_message("assistant")
        self.current.stream.thinking(text)
        if not getattr(self, '_stream_batch', False) and not self.current._generating:
            self.current.stream.flush()
        self._schedule_scroll()

    def clear(self):
        self._scroll_timer.stop()
        self._reading_position = None
        for message in self.messages:
            self.rows.removeWidget(message)
            message.hide()
            message.deleteLater()
        self.messages.clear()
        self.set_earlier_count(0)
        self.current = None
        self.follow_bottom = True
        self._update_edge_fade()
        self.navigationChanged.emit()

    def set_earlier_count(self, count):
        self._earlier_count = max(0, count)
        QTimer.singleShot(0, self, self._check_earlier_history)

    def prepend_history(self, prefix, *, replace_leading=0):
        """Insert only the new older rows; retain the current page and reader."""
        bar = self.verticalScrollBar()
        value, maximum, following = bar.value(), bar.maximum(), self.follow_bottom
        self._restore_depth += 1
        self.setUpdatesEnabled(False)
        try:
            for message in self.messages[:replace_leading]:
                self.rows.removeWidget(message)
                message.hide()
                message.deleteLater()
            del self.messages[:replace_leading]
            incoming = list(prefix.messages)
            for index, message in enumerate(incoming):
                prefix.rows.removeWidget(message)
                for signal, old, new in (
                    (message.editRequested, prefix.editRequested, self.editRequested),
                    (message.undoRequested, prefix.undoRequested, self.undoRequested),
                    (message.diffRequested, prefix.diffRequested, self.diffRequested),
                    (message.retryRequested, prefix.retryRequested, self.retryRequested),
                    (message.changed, prefix._schedule_scroll, self._schedule_scroll),
                ):
                    signal.disconnect(old)
                    signal.connect(new)
                message.setParent(self.content)
                self.rows.insertWidget(index, message)
                message.show()
            self.messages[:0] = incoming
            for message in incoming:
                if hasattr(message, 'failure_card'):
                    message.failure_card.retry_button.setEnabled(not self.busy and message is self.messages[-1])
            if self.current not in self.messages:
                self.current = self.messages[-1] if self.messages else None
            prefix.messages.clear()
            prefix.current = None
            self._relayout_rows()
            bar.setValue(bar.maximum() if following else value + bar.maximum() - maximum)
            self.follow_bottom = following
        finally:
            self._restore_depth -= 1
            self.setUpdatesEnabled(True)
        self._sync_visible_appearance()
        self._update_edge_fade()

        self.navigationChanged.emit()
        self._check_earlier_history()

    def toPlainText(self):
        return "\n".join(message.heading.text()+"\n"+(message.activity.toPlainText()+"\n" if message.activity else "")+message.body.toPlainText() for message in self.messages)

    def scroll_to_message(self, message) -> None:
        """Jump to one row without falling back to the live bottom.

        The right-edge navigator is a reading aid: picking an old prompt must
        leave ``follow_bottom`` off, otherwise the next streamed token would
        yank the reader away from the turn they just chose.
        """
        if message not in self.messages:
            return
        self._pending_scroll_message = message
        self._scroll_timer.stop()
        self.follow_bottom = False
        self._reading_position = None
        self._scroll_to_message_now(message)
        # A freshly restored page may still be committing wrapped row heights.
        # Re-apply once after the posted layout so the target lands on screen.
        QTimer.singleShot(0, self, self._apply_pending_message_scroll)

    def _apply_pending_message_scroll(self) -> None:
        message = getattr(self, "_pending_scroll_message", None)
        if message is None or message not in self.messages or self.follow_bottom:
            return
        self._pending_scroll_message = None
        self._scroll_to_message_now(message)

    def _scroll_to_message_now(self, message) -> None:
        self.rows.activate()
        self._restore_depth += 1
        try:
            top = message.mapTo(self.content, QPoint(0, 0)).y()
            bar = self.verticalScrollBar()
            bar.setValue(max(0, min(bar.maximum(), top - 10)))
        finally:
            self._restore_depth -= 1
        self.follow_bottom = False
        self._update_edge_fade()

    def resizeEvent(self, event):
        if self._restore_depth:
            # 批量恢复期间宽度由 `restore_batch` 收尾统一算。这里逐条重算会被
            # 批次内部的每次 `content.resize()` 触发一次——实测恢复一页 48 条
            # 会在这一条路径上白算 288 次 `set_width`。
            super().resizeEvent(event)
            return
        following = self.follow_bottom
        anchor = None if following else self._reading_anchor()
        self._scroll_timer.stop()
        self._restore_depth += 1
        try:
            super().resizeEvent(event)
            self._relayout_rows()
            if following:
                self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())
            else:
                self._restore_reading_anchor(anchor)
            self.follow_bottom = following
        finally:
            self._restore_depth -= 1
        self._sync_visible_appearance()
        self._update_edge_fade()


# ── 右侧消息导航 ────────────────────────────────────────────────
#
# A quiet strip of dashes beside the native scrollbar. Hovering opens the
# matching user prompt in a compact preview, and
# clicking a dash jumps the transcript to that turn. It is a
# reading aid, not a second scrollbar: only user prompts appear, and the strip
# stays out of the centered reading lane.

# 2026-10-24 用户要求：导航条整体缩小并再往右靠，打开右侧面板时不能压到
# 消息正文。滚动槽的可抓取宽度可能很宽（外观设置最大 32px），但可见把手
# 固定只占最右 5px + 2px 缝隙，所以按**把手**而不是整条滚槽来定位，
# 让导航条真正贴近右缘，同时与把手留出 4px 空隙。
NAV_RAIL_WIDTH = 24
NAV_RAIL_EDGE_GAP = 4
NAV_DASH_RIGHT_INSET = 0
NAV_ITEM_GAP = 12
NAV_DASH_W = 12
NAV_DASH_H = 2
NAV_DASH_HOVER_W = 15
NAV_DASH_ACTIVE_W = 18
NAV_CARD_WIDTH = 280
NAV_ROW_HEIGHT = 28
NAV_CARD_PAD = 6


def _navigation_text(message) -> str:
    """One line for the outline; user prompts can span many Markdown lines."""
    text = message.body.toPlainText() if message.body is not None else ""
    text = " ".join(text.split())
    return text or "（空消息）"


class MessageHistoryRow(QWidget):
    """A plain, right-aligned prompt in the hover preview."""

    def __init__(self, index: int, text: str, parent=None):
        super().__init__(parent)
        self.setProperty("codepulseAbsoluteTypography", True)
        self.index = index
        self.text = text
        self._active = False
        self.setFont(chat_font())
        self.setFixedHeight(NAV_ROW_HEIGHT)
        # 不挂原生提示：行文本已经完整画在行里，再弹一个黑色 QToolTip 等于把
        # 同一句话显示两遍（2026-10-20 用户明确不要）。

    def set_active(self, active: bool) -> None:
        if active != self._active:
            self._active = active
            self.update()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setFont(self.font())
            painter.setPen(theme.token_color("ink" if self._active else "ink_soft"))
            text_rect = self.rect().adjusted(8, 0, -8, 0)
            label = painter.fontMetrics().elidedText(
                self.text, Qt.TextElideMode.ElideRight, max(1, text_rect.width()))
            painter.drawText(text_rect, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, label)


class MessageHistoryCard(QWidget):
    """Compact preview of the prompt under the pointer."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setVisible(False)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        margin = POPUP_MARGIN + NAV_CARD_PAD
        outer = QVBoxLayout(self)
        outer.setContentsMargins(margin, margin, margin, margin)
        outer.setSpacing(0)
        self.rows = [MessageHistoryRow(-1, "", self)]
        outer.addWidget(self.rows[0])
        self._active = -1

    def set_preview(self, index: int, text: str, active: int, *, font=None) -> None:
        row = self.rows[0]
        row.index = index
        row.text = text
        row.setFont(font if font is not None else chat_font())
        metrics = QFontMetrics(row.font())
        row.setFixedHeight(max(NAV_ROW_HEIGHT, metrics.height()))
        self.set_active(active)
        row.update()
        parent = self.parentWidget()
        width = min(NAV_CARD_WIDTH, max(1, parent.width() - NAV_RAIL_WIDTH - 24)) if parent else NAV_CARD_WIDTH
        # 所有悬停卡统一宽度：从一条短提示移到长提示时卡片不再忽宽忽窄。
        self.setFixedSize(width, row.height() + 2 * (POPUP_MARGIN + NAV_CARD_PAD))

    def set_active(self, active: int) -> None:
        self._active = active
        for row in self.rows:
            row.set_active(row.index == active)

    def show_for(self, rail_rect: QRect) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        x = rail_rect.left() - self.width() - 8
        y = min(max(8, rail_rect.center().y() - self.height() // 2),
                max(8, parent.height() - self.height() - 8))
        self.move(max(8, x), y)
        self.show()
        self.raise_()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            surface = QRectF(self.rect()).adjusted(
                POPUP_MARGIN, POPUP_MARGIN, -POPUP_MARGIN, -POPUP_MARGIN)
            for spread in range(POPUP_MARGIN - 1, 0, -1):
                shadow = surface.adjusted(-spread, -spread + 2, spread, spread + 2)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(31, 35, 40, 2 + (POPUP_MARGIN - spread) // 2))
                painter.drawRoundedRect(shadow, 14 + spread, 14 + spread)
            painter.setPen(theme.border_pen())
            painter.setBrush(theme.token_color("sheet"))
            painter.drawRoundedRect(surface.adjusted(.4, .4, -.4, -.4), 14, 14)


class MessageNavigator(QWidget):
    """Right-edge outline rail: dashes, hover card, click-to-jump."""

    def __init__(self, parent=None, transcript=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._transcript = None
        self._entries = []
        self._signature = None
        self._active = -1
        self._hovered = -1
        self._rail_hovered = False
        self._spacing = NAV_ITEM_GAP
        self._card = MessageHistoryCard(parent)
        self._show_timer = QTimer(self)
        self._show_timer.setSingleShot(True)
        self._show_timer.timeout.connect(self._show_card)
        self.setVisible(False)
        if transcript is not None:
            self.bind(transcript)

    @property
    def has_entries(self) -> bool:
        return len(self._entries) >= 2

    def bind(self, transcript) -> None:
        if self._transcript is transcript:
            self.refresh()
            return
        old = self._transcript
        if old is not None:
            try:
                old.navigationChanged.disconnect(self.refresh)
                old.verticalScrollBar().valueChanged.disconnect(self._sync_active)
                old.verticalScrollBar().rangeChanged.disconnect(self._sync_active)
            except (RuntimeError, TypeError):
                pass
        self._transcript = transcript
        transcript.navigationChanged.connect(self.refresh)
        transcript.verticalScrollBar().valueChanged.connect(self._sync_active)
        transcript.verticalScrollBar().rangeChanged.connect(self._sync_active)
        self.refresh()

    def refresh(self) -> None:
        transcript = self._transcript
        if transcript is None:
            return
        messages = [message for message in transcript.messages
                    if message.role == "user" and message.body is not None]
        texts = [_navigation_text(message) for message in messages]
        signature = tuple((id(message), text) for message, text in zip(messages, texts))
        self._entries = list(zip(messages, texts))
        if signature != self._signature:
            self._signature = signature
            self._active = min(max(0, self._active), max(0, len(texts) - 1))
            self._hovered = -1
            self._hide_card()
        self._fit_rail()
        self._sync_active()
        if not self.has_entries:
            self._card.hide()
            self.hide()
            return
        parent = self.parentWidget()
        if parent is not None and transcript.isVisible():
            if not self.isVisible():
                self.show()
            rail_right = (parent.width() - ChatTranscript.HANDLE_RIGHT_GAP
                          - ChatTranscript.HANDLE_WIDTH - NAV_RAIL_EDGE_GAP)
            self.place(transcript.height(), rail_right)
            self.raise_()
        else:
            self.hide()

    def _fit_rail(self) -> None:
        count = len(self._entries)
        if count < 2:
            self.setFixedSize(0, 0)
            return
        self.setFixedSize(NAV_RAIL_WIDTH, count * self._spacing)
        self.update()

    def place(self, available_height: int, right_edge: int) -> None:
        """Place the rail beside the scrollbar and center it vertically."""
        if not self.has_entries:
            return
        available = max(80, available_height)
        spacing = min(NAV_ITEM_GAP, max(4, (available - 48) // len(self._entries)))
        if spacing != self._spacing:
            self._spacing = spacing
            self.setFixedSize(NAV_RAIL_WIDTH, len(self._entries) * spacing)
        height = self.height()
        y = max(12, (available_height - height) // 2)
        x = max(0, right_edge - self.width())
        self.move(x, y)
        self.raise_()

    def _index_at(self, y: int) -> int:
        if not self._entries:
            return -1
        index = int(y // max(1, self._spacing))
        return index if 0 <= index < len(self._entries) else -1

    def _sync_active(self, *_ignored) -> None:
        transcript = self._transcript
        if transcript is None or not self._entries:
            return
        bar = transcript.verticalScrollBar()
        active = 0
        if bar.maximum() > 0 and bar.value() >= bar.maximum() - 2:
            active = len(self._entries) - 1
        else:
            scanning = bar.value() + 12
            for index, (message, _text) in enumerate(self._entries):
                try:
                    top = message.mapTo(transcript.content, QPoint(0, 0)).y()
                except RuntimeError:
                    break
                if top <= scanning:
                    active = index
                else:
                    break
        if active != self._active:
            self._active = active
            self._card.set_active(active)
            self.update()

    def _show_card(self) -> None:
        if (not self._rail_hovered or not self.isVisible()
                or not 0 <= self._hovered < len(self._entries)):
            return
        index = self._hovered
        message, text = self._entries[index]
        self._card.set_preview(index, text, self._active, font=message._body_font())
        target = QRect(self.x(), self.y() + index * self._spacing,
                       self.width(), self._spacing)
        self._card.show_for(target)

    def _hide_card(self) -> None:
        self._show_timer.stop()
        self._card.hide()

    def _activate(self, index: int) -> None:
        if not (0 <= index < len(self._entries)):
            return
        message, _text = self._entries[index]
        self._active = index
        self._hovered = index
        self._card.set_active(index)
        self._transcript.scroll_to_message(message)
        self._hide_card()
        self.update()

    def hideEvent(self, event):
        self._rail_hovered = False
        self._hovered = -1
        self._hide_card()
        super().hideEvent(event)

    def mouseMoveEvent(self, event):
        self._rail_hovered = True
        index = self._index_at(int(event.position().y()))
        if index != self._hovered:
            self._hovered = index
            self.setCursor(Qt.CursorShape.PointingHandCursor if index >= 0
                           else Qt.CursorShape.ArrowCursor)
            self.update()
            if self._card.isVisible() and index >= 0:
                self._show_card()
        if index < 0:
            self._hide_card()
        if index >= 0 and not self._card.isVisible() and not self._show_timer.isActive():
            self._show_timer.start(80)
        super().mouseMoveEvent(event)

    def enterEvent(self, event):
        self._rail_hovered = True
        self._hovered = self._index_at(int(event.position().y()))
        self.update()
        if self._card.isVisible():
            self._show_card()
        elif self.has_entries:
            self._show_timer.start(80)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._rail_hovered = False
        self._hovered = -1
        self.update()
        self._hide_card()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            index = self._index_at(int(event.position().y()))
            if index >= 0:
                self._activate(index)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        if not self._entries:
            return
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            for index in range(len(self._entries)):
                middle = index * self._spacing + self._spacing / 2
                if index == self._active:
                    painter.setBrush(theme.token_color("ink") if theme.is_dark()
                                     else QColor(Qt.GlobalColor.black))
                    width = NAV_DASH_ACTIVE_W
                elif self._rail_hovered and index == self._hovered:
                    painter.setBrush(theme.token_color("muted"))
                    width = NAV_DASH_HOVER_W
                else:
                    painter.setBrush(theme.token_color("border_strong"))
                    width = NAV_DASH_W
                # Keep the right edge fixed as a hovered dash grows leftward.
                left = self.width() - NAV_DASH_RIGHT_INSET - width
                painter.drawRoundedRect(
                    QRectF(left, middle - NAV_DASH_H / 2, width, NAV_DASH_H), 1, 1)
