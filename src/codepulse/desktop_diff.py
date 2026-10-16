# -*- coding: utf-8 -*-
"""每轮对话后的变更审查面板：左列文件（A/M 徽标 + 筛选），右侧逐文件彩色 diff。

数据由 `desktop_glass._show_turn_diff` 准备：每个文件一组
`(项目相对路径, 本轮检查点里的旧内容, 磁盘上的新内容)`，diff 在本模块现算，
与消息里的变更卡同一口径（统一与 `desktop_glass._diff_counts` 对齐）。
"""
from __future__ import annotations

import difflib
import re
from pathlib import Path

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QTextCharFormat, QTextCursor, QTextFormat
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QPlainTextEdit, QPushButton, QStyledItemDelegate, QStyle, QTextEdit, QVBoxLayout, QWidget,
)

from .desktop_chat import ChatPlainTextEdit
from .desktop_glass import GlassDialog
from . import desktop_theme as theme
from . import desktop_typography as typography
from .desktop_typography import text_font

# 上下文行数（git 默认 3 行）；一次渲染的差分行上限，超长的文件只画前一段。
CONTEXT = 3
MAX_RENDER_LINES = 4000

# 左列固定宽度：delegate 按行实际宽度掐省略号，这里只约束整列。
LIST_WIDTH = 246

# 文件状态徽标：新增绿、修改蓝、删除红（深色档由 `theme.color` 查表翻档）。
_BADGE_COLORS = {"A": "#2f7d43", "M": "#438bd8", "D": "#b4233b"}
_ADDED_BG = QColor(47, 125, 67, 42)
_REMOVED_BG = QColor(180, 53, 64, 42)


def _counts(before: str, after: str) -> tuple[int, int]:
    """(+added, -removed) 行数；与消息里变更卡用的 `desktop_glass._diff_counts` 同口径。"""
    added = removed = 0
    for line in difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm=""):
        if line.startswith(("+++", "---")):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return added, removed


def _state(before: str, after: str) -> str:
    if not before.strip():
        return "A"
    if not after.strip():
        return "D"
    return "M"


def _diff_rows(before: str, after: str):
    """统一 diff 逐行展开：``(kind, old_no, new_no, text)``。

    kind ∈ {hunk, add, del, ctx, meta}；``hunk`` 行由 difflib 直接产出，
    行号从块头 ``@@ -l,s +l,s @@`` 往后推——diff 文本本身不带行号。
    """
    rows = []
    old_no = new_no = 0
    for line in difflib.unified_diff(before.splitlines(), after.splitlines(),
                                     n=CONTEXT, lineterm=""):
        if line.startswith(("--- ", "+++ ")):
            continue
        if line.startswith("@@"):
            match = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
            if match:
                old_no, new_no = int(match.group(1)), int(match.group(2))
            rows.append(("hunk", None, None, line))
        elif line.startswith("+"):
            rows.append(("add", None, new_no, line[1:]))
            new_no += 1
        elif line.startswith("-"):
            rows.append(("del", old_no, None, line[1:]))
            old_no += 1
        elif line.startswith(" "):
            rows.append(("ctx", old_no, new_no, line[1:]))
            old_no += 1
            new_no += 1
        else:
            rows.append(("meta", None, None, line))
    return rows


def _stats_html(added: int, removed: int) -> str:
    parts = []
    if added:
        parts.append(f'<span style="color:{theme.color("#2f7d43").name()};">+{added}</span>')
    if removed:
        parts.append(f'<span style="color:{theme.color("#b4233b").name()};">-{removed}</span>')
    return " ".join(parts)


def _ghost_button(text):
    item = QPushButton(text)
    item.setCursor(Qt.CursorShape.PointingHandCursor)
    item.setFixedHeight(28)
    item.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    theme.style_widget(
        item,
        "QPushButton { border: 1px solid rgba(150,175,200,150); border-radius: 8px; padding: 0 12px;"
        " font-size: 13px; color: #2b3444; background: rgba(255,255,255,190); }"
        "QPushButton:hover { background: rgba(255,255,255,235); }"
        "QPushButton:disabled { color: rgba(120,135,150,150); background: rgba(255,255,255,90); }")
    return item


class _FileRowDelegate(QStyledItemDelegate):
    """文件行绘制：A/M/D 徽标 + 文件名 + 弱化目录 + 右侧 +a −r。

    自绘而不是 `setItemWidget`：QSS 的 `::item` 内边距会把行控件的几何挤到
    意料之外（16px 高的控件里标签只剩 8px），而且 item 自带文字还会透出来叠印。
    """

    def sizeHint(self, option, index):  # noqa: N802 - Qt 命名
        return QSize(0, 30)

    def paint(self, painter, option, index):  # noqa: N802
        rect = option.rect
        align = Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if option.state & QStyle.StateFlag.State_Selected:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.color(96, 140, 196, 70))
            painter.drawRoundedRect(rect.adjusted(2, 2, -2, -2), 8, 8)
        name = index.data(Qt.ItemDataRole.DisplayRole) or ""
        state, added, removed = index.data(Qt.ItemDataRole.UserRole) or ("M", 0, 0)
        right = rect.right() - 10
        # 右侧 ± 统计先排，名字用剩下的宽度（- 在右、+ 在左，与 diff 习惯一致）。
        stat_font = text_font(12)
        stat_metrics = QFontMetrics(stat_font)
        painter.setFont(stat_font)
        for text, color in ((f"-{removed}" if removed else "", "#b4233b"),
                            (f"+{added}" if added else "", "#2f7d43")):
            if not text:
                continue
            width = stat_metrics.horizontalAdvance(text)
            painter.setPen(theme.color(color))
            painter.drawText(QRectF(right - width, rect.y(), width, rect.height()), align, text)
            right -= width + 6
        # 徽标
        x = rect.x() + 10
        badge_font = text_font(12)
        badge_font.setBold(True)
        painter.setFont(badge_font)
        painter.setPen(theme.color(_BADGE_COLORS.get(state, _BADGE_COLORS["M"])))
        painter.drawText(QRectF(x, rect.y(), 16, rect.height()), align, state)
        x += 20
        # 名字 + 目录：按现实宽度掐省略号
        path = Path(name)
        folder = str(path.parent).replace("\\", "/")
        folder_font = text_font(12)
        folder_metrics = QFontMetrics(folder_font)
        folder_text = ""
        if folder not in ("", "."):
            folder_text = folder_metrics.elidedText(folder + "/", Qt.TextElideMode.ElideMiddle, 84)
        folder_width = folder_metrics.horizontalAdvance(folder_text) + 6 if folder_text else 0
        name_font = text_font(13)
        name_metrics = QFontMetrics(name_font)
        name_space = max(24, right - 6 - x - folder_width)
        name_text = name_metrics.elidedText(path.name, Qt.TextElideMode.ElideMiddle, name_space)
        painter.setFont(name_font)
        painter.setPen(theme.color(typography.INK))
        painter.drawText(QRectF(x, rect.y(), name_space, rect.height()), align, name_text)
        if folder_text:
            painter.setFont(folder_font)
            painter.setPen(theme.color(typography.MUTED))
            folder_x = x + name_metrics.horizontalAdvance(name_text) + 6
            painter.drawText(QRectF(folder_x, rect.y(), folder_width, rect.height()), align, folder_text)
        painter.restore()


class TurnDiffViewer(GlassDialog):
    """本轮代码变更的审查面板（从变更卡的「查看变更」打开）。"""

    def __init__(self, parent=None, title="本轮代码变更", files=()):
        # 内容密集的对话框走不透明玻璃填充：亚克力背衬偶发合成空白。
        super().__init__(parent, acrylic=False)
        self.setWindowTitle(f"{title} · CodePulse")
        self.resize(1060, 720)

        # 行数据：(名字, 旧内容, 新内容, 状态, +N, -M)；同名文件只留第一条，
        # 内容都取点击时刻的最终版本（`_show_turn_diff` 已按序去重）。
        self.rows = []
        for name, before, after in files:
            before, after = before or "", after or ""
            added, removed = _counts(before, after)
            self.rows.append((str(name), before, after, _state(before, after), added, removed))
        self._hunks = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(22, 18, 22, 18)
        outer.setSpacing(12)

        head = QHBoxLayout()
        head.setSpacing(10)
        self.title_label = QLabel(title)
        self.title_label.setStyleSheet(f"background:transparent; color:{typography.INK}; font-size:15px;")
        head.addWidget(self.title_label)
        total_added = sum(row[4] for row in self.rows)
        total_removed = sum(row[5] for row in self.rows)
        self.totals_label = QLabel()
        self.totals_label.setTextFormat(Qt.TextFormat.RichText)
        self.totals_label.setStyleSheet("background:transparent; font-size:13px;")
        totals = _stats_html(total_added, total_removed)
        self.totals_label.setText(
            f'<span style="color:{typography.MUTED};">{len(self.rows)} 个文件</span>' + (f"　{totals}" if totals else ""))
        head.addWidget(self.totals_label)
        head.addStretch()
        close = _ghost_button("×")
        close.setFixedWidth(36)
        close.clicked.connect(self.close)
        head.addWidget(close)
        outer.addLayout(head)

        body = QHBoxLayout()
        body.setSpacing(14)

        left = QVBoxLayout()
        left.setSpacing(8)
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("筛选文件")
        self.filter.setFixedHeight(30)
        theme.style_widget(
            self.filter,
            "QLineEdit { background: rgba(255,255,255,120); border: 1px solid rgba(150,175,200,120);"
            " border-radius: 8px; padding: 0 10px; color: #2b3444; font-size: 13px; }")
        left.addWidget(self.filter)
        self.file_list = QListWidget()
        self.file_list.setFrameShape(QFrame.Shape.NoFrame)
        self.file_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.file_list.setItemDelegate(_FileRowDelegate(self.file_list))
        theme.style_widget(self.file_list, "QListWidget { background:transparent; border:none; outline:none; }")
        left.addWidget(self.file_list, 1)
        left_box = QWidget()
        left_box.setLayout(left)
        left_box.setFixedWidth(LIST_WIDTH)
        body.addWidget(left_box)

        right = QVBoxLayout()
        right.setSpacing(8)
        file_head = QHBoxLayout()
        file_head.setSpacing(8)
        self.file_label = QLabel()
        self.file_label.setTextFormat(Qt.TextFormat.RichText)
        self.file_label.setStyleSheet("background:transparent; font-size:13px;")
        file_head.addWidget(self.file_label)
        file_head.addStretch()
        self.file_stats = QLabel()
        self.file_stats.setTextFormat(Qt.TextFormat.RichText)
        self.file_stats.setStyleSheet("background:transparent; font-size:13px;")
        file_head.addWidget(self.file_stats)
        right.addLayout(file_head)
        self.body = ChatPlainTextEdit()
        self.body.setReadOnly(True)
        self.body.setFont(text_font(13, mono=True))
        self.body.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        theme.style_widget(
            self.body,
            f"background: transparent; border: none; color: {typography.INK};"
            f" font-family: {typography.font_css(mono=True)};"
            f" font-weight: {typography.font_weight(mono=True)}; font-size: 13px;")
        self.body.viewport().setAutoFillBackground(False)
        right.addWidget(self.body, 1)
        foot = QHBoxLayout()
        foot.setSpacing(8)
        self.prev_button = _ghost_button("上一处")
        self.prev_button.clicked.connect(lambda: self._jump_hunk(-1))
        self.next_button = _ghost_button("下一处")
        self.next_button.clicked.connect(lambda: self._jump_hunk(1))
        self.hint = QLabel()
        self.hint.setStyleSheet(f"background:transparent; color:{typography.MUTED}; font-size:12px;")
        foot.addWidget(self.prev_button)
        foot.addWidget(self.next_button)
        foot.addStretch()
        foot.addWidget(self.hint)
        right.addLayout(foot)
        body.addLayout(right, 1)
        outer.addLayout(body, 1)

        for name, _before, _after, state, added, removed in self.rows:
            item = QListWidgetItem()
            # 行内容由 delegate 自绘；item 本体只留名字、状态数据与悬停提示。
            item.setText(name)
            item.setData(Qt.ItemDataRole.UserRole, (state, added, removed))
            item.setToolTip(name)
            self.file_list.addItem(item)

        self.filter.textChanged.connect(self._apply_filter)
        self.file_list.currentRowChanged.connect(self._select_file)
        if self.rows:
            self.file_list.setCurrentRow(0)
        else:
            self.file_label.setText(f'<span style="color:{typography.MUTED};">本轮没有代码变更</span>')
            self.body.setPlainText("")
            self.hint.setText("")
            self._set_nav_enabled(False)

    # ── 左列：文件行 ─────────────────────────────────────────

    def _apply_filter(self, text):
        needle = (text or "").strip().lower()
        for index in range(self.file_list.count()):
            self.file_list.item(index).setHidden(bool(needle) and needle not in self.rows[index][0].lower())
        current = self.file_list.currentRow()
        if current >= 0 and self.file_list.item(current).isHidden():
            for index in range(self.file_list.count()):
                if not self.file_list.item(index).isHidden():
                    self.file_list.setCurrentRow(index)
                    break

    # ── 右列：逐文件 diff ─────────────────────────────────────

    def _select_file(self, index):
        if not 0 <= index < len(self.rows):
            return
        name, before, after, state, added, removed = self.rows[index]
        path = Path(name)
        folder = str(path.parent).replace("\\", "/")
        badge = f'<span style="color:{theme.color(_BADGE_COLORS[state]).name()}; font-weight:600;">{state}</span>'
        where = f'<span style="color:{typography.MUTED};">　{folder}/</span>' if folder not in ("", ".") else ""
        self.file_label.setText(f'{badge}　<span style="color:{typography.INK};">{path.name}</span>{where}')
        self.file_stats.setText(_stats_html(added, removed))
        self._render_diff(before, after)

    def _render_diff(self, before, after):
        self.body.clear()
        rows = _diff_rows(before, after)
        cursor = self.body.textCursor()
        muted = QTextCharFormat()
        muted.setForeground(theme.color(typography.MUTED))
        ink = QTextCharFormat()
        ink.setForeground(theme.color(typography.INK))
        added_format = QTextCharFormat()
        added_format.setForeground(theme.color(typography.INK))
        added_sign = QTextCharFormat()
        added_sign.setForeground(theme.color("#2f7d43"))
        removed_format = QTextCharFormat()
        removed_format.setForeground(theme.color(typography.INK))
        removed_sign = QTextCharFormat()
        removed_sign.setForeground(theme.color("#b4233b"))

        if not rows:
            cursor.insertText("没有内容差异（新建或已还原）", muted)
            self.body.setExtraSelections([])
            self._hunks = []
            self._set_nav_enabled(False)
            self.hint.setText("无差异")
            return

        numbers = [no for _kind, old, new, _text in rows for no in (old, new) if no]
        width = max(3, len(str(max(numbers, default=0))))
        first = True
        block_no = 0
        truncated = False
        self._hunks = []
        selections = []
        for kind, old_no, new_no, text in rows:
            if block_no >= MAX_RENDER_LINES:
                truncated = True
                break
            if not first:
                cursor.insertBlock()
            first = False
            if kind == "hunk":
                self._hunks.append(block_no)
                cursor.insertText(" "*(2*width+2) + text, muted)
            elif kind == "meta":
                cursor.insertText(" "*(2*width+2) + text, muted)
            elif kind == "add":
                cursor.insertText(f"{'':>{width}} {new_no:>{width}} ", muted)
                cursor.insertText("+", added_sign)
                cursor.insertText(text, added_format)
                selections.append(self._band(block_no, _ADDED_BG))
            elif kind == "del":
                cursor.insertText(f"{old_no:>{width}} {'':>{width}} ", muted)
                cursor.insertText("-", removed_sign)
                cursor.insertText(text, removed_format)
                selections.append(self._band(block_no, _REMOVED_BG))
            else:
                cursor.insertText(f"{old_no:>{width}} {new_no:>{width}} ", muted)
                cursor.insertText(" " + text, ink)
            block_no += 1
        if truncated:
            cursor.insertText("\n\n…… 差异过长，仅显示前 %d 行" % MAX_RENDER_LINES, muted)
        self.body.setExtraSelections(selections)
        self.body.setTextCursor(QTextCursor(self.body.document().begin()))
        if self._hunks:
            self.hint.setText(f"{len(self._hunks)} 处变更")
            self._set_nav_enabled(True)
            self._jump_hunk(1)  # 落在第一处变更上，省得读者自己找
        else:
            self.hint.setText("无差异")
            self._set_nav_enabled(False)

    def _band(self, block_no, color):
        """整行宽的 +/− 底色；字符格式只铺到文字末尾，铺满要靠 FullWidthSelection。"""
        selection = QTextEdit.ExtraSelection()
        selection.format = QTextCharFormat()
        selection.format.setBackground(color)
        selection.format.setProperty(QTextFormat.Property.FullWidthSelection, True)
        selection.cursor = QTextCursor(self.body.document().findBlockByNumber(block_no))
        return selection

    def _set_nav_enabled(self, enabled):
        self.prev_button.setEnabled(enabled)
        self.next_button.setEnabled(enabled)

    def _jump_hunk(self, step):
        if not self._hunks:
            return
        current = self.body.textCursor().blockNumber()
        if step > 0:
            target = next((block for block in self._hunks if block > current), self._hunks[0])
        else:
            target = next((block for block in reversed(self._hunks) if block < current), self._hunks[-1])
        self.body.setTextCursor(QTextCursor(self.body.document().findBlockByNumber(target)))
        self.body.centerCursor()


def show_turn_diff(host, title, files):
    """打开审查面板，并把它登记进宿主的 ``_viewers``（关窗即摘除）。"""
    viewer = TurnDiffViewer(host, title, files)
    host._viewers.append(viewer)
    viewer.finished.connect(lambda _result: host._viewers.remove(viewer) if viewer in host._viewers else None)
    viewer.show()
    return viewer
