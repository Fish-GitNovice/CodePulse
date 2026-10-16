"""Native chat rows with inline elapsed time and observable tool activity."""
from __future__ import annotations

import json
import math
import re
import time
import weakref
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QFontMetricsF, QKeySequence, QLinearGradient, QPainter, QPainterPath, QPen, QTextBlockFormat, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QApplication, QFrame, QGraphicsOpacityEffect, QGridLayout, QHBoxLayout, QLabel, QLayout, QLineEdit, QPlainTextEdit, QPushButton,
    QScrollArea, QSizePolicy, QTextBrowser, QToolButton, QVBoxLayout, QWidget,
)
from PySide6.QtGui import QTextDocument, QTextFormat, QTextOption

from .agent import Phase
from .desktop_tools import tool_display
from . import desktop_theme as theme
from . import desktop_typography as typography
from .desktop_typography import BODY_SIZE, FONT_STACK, UI_SIZE, text_font
from .desktop_popup import POPUP_INK, POPUP_MARGIN, POPUP_MUTED, POPUP_RULE, WhitePopup


# 会真正改变**每条消息**长相的外观字段。其余字段（玻璃层不透明度、滚动条宽度）
# 只影响对话区这个容器，改动它们时不必遍历消息树逐条重排富文本。
MESSAGE_APPEARANCE_FIELDS = frozenset(
    {"theme", "chat_font_size", "chat_font_family", "bubble_opacity"}
)


def chat_font(size=BODY_SIZE, mono=False, *, family=None):
    return text_font(size, mono=mono, family=family)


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
    """Keep original timestamps; missing history must not look newly sent."""
    if created_at is not None:
        try:
            return datetime.fromtimestamp(created_at).strftime("%H:%M")
        except (TypeError, ValueError, OverflowError, OSError):
            return "--:--"
    clock = re.search(r"\b(?:[01]\d|2[0-3]):[0-5]\d\b", heading or "")
    return clock.group() if clock else "--:--" if historical else datetime.now().strftime("%H:%M")


def duration(seconds):
    seconds = max(0, int(seconds))
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return (f"{hours}小时 {minutes}分钟 {seconds}秒" if hours else
            f"{minutes}分钟 {seconds}秒" if minutes else f"{seconds}秒")


EDIT_TOOLS = {"write_file", "edit_file"}
CODE_HEADER_HEIGHT = 30

# 代码块语法高亮底色（对应 VS Code Light 风格，参考用户提供的截图）。
# 这里是"浅色档的字面量"，实际取色必须在绘制时过一遍 theme.color()——
# 写成模块级常量会在导入期冻死，主题切换时不会跟着变。
CODE_COLORS = {
    "keyword": "#a626a4",   # 关键字：紫
    "type": "#c18401",      # 类型/类名：橙
    "method": "#4078f2",    # 方法调用：蓝
    "number": "#986801",    # 数字：深橙
    "string": "#50a14f",    # 字符串：绿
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
MIN_FRAME_LINES = 4


def edit_stats(name, arguments) -> tuple[int, int]:
    """(+added, -removed) lines for a file-writing tool call, from its arguments.

    The row only needs an immediate figure; the post-turn card recomputes the
    authoritative totals against the checkpoint snapshot.
    """
    if name not in EDIT_TOOLS or not isinstance(arguments, dict):
        return 0, 0
    if name == "edit_file":
        old = str(arguments.get("old_string") or "")
        new = str(arguments.get("new_string") or "")
    else:
        old = ""
        new = str(arguments.get("content") or "")
    def lines(text):
        return text.count("\n") + int(bool(text) and not text.endswith("\n")) if len(text) > 30_000 else len(text.splitlines())
    return lines(new), lines(old)


class TextContextRow(QPushButton):
    def __init__(self, title, shortcut, parent):
        super().__init__(parent)
        self.title, self.shortcut = title, shortcut
        self.setAccessibleName(title)
        self.setFixedHeight(35)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self.isEnabled() and (self.underMouse() or self.hasFocus()):
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor("#f0f2f5"))
                painter.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 7, 7)
            painter.setFont(chat_font(14))
            painter.setPen(QColor(POPUP_INK if self.isEnabled() else "#a0a4aa"))
            painter.drawText(QRectF(11, 0, self.width()-22, self.height()),
                             Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.title)
            if self.shortcut:
                painter.setPen(QColor(POPUP_MUTED if self.isEnabled() else "#a0a4aa"))
                painter.drawText(QRectF(11, 0, self.width()-22, self.height()),
                                 Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, self.shortcut)


class TextContextPopup(WhitePopup):
    """A readable context menu on the translucent desktop surface."""

    def __init__(self, owner, actions):
        super().__init__(owner, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.setFixedWidth(236)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(POPUP_MARGIN+7, POPUP_MARGIN+7, POPUP_MARGIN+7, POPUP_MARGIN+7)
        layout.setSpacing(2)
        self.rows = []
        for title, shortcut, callback, enabled in actions:
            if self.rows and title in {"剪切", "全选"}:
                rule = QFrame(self)
                rule.setFixedHeight(1)
                theme.style_widget(rule, f"background: {POPUP_RULE}; border: none;", light=True)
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
    if link:
        actions.append(("复制链接地址", "", lambda: QApplication.clipboard().setText(link), True))
    if writable:
        actions.append(("粘贴", "Ctrl+V", editor.paste, bool(QApplication.clipboard().text())))
    actions.append(("全选", "Ctrl+A", editor.selectAll, bool(text)))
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

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.resized.emit()

    def paintEvent(self, event):
        # Each code range has its own content-sized surface under the text.
        if self._code_cards:
            painter = QPainter(self.viewport())
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            # 70% 不透明磨砂白底 + 浅描边：壁纸隐约透出。
            painter.setPen(QPen(theme.color(255, 255, 255, 150), 1.2))
            painter.setBrush(theme.color(255, 255, 255, 178))
            for rect in self._code_cards:
                painter.drawRoundedRect(rect, 16, 16)
            painter.end()
        if self._inline_codes:
            painter = QPainter(self.viewport())
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if theme.is_dark():
                painter.setPen(QPen(QColor(121, 157, 189, 85), .8))
                painter.setBrush(QColor(49, 75, 104, 190))
            else:
                # 浅色档跟代码块卡片同一支笔：磨砂白底 + 浅描边。
                painter.setPen(QPen(theme.color(255, 255, 255, 150), 1.2))
                painter.setBrush(theme.color(255, 255, 255, 178))
            for rect in self.inline_code_rects():
                # 圆角取短边一半以内即可接近胶囊形，跟 composer 芯片的圆润度一致。
                radius = min(rect.height()/2., 9.)
                painter.drawRoundedRect(rect, radius, radius)
            painter.end()
        super().paintEvent(event)

    def inline_code_rects(self):
        """Use laid-out lines so wrapped code chips follow the actual glyphs."""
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
                pad_x, pad_y = 6., 3.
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


class ToolRecord(QFrame):
    changed = Signal()

    def __init__(self, event, parent=None):
        super().__init__(parent)
        self.tool_id, self.name = event.tool_id, event.name
        self.arguments = {}
        self.output = ""
        self._deferred_content = None
        self.state = "requested"
        self.failed = False
        self.user_toggled = False
        self.added = 0
        self.removed = 0
        self._stats_deferred = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)
        # 胶囊样式：小圆点报状态（运行中暖色、完成灰、失败红），整行收成
        # 一颗圆角胶囊，与段落正文按发生顺序交错排布。
        self.dot = QLabel(self)
        self.dot.setStyleSheet(f"color:{typography.MUTED}; font-size:9px;")
        header.addWidget(self.dot, 0)
        self.toggle = QPushButton()
        self.toggle.setCheckable(True)
        self.toggle.setFixedHeight(26)
        self.toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggle.setStyleSheet(f"QPushButton {{ text-align:left; padding:0 8px; border:none; border-radius:13px; color:{typography.MUTED}; background:rgba(255,255,255,26); font-size:13px; }} QPushButton:hover {{ background:rgba(255,255,255,55); }}")
        self.toggle.toggled.connect(self._toggle)
        self.toggle.clicked.connect(self._user_toggle)
        header.addWidget(self.toggle, 1)
        self.stats = QLabel()
        self.stats.setTextFormat(Qt.TextFormat.RichText)
        self.stats.setStyleSheet("background:transparent; border:none; font-size:13px;")
        self.stats.hide()
        header.addWidget(self.stats, 0)
        layout.addLayout(header)
        self.details = QFrame()
        theme.style_widget(self.details, "QFrame { background:rgba(230,237,242,55); border:1px solid rgba(255,255,255,80); border-radius:10px; }")
        detail = QVBoxLayout(self.details)
        detail.setContentsMargins(10, 8, 10, 8)
        detail.setSpacing(5)
        self.kind = QLabel(tool_display(self.name)[1])
        self.kind.setStyleSheet(f"background:transparent; border:none; color:{typography.MUTED}; font-size:14px;")
        detail.addWidget(self.kind)
        self.content = ChatPlainTextEdit()
        self.content.setReadOnly(True)
        self.content.setFont(chat_font(14, mono=True))
        self.content.setStyleSheet(
            f"background:transparent; border:none; color:{typography.INK};"
            f" font-family:{typography.font_css(mono=True)};"
            f" font-weight:{typography.font_weight(mono=True)}; font-size:14px;")
        self.content.viewport().setAutoFillBackground(False)
        self.content.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        detail.addWidget(self.content)
        layout.addWidget(self.details)
        self.details.hide()
        self.update_event(event)

    def _toggle(self, checked):
        if checked and self._deferred_content is not None:
            output = self._deferred_content
            self._deferred_content = None
            self._set_content(self._format_arguments(), output)
        if checked and self._stats_deferred:
            self.added, self.removed = edit_stats(self.name, self.arguments)
            self._stats_deferred = False
        self.details.setVisible(checked)
        self._render_title()
        self.changed.emit()

    def _user_toggle(self):
        self.user_toggled = True

    def summary(self):
        value = (self.arguments.get("command") or self.arguments.get("path")
                 or self.arguments.get("pattern") or self.arguments.get("city")
                 or self.arguments.get("url") or "")
        if isinstance(value, (dict, list, tuple)):
            return "复杂参数"
        return " ".join(str(value)[:500].split())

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
        verb = tool_display(self.name)[0]
        prefix = {"requested": "准备", "start": "正在", "end": "已", "waiting": "等待授权 · ", "stopped": "已停止 · ", "failed": "执行失败 · "}[self.state]
        dot_color = {"requested": "#c98a26", "start": "#c98a26", "waiting": "#c98a26",
                     "failed": typography.ERROR}.get(self.state, typography.MUTED)
        self.dot.setStyleSheet(f"color:{dot_color}; font-size:9px;")
        title = prefix+verb
        summary = self.summary()
        if summary:
            title += "  "+summary
        width = max(100, self.width()-28)
        title = self.toggle.fontMetrics().elidedText(title, Qt.TextElideMode.ElideRight, width)
        self.toggle.setText(("▾  " if self.toggle.isChecked() else "▸  ")+title)
        self.toggle.setToolTip(self.summary() or self.name)
        self.toggle.setAccessibleName(prefix+verb)
        self._render_stats()

    def _render_stats(self):
        """Show the line delta of an edit on the right of its row."""
        if not self.added and not self.removed:
            self.stats.hide()
            return
        parts = []
        if self.added:
            parts.append(f'<span style="color:#2f7d43;">+{self.added}</span>')
        if self.removed:
            parts.append(f'<span style="color:#b4233b;">-{self.removed}</span>')
        self.stats.setText(" ".join(parts))
        self.stats.setToolTip(f"本次编辑片段：新增 {self.added} 行 / 删除 {self.removed} 行")
        self.stats.show()

    def update_event(self, event):
        if event.arguments:
            self.arguments = event.arguments
        self.state = event.phase.value
        result = event.result
        if result is not None:
            self.output = result.content
            self.failed = result.is_error
            if self.failed:
                self.state = "failed"
            self._stats_deferred = not self.toggle.isChecked() and self._arguments_are_large(self.arguments)
            if not self._stats_deferred:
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
        if event.phase == Phase.START:
            self.toggle.setChecked(True)
        self._render_title()
        self.changed.emit()

    def _set_content(self, arguments, output):
        if self.name == "bash" and output != "等待执行结果…":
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

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._render_title()


class ActivityPanel(QWidget):
    changed = Signal()
    elapsedChanged = Signal(str)

    def __init__(self, started=None, parent=None):
        super().__init__(parent)
        self.started = started
        self.running = started is not None
        self.elapsed = 0
        # 设置里的「显示耗时」开关（`Preferences.show_elapsed`）。关掉后不再显示
        # 「用时 X」，但**展开过程区的入口必须留着**，否则本轮的工具记录就点不开了。
        self.show_elapsed = True
        self.records = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(7)
        self.elapsed_label = QLabel(self)
        self.elapsed_label.setStyleSheet(f"color:{typography.MUTED}; font-size:14px;")
        self.elapsed_label.hide()
        self.summary_toggle = QPushButton(self)
        self.summary_toggle.setFixedHeight(28)
        self.summary_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.summary_toggle.setStyleSheet(f"QPushButton {{ text-align:left; padding:0; border:none; background:transparent; color:{typography.MUTED}; font-size:14px; }} QPushButton:hover {{ color:{typography.INK}; }}")
        self.summary_toggle.clicked.connect(self._toggle_history)
        self.summary_toggle.hide()
        layout.addWidget(self.summary_toggle)
        divider = self.divider = QFrame()
        divider.setFixedHeight(1)
        theme.style_widget(divider, "background:rgba(105,120,135,60); border:none;")
        layout.addWidget(divider)
        self.apply_layout()
        self.process_content = QWidget(self)
        process_layout = self._process_layout = QVBoxLayout(self.process_content)
        process_layout.setContentsMargins(0, 0, 0, 0)
        process_layout.setSpacing(7)
        # 思考过程：模型推理（reasoning / extended thinking）的实时展示区。
        # 风格刻意安静（弱化色 + 斜体），置于过程区最上方；本轮结束时随
        # process_content 一起收起，只在"用时 X"那行留下入口。
        self.reasoning_label = QLabel("思考过程", self)
        self.reasoning_label.setStyleSheet(f"color:{typography.MUTED}; font-size:13px;")
        self.reasoning_label.hide()
        process_layout.addWidget(self.reasoning_label)
        self._reasoning = ""
        self._reasoning_visible_length = 0
        # 过程流里的叙述段落：工具调用前写下的正文封存成一段，与工具胶囊按
        # 发生顺序交错排列——读到的就是「文字 → 做了什么 → 文字 → …」。
        self._runs = []
        self._runs_visible_length = 0
        # 思考区的 QTextBrowser 与展开按钮推迟到第一次真正用到时才建。
        # 恢复一页历史时，绝大多数助手回复没有思考，却要为每个面板白建两个
        # 控件——实测约占一页落屏成本的三分之一。
        self._reasoning_browser = None
        self._reasoning_expand_button = None
        self.phase_label = QLabel("正在连接模型…" if self.running else "工具记录")
        self.phase_label.setStyleSheet(f"color:{typography.MUTED}; font-size:14px;")
        self.phase_label.setWordWrap(True)
        process_layout.addWidget(self.phase_label)
        self.tools = QVBoxLayout()
        self.tools.setSpacing(5)
        process_layout.addLayout(self.tools)
        layout.addWidget(self.process_content)
        self.tick()

    # ── 过程区的重控件：第一次用到才建 ────────────────────────

    @property
    def reasoning(self):
        if self._reasoning_browser is None:
            self._build_reasoning_view()
        return self._reasoning_browser

    def _insert_after(self, anchor, widget):
        """把 ``widget`` 插到 ``anchor`` 之后，保持过程区固定的阅读顺序。

        思考区的浏览器与展开按钮是惰性建的，插进来的先后顺序不固定，所以位置
        按当前布局里已存在的锚点算，而不是写死索引——写死会让后插的那一半掉
        到 phase_label / 工具记录后面去。
        """
        index = self._process_layout.indexOf(anchor)
        self._process_layout.insertWidget(index + 1 if index >= 0 else 1, widget)

    def _build_reasoning_view(self):
        browser = ChatTextBrowser(self.process_content)
        browser.setFrameShape(QFrame.Shape.NoFrame)
        browser.setFont(chat_font(14))
        browser.setStyleSheet(f"font-size:14px; color:{typography.MUTED}; font-style:italic;")
        browser.setOpenExternalLinks(False)
        browser.setOpenLinks(False)
        browser.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        browser.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        browser.viewport().setAutoFillBackground(False)
        browser.document().setDocumentMargin(0)
        browser.document().documentLayout().documentSizeChanged.connect(self._fit_reasoning)
        browser.hide()
        self._insert_after(self.reasoning_label, browser)
        self._reasoning_browser = browser
        button = QPushButton("查看完整思考过程", self.process_content)
        button.setObjectName("expandHistoricalReasoning")
        button.clicked.connect(self._expand_reasoning)
        button.hide()
        self._insert_after(browser, button)
        self._reasoning_expand_button = button
        self._wrap_reasoning()

    def _wrap_reasoning(self):
        browser = self._reasoning_browser
        if browser is not None:
            browser.setLineWrapMode(QTextBrowser.LineWrapMode.FixedPixelWidth)
            browser.setLineWrapColumnOrWidth(max(100, self.width()-4))

    def _wrap_runs(self):
        """封存段落跟随过程区宽度换行（与正文同一套规则，只是宽度取面板的）。"""
        for run in self._runs:
            browser = run["browser"]
            browser.setLineWrapMode(QTextBrowser.LineWrapMode.FixedPixelWidth)
            browser.setLineWrapColumnOrWidth(max(100, self.width()-4))

    def _toggle_history(self):
        expanded = not self.process_content.isVisible()
        self.process_content.setVisible(expanded)
        self._refresh_summary(expanded)
        self.changed.emit()

    def apply_layout(self):
        self.divider.setVisible(not theme.is_dark())
        self.summary_toggle.setFixedHeight(20 if theme.is_dark() else 28)
        self.layout().setSpacing(4 if theme.is_dark() else 7)
        self.summary_toggle.setStyleSheet(
            f"QPushButton {{ text-align:left; padding:0; border:none; background:transparent;"
            f" color:{typography.MUTED}; font-size:{12 if theme.is_dark() else 14}px; }}"
            f"QPushButton:hover {{ color:{typography.INK}; }}")

    def set_show_elapsed(self, enabled) -> None:
        """设置里的「显示耗时」：只影响文案，不影响过程区的折叠入口。"""
        enabled = bool(enabled)
        if enabled == self.show_elapsed:
            return
        self.show_elapsed = enabled
        self._refresh_summary(self.process_content.isVisible())
        self.changed.emit()

    def _refresh_summary(self, expanded=False):
        arrow = "⌄" if expanded else "›"
        count = f"{len(self.records)}次操作" if self.records else ""
        if self.show_elapsed:
            self.summary_toggle.setText(f"用时 {duration(self.elapsed)}  {arrow}  {count}" if count
                                        else f"用时 {duration(self.elapsed)}  {arrow}")
        else:
            # 关掉耗时后，没有操作记录时也得留一句话，否则这一行会变成空白按钮。
            self.summary_toggle.setText(f"{count}  {arrow}" if count else f"查看过程  {arrow}")

    def seal_run(self, text, *, preview_limit=None):
        """把一段叙述封存进过程流，排在此刻已就位的工具记录之前。

        流式回复在工具调用前写下的文字先留在正文里；工具一出现就把这段文字
        从正文移到这里，正文清零、给工具之后的下一段叙述腾位。历史恢复走同
        一条路：每条带工具调用的历史消息都把累积的正文封存成一段。
        """
        if not text:
            return
        browser = ChatTextBrowser(self.process_content)
        browser.setFrameShape(QFrame.Shape.NoFrame)
        browser.setFont(chat_font())
        browser.setStyleSheet(f"font-size:{BODY_SIZE}px; color:{typography.INK};")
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
            style.setFont(chat_font())
            style.setForeground(theme.color(typography.INK))
            block = QTextBlockFormat()
            block.setLineHeight(BODY_SIZE+10, QTextBlockFormat.LineHeightTypes.FixedHeight.value)
            cursor.setBlockFormat(block)
            cursor.insertText(visible, style)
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
        return "\n\n".join(run["text"] for run in self._runs)

    def _expand_run(self, run):
        browser = run["browser"]
        browser.clear()
        cursor = browser.textCursor()
        style = QTextCharFormat()
        style.setFont(chat_font())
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
        height = max(22, math.ceil(browser.document().size().height())+4)
        if height != browser.height():
            browser.setFixedHeight(height)

    def add_reasoning(self, text, *, preview_limit=None):
        """追加一段模型推理文本；增量插入，避免长思考时每帧全量重排。"""
        if not text:
            return
        self._reasoning += text
        visible = text if preview_limit is None else text[:max(0, preview_limit-self._reasoning_visible_length)]
        self._reasoning_visible_length += len(visible)
        browser = self.reasoning  # 第一次用到才把浏览器与展开按钮建出来
        if len(visible) < len(text):
            self._reasoning_expand_button.show()
        if not visible:
            return
        cursor = browser.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText(visible, self._reasoning_format())
        browser.setTextCursor(cursor)
        if not self.reasoning_label.isVisible():
            self.reasoning_label.show()
        browser.show()
        self._fit_reasoning()
        self.changed.emit()

    def _expand_reasoning(self):
        browser = self.reasoning
        browser.clear()
        cursor = browser.textCursor()
        cursor.insertText(self._reasoning, self._reasoning_format())
        self._reasoning_expand_button.hide()
        self._fit_reasoning()
        self.changed.emit()

    @staticmethod
    def _reasoning_format():
        """思考文本的字符格式：弱化色 + 斜体，不依赖 QSS 是否透传到文档。"""
        style = QTextCharFormat()
        style.setForeground(theme.color(typography.MUTED))
        style.setFontItalic(True)
        return style

    def reset_reasoning(self):
        """流式重试（Event.reset_text）时清掉已渲染的推理，避免与重试后的思考重复。"""
        if not self._reasoning:
            return
        self._reasoning = ""
        self._reasoning_visible_length = 0
        if self._reasoning_browser is not None:
            self._reasoning_browser.clear()
            self._reasoning_browser.hide()
        self.reasoning_label.hide()
        if self._reasoning_expand_button is not None:
            self._reasoning_expand_button.hide()
        self.changed.emit()

    def has_reasoning(self):
        return bool(self._reasoning)

    def _fit_reasoning(self, *_):
        """思考区随内容长高，但封顶 360px：超长的推理改为内部滚动。"""
        browser = self._reasoning_browser
        if browser is None:
            return
        height = max(20, min(360, math.ceil(browser.document().size().height())+6))
        if height != browser.height():
            browser.setFixedHeight(height)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._wrap_runs()
        for run in self._runs:
            self._fit_run(run)
        self._wrap_reasoning()
        self._fit_reasoning()

    def tick(self):
        if self.running:
            self.elapsed = time.monotonic()-self.started
        self.elapsed_label.setText(("正在处理 " if self.running else "已处理 ")+duration(self.elapsed))
        self.elapsedChanged.emit(self.elapsed_label.text())

    def set_phase(self, phase):
        if self.running:
            text = phase+"…" if not phase.endswith(("…", "。")) else phase
            if text != self.phase_label.text() or self.phase_label.isHidden():
                self.phase_label.setText(text)
                self.phase_label.show()
                self.changed.emit()

    def tool_event(self, event):
        if event.phase == Phase.START:
            for previous in self.records.values():
                if previous.tool_id != event.tool_id and previous.state in {"end", "failed"} and not previous.user_toggled:
                    previous.toggle.setChecked(False)
        record = self.records.get(event.tool_id)
        if record is None:
            record = ToolRecord(event, self)
            self.records[event.tool_id] = record
            self.tools.addWidget(record)
            record.changed.connect(self.changed)
        else:
            record.update_event(event)
        self.changed.emit()

    def waiting(self, name):
        for record in reversed(list(self.records.values())):
            if record.name == name and record.state == "start":
                record.state = "waiting"
                record._render_title()
                break
        self.set_phase("等待工具授权")

    def finish(self, error="", stopped=False, elapsed_seconds=None):
        self.tick()
        self.running = False
        if elapsed_seconds is not None:
            self.elapsed = max(0, elapsed_seconds)
        self.tick()
        self.phase_label.setText("请求失败" if error else "已停止" if stopped else "")
        self.phase_label.setVisible(bool(error or stopped))
        for record in self.records.values():
            if record.state in {"requested", "start", "waiting"}:
                record.state = "stopped" if stopped else "failed"
                record.content.setPlainText(record.content.toPlainText().replace("等待执行结果…", "已停止，未收到执行结果" if stopped else "本轮结束，未收到执行结果"))
                record._render_title()
        self._refresh_summary()
        self.summary_toggle.show()
        self.process_content.hide()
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
        # 惰性控件还没建就等于「没有内容」，不要为了取文本把它们造出来。
        reasoning = self._reasoning_browser.toPlainText() if self._reasoning_browser is not None else ""
        return "\n".join([self.elapsed_label.text() if self.started is not None else "", reasoning, self.sealed_text(), self.phase_label.text()]+[record.name+"\n"+record.content.toPlainText() for record in self.records.values()])


class MessageAction(QPushButton):
    """Quiet vector actions, with clipboard confirmation while hovered."""
    def __init__(self, action, parent=None):
        super().__init__(parent)
        self.action = action
        self.copied = False
        self.setFixedSize(28, 28)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        title = {"edit": "编辑消息", "pin": "标记消息"}.get(action, "复制消息")
        self.setToolTip(title)
        self.setAccessibleName(title)
        self._confirmation = QTimer(self)
        self._confirmation.setSingleShot(True)
        self._confirmation.timeout.connect(self._reset)

    def _reset(self):
        self.copied = False
        self.setToolTip("复制消息")
        self.update()

    def confirm_copy(self):
        self.copied = True
        self.setToolTip("已复制")
        self._confirmation.start(1600)
        self.update()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self.underMouse() and self.isEnabled():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.color(255, 255, 255, 70))
                painter.drawRoundedRect(QRectF(self.rect()), 8, 8)
            painter.translate(14, 14)
            scale = .6 if self.action == "pin" else .8
            painter.scale(scale, scale)
            painter.translate(-14, -14)
            painter.setPen(QPen(theme.color(typography.INK if self.isEnabled() else typography.MUTED), 1.15))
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


class UserBubble(QWidget):
    """Borderless user message, with actions rendered outside the bubble."""

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(QPen(QColor(116, 160, 171, 90), 1) if theme.is_dark() else QPen(Qt.PenStyle.NoPen))
            alpha = round(255 * getattr(self, "opacity", 50) / 100)
            painter.setBrush(QColor(46, 72, 85, alpha) if theme.is_dark() else theme.color(231, 242, 252, alpha))
            radius = 12 if theme.is_dark() else 18
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), radius, radius)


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
            area = QRectF(self.rect()).adjusted(2, 2, -2, -2)
            painter.setPen(QPen(theme.color(70, 107, 146, 36), 4))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(area, 16, 16)
            top, bottom, border = self.surface_colors()
            if self.stays_light:
                # 深色档的近白分量会被规则映射成深灰，这里要的是"就是白的"。
                top, bottom, border = QColor(*top), QColor(*bottom), QColor(*border)
            else:
                top, bottom, border = theme.color(*top), theme.color(*bottom), theme.color(*border)
            surface = QLinearGradient(0, 0, 0, self.height())
            surface.setColorAt(0, top)
            surface.setColorAt(1, bottom)
            painter.setBrush(surface)
            painter.setPen(QPen(border, 1))
            painter.drawRoundedRect(area, 16, 16)


class TurnSummaryCard(MessageSurface):
    """Post-turn change summary: 已编辑 N 个文件 +A -D, with 撤销 / 查看变更."""

    undoRequested = Signal()
    diffRequested = Signal(object)
    stays_light = True  # 固定白卡：深色档也保持白底深字，不被主题映射成深灰

    def __init__(self, files, parent=None):
        super().__init__("assistant")
        self.files = list(files)
        added = sum(item[1] for item in self.files)
        removed = sum(item[2] for item in self.files)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 9, 12, 9)
        layout.setSpacing(10)
        self.heading = QLabel(f"已编辑 {len(self.files)} 个文件")
        self.heading.setStyleSheet(f"background:transparent; border:none; color:{typography.LIGHT_INK}; font-size:14px;")
        layout.addWidget(self.heading)
        self.stats = QLabel()
        self.stats.setTextFormat(Qt.TextFormat.RichText)
        parts = []
        if added:
            parts.append(f'<span style="color:#2f7d43;">+{added}</span>')
        if removed:
            parts.append(f'<span style="color:#b4233b;">-{removed}</span>')
        self.stats.setText(" ".join(parts))
        self.stats.setStyleSheet("background:transparent; border:none; font-size:13px;")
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
        " font-size: 13px; color: #2b3444; background: rgba(255,255,255,190); }"
        "QPushButton:hover { background: #ffffff; }"
    )
    button.clicked.connect(callback)
    return button


class ChatMessage(QWidget):
    changed = Signal()
    editRequested = Signal(object)
    undoRequested = Signal()
    diffRequested = Signal(object)

    def __init__(self, role, heading, parent=None, *, created_at=None, history_index=None, historical=False, literal=False):
        super().__init__(parent)
        self.role = role
        # Command output and notices must keep literal columns, so they skip
        # Markdown rendering even though they share this row type.
        self.literal = literal
        self.history_index = history_index
        # Streaming Markdown run: raw text plus the document range it occupies.
        self._md_text = ""
        self._md_start = None
        self._md_end = None
        self._full_body_text = None
        self.body_expand_button = None
        self.clock = message_clock(created_at, heading, historical=historical)
        self.activity = None
        self.summary_card = None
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
        if role == "user":
            row.addStretch()
        self.column = QWidget()
        self.column_layout = QVBoxLayout(self.column)
        margins = (0, 0, 0, 0) if role == "user" else (8, 10, 8, 8)
        self.column_layout.setContentsMargins(*margins)
        self.column_layout.setSpacing(8)
        self.heading = QLabel("", self.column)
        self.heading.setTextFormat(Qt.TextFormat.PlainText)
        self.heading.setStyleSheet(f"color:{typography.MUTED}; font-size:14px;")
        self.heading.setAlignment(Qt.AlignmentFlag.AlignRight if role == "user" else Qt.AlignmentFlag.AlignLeft)
        self.heading.hide()
        self.body = ChatTextBrowser()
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
        self.body.setFont(chat_font())
        self.body.setStyleSheet(
            f"font-family:{typography.font_css(self.font_family)};"
            f" font-weight:{typography.font_weight(self.font_family)};"
            f" font-size:{self.font_size}px; color:{typography.INK};")
        cursor = self.body.textCursor()
        block = QTextBlockFormat()
        block.setAlignment(Qt.AlignmentFlag.AlignLeft)
        block.setLineHeight(self.font_size+10, QTextBlockFormat.LineHeightTypes.FixedHeight.value)
        cursor.setBlockFormat(block)
        self.body.setTextCursor(cursor)
        self.body.document().documentLayout().documentSizeChanged.connect(self._fit_body)
        self._code_buttons = []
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
            # 上下留白比左右小一档：正文行盒本身已有 26px 行高（16px 字号），
            # 再给 8px 会显得"字被泡在框里"（单行气泡 46px）。5px 实测 40px，
            # 与文字最协调；要更紧可降到 4px。
            bubble_layout.setContentsMargins(16, 5, 16, 5)
            bubble_layout.addWidget(self.body)
            self.column_layout.addWidget(self.user_bubble)
        else:
            self.column_layout.addWidget(self.body)
        self.body.hide()
        # A stable footer follows the message content in both themes.
        self.footer_slot = QWidget()
        self.footer_slot.setFixedHeight(28)
        slot = QVBoxLayout(self.footer_slot)
        slot.setContentsMargins(0, 0, 0, 0)
        self.footer = QWidget()
        footer = QHBoxLayout(self.footer)
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(4)
        if role == "user":
            footer.addStretch()
        self.time_label = QLabel(self.clock)
        self.time_label.setTextFormat(Qt.TextFormat.PlainText)
        self.time_label.setFont(chat_font(12))
        self.time_label.setStyleSheet(f"color:{typography.MUTED}; font-size:12px;")
        self.time_label.setToolTip("时间未记录" if self.clock == "--:--" else "消息时间")
        footer.addWidget(self.time_label)
        self.edit_button = MessageAction("edit") if role == "user" else None
        if self.edit_button is not None:
            self.edit_button.clicked.connect(lambda: self.editRequested.emit(self))
            # Keep the existing edit callback for integrations. This footer's
            # current scope is only timestamp and copy.
            self.edit_button.setParent(self.footer)
            self.edit_button.hide()
        self.copy_button = MessageAction("copy")
        self.copy_button.clicked.connect(self._copy)
        footer.addWidget(self.copy_button)
        if role != "user":
            footer.addStretch()
        slot.addWidget(self.footer)
        self.footer.show()
        self.column_layout.addWidget(self.footer_slot)
        row.addWidget(self.column)
        if role != "user":
            row.addStretch()
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self._apply_layout()

    def _apply_layout(self):
        dark = theme.is_dark()
        margins = (0, 10, 0, 8) if self.role == "assistant" else (0, 0, 0, 0)
        self.column_layout.setContentsMargins(*margins)
        self.column_layout.setSpacing(8)
        self.time_label.setStyleSheet(f"color:{typography.MUTED}; font-size:12px;")
        self.time_label.show()
        self.footer.show()
        self.row_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        if self.user_bubble:
            self.user_bubble.layout().setContentsMargins(*(12, 2, 12, 2) if dark else (16, 5, 16, 5))
        if self.activity:
            self.activity.apply_layout()

    def set_images(self, images):
        if not images:
            return
        from .desktop_attachments import image_pixmap, preview_image
        from PySide6.QtGui import QIcon
        self.image_strip = QWidget()
        layout = QGridLayout(self.image_strip)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        for image in images:
            thumbnail = QPushButton()
            thumbnail.setFixedSize(64, 52)
            thumbnail.setIcon(QIcon(image_pixmap(image)))
            thumbnail.setIconSize(QSize(60, 46))
            thumbnail.setToolTip(image.name + " · 点击预览")
            thumbnail.setCursor(Qt.CursorShape.PointingHandCursor)
            theme.style_widget(thumbnail, "border:none; border-radius:8px; background:rgba(255,255,255,75);")
            thumbnail.clicked.connect(lambda _checked=False, image=image: preview_image(image, self))
            self.image_thumbnails.append(thumbnail)
            layout.addWidget(thumbnail, 0, len(self.image_thumbnails)-1)
        target = self.user_bubble.layout() if self.user_bubble is not None else self.column_layout
        target.insertWidget(0, self.image_strip)
        if self._available_width:
            self.set_width(self._available_width)
        self.changed.emit()

    def _body_font(self):
        return chat_font(self.font_size, family=self.font_family)

    def apply_appearance(self, preferences, fields=None):
        """把一份外观落到这条消息上。

        `fields` = 本次**真正改动**的外观字段（`None` / 含 `theme` = 全部重来）。
        以前无条件走完整路径：布局 + 气泡 + 字号重排——于是"拖玻璃不透明度"这种跟
        消息毫不相干的调节，也会把每条消息的富文本重排一遍，这才是滑动卡顿的根。
        现在分档：只有字体类字段才碰文本，气泡类只改气泡，其余直接返回。
        """
        full = fields is None or "theme" in fields
        fonts = full or bool(fields & {"chat_font_size", "chat_font_family"})
        bubbles = full or "bubble_opacity" in fields
        if full:
            # 布局只跟主题（深浅档的边距）有关，非主题改动不必重算。
            self._apply_layout()
        self._show_elapsed = preferences.show_elapsed
        if self.activity is not None:
            self.activity.set_show_elapsed(self._show_elapsed)
        if bubbles and self.user_bubble is not None:
            self.user_bubble.opacity = preferences.bubble_opacity
            self.user_bubble.update()
        if not fonts:
            return
        if self.font_size == preferences.chat_font_size and self.font_family == preferences.chat_font_family:
            if self._available_width:
                self.set_width(self._available_width)
            return
        self.font_size = preferences.chat_font_size
        self.font_family = preferences.chat_font_family
        with self._defer_document_work():
            self.body.setFont(self._body_font())
            self.body.setStyleSheet(
                f"font-family:{typography.font_css(self.font_family)};"
                f" font-weight:{typography.font_weight(self.font_family)};"
                f" font-size:{self.font_size}px; color:{typography.INK};")
            cursor = QTextCursor(self.body.document())
            cursor.select(QTextCursor.SelectionType.Document)
            style = QTextCharFormat()
            style.setProperty(QTextFormat.Property.FontPixelSize, self.font_size)
            cursor.mergeCharFormat(style)
            # Keep code spans monospace and existing bold/italic/error colours.
            self._normalize_text_fonts(0, self.body.document().characterCount()-1)
            cursor.select(QTextCursor.SelectionType.Document)
            line = QTextBlockFormat()
            line.setLineHeight(self.font_size+10, QTextBlockFormat.LineHeightTypes.FixedHeight.value)
            cursor.mergeBlockFormat(line)
        if self._available_width:
            self.set_width(self._available_width)
        self._fit_body()

    def copy_text(self):
        return (self._full_body_text if self._full_body_text is not None else self.body.toPlainText()) or (
            self.activity.sealed_text() if self.activity else "")

    def set_body_preview(self, full_text):
        """Keep a long historical answer available without laying it out on open."""
        self._full_body_text = full_text
        if self.body_expand_button is None:
            button = QPushButton("查看全文", self.column)
            button.setObjectName("expandHistoricalMessage")
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            theme.style_widget(button, "QPushButton { border:0; color:#397bb6; text-align:left; padding:4px 0; background:transparent; }")
            button.clicked.connect(self.expand_body)
            self.column_layout.insertWidget(self.column_layout.indexOf(self.footer_slot), button)
            self.body_expand_button = button
        self._refresh_footer()
        self.changed.emit()

    def expand_body(self):
        if self._full_body_text is None:
            return
        full_text = self._full_body_text
        self.reset_body()
        self.append(full_text)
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
        self.time_label.setText(self.clock)
        self.time_label.setToolTip("时间未记录" if self.clock == "--:--" else "消息时间")
        self.time_label.show()
        self.copy_button.setEnabled(bool(self.copy_text()))

    def set_timestamp(self, created_at):
        self.clock = message_clock(created_at, historical=True)
        self._refresh_footer()
        if self._available_width:
            self.set_width(self._available_width)

    def set_width(self, available):
        self._available_width = available
        self.row_layout.setContentsMargins(0, 0, 0, 0)
        # The row spans the composer; the content column only takes what it
        # needs. Keep long user bubbles narrower while retaining right alignment.
        available = max(1, available)
        limit = min(available, max(200, round(available*.85))) if self.role == "user" else available
        column_margins = self.column_layout.contentsMargins()
        padding = column_margins.left()+column_margins.right()
        if self.user_bubble is not None:
            bubble_margins = self.user_bubble.layout().contentsMargins()
            padding += bubble_margins.left()+bubble_margins.right()
        # A short user bubble uses equal layout margins on both sides. The
        # extra width is only useful for assistant content; on a user bubble
        # it becomes four empty pixels entirely to the right of the text.
        width = max(40, natural_text_width(self.body)+padding+(0 if self.role == "user" else 4))
        if self.image_strip is not None:
            count = len(self.image_thumbnails)
            width = max(width, count*64+max(0, count-1)*6+padding)
        if self.activity is not None:
            width = max(width, self._activity_width()+column_margins.left()+column_margins.right())
        if self.summary_card is not None:
            width = max(width, self.summary_card.sizeHint().width())
        for button in self._code_buttons:
            if not button.isHidden():
                width = max(width, button.sizeHint().width()+60+padding)
        width = max(width, self.footer.sizeHint().width())
        width = min(limit, width)
        self.column.setFixedWidth(width)
        if self.image_strip is not None:
            self._reflow_images(max(1, width-padding))
        self.body.setLineWrapMode(QTextBrowser.LineWrapMode.FixedPixelWidth)
        self.body.setLineWrapColumnOrWidth(max(1, width-padding))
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
        width = 0
        for widget in (activity.elapsed_label, activity.summary_toggle):
            if not widget.isHidden():
                width = max(width, widget.sizeHint().width())
        if not activity.process_content.isHidden():
            for widget in (activity.reasoning_label, activity.phase_label):
                if not widget.isHidden():
                    width = max(width, widget.fontMetrics().horizontalAdvance(widget.text())+4)
            # 直接看惰性控件本身：没建出来就是没内容，别为了量宽度把它们造出来。
            for browser in [activity._reasoning_browser]+[run["browser"] for run in activity._runs]:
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
        height = max(20, math.ceil(self.body.document().size().height())+4)
        if height != self.body.height():
            self.body.setFixedHeight(height)
            self.changed.emit()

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
        if self.literal or tag != "assistant" or self.role != "assistant":
            self._append_plain(text, tag)
        else:
            with self._defer_document_work():
                self._append_markdown(text)
        self.body.show()
        if self._available_width:
            self.set_width(self._available_width)
        self._fit_body()
        self._refresh_footer()
        self.changed.emit()

    def reset_body(self):
        """Drop the rendered text and the Markdown run it belonged to."""
        self.body.clear()
        self._full_body_text = None
        self._md_text = ""
        self._md_start = None
        self._md_end = None
        for button in self._code_buttons:
            button.hide()
        self.body._inline_codes = ()
        self.body._code_cards = ()

    def _cursor_at_end(self, *, right=False):
        cursor = self.body.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        block = QTextBlockFormat()
        block.setAlignment(Qt.AlignmentFlag.AlignRight if right else Qt.AlignmentFlag.AlignLeft)
        block.setLineHeight(self.font_size+10, QTextBlockFormat.LineHeightTypes.FixedHeight.value)
        cursor.setBlockFormat(block)
        return cursor

    def _append_plain(self, text, tag):
        # Notices and command output keep literal columns, so they end any
        # Markdown run that was streaming above them.
        self._md_text = ""
        self._md_start = None
        self._md_end = None
        cursor = self._cursor_at_end()
        style = QTextCharFormat()
        if tag == "command":
            style.setFont(chat_font(UI_SIZE, mono=True))
            style.setForeground(theme.color(typography.INK))
        elif tag == "meta":
            style.setFont(chat_font(UI_SIZE))
            style.setForeground(theme.color(typography.MUTED))
        elif tag == "error":
            style.setFont(chat_font(UI_SIZE))
            style.setForeground(theme.color(typography.ERROR))
        else:
            style.setFont(self._body_font())
            style.setForeground(theme.color(typography.INK))
        cursor.insertText(text, style)
        self.body.setTextCursor(cursor)

    def _append_markdown(self, text):
        """Re-render the whole Markdown run: constructs can span stream deltas."""
        document = self.body.document()
        if self._md_start is None:
            cursor = self.body.textCursor()
            cursor.movePosition(QTextCursor.MoveOperation.End)
            self._md_start = self._md_end = cursor.position()
        editor = QTextCursor(document)
        editor.setPosition(self._md_start)
        editor.setPosition(self._md_end, QTextCursor.MoveMode.KeepAnchor)
        editor.removeSelectedText()
        editor.setPosition(self._md_start)
        editor.insertFragment(self._markdown_fragment(self._with_hard_breaks(self._md_text + text)))
        self._md_text += text
        self._md_end = editor.position()
        self._style_markdown(self._md_start, self._md_end)
        cursor = QTextCursor(document)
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

    def _markdown_fragment(self, text):
        scratch = QTextDocument()
        scratch.setDefaultFont(self._body_font())
        scratch.setMarkdown(text)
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
        self._highlight_code_blocks(self._code_block_ranges(document=scratch), document=scratch)
        source = QTextCursor(scratch)
        source.select(QTextCursor.SelectionType.Document)
        return source.selection()

    def _style_markdown(self, start, end):
        """Use the selected text face without losing Markdown emphasis or code."""
        if end <= start:
            return
        cursor = QTextCursor(self.body.document())
        cursor.setPosition(start)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        block = QTextBlockFormat()
        block.setAlignment(Qt.AlignmentFlag.AlignLeft)
        block.setLineHeight(self.font_size+10, QTextBlockFormat.LineHeightTypes.FixedHeight.value)
        cursor.mergeBlockFormat(block)
        # Text colour, families and syntax colours already arrived with the
        # fragment (see `_markdown_fragment`); only block formats stay live.
        ranges = self._code_block_ranges()
        framed = self._framed_ranges(ranges)
        # Even short fences imported as <pre> must wrap instead of clipping.
        for begin, finish in ranges:
            cursor = QTextCursor(self.body.document())
            cursor.setPosition(begin)
            cursor.setPosition(finish-1, QTextCursor.MoveMode.KeepAnchor)
            wrapping = QTextBlockFormat()
            wrapping.setNonBreakableLines(False)
            cursor.mergeBlockFormat(wrapping)
        # 缩进/防裁折行只给真围栏块；行内代码独占行不上框也不动布局。
        self._wrap_code_blocks(framed)
        self._refresh_code_overlays()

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
                    ranges.append((max(start, fragment.position()),
                                   min(end, fragment.position()+fragment.length()),
                                   code, fmt.fontWeight()))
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
            font = chat_font(self.font_size, mono=code, family=self.font_family)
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
            code_line = True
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
        return runs

    def _fence_contents(self, *, include_open=False):
        """从 markdown 源里取出 ``` 围栏的内容行，按出现顺序返回。

        只有闭合的围栏才算：尾部未闭合的（流式进行中）不返回。
        """
        regions, current = [], None
        for line in self._md_text.splitlines():
            if line.lstrip().startswith(("```", "~~~")):
                if current is None:
                    current = []
                else:
                    regions.append(current)
                    current = None
                continue
            if current is not None:
                current.append(line)
        if include_open and current is not None:
            regions.append(current)
        return regions

    def _framed_ranges(self, ranges=None):
        """够格上框的代码块：内容必须真的来自一个 ``` 围栏，且行数够多。

        按字体找出的"整行等宽"段落里混着行内代码独占一行的情况
        （比如 `javac xxx`、`java xxx` 这类命令），它们不是完整代码；
    另外 `javac ...` 两三行的命令提示就算被模型包进围栏，也不值得上框——
        只有达到 MIN_FRAME_LINES 行的才算"完整的代码"。
        """
        if ranges is None:
            ranges = self._code_block_ranges()
        document = self.body.document()
        regions = self._fence_contents()
        used = [False] * len(regions)
        framed = []
        for begin, finish in ranges:
            lines = []
            block = document.findBlock(begin)
            while block.isValid() and block.position() < finish:
                lines.append(block.text().rstrip())
                block = block.next()
            if len(lines) < MIN_FRAME_LINES:
                continue
            for index, content in enumerate(regions):
                if used[index]:
                    continue
                if [line.rstrip() for line in content] == lines:
                    used[index] = True
                    framed.append((begin, finish))
                    break
        return framed

    def _wrap_code_blocks(self, ranges):
        """代码块留出卡片内边距；圆角底色由 ChatTextBrowser.paintEvent 绘制。

        markdown 导入的代码块带 nonBreakableLines（<pre> 语义），长行不会折、
        直接被右边界裁掉——这里显式关掉，让它按正文宽度折行。
        """
        document = self.body.document()
        for begin, finish in ranges:
            probe = document.findBlock(begin)
            if not probe.isValid():
                continue
            first_position = probe.position()
            last_position = first_position
            while probe.isValid() and probe.position() < finish:
                last_position = probe.position()
                probe = probe.next()
            # 整段一次 merge：早年逐行 merge 时每一行都让文档重排一次
            # （图书馆那条会话实测 652 行 ≈ 344ms）。首行/末行的页眉留白
            # 仍然是单块 merge，保持原样。
            run = QTextCursor(document)
            run.setPosition(first_position)
            run.setPosition(max(first_position, finish-1), QTextCursor.MoveMode.KeepAnchor)
            layout = QTextBlockFormat()
            layout.setLeftMargin(10)
            layout.setRightMargin(10)
            layout.setNonBreakableLines(False)
            run.mergeBlockFormat(layout)
            header = QTextCursor(document)
            header.setPosition(first_position)
            top = QTextBlockFormat()
            # Keep the copy action above code, rather than over its
            # first line when the card is compact.
            top.setTopMargin(CODE_HEADER_HEIGHT+8)
            header.mergeBlockFormat(top)
            footer = QTextCursor(document)
            footer.setPosition(last_position)
            bottom = QTextBlockFormat()
            bottom.setBottomMargin(8)
            footer.mergeBlockFormat(bottom)

    def _highlight_code_blocks(self, ranges, *, document=None):
        """轻量语法高亮：关键字/类型/方法/数字/字符串/注释，按块逐行上色。"""
        if document is None:
            document = self.body.document()
        # 每次绘制都重新取色：主题可能在两次渲染之间被切换过。
        palette = {kind: theme.color(value) for kind, value in CODE_COLORS.items()}
        for begin, finish in ranges:
            block = document.findBlock(begin)
            while block.isValid() and block.position() < finish:
                text = block.text()
                offset = block.position()
                for match in CODE_TOKEN_RE.finditer(text):
                    kind = match.lastgroup
                    color, italic = None, False
                    if kind == "comment":
                        color, italic = palette["comment"], True
                    elif kind == "string":
                        color = palette["string"]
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
                    if italic:
                        style.setFontItalic(True)
                    cursor.mergeCharFormat(style)
                block = block.next()

    def _refresh_code_overlays(self, *_):
        """维护每个代码块右上角的「复制」悬浮按钮的位置与显隐。"""
        if self._defer_depth:
            self._overlays_dirty = True
            return
        ranges = self._framed_ranges(self._code_block_ranges())
        viewport = self.body.viewport()
        while len(self._code_buttons) < len(ranges):
            button = QToolButton(viewport)
            button.setText("复制")
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            theme.style_widget(
                button,
                "QToolButton { background: rgba(255,255,255,232); border: 1px solid #b9cfe6;"
                " border-radius: 9px; color: #23456a; font-size: 11px; padding: 2px 9px; }"
                "QToolButton:hover { border-color: #5d9bdb; background: white; }")
            button.clicked.connect(lambda _checked=False, b=button: self._copy_code_block(b))
            self._code_buttons.append(button)
        document = self.body.document()
        cards = []
        for index, button in enumerate(self._code_buttons):
            if index >= len(ranges):
                button.hide()
                continue
            begin, finish = ranges[index]
            reader = QTextCursor(document)
            reader.setPosition(begin)
            reader.setPosition(finish - 1, QTextCursor.MoveMode.KeepAnchor)
            button._code_text = reader.selectedText().replace("\u2029", "\n")
            anchor = QTextCursor(document)
            anchor.setPosition(begin)
            button.adjustSize()
            first = document.findBlock(begin)
            if first.isValid():
                # 卡片底边按块尾（折行后的最后一行）算，末块折行时不缺高度。
                top_line = self.body.cursorRect(QTextCursor(first))
                tail = QTextCursor(document)
                tail.setPosition(finish - 1)
                bottom_line = self.body.cursorRect(tail)
                y0 = top_line.y() - CODE_HEADER_HEIGHT - 7
                y1 = bottom_line.y() + bottom_line.height() + 7
                content_right = 0.
                block = first
                while block.isValid() and block.position() < finish:
                    origin = document.documentLayout().blockBoundingRect(block).topLeft()
                    layout = block.layout()
                    for line_index in range(layout.lineCount()):
                        line = layout.lineAt(line_index)
                        content_right = max(content_right, origin.x()+line.x()+line.naturalTextWidth())
                    block = block.next()
                width = min(max(1, viewport.width()-4),
                            max(button.width()+24, math.ceil(content_right)+10))
                card = QRectF(2, y0, width, y1-y0)
                cards.append(card)
                button.move(max(4, round(card.right())-button.width()-12), round(card.top())+6)
                button.show()
                button.raise_()
        self.body._code_cards = cards
        inline = []
        code_runs = self._code_block_ranges()
        fenced_text = ["\n".join(lines).strip() for lines in self._fence_contents(include_open=True)]
        fenced = []
        for begin, finish in code_runs:
            reader = QTextCursor(document)
            reader.setPosition(begin)
            reader.setPosition(finish-1, QTextCursor.MoveMode.KeepAnchor)
            if reader.selectedText().replace("\u2029", "\n").strip() in fenced_text:
                fenced.append((begin, finish))
        block = document.firstBlock()
        while block.isValid():
            iterator = block.begin()
            while not iterator.atEnd():
                fragment = iterator.fragment()
                if fragment.isValid() and fragment.charFormat().fontFixedPitch():
                    begin, end = fragment.position(), fragment.position()+fragment.length()
                    if not any(first <= begin < last for first, last in fenced):
                        inline.append((begin, end))
                iterator += 1
            block = block.next()
        self.body._inline_codes = inline
        self.body.viewport().update()

    def _copy_code_block(self, button):
        text = getattr(button, "_code_text", "")
        if not text:
            return
        QApplication.clipboard().setText(text)
        button.setText("已复制 ✓")
        button.adjustSize()
        self._refresh_code_overlays()
        QTimer.singleShot(1200, button, lambda: (button.setText("复制"), button.adjustSize(), self._refresh_code_overlays()))

    def add_activity(self, started=None):
        if self.activity is None:
            self.activity = ActivityPanel(started, self.column)
            self.activity.set_show_elapsed(self._show_elapsed)
            self.activity.changed.connect(self._refresh_content_width)
            self.activity.changed.connect(self._refresh_footer)
            self.activity.elapsedChanged.connect(self._refresh_footer)
            self.activity.elapsedChanged.connect(self._refresh_content_width)
            self.column_layout.insertWidget(0, self.activity)
            self._refresh_footer()
            if self._available_width and not self.defer_width:
                self.set_width(self._available_width)
        return self.activity

    def add_change_summary(self, files):
        """Append the post-turn 已编辑 N 个文件 card below the answer."""
        card = TurnSummaryCard(files, self.column)
        card.undoRequested.connect(self.undoRequested)
        card.diffRequested.connect(self.diffRequested)
        self.column_layout.insertWidget(self.column_layout.indexOf(self.footer_slot), card)
        self.summary_card = card
        if self._available_width and not self.defer_width:
            self.set_width(self._available_width)
        self.changed.emit()
        return card


class ChatTranscript(QScrollArea):
    SCROLL_GAP = 16
    editRequested = Signal(object)
    undoRequested = Signal()
    diffRequested = Signal(object)
    loadEarlierRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.messages = []
        self.appearance = None
        self.current = None
        self.busy = False
        self.follow_bottom = True
        self._restore_depth = 0
        self._laid_out_width = None
        self._scroll_timer = QTimer(self)
        self._scroll_timer.setSingleShot(True)
        self._scroll_timer.timeout.connect(self._scroll_bottom)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setViewportMargins(0, 0, self.SCROLL_GAP, 0)
        # 常驻透明滚动槽：无论是否出现滚动内容，气泡可用宽度都保持不变。
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        theme.style_widget(
            self.verticalScrollBar(),
            "QScrollBar:vertical { background:transparent; width:20px; margin:13px 0; }"
            "QScrollBar::handle:vertical { background:rgba(126,143,160,95); border-radius:6px;"
            " min-height:50px; margin:0 4px; }"
            "QScrollBar::handle:vertical:hover { background:rgba(126,143,160,140); }"
        )
        self.viewport().setAutoFillBackground(False)
        self.edge_fade = QGraphicsOpacityEffect(self.viewport())
        self.edge_fade.setOpacity(1.)
        self.edge_fade.setEnabled(False)
        self.viewport().setGraphicsEffect(self.edge_fade)
        self.content = QWidget()
        self.rows = QVBoxLayout(self.content)
        self.rows.setContentsMargins(0, 88, 0, 8)
        self.rows.setSpacing(23)
        self.rows.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.rows.setSizeConstraint(QLayout.SizeConstraint.SetMinAndMaxSize)
        self.more_button = QPushButton("加载更早消息", self.content)
        self.more_button.setObjectName("loadEarlierMessages")
        self.more_button.setCursor(Qt.CursorShape.PointingHandCursor)
        theme.style_widget(self.more_button, "QPushButton { border:0; color:#397bb6; padding:8px; background:transparent; }")
        self.more_button.clicked.connect(self.loadEarlierRequested.emit)
        self.rows.addWidget(self.more_button)
        self.more_button.hide()
        self.setWidget(self.content)
        self.content.setAutoFillBackground(False)
        self.verticalScrollBar().valueChanged.connect(self._scroll_changed)
        self.verticalScrollBar().rangeChanged.connect(self._schedule_scroll)
        self._apply_layout()

    def _apply_layout(self):
        self.rows.setContentsMargins(0, 16 if theme.is_dark() else 88, 0, 12 if theme.is_dark() else 8)
        self.rows.setSpacing(24 if theme.is_dark() else 23)

    def _scroll_changed(self, value):
        if self._restore_depth:
            return
        self.follow_bottom = value >= self.verticalScrollBar().maximum()-24
        self._update_edge_fade()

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

    def _scroll_bottom(self):
        if self.follow_bottom:
            self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())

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
                    last_available = None
                    for _ in range(2):
                        available = max(150, self.viewport().width())
                        for message in self.messages:
                            message.set_width(available)
                        last_available = available
                        self.rows.invalidate()
                        self.rows.activate()
                        minimum = self.rows.minimumSize()
                        self.content.resize(
                            max(self.viewport().width(), minimum.width()),
                            max(self.viewport().height(), minimum.height()),
                        )
                        self.rows.activate()
                    self._laid_out_width = last_available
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
                        self.setUpdatesEnabled(updates_enabled)

    def start_message(self, role, text="", heading=None, **metadata):
        message = ChatMessage(role, heading, self.content, **metadata)
        # 恢复批次里的行不必逐条重算宽度：批次收尾会对整页算一次。
        message.defer_width = self._restore_depth > 0
        message.editRequested.connect(self.editRequested)
        message.undoRequested.connect(self.undoRequested)
        message.diffRequested.connect(self.diffRequested)
        if message.edit_button:
            message.edit_button.setEnabled(not self.busy and message.history_index is not None)
        self.messages.append(message)
        self.current = message
        self.rows.addWidget(message)
        message.set_width(max(150, self.viewport().width()))
        message.changed.connect(self._schedule_scroll)
        message.append(text)
        if self.appearance is not None:
            message.apply_appearance(self.appearance)
        self.follow_bottom = True
        self._schedule_scroll()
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
        self.appearance = preferences
        full = fields is None or "theme" in fields
        if full:
            self._apply_layout()
        width = preferences.scrollbar_width
        margin = max(2, round(width*.2))
        if getattr(self, "_scrollbar_width", None) != width:
            self._scrollbar_width = width
            theme.style_widget(
                self.verticalScrollBar(),
                f"QScrollBar:vertical {{ background:transparent; width:{width}px; margin:13px 0; }}"
                f"QScrollBar::handle:vertical {{ background:rgba(126,143,160,95); border-radius:{max(3,(width-2*margin)//2)}px;"
                f" min-height:{max(25,round(width*2.5))}px; margin:0 {margin}px; }}"
                "QScrollBar::handle:vertical:hover { background:rgba(126,143,160,140); }"
            )
        if live:
            # 拖动中：容器已经跟着变了，消息树留给松手后的那次完整落账。
            self._schedule_scroll()
            return
        if fields is None or (fields & MESSAGE_APPEARANCE_FIELDS):
            for message in self.messages:
                message.apply_appearance(preferences, None if full else fields)
        self._schedule_scroll()

    def set_busy(self, busy):
        self.busy = busy
        for message in self.messages:
            if message.edit_button:
                message.edit_button.setEnabled(not busy and message.history_index is not None)

    def append_text(self, text, tag="assistant"):
        if self.current is None:
            self.start_message("assistant")
        self.current.append(text, tag)

    def start_activity(self, started):
        self.current.add_activity(started)
        self._schedule_scroll()

    def activity(self):
        return self.current.activity if self.current is not None else None

    def tool_event(self, event):
        if self.current is None or self.current.role != "assistant":
            self.start_message("assistant")
        activity = self.current.add_activity()
        if event.phase in {Phase.REQUESTED, Phase.START} and self.current.body.toPlainText():
            activity.seal_run(self.current.body.toPlainText())
            self.current.reset_body()
            self.current.body.hide()
        activity.tool_event(event)
        self._schedule_scroll()

    def reasoning(self, text):
        """模型推理增量 → 当前回合过程区的"思考过程"栏。"""
        if self.current is None or self.current.role != "assistant":
            self.start_message("assistant")
        activity = self.current.add_activity()
        activity.add_reasoning(text)
        self._schedule_scroll()

    def clear(self):
        self._scroll_timer.stop()
        for message in self.messages:
            self.rows.removeWidget(message)
            message.hide()
            message.deleteLater()
        self.messages.clear()
        self.set_earlier_count(0)
        self.current = None
        self.follow_bottom = True
        self._update_edge_fade()

    def set_earlier_count(self, count):
        self.more_button.setVisible(count > 0)
        if count > 0:
            self.more_button.setText(f"加载更早消息（还有 {count} 条记录）")

    def toPlainText(self):
        return "\n".join(message.heading.text()+"\n"+(message.activity.toPlainText()+"\n" if message.activity else "")+message.body.toPlainText() for message in self.messages)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_edge_fade()
        if self._restore_depth:
            # 批量恢复期间宽度由 `restore_batch` 收尾统一算。这里逐条重算会被
            # 批次内部的每次 `content.resize()` 触发一次——实测恢复一页 48 条
            # 会在这一条路径上白算 288 次 `set_width`。
            return
        available = max(150, self.viewport().width())
        if available != self._laid_out_width:
            for message in self.messages:
                message.set_width(available)
            self._laid_out_width = available
        self._schedule_scroll()
