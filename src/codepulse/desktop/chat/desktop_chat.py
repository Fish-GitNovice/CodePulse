"""Native chat rows with inline elapsed time and observable tool activity."""
from __future__ import annotations

import json
import math
import re
import time
import weakref
from bisect import bisect_left
from shiboken6 import isValid
from contextlib import contextmanager, nullcontext
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSignalBlocker, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QBrush, QColor, QCursor, QFont, QFontMetrics, QFontMetricsF, QLinearGradient, QPainter, QPixmap, QPainterPath, QPen, QTextBlockFormat, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QApplication, QFrame, QGraphicsOpacityEffect, QGridLayout, QHBoxLayout, QLabel, QLayout, QPlainTextEdit, QPushButton,
    QScrollArea, QSizePolicy, QTextBrowser, QToolTip, QVBoxLayout, QWidget, QMessageBox,
)
from PySide6.QtGui import QTextDocument, QTextFormat, QTextLayout, QTextListFormat, QTextOption

from codepulse.agent_events import ToolPhase
# 行数增减估算与终端版共用（终端也要在工具行 / 回合汇总里显示 +A -D）；
# 放在独立模块避免终端为了一个纯函数把 PySide6 拖进来。
from codepulse.editstat import EDIT_TOOLS, edit_stats
from codepulse.failure_visibility import (
    failure_presentation,
    failure_state,
    recovered_tool_failures,
    resolved_nonzero_run_retries,
)
from codepulse.desktop.desktop_tools import code_reason, failure_reason, quiet_tool_activity, tool_activity_title, tool_display, tool_icon, tool_summary
from codepulse.toolnames import canonical_tool_name
from codepulse.desktop.workspace.desktop_diff import DiffStatsLabel
from codepulse.desktop.theme.desktop_scaling import ABSOLUTE_TEXT, controller as scaling_controller
from codepulse.desktop.workspace.desktop_tables import paint_tables, reflow_tables, style_tables, table_clipboard
from codepulse.desktop.chat.desktop_thinking import ThinkingLabel
from codepulse.desktop.chat.desktop_stream import MarkdownStream, ReasoningMarkdown, StreamRenderer, regular_process_text
from codepulse.desktop.theme.desktop_scrollbars import ReasoningScrollBar, RevealScrollBar, reveal_scrollbar_style
from codepulse.desktop.chat.desktop_stream_widgets import PhaseBar, TurnFailureCard, span_text
from codepulse.stream_markdown import PlainLabelStream, fence_blocks, plain_response_labels
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.chat import desktop_scrim
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme import desktop_ui as ui
from codepulse.desktop.theme.desktop_typography import BODY_SIZE, FONT_STACK, UI_SIZE, text_font
from codepulse.desktop.theme.svg_icon import render_svg, wrap_body
from codepulse.glass.editors import (
    ChatLineEdit,
    ChatPlainTextEdit,
    TextContextPopup,
    TextContextRow,
    _EDITORS_WITH_SELECTION,
    _SelectableEditor,
    editors_with_selection,
    open_text_context_popup,
    show_text_context_popup,
)
from codepulse.desktop.chat.desktop_chat_code import (
    CODE_COLORS, CODE_KEYWORDS, CODE_TOKEN_RE,
    CodeCardMixin, MAJOR_DIVIDER_PROP, PRIORITY_TIER_PROP, chat_font,
)
from codepulse.desktop.chat.desktop_chat_navigator import (
    NAV_CARD_FOOTER_GAP,
    NAV_CARD_PAD_X,
    NAV_CARD_PAD_Y,
    NAV_CARD_RADIUS,
    NAV_CARD_SECTION_GAP,
    NAV_CARD_WIDTH,
    NAV_DASH_ACTIVE_W,
    NAV_DASH_H,
    NAV_DASH_HOVER_W,
    NAV_DASH_RIGHT_INSET,
    NAV_DASH_W,
    NAV_ITEM_GAP,
    NAV_RAIL_EDGE_GAP,
    NAV_RAIL_WIDTH,
    NAV_SUMMARY_MAX_LINES,
    NAV_TITLE_MAX_LINES,
    MessageHistoryCard,
    MessageNavigator,
    _clean_preview_source,
    _message_plain_text,
    _navigation_text,
    _prompt_preview_text,
    _shape_clamped_lines,
    _timestamp_moment,
    _turn_preview_data,
    format_navigator_timestamp,
)


# 会真正改变**每条消息**长相的外观字段。其余字段（玻璃层不透明度、滚动条宽度）
# 只影响对话区这个容器，改动它们时不必遍历消息树逐条重排富文本。
MESSAGE_APPEARANCE_FIELDS = frozenset(
    {"theme", "wallpaper_effects_enabled", "chat_font_size", "chat_font_family", "stream_animation"}
)


def message_appearance_signature(preferences):
    """One comparison contract for eagerly and lazily refreshed message rows."""
    return (theme.current(), preferences.chat_font_size, preferences.chat_font_family,
            preferences.show_elapsed, getattr(preferences, 'stream_animation', True),
            theme.animation_enabled())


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
        moment = _timestamp_moment(created_at)
        if moment is None:
            return "--:--"
        return f"{moment.month}月{moment.day}日 {moment:%H:%M}"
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


# 少于这个行数的围栏块（比如 `javac xxx` 两行命令提示）不上框。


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


def _pill_fill_path(box: QRectF, radius: float, *, open_left: bool, open_right: bool) -> QPainterPath:
    """Build a rounded pill fill path with square corners on open wrap edges."""
    l, t, r_, b = box.left(), box.top(), box.right(), box.bottom()
    rad = max(0.0, min(radius, box.width() / 2.0, box.height() / 2.0))
    d = rad * 2.0
    path = QPainterPath()
    if not open_left and rad > 0:
        path.moveTo(l, t + rad)
        path.arcTo(l, t, d, d, 180.0, -90.0)
    else:
        path.moveTo(l, t)
    if not open_right and rad > 0:
        path.lineTo(r_ - rad, t)
        path.arcTo(r_ - d, t, d, d, 90.0, -90.0)
        path.lineTo(r_, b - rad)
        path.arcTo(r_ - d, b - d, d, d, 0.0, -90.0)
    else:
        path.lineTo(r_, t)
        path.lineTo(r_, b)
    if not open_left and rad > 0:
        path.lineTo(l + rad, b)
        path.arcTo(l, b - d, d, d, 270.0, -90.0)
    else:
        path.lineTo(l, b)
    path.closeSubpath()
    return path


def _pill_stroke_path(box: QRectF, radius: float, *, open_left: bool, open_right: bool) -> QPainterPath:
    """Build a continuous border path leaving line-wrap split edges unclosed."""
    l, t, r_, b = box.left(), box.top(), box.right(), box.bottom()
    rad = max(0.0, min(radius, box.width() / 2.0, box.height() / 2.0))
    d = rad * 2.0
    path = QPainterPath()
    if open_left and open_right:
        path.moveTo(l, t)
        path.lineTo(r_, t)
        path.moveTo(l, b)
        path.lineTo(r_, b)
    elif open_right:
        path.moveTo(r_, t)
        if rad > 0:
            path.lineTo(l + rad, t)
            path.arcTo(l, t, d, d, 90.0, 90.0)
            path.lineTo(l, b - rad)
            path.arcTo(l, b - d, d, d, 180.0, 90.0)
        else:
            path.lineTo(l, t)
            path.lineTo(l, b)
        path.lineTo(r_, b)
    else:
        path.moveTo(l, t)
        if rad > 0:
            path.lineTo(r_ - rad, t)
            path.arcTo(r_ - d, t, d, d, 90.0, -90.0)
            path.lineTo(r_, b - rad)
            path.arcTo(r_ - d, b - d, d, d, 0.0, -90.0)
        else:
            path.lineTo(r_, t)
            path.lineTo(r_, b)
        path.lineTo(l, b)
    return path


def _paint_inline_pill_slice(painter: QPainter, rect: QRectF, radius: float, *,
                             fill, border, open_left: bool = False,
                             open_right: bool = False) -> None:
    """Paint one inline code pill segment, keeping wrapped split edges open."""
    if not open_left and not open_right:
        theme.paint_surface(painter, rect, radius, fill=fill, border=border)
        return
    frame = QRectF(rect)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    fill_box = theme.inside_stroke_rect(painter, frame, 0.0)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(theme.paint_color(fill))
    painter.drawPath(_pill_fill_path(fill_box, radius, open_left=open_left, open_right=open_right))
    if border is not None:
        line_box = theme.inside_stroke_rect(painter, frame, 1.0)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(border if isinstance(border, QPen) else theme.outline_pen(theme.paint_color(border)))
        painter.drawPath(_pill_stroke_path(
            line_box, max(0.0, radius - 0.5), open_left=open_left, open_right=open_right
        ))
    painter.restore()


class ChatTextBrowser(_SelectableEditor, QTextBrowser):
    """聊天正文编辑器；代码块的圆角卡片画在文字**下面**。"""

    resized = Signal()
    _code_cards = ()
    _inline_codes = ()
    # 悬停中的那条链接：(begin, finish, 字色, 字体)；None = 指针没压在链接上。
    # 下划线是画出来的，不进文档格式（见 `_paint_link_underline`）。
    _hover_link = None
    _hover_link_rects = ()
    _hover_link_revision = -1
    # 整段选中时补画列表项目符号要用的底色：Qt 在 marker 矩形里刷了选区底，
    # 补画前得先盖回去。助手正文压在画布上、用户正文压在气泡上，两处不同色，
    # 由 `ChatMessage` 按角色指定。
    marker_backdrop = "canvas"
    # 右键菜单开关：用户消息把它关掉（复制/编辑在页脚常驻），助手正文保留
    # 复制/全选/链接这些纯文本操作。
    suppress_context_menu = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Conversation output is read-only. Neither Qt's focus caret nor a
        # second, manually painted caret belongs in the streamed answer.
        self.setCursorWidth(0)
        # 这一下按下之后出来的选区是人有意拖/双击选的吗（点链接默认不是）。
        self._selection_is_intentional = False
        self._last_reflow_width = None
        self.anchorClicked.connect(lambda url: open_workspace_link(self, url))

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        # 点链接时 Qt 会把「当前锚点」整段选中，再给这一圈画点线框（给键盘链接
        # 导航用的焦点提示）。正文是只读流：那层选区本来就看不见，框却一直留在
        # 那里，看着像按钮按下去没弹起来。单击就把光标收到链接右侧；拖选和双击
        # 取词出来的选区是人要的，原样留着。
        if event.button() == Qt.MouseButton.LeftButton and not self._selection_is_intentional:
            self.drop_anchor_focus_ring()

    def mousePressEvent(self, event):
        # 每一轮按下的默认预期是"这一下只是点链接"，拖动/双击再改成保留选区。
        self._selection_is_intentional = False
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.MouseButton.LeftButton:
            self._selection_is_intentional = True
        super().mouseMoveEvent(event)
        self._sync_hover_link(event.position().toPoint())

    def leaveEvent(self, event):
        # 指针离开正文：那条线不能留在屏上。
        self._set_hover_link(None)
        super().leaveEvent(event)

    @staticmethod
    def _cursor_at(document, position):
        cursor = QTextCursor(document)
        cursor.setPosition(position)
        return cursor

    def _link_span_at(self, position):
        """`position` 所在那条链接的范围、字色与字体；不在链接里返回 None。

        一条链接会被强调、行内芯片切成好几段 fragment，但视觉上是一条，下划线
        要一口气画到底——这里把同一 href 且首尾相接的片段并回一整段。
        """
        block = self.document().findBlock(position)
        if not block.isValid():
            return None
        runs = []
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid() and fragment.length():
                start = fragment.position()
                stop = start + fragment.length()
                fmt = fragment.charFormat()
                if not fmt.isAnchor():
                    runs.append(None)
                elif (runs and runs[-1] is not None and runs[-1][1] == start
                        and runs[-1][2].anchorHref() == fmt.anchorHref()):
                    runs[-1] = (runs[-1][0], stop, runs[-1][2])
                else:
                    runs.append((start, stop, fmt))
            iterator += 1
        for run in runs:
            if run is not None and run[0] <= position < run[1]:
                color = run[2].foreground().color()
                return (run[0], run[1], color, run[2].font())
        return None

    def _link_line_rects(self, span):
        """链接逐行的 (左, 右, 基线 y)，都是视口坐标。

        横坐标走 `QTextLine.cursorToX`：它按"行内位置"算，折行处不会像光标矩形
        那样把边界解释到下一行去。竖坐标从同一行内某个**严格落在行中**的字位取
        光标矩形——折行边界上的字位会被 Qt 判给上一行。
        """
        begin, finish = span[0], span[1]
        document = self.document()
        rects = []
        block = document.findBlock(begin)
        while block.isValid() and block.position() < finish:
            text_layout = block.layout()
            base = block.position()
            for index in range(text_layout.lineCount()):
                line = text_layout.lineAt(index)
                first = max(begin - base, line.textStart())
                last = min(finish - base, line.textStart() + line.textLength())
                if last <= first:
                    continue
                inside = line.textStart() + min(1, max(0, line.textLength() - 1))
                anchor = self.cursorRect(self._cursor_at(document, base + inside))
                origin = line.cursorToX(inside)[0]
                left = anchor.x() + line.cursorToX(first)[0] - origin
                right = anchor.x() + line.cursorToX(last)[0] - origin
                if right <= left:
                    continue
                rects.append((left, right, anchor.y() + line.ascent()))
            block = block.next()
        return rects

    def _hover_link_area(self):
        """那条线可能覆盖的区域，用来只重画这一小条。"""
        area = QRect()
        for left, right, baseline in self._hover_link_rects:
            band = QRectF(left - 1, baseline - 2, right - left + 2, 14).toAlignedRect()
            area = band if area.isNull() else area.united(band)
        return area

    def _set_hover_link(self, span):
        if self._hover_link is not None and span is not None:
            if self._hover_link[:2] == span[:2]:
                return
        elif self._hover_link is None and span is None:
            return
        dirty = self._hover_link_area()
        self._hover_link = span
        self._hover_link_rects = self._link_line_rects(span) if span else ()
        self._hover_link_revision = self.document().revision()
        dirty = dirty.united(self._hover_link_area())
        if not dirty.isNull():
            self.viewport().update(dirty)

    def _sync_hover_link(self, point):
        span = None
        if self.anchorAt(point):
            position = self.cursorForPosition(point).position()
            span = self._link_span_at(position)
            if span is None and position > 0:
                # 指针压在最末一个字的右半边时，光标落在链接**之后**那一格。
                span = self._link_span_at(position - 1)
        self._set_hover_link(span)

    def _paint_link_underline(self):
        """指针底下那条链接的一道线：常显的下划线会被满屏路径连成横线。"""
        if self._hover_link is None:
            return
        revision = self.document().revision()
        if revision != self._hover_link_revision:
            # 流式追加、改字号、重排都会让字符位置与行几何一起失效：按旧起点
            # 重新认一次这段文字还是不是链接，再重算几何。
            span = self._link_span_at(self._hover_link[0])
            self._hover_link = span
            self._hover_link_rects = self._link_line_rects(span) if span else ()
            self._hover_link_revision = revision
        if not self._hover_link_rects:
            return
        metrics = QFontMetricsF(self._hover_link[3])
        ratio = self.viewport().devicePixelRatioF() or 1.0
        pen = QPen(self._hover_link[2])
        pen.setCosmetic(True)
        pen.setWidthF(max(1.0, metrics.lineWidth()))
        pen.setCapStyle(Qt.PenCapStyle.FlatCap)
        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        painter.setPen(pen)
        offset = metrics.underlinePos()
        for left, right, baseline in self._hover_link_rects:
            # 落在整设备像素的中间才是一条实线，否则抗锯齿会糊成两行浅灰。
            y = (round((baseline + offset) * ratio) + 0.5) / ratio
            painter.drawLine(QPointF(left, y), QPointF(right, y))
        painter.end()

    def mouseDoubleClickEvent(self, event):
        self._selection_is_intentional = True
        super().mouseDoubleClickEvent(event)

    def anchor_stop(self, position):
        """`position` 落在某个锚点里时返回它右侧边界，否则 None。"""
        iterator = self.document().findBlock(position).begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid():
                start = fragment.position()
                stop = start + len(fragment.text())
                if start <= position < stop and fragment.charFormat().isAnchor():
                    return stop
            iterator += 1
        return None

    def drop_anchor_focus_ring(self):
        """把落在链接上的光标（和那层看不见的选中）收掉，焦点框就不会画出来。"""
        cursor = self.textCursor()
        position = cursor.selectionEnd() if cursor.hasSelection() else cursor.position()
        # 两个锚点紧挨着时右侧边界仍算在下一个锚点里，继续往右挪。
        for _ in range(4):
            stop = self.anchor_stop(position)
            if stop is None:
                break
            position = stop
        if position == cursor.position() and not cursor.hasSelection():
            return
        cursor.setPosition(position)
        self.setTextCursor(cursor)
        # 那一圈是随"当前锚点"画的：光标挪走之后要主动重画，否则旧像素还留在屏上。
        self.viewport().update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        width = (
            self.lineWrapColumnOrWidth()
            if (self.lineWrapMode() == QTextBrowser.LineWrapMode.FixedPixelWidth
                and self.lineWrapColumnOrWidth() > 0)
            else self.viewport().width()
        )
        if width != self._last_reflow_width:
            self._last_reflow_width = width
            reflow_tables(self.document(), width, self.font())
        if self._hover_link is not None:
            self._hover_link_rects = self._link_line_rects(self._hover_link)
        self.resized.emit()

    def scrollContentsBy(self, dx, dy):
        super().scrollContentsBy(dx, dy)
        # 行几何是视口坐标：滚过之后旧的那条会钉在原地。
        if self._hover_link is not None:
            self._hover_link_rects = self._link_line_rects(self._hover_link)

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
        doc = self.document()
        table_cache = getattr(doc, '_codepulse_table_paint_geometry', None)
        may_have_tables = (table_cache is None or table_cache.frames is None
                           or bool(table_cache.frames))
        if may_have_tables or self._code_cards or self._inline_codes:
            painter = QPainter(self.viewport())
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if may_have_tables:
                paint_tables(self, painter, event.rect())
            if self._inline_codes:
                self._paint_inline_code_pills(painter, event.rect())
            # Each code range has its own full-column surface under the text.
            if self._code_cards:
                clip = QRectF(event.rect())
                first = bisect_left(self._code_cards, clip.top(), key=lambda rect: rect.bottom())
                for index in range(first, len(self._code_cards)):
                    rect = self._code_cards[index]
                    if rect.top() > clip.bottom():
                        break
                    if rect.intersects(clip):
                        theme.paint_surface(painter, rect, 8, fill=theme.token_color("code_bg"),
                                            border="code_border")
            painter.end()
        super().paintEvent(event)
        # 列表项被选中时 Qt 连项目符号一起刷成选区底 + 白点，这里补回原样。
        self._paint_selected_list_markers(event.rect())
        self._paint_block_accents(event.rect())
        # 下划线画在文字之上、只在指针压着的那条链接下面。
        self._paint_link_underline()

    def _paint_selected_list_markers(self, dirty_rect):
        """选中的列表项：把项目符号补回墨色，盖掉 Qt 刷的那枚蓝底白点。

        `QTextDocumentLayoutPrivate::drawListItem` 在块命中选区时用选区的
        前景/底画 marker（`setPen(selectionFormat->foreground())` +
        `fillRect(r, selectionFormat->background())`），所以整段拖选之后，
        黑点会变成"小蓝块上的一枚白点"——正文必须白字（蓝底才读得出来），
        只有 marker 要维持原样，只能按 Qt 自己的几何重画一遍。

        几何照抄 Qt：`pos = layout.position() + firstLine.naturalTextRect()`
        （左对齐）→ `xoff = -(空格宽) - marker 宽`；
        圆/圆环/方块 marker 宽高 = `lineSpacing()/3`，编号类取 `itemText` 的宽度。
        """
        selection = self.textCursor()
        if not selection.hasSelection():
            return
        sel_start, sel_end = selection.selectionStart(), selection.selectionEnd()
        document = self.document()
        doc_layout = document.documentLayout()
        offset_x = self.horizontalScrollBar().value()
        offset_y = self.verticalScrollBar().value()
        clip = QRectF(dirty_rect)
        ink = QColor(theme.color(typography.INK))
        backdrop = QColor(theme.token_color(self.marker_backdrop))
        painter = None
        block = self.cursorForPosition(QPoint(0, max(0, dirty_rect.top()))).block()
        try:
            while block.isValid():
                bounds = doc_layout.blockBoundingRect(block).translated(-offset_x, -offset_y)
                if bounds.top() > clip.bottom():
                    break
                listing = block.textList()
                selected = listing is not None and block.position() < sel_end and (
                    block.position() + max(1, block.length()) > sel_start)
                if selected and bounds.intersects(clip):
                    if painter is None:
                        painter = QPainter(self.viewport())
                        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                    self._paint_list_marker(painter, block, listing, ink, backdrop,
                                            QPointF(-offset_x, -offset_y))
                block = block.next()
        finally:
            if painter is not None:
                painter.end()

    def _paint_list_marker(self, painter, block, listing, ink, backdrop, offset):
        """按 Qt 的落点重画一枚项目符号（`_paint_selected_list_markers` 的实现）。"""
        layout = block.layout()
        if layout is None or layout.lineCount() == 0:
            return
        line = layout.lineAt(0)
        font = QFont(block.charFormat().font())
        metrics = QFontMetricsF(font)
        style = listing.format().style()
        if block.blockFormat().hasProperty(QTextFormat.Property.ListStyle):
            style = QTextListFormat.Style(
                block.blockFormat().intProperty(QTextFormat.Property.ListStyle))
        position = layout.position() + line.naturalTextRect().topLeft() + offset
        text = ''
        if style in (QTextListFormat.Style.ListDisc, QTextListFormat.Style.ListCircle,
                     QTextListFormat.Style.ListSquare):
            size = metrics.lineSpacing() / 3.0
            width = height = size
        elif style == QTextListFormat.Style.ListStyleUndefined:
            return
        else:
            text = listing.itemText(block)
            width = metrics.horizontalAdvance(text)
            height = metrics.height()
        left = position.x() - metrics.horizontalAdvance(' ') - width
        # Qt 的 marker 中心比 em 盒中心低一个 descent（Qt 6.12 实测：12px 字
        # 低 3.3px、15px 低 3.2px），不补这一档圆点会比未选中时高两三像素。
        top = position.y() + metrics.height() / 2 - height / 2 + metrics.descent()
        rect = QRectF(left, top, width, height)
        # Qt 在 marker 矩形里铺了选区底：先用正文自己的底色盖回去（留 3 像素
        # 余量，覆盖抗锯齿描边），再画墨色符号。
        painter.fillRect(rect.adjusted(-3.0, -3.0, 3.0, 3.0), backdrop)
        painter.save()
        if text:
            marker = QTextLayout(text, font)
            option = QTextOption(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignAbsolute)
            option.setTextDirection(block.textDirection())
            marker.setTextOption(option)
            marker.beginLayout()
            marker_line = marker.createLine()
            if marker_line.isValid():
                marker_line.setLeadingIncluded(True)
            marker.endLayout()
            painter.setPen(QPen(ink, 0))
            marker.draw(painter, QPointF(rect.left(), position.y()))
        elif style == QTextListFormat.Style.ListSquare:
            painter.fillRect(rect, ink)
        elif style == QTextListFormat.Style.ListCircle:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(ink, 0))
            painter.drawEllipse(rect.translated(0.5, 0.5))
        else:  # ListDisc
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(ink)
            painter.drawEllipse(rect)
        painter.restore()

    def _paint_block_accents(self, dirty_rect):
        """Draw restrained vertical tier bars, quote rules and chapter hairlines."""
        doc = self.document()
        rev = doc.revision()
        tier_tokens = {'high': 'danger', 'medium': 'warning', 'low': 'faint'}
        if getattr(self, '_block_accents_rev', None) != rev:
            has_accents = False
            probe = doc.begin()
            while probe.isValid():
                fmt = probe.blockFormat()
                if (fmt.property(PRIORITY_TIER_PROP) in tier_tokens
                        or fmt.boolProperty(MAJOR_DIVIDER_PROP)
                        or fmt.intProperty(QTextFormat.Property.BlockQuoteLevel)):
                    has_accents = True
                    break
                probe = probe.next()
            self._block_accents_rev = rev
            self._has_block_accents = has_accents
        if not self._has_block_accents:
            return
        doc_layout = doc.documentLayout()
        offset_x = self.horizontalScrollBar().value()
        offset_y = self.verticalScrollBar().value()
        viewport_w = self.viewport().width()
        clip_top = dirty_rect.top()
        clip_bottom = dirty_rect.bottom()
        block = self.cursorForPosition(QPoint(0, max(0, clip_top))).block()
        painter = None
        try:
            while block.isValid():
                bounds = doc_layout.blockBoundingRect(block).translated(-offset_x, -offset_y)
                fmt = block.blockFormat()
                top_edge = bounds.top() - fmt.topMargin()
                if top_edge > clip_bottom:
                    break
                if bounds.bottom() >= clip_top:
                    tier = fmt.property(PRIORITY_TIER_PROP)
                    divider = fmt.boolProperty(MAJOR_DIVIDER_PROP)
                    quote = fmt.intProperty(QTextFormat.Property.BlockQuoteLevel)
                    if tier in tier_tokens or divider or quote:
                        if painter is None:
                            painter = QPainter(self.viewport())
                            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                        if divider:
                            rule_y = round(bounds.top() - max(8, fmt.topMargin() * .55))
                            painter.fillRect(QRectF(bounds.left(), rule_y, max(0.0, viewport_w - bounds.left()), 1.0),
                                             theme.token_color('divider'))
                        if (tier in tier_tokens or quote) and block.layout().lineCount() > 0:
                            text_layout = block.layout()
                            first_line = text_layout.lineAt(0)
                            char_font = (block.begin().fragment().charFormat().font().resolve(doc.defaultFont())
                                         if not block.begin().atEnd() else self.font())
                            metrics = QFontMetricsF(char_font)
                            cap = metrics.capHeight() or metrics.ascent() * .72
                            painter.setPen(Qt.PenStyle.NoPen)
                            if tier in tier_tokens:
                                bar_h = max(12.0, round(cap + 2))
                                center_y = bounds.top() + first_line.y() + first_line.ascent() - cap / 2 + 1.0
                                painter.setBrush(theme.token_color(tier_tokens[tier]))
                                painter.drawRoundedRect(
                                    QRectF(bounds.left(), center_y - bar_h / 2, 3.0, bar_h), 1.5, 1.5)
                            if quote:
                                last_line = text_layout.lineAt(text_layout.lineCount() - 1)
                                prev_q = (block.previous().isValid()
                                          and block.previous().blockFormat().intProperty(
                                              QTextFormat.Property.BlockQuoteLevel))
                                next_q = (block.next().isValid()
                                          and block.next().blockFormat().intProperty(
                                              QTextFormat.Property.BlockQuoteLevel))
                                bar_top = (bounds.top() - 2.0 if prev_q
                                           else bounds.top() + first_line.y() + first_line.ascent() - cap - 1.0)
                                bar_bottom = (bounds.bottom() + fmt.bottomMargin() + 2.0 if next_q
                                              else bounds.top() + last_line.y() + last_line.ascent()
                                              + max(2.0, metrics.descent() * .5))
                                painter.setBrush(theme.token_color('line_strong'))
                                painter.drawRoundedRect(
                                    QRectF(bounds.left() + 2, bar_top, 3.0, max(10.0, bar_bottom - bar_top)),
                                    1.5, 1.5)
                block = block.next()
        finally:
            if painter is not None:
                painter.end()

    def _inline_code_span_rects(self, begin, end, pad_x=4., pad_y=2., *, uniform_height=False, clamp_tight=False):
        document = self.document()
        cursor = QTextCursor(document)
        cursor.setPosition(begin)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        fmt = cursor.charFormat()
        metrics = QFontMetricsF(fmt.font().resolve(document.defaultFont()))
        block = document.findBlock(begin)
        block_text = block.text()
        layout = block.layout()
        origin = document.documentLayout().blockBoundingRect(block).topLeft()
        cap = metrics.capHeight() or metrics.ascent() * .72
        uniform_above = cap + pad_y + 1.0
        uniform_below = max(pad_y + 1.0, metrics.descent() * .95)
        rects = []
        for index in range(layout.lineCount()):
            line = layout.lineAt(index)
            line_start = line.textStart()
            line_end = line_start + line.textLength()
            first = max(begin-block.position(), line_start)
            last = min(end-block.position(), line_end)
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
            anchor_x = origin.x()+min(x0, x1)
            left = anchor_x+ink.left()-pad_x
            width = max(1., ink.width()+pad_x*2)
            if clamp_tight:
                # Tight non-space neighbors (e.g. `(tight)` or `调用`x`接口`) leave no
                # word space for external horizontal padding; keep pill edges from
                # slicing adjacent glyphs while still giving spacious neighbors full pad_x.
                right = left + width
                if first > line_start and first - 1 < len(block_text):
                    prev_ch = block_text[first - 1]
                    if not (prev_ch.isspace() or prev_ch in "。，、；：？！）》」』】—…"):
                        left = max(left, anchor_x - 0.6)
                if last < line_end and last < len(block_text):
                    next_ch = block_text[last]
                    if not (next_ch.isspace() or next_ch in "（《「『【"):
                        right = min(right, origin.x() + max(x0, x1) + 0.6)
                width = max(1., right - left)
            # Keep pill borders inside the paintable viewport so a span starting
            # at column 0 or ending at the right wrap edge never loses its rounded cap.
            right = left + width
            left = max(0.0, left)
            viewport_w = float(self.viewport().width())
            if viewport_w > 0 and self.horizontalScrollBar().maximum() == 0:
                right = min(viewport_w, max(left + 1.0, right))
            width = max(1.0, right - left)
            # 垂直：以墨迹自己的中线为锚，芯片上下各留 pad_y。
            # 不能用行盒居中——行盒比拉丁字形高出一大截，会把芯片顶到
            # 中文字缝里去。所以先算墨迹在文档坐标里的上下沿，再对称外扩。
            baseline = origin.y()+line.y()+line.ascent()
            if uniform_height:
                top = baseline-uniform_above
                height = max(1., uniform_above+uniform_below)
            else:
                ink_top = baseline+ink.top()
                top = ink_top-pad_y
                height = max(1., ink.height()+pad_y*2)
            rects.append(QRectF(left, top, width, height))
        return rects

    def _paint_inline_code_pills(self, painter, dirty_rect):
        """Draw subtle pill chips behind inline code spans."""
        document = self.document()
        offset = QPointF(-self.horizontalScrollBar().value(), -self.verticalScrollBar().value())
        clip = QRectF(dirty_rect)
        clip_top = clip.top() - 8.0
        clip_bottom = clip.bottom() + 8.0
        accent_color = theme.token_color('inline_code_accent')
        dark = theme.is_dark()
        animated = theme.animation_enabled()
        accent_fill = QColor(theme.token_color('accent_soft'))
        accent_fill.setAlpha(190 if not dark else 155)
        accent_stroke = QColor(theme.token_color('accent'))
        accent_stroke.setAlpha(48)
        if animated:
            neutral_fill = QColor(theme.token_color('table_header'))
            neutral_stroke = QColor(theme.token_color('border'))
            neutral_stroke.setAlpha(120)
        else:
            neutral_fill = QColor(theme.token_color('artifact_pill_bg'))
            neutral_fill.setAlpha(205)
            neutral_stroke = QColor(theme.token_color('artifact_border'))
            neutral_stroke.setAlpha(210)
        cache_key = (
            document.revision(),
            self.viewport().width(),
            self.horizontalScrollBar().maximum() == 0,
            document.defaultFont().key(),
            accent_color.rgba(),
            id(self._inline_codes),
            len(self._inline_codes),
        )
        cached = getattr(self, '_inline_pill_geom_cache', None)
        if cached is not None and cached[0] == cache_key:
            span_cache = cached[1]
        else:
            span_cache = {}
            self._inline_pill_geom_cache = (cache_key, span_cache)
        off_y = offset.y()
        doc_layout = document.documentLayout()
        cursor = None
        band_top = clip_top - off_y - 32.0
        band_bottom = clip_bottom - off_y + 32.0
        for key in self._inline_codes:
            entry = span_cache.get(key)
            if entry is None:
                begin, end = key
                block = document.findBlock(begin)
                if not block.isValid():
                    span_cache[key] = ()
                    continue
                block_rect = doc_layout.blockBoundingRect(block)
                # 仅计算与当前绘制裁切带相交的段落，流式长文不再每帧全量排版所有药丸。
                if block_rect.bottom() < band_top or block_rect.top() > band_bottom:
                    continue
                if cursor is None:
                    cursor = QTextCursor(document)
                cursor.setPosition(begin)
                in_table = cursor.currentTable() is not None
                cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
                is_accent = cursor.charFormat().foreground().color() == accent_color
                pad_x, pad_y = (5.5, 2.5) if in_table else (5.0, 2.3)
                rects = self._inline_code_span_rects(
                    begin, end, pad_x=pad_x, pad_y=pad_y, uniform_height=True, clamp_tight=not in_table
                )
                if not rects:
                    span_cache[key] = ()
                    continue
                min_y = min(r.top() for r in rects)
                max_y = max(r.bottom() for r in rects)
                entry = (min_y, max_y, is_accent, in_table, tuple(rects))
                span_cache[key] = entry
            if not entry:
                continue
            min_y, max_y, is_accent, in_table, rects = entry
            if max_y + off_y < clip_top:
                continue
            if min_y + off_y > clip_bottom:
                if not in_table:
                    break
                continue
            fill, stroke = ((accent_fill, accent_stroke) if is_accent
                            else (neutral_fill, neutral_stroke))
            last_idx = len(rects) - 1
            for idx, rect in enumerate(rects):
                pill = rect.translated(offset)
                if not pill.intersects(clip):
                    continue
                _paint_inline_pill_slice(
                    painter, pill, 5.0, fill=fill, border=stroke,
                    open_left=idx > 0, open_right=idx < last_idx,
                )

    def _paint_table_inline_pills(self, painter, dirty_rect):
        """Compatibility alias for `_paint_inline_code_pills`."""
        self._paint_inline_code_pills(painter, dirty_rect)

    def inline_code_rects(self):
        """Glyph-anchored bounds for wrapped inline code spans."""
        result = []
        for begin, end in self._inline_codes:
            result.extend(self._inline_code_span_rects(begin, end))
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

    def context_actions(self, event):
        table = self.cursorForPosition(event.pos()).currentTable()
        if table is None:
            return []
        # Capture data now: a streaming tail may be replaced while the
        # context menu is open, invalidating its original QTextTable.
        data = table_clipboard(table)
        return [("复制表格", "", lambda data=data: QApplication.clipboard().setMimeData(data), True)]

    def clear_selection(self):
        cursor = self.textCursor()
        if cursor.hasSelection():
            cursor.clearSelection()
            self.setTextCursor(cursor)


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
        if self.isVisible() and (self.underMouse() or self._content_hover):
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


_ROW_OPTICAL_CACHE: dict[str, tuple[float, float, float, float]] = {}


def _row_optical_metrics(font: QFont) -> tuple[float, float, float, float]:
    """Cached ``(line_height, ascent, glyph_mid_from_baseline, visual_shift)`` for mixed CJK/Latin rows."""
    key = font.key()
    cached = _ROW_OPTICAL_CACHE.get(key)
    if cached is not None:
        return cached
    layout = QTextLayout("已查看图像", font)
    layout.beginLayout()
    line = layout.createLine()
    layout.endLayout()
    metrics = QFontMetricsF(font)
    line_height = line.height() if line.isValid() else metrics.height()
    ascent = line.ascent() if line.isValid() else metrics.ascent()
    bounds = [run.rawFont().boundingRect(g) for run in layout.glyphRuns() for g in run.glyphIndexes()]
    if bounds:
        glyph_mid = (min(b.top() for b in bounds) + max(b.bottom() for b in bounds)) / 2.0
    else:
        glyph_mid = -metrics.capHeight() / 2.0
    result = (line_height, ascent, glyph_mid, typography.visual_centre_shift(font))
    _ROW_OPTICAL_CACHE[key] = result
    return result


def _row_optical_center_y(font: QFont, height: float) -> float:
    """Visual vertical midpoint of text painted by ``draw_text_centred`` inside ``height``."""
    line_height, ascent, glyph_mid, shift = _row_optical_metrics(font)
    box_top = max(0.0, (height - line_height) / 2.0)
    return box_top + ascent - shift + glyph_mid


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
        self.hover_path = ""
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
        line_height = math.ceil(_row_optical_metrics(self.verb_font)[0])
        self.setFixedHeight(max(20, self.fontMetrics().height() + 2, line_height + 2))
        parent = self.parentWidget()
        if isinstance(parent, ToolRecord):
            parent._sync_glyph_alignment()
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

    def set_hover_path(self, path):
        self.hover_path = path or ""
        self._sync_tooltip()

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

    def _cached_layout(self):
        suffix_room = self._suffix_room()
        gap = self._argument_gap()
        key = (self.width(), self.verb, self.arguments, suffix_room, gap,
               self.verb_font.key(), self.argument_font.key())
        cached = getattr(self, '_layout_cache', None)
        if cached is not None and cached[0] == key:
            return cached[1]
        shown_verb = QFontMetrics(self.verb_font).elidedText(
            self.verb, Qt.TextElideMode.ElideRight,
            max(0, self.width() - self.CHEVRON_ROOM - suffix_room))
        verb_width = QFontMetrics(self.verb_font).horizontalAdvance(shown_verb)
        left, tail, shown = verb_width + gap, verb_width, ''
        room = max(0, self.width() - left - self.CHEVRON_ROOM - suffix_room)
        if self.arguments and room > 12:
            metrics = QFontMetrics(self.argument_font)
            shown = metrics.elidedText(self.arguments, Qt.TextElideMode.ElideRight, room)
            tail = left + metrics.horizontalAdvance(shown)
        result = (shown_verb, verb_width, left, room, shown, tail)
        self._layout_cache = (key, result)
        return result

    def _shown_verb(self):
        return self._cached_layout()[0]

    def _text_layout(self):
        return self._cached_layout()[1:]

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
        # or file-backed rows need a full-path preview; the full command stays in details.
        from codepulse.desktop.theme.desktop_tooltip import TIP_MAX_WIDTH, TOOLTIP_FONT_SIZE, wrap_tip_text
        shown = self._text_layout()[3]
        verb_clipped = self._shown_verb() != self.verb
        clipped = verb_clipped or shown != self.arguments
        text = ""
        if verb_clipped and not self.opened:
            width = max(1, min(typography.ui_px(TIP_MAX_WIDTH) - 24, self.width()))
            text = wrap_tip_text(self.verb, ui.ui_font(TOOLTIP_FONT_SIZE), width, max_lines=2)
        elif self.file_path:
            text = self.file_path
        elif self.hover_path and not self.opened:
            text = self.hover_path
        elif clipped and not self.opened:
            width = max(1, min(typography.ui_px(TIP_MAX_WIDTH) - 24, self.width()))
            text = wrap_tip_text(self.arguments, ui.ui_font(TOOLTIP_FONT_SIZE), width, max_lines=2)
        self.setToolTip(text)

    def resizeEvent(self, event):
        self._position_suffix()
        self._sync_tooltip()
        super().resizeEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            verb_width, left, room, shown, tail = self._text_layout()
            painter.setFont(self.verb_font)
            hover = self._content_hover
            ink = theme.token_color('activity_hover' if hover else 'activity_ink')
            painter.setPen(ink)
            typography.draw_text_centred(painter, QRect(0, 0, verb_width + 2, self.height()),
                                         self._shown_verb())
            if shown:
                painter.setFont(self.argument_font)
                painter.setPen(ink)
                typography.draw_text_centred(painter, QRect(left, 0, room, self.height()), shown)
            if self.property('persistentDisclosure') or self._content_hover or self.paints_keyboard_focus():
                center_y = _row_optical_center_y(self.verb_font, self.height())
                ui.draw_chevron(painter, QPointF(min(tail + self._suffix_room() + 10, self.width()-6), center_y), size=3.2,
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
        with QPainter(self) as painter:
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


def aggregates_failure(event) -> bool:
    """这条工具事件的结果是否只该折成计数（只读尝试、且不是要用户动手的失败）。"""
    result = getattr(event, 'result', None)
    return bool(result is not None and result.is_error
                and failure_presentation(event.name, result.code,
                                         getattr(event, 'execution_status', '')) == 'aggregate')


def aggregated_phrase(names) -> str:
    """折叠行那句提示：能点名就点名，混着就说"项"（措辞只有 `pending_phrase` 一处）。"""
    pending = pending_phrase([], list(names))
    return f'另有 {pending}' if pending else ''


_INTERRUPTED_CODES = frozenset({'user_steering_interrupted', 'user_steering_pending'})
_PENDING_STATUSES = frozenset({'not_applied', 'waiting', 'stopped'})


def _failure_entry(item) -> tuple[str, str, str]:
    if isinstance(item, tuple):
        return canonical_tool_name(item[0]), item[1], item[2]
    return canonical_tool_name(item), '', ''


def pending_phrase(kept, folded) -> str:
    """摘要末尾那句未成项的计数（不带「另有」，由调用方拼）。

    仅真正被中断/未执行的步骤才称「未完成」；已运行结束但失败或返回非零退出码的
    操作统一标为「未成功」（同一类动作可点名时直接点出命令/网页），避免与顶部
    「已完成」语义矛盾。
    """
    kept_items = [_failure_entry(item) for item in kept]
    folded_items = [_failure_entry(item) for item in folded]
    items = [*kept_items, *folded_items]
    if not items:
        return ''
    total = len(items)
    if kept_items and all(
        code in _INTERRUPTED_CODES or status in _PENDING_STATUSES
        for _, code, status in kept_items
    ):
        return f'{total} 项未完成'
    if all(name == 'web_fetch' for name, _, _ in items):
        return f'{total} 个网页未读取'
    if all(name == 'run' for name, _, _ in items):
        return f'{total} 次命令未成功'
    return f'{total} 项未成功'


_PULSING_TOOL_GLYPHS = weakref.WeakSet()
_TOOL_PULSE_TIMER = None


def _tick_pulsing_tool_glyphs():
    for glyph in tuple(_PULSING_TOOL_GLYPHS):
        if not isValid(glyph) or not glyph._pulsing:
            _PULSING_TOOL_GLYPHS.discard(glyph)
            continue
        if not glyph.isVisible():
            continue
        win = glyph.window()
        if win is not None and win is not glyph and win.isMinimized():
            continue
        glyph.update()
    if not _PULSING_TOOL_GLYPHS and _TOOL_PULSE_TIMER is not None:
        _TOOL_PULSE_TIMER.stop()


def _sync_tool_pulse_timer(glyph, active: bool):
    global _TOOL_PULSE_TIMER
    if active:
        _PULSING_TOOL_GLYPHS.add(glyph)
        if _TOOL_PULSE_TIMER is None:
            app = QApplication.instance()
            if app is None:
                return
            _TOOL_PULSE_TIMER = QTimer(app)
            _TOOL_PULSE_TIMER.setTimerType(Qt.TimerType.CoarseTimer)
            _TOOL_PULSE_TIMER.setInterval(40)
            _TOOL_PULSE_TIMER.timeout.connect(_tick_pulsing_tool_glyphs)
        if not _TOOL_PULSE_TIMER.isActive():
            _TOOL_PULSE_TIMER.start()
    else:
        _PULSING_TOOL_GLYPHS.discard(glyph)
        if not _PULSING_TOOL_GLYPHS and _TOOL_PULSE_TIMER is not None:
            _TOOL_PULSE_TIMER.stop()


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
        self._pixmap_env_key = None
        self._pulsing = False
        self._origin = 0.0
        self._center_y = None

    def set_row_alignment(self, row_height: int, center_y: float) -> None:
        """Match sibling RowTitle height and align the 18x18 icon to its text midpoint."""
        target_height = max(18, int(row_height))
        if self.height() != target_height or self.width() != 18:
            self.setFixedSize(18, target_height)
        self._center_y = float(center_y)
        self.update()

    def set_symbol(self, symbol, role):
        self._symbol, self._icon_role = symbol, role
        self._refresh_pixmap()

    def _refresh_pixmap(self):
        if self._symbol is None:
            return
        env_key = (theme.current(), self.devicePixelRatioF())
        key = self._symbol, theme.token(self._icon_role), env_key[1]
        if key != self._icon_key:
            from codepulse.desktop.workspace.desktop_workspace import icon_pixmap
            self.setPixmap(icon_pixmap(*key, size=18))
            self._icon_key = key
        self._pixmap_env_key = env_key

    def set_pulsing(self, on):
        on = bool(on)
        if on == self._pulsing:
            return
        self._pulsing = on
        if on:
            self._origin = time.monotonic()
        _sync_tool_pulse_timer(self, on)
        self.update()

    def paintEvent(self, event):
        env_key = (theme.current(), self.devicePixelRatioF())
        if env_key != self._pixmap_env_key:
            self._refresh_pixmap()
        pixmap = self.pixmap()
        if pixmap is None or pixmap.isNull():
            super().paintEvent(event)
            return
        ratio = self.devicePixelRatioF() or 1.0
        w, h = pixmap.width() / ratio, pixmap.height() / ratio
        center_y = self._center_y if self._center_y is not None else self.height() / 2.0
        origin = QPointF(round((self.width() - w) / 2 * ratio) / ratio,
                         round((center_y - h / 2.0) * ratio) / ratio)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
            if self._pulsing:
                phase = ((time.monotonic()-self._origin)*1000 % self.PULSE_MS)/self.PULSE_MS
                painter.setOpacity(0.35+0.65*(0.5-0.5*math.cos(phase*2*math.pi)))
            painter.drawPixmap(origin, pixmap)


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
        self._resolved_retry = False
        # 本段被插话切断时置真：结果会跟在下一条消息里，这里不再冒充「正在执行」。
        self._frozen = False
        self.result = None
        self.execution_status = ''
        self._failure_reason_output = None
        self._failure_reason = ''
        # 只读尝试的失败默认不占行，折进过程区末尾的一行计数；用户点开才露出来。
        self._quiet_activity = False
        self._aggregated = False
        self.revealed = False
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
        self.dot.setStyleSheet("background:transparent; border:0;")
        header.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignVCenter)
        self.toggle = RowTitle(self)
        self.toggle.setCheckable(True)
        self.toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggle.toggled.connect(self._toggle)
        self.toggle.clicked.connect(self._user_toggle)
        self.toggle.fileActivated.connect(self._open_edited_file)
        header.addWidget(self.toggle, 1, Qt.AlignmentFlag.AlignVCenter)
        self._sync_glyph_alignment()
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
        theme.style_widget(self.kind, "background:transparent; border:none; color:@muted; font-size:13px;")
        header.addWidget(self.kind, 0)
        header.addStretch()
        # Retain the diagnostic buffer for internal consumers, outside the UI.
        # 该缓冲区在界面中始终隐藏（展示走可读卡片），改为首次访问 `.content` 时
        # 懒创建 ChatPlainTextEdit，避免每条工具记录白建编辑器、QTextDocument 与双滚动条。
        self._content = None
        self._content_text = ""
        self._content_fixed_height = 62
        layout.addWidget(self.details)
        self.details.hide()
        self.update_event(event)

    @property
    def content(self):
        editor = self._content
        if editor is None:
            editor = ChatPlainTextEdit(self)
            editor.setReadOnly(True)
            # Cursor-based streaming must not retain an undo history for tool output.
            editor.setUndoRedoEnabled(False)
            editor.setFont(chat_font(14, mono=True))
            theme.style_widget(editor,
                "background:transparent; border:none; color:@ink_soft;"
                f" font-family:{typography.font_css(mono=True)};"
                f" font-weight:{typography.font_weight(mono=True)}; font-size:14px;")
            editor.viewport().setAutoFillBackground(False)
            editor.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            editor.hide()
            if self._content_text:
                editor.setPlainText(self._content_text)
            editor.setFixedHeight(self._content_fixed_height)
            self._content = editor
        return editor

    @content.setter
    def content(self, value):
        self._content = value

    def plain_text(self) -> str:
        if self._content is not None:
            return self._content.toPlainText()
        return self._content_text

    def _replace_content_text(self, old: str, new: str) -> None:
        if self._content is not None:
            self._content.setPlainText(self._content.toPlainText().replace(old, new))
        self._content_text = self._content_text.replace(old, new)
        if getattr(self, "_last_content", None) is not None:
            self._last_content = self._last_content.replace(old, new)

    def _sync_glyph_alignment(self):
        toggle = getattr(self, 'toggle', None)
        if toggle is None:
            return
        height = toggle.height()
        self.dot.set_row_alignment(height, _row_optical_center_y(toggle.verb_font, height))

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
        from codepulse.desktop.workspace.desktop_artifacts import open_artifact, workspace_for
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
        # 结果码自带一句合格的原因时用它：正文是写给模型的长句（「已按用户最新
        # 补充中止此步骤：执行被中断…」），塞进折叠行标题会把一整段话挤进去。
        short = code_reason(getattr(self.result, 'code', '') or '')
        if short:
            return short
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
        # Tool state changes here; RowTitle handles clipping on resize itself.
        # Rebuilding this row on every divider move repolishes all tool icons.
        symbol = tool_icon(self.name)
        self.dot.set_symbol(
            symbol,
            'danger' if self.failed and not self.quiet_failure and not self._resolved_retry else 'activity_ink',
        )
        # 执行中让图标自己呼吸，替代原来"一行蓝点 + 静态图标"的双重状态提示。
        # 被切断的段落（seal）不再呼吸：它已经交出去了，动画留在原地就是假活。
        self.dot.set_pulsing(self.state in {"requested", "start", "waiting"} and not self._frozen)
        self.kind.hide()
        reason = self.failure_reason()
        title = tool_activity_title(self.name, self.state, reason)
        summary = self.summary()
        raw_path = str(self.arguments.get('path') or self.arguments.get('file_path') or '')
        file_path = str(self.arguments.get('path') or '') if self.name in EDIT_TOOLS else ''
        hover_path = (
            raw_path
            if (file_path or (self.name in {'read', 'validate_file', 'read_media'} and raw_path and raw_path != summary))
            else ''
        )
        if file_path:
            summary = file_path.replace('\\', '/').rsplit('/', 1)[-1]
        if self.name in EDIT_TOOLS and self.state == 'end' and self.toggle.isChecked():
            title, summary, file_path, hover_path = '已编辑的文件', '', '', ''
        # Keep each operation identifiable in the timeline without opening its
        # arguments: paths, queries, commands, and locations stay in the row.
        # 动作与参数分成两段画（中间不插「·」），参数由 RowTitle 自己省略。
        if hasattr(self, 'canonical_title') and tool_display(self.name)[1] == '工具':
            title, summary = self.canonical_title, ""
            file_path, hover_path = '', ''
            if self.state in {'failed', 'notice', 'uncertain'}:
                title = {'failed': '执行失败', 'notice': '未完成', 'uncertain': '结果不确定'}[self.state] + ' · ' + title
            if reason:
                title += f' · {reason}'
        if self.quiet_failure and self.name in {'find', 'search', 'discover_tools'}:
            title = '查找提示' if self.name != 'discover_tools' else '工具选择提示'
            if self.result is not None and self.result.code == 'timeout':
                title += ' · 可缩小目录继续查找'
            # Preserve diagnostics in expandable details, not a red error banner.
        self.toggle.set_hover_path(hover_path)
        self.toggle.set_file_path(file_path)
        self.toggle.set_row(title, summary, self.toggle.isChecked())
        self.toggle.setAccessibleName(title+(" · "+summary if summary else ""))
        self.toggle.setAccessibleDescription("展开操作详情" if not self.toggle.isChecked() else "收起操作详情")
        self._render_stats()
        quiet = self._recovered_failure or quiet_tool_activity(self.name, self.arguments, self.state, failed=self.failed)
        self._quiet_activity = quiet
        # 只读尝试的普通失败不单独出行：同一个失败在摘要、行、验收记录里各说一遍，
        # 只会把用户想看的结果挤下去。计数与展开入口由 ActivityPanel 统一给。
        self._aggregated = bool(
            not quiet and self.failed and self.result is not None
            and failure_presentation(self.name, self.result.code, self.execution_status) == 'aggregate')
        self._sync_visibility()

    def _sync_visibility(self):
        self.setVisible(not self._quiet_activity and (not self._aggregated or self.revealed))

    def set_revealed(self, revealed):
        """用户点了「另有 N 项未成功」：把折起来的这几条露出来（或再收起）。"""
        revealed = bool(revealed)
        if revealed == self.revealed:
            return
        self.revealed = revealed
        self._render_title()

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
        self.stats.setToolTip(f"+{self.added} / -{self.removed} 行")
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
        if event.approval_status:
            self.state = {'awaiting_approval': 'waiting', 'approved': 'start', 'denied': 'notice'}[event.approval_status]
        self.failed = result is not None and result.is_error
        self.quiet_failure = False
        if result is not None:
            self.output = result.content
            state = failure_state(result.is_error, result.code, self.execution_status, tool_name=self.name)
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
            self._content_text = "内容较长，展开后加载"
            self._content_fixed_height = 62
            self._last_content = None
            if self._content is not None:
                self._content.setPlainText(self._content_text)
                self._content.setFixedHeight(62)
        else:
            self._deferred_content = None
            self._set_content(self._format_arguments(), output)
        self._render_title()
        self.changed.emit()

    def freeze(self):
        """本段被切断：停掉"正在执行"的动效，但不给这条记录判结局。

        切断可能落在工具真还在跑的那一帧（长命令、等授权），此时它既没有结果
        也不该有结局——写成 failed 是假失败。只把脉冲停掉，标题保持原样。
        """
        if self._frozen:
            return
        self._frozen = True
        self._render_title()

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
        previous = getattr(self, "_last_content", None)
        height = min(180, max(62, (content.count("\n")+1)*21+6))
        self._content_text = content
        self._content_fixed_height = height
        editor = self._content if isinstance(self, ToolRecord) else self.content
        if content != previous:
            if editor is not None:
                if previous is not None and len(content) <= 30_000 and content.startswith(previous):
                    selection = editor.textCursor()
                    anchor, position = selection.anchor(), selection.position()
                    cursor = QTextCursor(editor.document())
                    cursor.movePosition(QTextCursor.MoveOperation.End)
                    cursor.insertText(content[len(previous):])
                    if anchor != position:
                        selection.setPosition(anchor)
                        selection.setPosition(position, QTextCursor.MoveMode.KeepAnchor)
                        editor.setTextCursor(selection)
                else:
                    editor.setPlainText(content)
            self._last_content = content
        if editor is not None:
            editor.setFixedHeight(height)
        # Internal text consumers keep the result; the UI uses readable cards.
        self._card_output = self.output if self.output else output
        self._sync_card()

    def _build_card(self, output):
        """Every operation exposes only its readable result view."""
        if self.name in {'browser', 'browser_snapshot', 'open_preview', 'start_preview'}:
            from codepulse.desktop.workspace.desktop_browser_detail import BrowserToolDetail
            card = BrowserToolDetail(self.name, self.arguments, output,
                                     failed=self.failed and not self.quiet_failure,
                                     quiet_failure=self.quiet_failure, state=self.state, parent=self.details)
            card.changed.connect(self.changed)
            return card
        if self.name in EDIT_TOOLS and not self.failed and self.state == 'end':
            from codepulse.desktop.workspace.desktop_edit_preview import FileEditPreview
            return FileEditPreview(self.name, self.arguments, self.details)
        if self.name == 'run':
            from codepulse.desktop.chat.desktop_tool_details import shell_tool_card
            return shell_tool_card(self.arguments, output, failed=self.failed and not self.quiet_failure,
                                   state=self.state, parent=self.details)
        if self.name == 'read' and not self.failed and self.state == 'end':
            from codepulse.desktop.workspace.desktop_file_preview import FileReadPreview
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
        from codepulse.desktop.chat.desktop_tool_details import readable_tool_card
        return readable_tool_card(self.arguments, output, failed=self.failed and not self.quiet_failure,
                                  state=self.state, parent=self.details,
                                  compact_result=self.name in {'search', 'find'})

    def _sync_card(self):
        """Build on first opening or changed data; folding keeps the reading state."""
        if not self.toggle.isChecked() or (self._card is not None and not self._card_dirty):
            return
        card = self._build_card(self._card_output)
        if card is not None:
            from codepulse.desktop.chat.desktop_tool_style import apply_tool_detail_style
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
                              'background:@glass_bg; border-radius:10px;') + ' }')
        if self._content is not None:
            self._content.hide()


class ProcessSummary(ui.KeyboardFocusMixin, QPushButton):
    """收尾行：「已完成，用时 N」+ 展开箭头。过程区的展开入口就是它本身。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.expanded = False
        self.has_details = False
        self.always_show_chevron = False
        self.setFont(ui.ui_font(14, 400))
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.has_details and (
                self.expanded or self.always_show_chevron
                or self.underMouse() or self.paints_keyboard_focus()):
            fm = QFontMetricsF(self.font())
            text = self.text()
            if text:
                baseline_y = self.height() / 2 + (fm.ascent() - fm.descent()) / 2
                # QPushButton 经样式表绘制的文字视觉中心比 tightBoundingRect 偏低约 1px；
                # 加 1.0px 补偿后箭头中心与中英文混排字形视觉中线齐平。
                center_y = baseline_y + fm.tightBoundingRect(text).center().y() + 1.0
            else:
                center_y = self.height() / 2 + typography.visual_centre_shift(self.font()) + 1.0
            with QPainter(self) as painter:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                highlighted = self.isEnabled() and (self.underMouse() or self.paints_keyboard_focus())
                ui.draw_chevron(painter, QPointF(self.width()-11, center_y),
                                size=3.5, color=theme.token_color("ink" if highlighted else "muted"),
                                direction="down" if self.expanded else "right")


class ProcessHeader(QWidget):
    """The persistent completion disclosure, above the collapsible turn."""

    def paintEvent(self, event):
        if self.property('completed') and self.property('show_divider') is not False:
            with QPainter(self) as painter:
                ui.draw_hairline(painter, 0, self.height() - 1, self.width(),
                                 color=theme.token('line_strong'))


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
            center_y = _row_optical_center_y(self.label_font, self.height())
            if self.leading_symbol:
                from codepulse.desktop.workspace.desktop_workspace import ICONS, paint_icon
                ICONS.setdefault('thought', '<ellipse cx="12" cy="12" rx="10" ry="4" transform="rotate(45 12 12)"/><ellipse cx="12" cy="12" rx="10" ry="4" transform="rotate(-45 12 12)"/><circle cx="12" cy="12" r="1"/>')
                paint_icon(painter, self.leading_symbol, ink.name(),
                           QRectF(0, center_y - 9.0, 18, 18))
            if self.property('persistentDisclosure') or self._content_hover or self.paints_keyboard_focus():
                ui.draw_chevron(painter, QPointF(min(self._content_end()+10, self.width()-6), center_y), size=3,
                                color=ink, direction="down" if self.isChecked() else "right")
            painter.setPen(ink)
            painter.setFont(self.label_font)
            text = self._display_text()
            typography.draw_text_centred(painter, self.rect().adjusted(self._text_left(), 0, -self.CHEVRON_ROOM-4, 0), text)
            if self.trailing:
                trailing = self._trailing_rect()
                painter.save()
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(ink)
                painter.drawEllipse(QPointF(trailing.left()-10, center_y), 1.9, 1.9)
                painter.restore()
                typography.draw_text_centred(painter, trailing, self.trailing)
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
                f" font-family:{typography.font_css(font.families())};"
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
        self._paused_for_input = False
        self.suppress_header = False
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
        self._waiting_tools = set()
        self._has_error_records = False
        # 「已查看 N 张图像」折叠条（逆向 WorkBuddy toolImagePreview 的本端口）。
        # 一个回合（ActivityPanel）最多一条；按 tool_id 去重，流式重放同一
        # 工具事件不会重复计数。
        self._image_strip = None
        self._image_strip_tools = set()
        # 「另有 N 项未成功 ›」：只读失败折成的一行，点开才是那几条原始记录。
        self._aggregate_row = None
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
            self._sync_turn_resolutions()

    def _turn_segments(self):
        owner = getattr(self, '_stream_owner', None)
        if owner is None:
            return (self,)
        head = owner.turn_head or owner
        sections = []
        for seg in (head, *head.turn_segments):
            activity = getattr(seg, 'activity', None)
            if activity is not None and activity not in sections:
                sections.append(activity)
        return tuple(sections) if sections else (self,)

    def _turn_attempts(self):
        attempts = []
        for activity in self._turn_segments():
            if activity._deferred_stream is not None:
                attempts.extend(activity._deferred_stream.native_tools.values())
            else:
                attempts.extend(activity._records.values())
        return tuple(attempts)

    def _sync_turn_resolutions(self):
        segments = self._turn_segments()
        if not any(seg._has_error_records for seg in segments):
            return
        turn_attempts = self._turn_attempts()
        recovered = recovered_tool_failures(turn_attempts)
        resolved_runs = resolved_nonzero_run_retries(turn_attempts)
        for seg in segments:
            if seg._deferred_stream is not None:
                if seg is not self:
                    seg._refresh_summary(not seg.process_content.isHidden())
                continue
            changed = False
            for previous in seg._records.values():
                hidden = previous.tool_id in recovered
                resolved = previous.tool_id in resolved_runs
                if previous._recovered_failure != hidden or previous._resolved_retry != resolved:
                    previous._recovered_failure = hidden
                    previous._resolved_retry = resolved
                    previous._render_title()
                    changed = True
            if changed and seg is not self:
                seg._refresh_summary(not seg.process_content.isHidden())

    def _history_tool_names(self):
        """摘要只报**有效**操作。

        以前按工具名去重、不看结果，两个 `web_fetch` 全失败时摘要仍写「读取了网页」，
        而下面三行又写着「未完成」——同一屏里自相矛盾。失败的只读尝试改由
        `_trial_failures()` 收成一句计数。
        """
        if self._deferred_stream is not None:
            recovered = recovered_tool_failures(self._deferred_stream.native_tools.values())
            return [event.name for event in self._deferred_stream.native_tools.values()
                    if event.tool_id not in recovered
                    # 与就地记录同一条口径：失败的不进摘要（含只读尝试与真错误）。
                    and not (event.result is not None and event.result.is_error)
                    and not quiet_tool_activity(event.name, event.arguments, event.phase.value,
                                               failed=bool(event.result and event.result.is_error))]
        return [record.name for record in self._records.values()
                if not record.failed and not record._recovered_failure
                and not quiet_tool_activity(record.name, record.arguments, record.state, failed=record.failed)]

    def _failure_rows(self, *, include_resolved_runs: bool = False):
        """本轮失败行的两本账：(逐条保留的, 折成计数的)，每项为 `(工具名, 错误码, 执行状态)`。

        摘要只报有效操作，但逐条保留的失败仍占一行——入口得留着，否则一个只失败了的
        回合会把过程区整块藏掉，用户再也看不到原因；不过同参数重跑已通过的 `run`
        只保留明细行用于审计，不再在折叠摘要里重复报警。
        """
        kept, folded = [], []
        turn_attempts = self._turn_attempts()
        if self._deferred_stream is not None:
            recovered = recovered_tool_failures(turn_attempts)
            resolved_runs = set() if include_resolved_runs else resolved_nonzero_run_retries(turn_attempts)
            for event in self._deferred_stream.native_tools.values():
                if (event.tool_id in recovered or event.tool_id in resolved_runs
                        or event.result is None or not event.result.is_error
                        or quiet_tool_activity(event.name, event.arguments, event.phase.value, failed=True)):
                    continue
                entry = (event.name, event.result.code, getattr(event, 'execution_status', ''))
                (folded if aggregates_failure(event) else kept).append(entry)
            return kept, folded
        resolved_runs = set() if include_resolved_runs else resolved_nonzero_run_retries(turn_attempts)
        for record in self._records.values():
            if (not record.failed or record._recovered_failure or record._quiet_activity
                    or record.tool_id in resolved_runs):
                continue
            code = record.result.code if record.result is not None else ''
            entry = (record.name, code, record.execution_status)
            (folded if record._aggregated else kept).append(entry)
        return kept, folded

    def _trial_failures(self):
        """被折成计数的只读失败（名字列表）。历史首屏还没建明细时从存档事件取。"""
        return self._failure_rows()[1]

    def _aggregated_records(self):
        # 被同参重试救回来的那些已经由 `_recovered_failure` 收走，不再计入聚合行。
        return [record for record in self._records.values()
                if record._aggregated and not record._recovered_failure and not record._quiet_activity]

    def _refresh_aggregate_row(self):
        """把这一轮折起来的只读失败收在过程区末尾，默认收起。"""
        names = self._trial_failures()
        records = self._aggregated_records()
        if not records:
            # 历史首屏的明细还没建：等展开过程区时再补这一行。
            if self._aggregate_row is not None:
                self._aggregate_row.hide()
            return
        if self._aggregate_row is None:
            row = ActivityDisclosure(self.process_content)
            row.setProperty('persistentDisclosure', True)
            row.label_font = ui.ui_font(14, 400, tracking=0)
            row.setFont(row.label_font)
            row.toggled.connect(self._toggle_aggregated)
            # 紧跟在工具组之后、验收记录之前。
            self._process_layout.insertWidget(1, row)
            self._aggregate_row = row
        row = self._aggregate_row
        row.setText(aggregated_phrase(names))
        row.setVisible(True)
        row.setAccessibleDescription(
            '收起这几条记录' if row.isChecked() else '展开这几条未成功的记录')

    def _toggle_aggregated(self, checked):
        records = self._aggregated_records()
        def change():
            for record in records:
                record.set_revealed(checked)
        self._change_disclosure(self._aggregate_row, change)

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
        owner = getattr(self, '_stream_owner', None)

        def change():
            self.setVisible(self.has_own_details() and expanded)
            if owner is not None:
                for seg in owner.turn_segments:
                    if seg.activity is not None:
                        seg.activity._history_expanded = expanded
                        seg.activity.setVisible(seg.activity.has_own_details() and expanded)
                        seg.activity._refresh_summary()

        self._change_disclosure(self.header, change)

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
        self.layout().setSpacing(4)
        theme.style_widget(self.phase_label, "color:@muted; font-size:14px; background:transparent;")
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
        names = self._history_tool_names()
        tool_count = len(names)
        count = f"{tool_count}次操作" if tool_count else ""
        own_details = self.has_own_details(names=names)
        details = self.has_details(names=names)
        # Late results may add details, but must never open a completed turn.
        if self._finished:
            self.setVisible(own_details and self._history_expanded)
        if self.suppress_header:
            self.elapsed_label.setVisible(False)
            self.summary_toggle.setVisible(False)
            self.header.setProperty('completed', self._finished)
            self.header.setVisible(False)
            self.header.update()
            self._refresh_activities(names=names, details=own_details)
            self._refresh_aggregate_row()
            return
        timed = self.show_elapsed and self.elapsed >= 1
        text = self._outcome + (f"，用时 {short_duration(self.elapsed)}" if timed else "")
        visible = (not self._paused_for_input) and self._finished and (details or timed or self._outcome != "已完成")
        self.summary_toggle.expanded = self._history_expanded
        self.summary_toggle.has_details = details
        self.summary_toggle.always_show_chevron = self._outcome != "已完成"
        self.summary_toggle.setEnabled(details)
        self.summary_toggle.setCursor(Qt.CursorShape.PointingHandCursor if details else Qt.CursorShape.ArrowCursor)
        self.summary_toggle.setText(text)
        self.summary_toggle.setVisible(visible)
        live = (not self._paused_for_input) and self.running and not self._finished and self.show_elapsed
        self.elapsed_label.setVisible(live)
        self.header.setProperty('completed', self._finished)
        if self._outcome == "已停止":
            owner = getattr(self, '_stream_owner', None)
            has_body = bool(
                owner is not None
                and (owner._full_body_text or (not owner.body.document().isEmpty() and owner.body.toPlainText().strip()))
            )
            has_below = has_body or (own_details and self._history_expanded)
            self.header.setProperty('show_divider', has_below)
        else:
            self.header.setProperty('show_divider', True)
        self.header.setVisible(live or visible)
        self.header.update()
        action = "收起过程" if self._history_expanded else "展开过程"
        self.summary_toggle.setAccessibleName(text + (f"，{action}" if details else ""))
        self.summary_toggle.setAccessibleDescription(
            (f"{action} · {count}" if count else action) if details else text)
        self.summary_toggle.update()
        self._refresh_activities(names=names, details=own_details)
        self._refresh_aggregate_row()

    def _refresh_activities(self, *, names=None, details=None):
        if names is None:
            names = self._history_tool_names()
        if details is None:
            details = self.has_details(names=names)
        labels = {
            'run': '运行了命令', 'edit': '编辑了文件', 'write': '创建了文件',
            'read': '已读取文件', 'read_image': '查看了图像', 'generate_image': '生成了图片', 'generate_video': '生成了视频', 'search': '搜索了文件内容',
            'find': '查找了文件', 'web_search': '搜索了网页', 'web_fetch': '读取了网页',
            'get_weather': '查询了天气',
        }
        visible_names = [name for name in names if name != 'discover_tools'] or list(names)
        parts = []
        called = []
        for name in visible_names:
            if name in labels:
                part = labels[name]
                if part not in parts:
                    parts.append(part)
                continue
            label, kind = tool_display(name)
            if name.startswith('mcp__') and kind == '工具':
                target = name[5:].split('__', 1)[0] or label
            else:
                target = label
            if target not in called:
                called.append(target)
        if called:
            parts.append('调用了 ' + '、'.join(called))
        kept, folded = self._failure_rows()
        if self.has_reasoning() and not parts:
            parts.append('进行了思考')
        if self._runs and not parts:
            parts.append('查看执行过程')
        if self.notices and not parts:
            parts.append('查看运行记录')
        text = '，'.join(parts[:3])+('等' if len(parts) > 3 else '')
        # 折起来的只读失败只留一句计数：要细节就点过程区末尾那一行。
        # 一个只失败了的回合也得有入口，所以没成功操作时这句自己顶上去。
        pending = pending_phrase(kept, folded)
        if pending:
            text = f'{text}，另有 {pending}' if text else f'有 {pending}'
        self.activities_toggle.setText(text)
        self.activities_toggle.setAccessibleDescription(
            '收起活动列表' if self.activities_toggle.isChecked() else '展开活动列表')
        self.activities_toggle.setVisible(self._finished and details)

    def has_own_details(self, *, names=None):
        if names is None:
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
        kept, folded = self._failure_rows(include_resolved_runs=True)
        return bool(deferred_details or names or self._reasoning or self._runs or self.notices
                    or kept or folded)

    def has_details(self, *, names=None):
        if self.has_own_details(names=names):
            return True
        if self.suppress_header:
            return False
        owner = getattr(self, '_stream_owner', None)
        if owner is not None:
            return any(seg.activity is not None and seg.activity.has_own_details()
                       for seg in owner.turn_segments)
        return False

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
            # 旁注（验收记录、协作结果、重试说明）是给人读的内容，不是工具行的
            # 元数据。整块压到 @activity_ink 后，一屏只剩一个灰：收尾行、工具行、
            # 旁注全是 #747577，看不出哪句该先读（2026-11-16 用户截图）。
            theme.style_widget(self._notices_label, 'color:@ink_soft; font-size:14px; background:transparent;')
            # 旁注是"结果之后的一句话"，不是过程区的标题：以前插在 index 0，
            # 用户还没看到任何结果，先读到一串没做到的条目（2026-11-20 截图）。
            self._process_layout.addWidget(self._notices_label)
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
        theme.style_widget(browser,
            f'font-family:{typography.font_css(font.families())}; '
            f'font-size:{font.pixelSize()}px; font-weight:400; '
            f'color:@ink; background:transparent; border:0; padding:{top}px 0 14px 0;')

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

    def status(self, text):
        """一句话阶段：不套 `set_phase` 的省略号和「思考中」归一。

        「正在压缩上下文」「正在停止」本身就是完整说法，`set_phase` 会再补一个
        省略号，读起来成两截。只有这一段还在跑的时候才写。
        """
        if not self.running or self.phase_label.retry is not None:
            return
        if self._response_kind == 'text' and not self._waiting_for_response:
            return
        if text == self.phase_label.text() and self.phase_label.isVisible():
            return
        self.phase_label.start(text)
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
        if event.phase == ToolPhase.START:
            for previous in self._records.values():
                if previous.tool_id != event.tool_id and previous.toggle.isChecked() and previous.state in {"end", "failed", "notice", "uncertain"} and not previous.user_toggled:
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
            if (event.phase == ToolPhase.REQUESTED and record.state == 'pending'
                    and not event.approval_status):
                self.changed.emit()
                return
        if record.state == 'waiting':
            self._waiting_tools.add(record.tool_id)
        else:
            self._waiting_tools.discard(record.tool_id)
        if record.failed:
            self._has_error_records = True
        if self.running and self._waiting_tools:
            self.phase_label.start('等待你的授权')
        owner = getattr(self, '_stream_owner', None)
        if owner is not None and owner.suppress_footer:
            self.phase_label.setVisible(False)
        if event.phase == ToolPhase.END and event.result is not None:
            self._sync_turn_resolutions()
        self._observe_image_views(event, record)
        if self.running:
            self.process_content.show()
            self.show()
        self._refresh_summary(not self.process_content.isHidden())
        self.changed.emit()

    def _observe_image_views(self, event, record):
        """图片查看类工具完成 → 并入「已查看 N 张图像」折叠条。

        采集时机对齐 WorkBuddy：END 事件（工具结果）一到达就进折叠条，
        流式中即时可见，不等回合结束。折叠条插在首个看图工具行的正后方，
        后续看图调用只往同一条里累加来源。
        """
        from codepulse.desktop.chat.desktop_image_strip import view_tool_sources
        if event.tool_id in self._image_strip_tools:
            return
        sources = view_tool_sources(event)
        if not sources:
            return
        self._image_strip_tools.add(event.tool_id)
        strip = self._image_strip
        if strip is None:
            from codepulse.desktop.chat.desktop_image_strip import ImagePreviewStrip
            strip = ImagePreviewStrip(self)
            self._image_strip = strip
            strip.changed.connect(self.changed)
            index = self.tools.indexOf(record)
            self.tools.insertWidget(index + 1 if index >= 0 else self.tools.count(), strip)
        for source in sources:
            strip.add_source(source)
        self.changed.emit()

    def waiting(self, name):
        self._waiting_for_response = False
        self._streaming_response = False
        for record in reversed(list(self._records.values())):
            # 授权等待可能发生在 START 之前（工具事件只到 requested）或之后，
            # 两个状态都要落到 waiting，否则整行停在「准备…」而阶段行已经在等授权。
            if record.name == name and record.state in {"requested", "start"}:
                record.state = "waiting"
                record._render_title()
                break
        # 授权等待有两个入口：工具事件带 approval_status 时走 _render_tool_event，
        # PermissionNeeded 走这里。两处必须是同一句话，否则用户在同一秒里看到
        # 「等待你的授权」和「等待工具授权」两种说法。也不走 set_phase：它在
        # 「上一条是文本回复」时会提前返回，把授权等待整段吞掉。
        self.phase_label.start("等待你的授权")

    def _completed_edited_files(self):
        """已成功落盘的编辑文件摘要 [(path, added, removed)]，按文件去重汇总。"""
        totals = {}
        order = []
        if self._deferred_stream is not None:
            for event in self._deferred_stream.native_tools.values():
                if (event.name not in EDIT_TOOLS or event.phase != ToolPhase.END
                        or event.result is None or event.result.is_error):
                    continue
                path = event.arguments.get("path") or event.arguments.get("file_path")
                if not path:
                    continue
                key = str(path)
                added, removed = edit_stats(event.name, event.arguments)
                if key not in totals:
                    totals[key] = [0, 0]
                    order.append(key)
                totals[key][0] += added
                totals[key][1] += removed
            return [(key, totals[key][0], totals[key][1]) for key in order]
        for record in self._records.values():
            if record.name in EDIT_TOOLS and record.state == "end" and not record.failed:
                path = record.arguments.get("path") or record.arguments.get("file_path")
                if not path:
                    continue
                key = str(path)
                if key not in totals:
                    totals[key] = [0, 0]
                    order.append(key)
                totals[key][0] += record.added
                totals[key][1] += record.removed
        return [(key, totals[key][0], totals[key][1]) for key in order]

    def _should_keep_open_on_finish(self, *, error="", stopped=False):
        """失败或中途停止且没有最终正文时，保持已完成的过程轨迹可见（对齐主流 Agent）。"""
        if not (error or stopped) or not self.has_own_details():
            return False
        owner = getattr(self, '_stream_owner', None)
        if owner is not None and owner._has_answer_body():
            return False
        return True

    def finish(self, error="", stopped=False, elapsed_seconds=None, *, needs_input=False):
        was_finished = self._finished
        self._finished = True
        self._paused_for_input = bool(needs_input and not error and not stopped)
        self._outcome = "请求失败" if error else "已停止" if stopped else "已完成"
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
                record._replace_content_text("等待执行结果…", "已停止，未收到执行结果" if stopped else "本轮结束，未收到执行结果")
                record._render_title()
        if not was_finished:
            keep_open = self._should_keep_open_on_finish(error=error, stopped=stopped)
            self._history_expanded = keep_open
            if keep_open and self._deferred_stream is not None:
                self.ensure_history_details()
            self._sync_activities_expansion(keep_open)
        self.setVisible(self.has_own_details() and self._history_expanded)
        self._refresh_summary()
        if self._notices_label is not None:
            self._notices_label.show()
        for thought in self._thought_rows.values():
            thought.set_completed()
            thought.show()
        for record in self._records.values():
            if not record.user_toggled:
                record.toggle.setChecked(False)
        if self._image_strip is not None:
            # 对应 WorkBuddy 的 isFinished 翻转：回合结束自动收起缩略图，
            # 只留「已查看 N 张图像」标题行；用户手动展开过则尊重用户。
            self._image_strip.set_streaming(False)
        if (error or stopped) and owner is not None:
            if owner.summary_card is None:
                edited = self._completed_edited_files()
                if edited:
                    owner.add_change_summary(edited)
            owner._sync_failure_progress()
        self.changed.emit()

    def resume_from_input(self, started=None):
        """用户回答追问后恢复同一轮：顶部总耗时继续计时，不拆成两段。"""
        self._paused_for_input = False
        self._finished = False
        self.running = True
        self._outcome = "已完成"
        self.started = started if started is not None else time.monotonic() - self.elapsed
        self.tick()
        self._refresh_summary(not self.process_content.isHidden())
        self.changed.emit()

    def seal(self, note=''):
        """本段被后续补充切断：收口这一段，后续内容落到下一条消息里。

        与 `finish()` 的分工是语义：`finish` 是"这一轮结束"——写 outcome、把悬空
        的工具记录判成失败、亮出通知条；`seal` 只是"这个 panel 不再接收本轮事件"。
        切段之后同一轮还在跑，用 `finish` 会把还在等结果的行写成「本轮结束，未
        收到执行结果」，那是假失败。

        不封这一段，`running` 会一直为真：`_apply_footer` 判这条消息"生成中"，
        页脚的时间/复制入口永不出现，phase 行带着切断前的最后一句（常见是
        「正在执行工具…」）停在消息末尾，`PhaseBar` 的 33ms 定时器也一直转——
        2026-11-18 用户截图里那两处状态就是这么来的。
        """
        if self._finished:
            return
        self.tick()                  # 定格「已处理 X」：必须在 running 翻假之前
        self._finished = True
        self._outcome = "已完成"
        self.running = False
        self._waiting_for_response = self._streaming_response = False
        self.tick()
        self.phase_label.show_status(note)   # 空串即隐藏，shimmer 定时器同时停
        for record in self._records.values():
            record.freeze()
        for thought in self._thought_rows.values():
            thought.set_completed()
            thought.show()
        if self._notices_label is not None:
            self._notices_label.show()
        if self._image_strip is not None:
            self._image_strip.set_streaming(False)
        self._history_expanded = False
        self._sync_activities_expansion(False)
        self._refresh_summary()
        self.changed.emit()

    def can_cut_for_steering(self):
        """能否在"提交补充那一刻"切段：只认工具执行期。

        出字期切段会把一句话劈成两半（上半句留在旧段、下半句掉进新段），那种
        情形交给 agent 停流之后再切（`steering_cut`）；没有工具在跑时切的只是
        等待模型的空白，切了只是多一条空行。
        """
        if not self.running or self._finished:
            return False
        if self._streaming_response or self._response_kind == 'text':
            return False
        return any(record.state == 'start' for record in self._records.values())

    def release_live_tools(self):
        """摘出还在跑的工具行（控件本体），交给下一段继续接收结果。

        不判结局、不 `freeze()`：工具可能真的还在跑。搬的是同一批控件，结果
        到达时新的一段按 `tool_id` 找到这行往上写，旧段不会多画一条空行。
        """
        live = [record for record in self._records.values() if record.state == 'start']
        for record in live:
            self._records.pop(record.tool_id, None)
            try:
                record.changed.disconnect(self.changed)
            except (RuntimeError, TypeError):
                pass
            self.tools.removeWidget(record)
            record.hide()
        if live:
            self._refresh_summary()
            self.changed.emit()
        return live

    def adopt_live_tools(self, records):
        """接住上一段摘下来的工具行：接着转，阶段行回到「执行工具」。"""
        pending = [record for record in records or ()
                   if record.tool_id not in self._records]
        if not pending:
            return
        for record in pending:
            record.changed.connect(self.changed)
            self._records[record.tool_id] = record
            self.tools.addWidget(record)
            record.show()
        self.running = True
        self._finished = False
        self._waiting_for_response = False
        self._streaming_response = False
        self._response_kind = 'tool'
        self.phase_label.start('正在执行工具…')
        self.process_content.show()
        self.show()
        self._refresh_summary(True)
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
        return "\n".join([self.elapsed_label.text() if self.started is not None else "", self._reasoning, self.sealed_text(), self.phase_label.text(), *self.notices.values()]+[record.name+"\n"+record.plain_text() for record in self.records.values()])


_EDIT_PENCIL_SVG = (
    '<path d="M4.2 19.8 5.2 15.1 16.3 4.0 20.0 7.7 8.9 18.8 Z"/>'
    '<path d="M13.8 6.5 16.3 4.0 20.0 7.7 17.5 10.2 Z" fill="currentColor" stroke="none"/>'
)


class MessageAction(QPushButton):
    """Quiet vector actions, with clipboard confirmation while hovered."""
    def __init__(self, action, parent=None, *, ink="ink"):
        super().__init__(parent)
        self.action = action
        self.ink = ink
        self.copied = False
        self.revealed = True
        self.setFixedSize(26, 26)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        title = {"recall": "撤回消息", "edit": "编辑消息", "pin": "标记消息"}.get(action, "复制消息")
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
                painter.drawRoundedRect(theme.inside_stroke_rect(painter, self.rect(), 2.0), 5, 5)
            if not self.copied and self.action == "edit":
                ratio = painter.device().devicePixelRatioF() or 1.0
                color = theme.token(self.ink if self.isEnabled() else "faint")
                pixmap = render_svg(
                    wrap_body(_EDIT_PENCIL_SVG, color, stroke=1.6),
                    dpr=ratio, width=15, height=15,
                )
                width, height = pixmap.width() / ratio, pixmap.height() / ratio
                origin = QPointF(
                    round(((self.width() - width) / 2.0) * ratio) / ratio,
                    round(((self.height() - height) / 2.0) * ratio) / ratio,
                )
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
                painter.drawPixmap(origin, pixmap)
                return
            painter.translate(self.width() / 2.0, self.height() / 2.0)
            scale = .6 if self.action == "pin" else .65
            painter.scale(scale, scale)
            painter.translate(-14, -14)
            pen = QPen(theme.token_color(self.ink if self.isEnabled() else "faint"), 1.65)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            if self.copied:
                painter.drawLine(QPointF(7, 14), QPointF(12, 19))
                painter.drawLine(QPointF(12, 19), QPointF(22, 9))
            elif self.action == "copy":
                painter.drawRoundedRect(QRectF(10.0, 6.0, 11.5, 11.5), 2.2, 2.2)
                back = QPainterPath()
                back.moveTo(6.5, 10.0)
                back.lineTo(6.5, 18.5)
                back.quadTo(6.5, 21.0, 9.0, 21.0)
                back.lineTo(17.5, 21.0)
                painter.drawPath(back)
            elif self.action == "pin":
                if self.isChecked():
                    painter.setBrush(theme.color(typography.INK))
                path = QPainterPath()
                path.moveTo(10, 5); path.lineTo(19, 5); path.lineTo(17, 8)
                path.lineTo(17, 13); path.lineTo(20, 16); path.lineTo(9, 16)
                path.lineTo(12, 13); path.lineTo(12, 8); path.closeSubpath()
                painter.drawPath(path)
                painter.drawLine(QPointF(14, 16), QPointF(14, 23))
            elif self.action == "edit":
                # 铅笔：斜杆加笔尖三角，与撤回箭头并排（撤回 → 编辑）。
                pencil = QPainterPath()
                pencil.moveTo(9.0, 17.0)
                pencil.lineTo(18.0, 8.0)
                pencil.lineTo(20.0, 10.0)
                pencil.lineTo(11.0, 19.0)
                pencil.closeSubpath()
                painter.drawPath(pencil)
                painter.drawLine(QPointF(9.0, 17.0), QPointF(8.0, 20.0))
                painter.drawLine(QPointF(11.0, 19.0), QPointF(8.0, 20.0))
            else:
                arrow = QPainterPath()
                arrow.moveTo(10.5, 7.0)
                arrow.lineTo(7.0, 10.5)
                arrow.lineTo(10.5, 14.0)
                arrow.moveTo(7.0, 10.5)
                arrow.lineTo(16.5, 10.5)
                arrow.arcTo(QRectF(11.75, 10.5, 9.5, 9.5), 90.0, -180.0)
                arrow.lineTo(10.0, 20.0)
                painter.drawPath(arrow)


class ImageThumbnail(QPushButton):
    """Square, center-cropped image card with rounded corners and a hairline border."""

    SIZE = 72
    RADIUS = 12

    def __init__(self, pixmap):
        super().__init__()
        self._pixmap = pixmap
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def paintEvent(self, event):
        if self._pixmap.isNull():
            return
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            target = theme.inside_stroke_rect(painter, self.rect(), 0.0)
            # 居中裁切：短边铺满方块，长边两侧裁掉，不留空白。
            src = QRectF(self._pixmap.rect())
            side_ratio = target.width() / max(1.0, target.height())
            if src.width() / max(1.0, src.height()) > side_ratio:
                w = src.height() * side_ratio
                src = QRectF(src.x() + (src.width() - w) / 2, src.y(), w, src.height())
            else:
                h = src.width() / side_ratio
                src = QRectF(src.x(), src.y() + (src.height() - h) / 2, src.width(), h)
            path = QPainterPath()
            path.addRoundedRect(target, self.RADIUS, self.RADIUS)
            painter.save()
            painter.setClipPath(path)
            painter.drawPixmap(target, self._pixmap, src)
            if self.underMouse():
                painter.fillRect(target, QColor(255, 255, 255, 18) if theme.is_dark() else QColor(0, 0, 0, 14))
            painter.restore()
            theme.paint_outline(painter, self.rect(), self.RADIUS, "border")

    def enterEvent(self, event):
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.update()
        super().leaveEvent(event)


# 用户消息气泡内边距：正文行高（1.65x）与 `_fit_body` 的留余在字形上下各已有约 7px
# 视觉空隙，上下给 5px 可保持 ~12px 视觉留白（14px 字号下单行约 37px），紧凑且不显扁。
USER_BUBBLE_MARGINS = (16, 5, 16, 5)


class UserBubble(QWidget):
    """Content-sized bubble using the active base or animation theme."""

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color('user_bg'))
            max_radius = 16 if self.property('hasFileStrip') else 22
            radius = min(max_radius, self.height() / 2)
            if theme.animation_enabled():
                theme.paint_animation_surface(self, painter, self.rect(), radius)
            else:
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
            if self.stays_light:
                fill, border = QColor("#ffffff"), QColor("#dfdfdf")
            else:
                if theme.paint_animation_surface(self, painter, self.rect(), 10):
                    return
                fill, border = theme.token_color("sheet"), theme.token_color("border")
            theme.paint_surface(painter, self.rect(), 10, fill=fill, border=border)


class TurnSummaryCard(MessageSurface):
    """Post-turn change summary: 已编辑 N 个文件 +A -D, with 撤销 / 查看变更."""

    undoRequested = Signal()
    diffRequested = Signal(object)
    stays_light = False

    def __init__(self, files, parent=None):
        super().__init__("assistant")
        self.files = list(files)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        added = sum(item[1] for item in self.files)
        removed = sum(item[2] for item in self.files)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 7, 12, 7)
        layout.setSpacing(10)
        self.heading = QLabel(f"已编辑 {len(self.files)} 个文件")
        self.heading.setTextFormat(Qt.TextFormat.PlainText)
        theme.style_widget(self.heading, "background:transparent; border:none; color:@ink; font-size:14px;")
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
        self.chevron = QLabel("›")
        self.chevron.setTextFormat(Qt.TextFormat.PlainText)
        theme.style_widget(self.chevron, "background:transparent; border:none; color:@faint; font-size:15px;")
        layout.addWidget(self.chevron)
        layout.addStretch()
        self.undo_button = summary_button("撤销", self.undoRequested.emit)
        self.diff_button = summary_button("查看变更", lambda: self.diffRequested.emit(self.files))
        layout.addWidget(self.undo_button)
        layout.addWidget(self.diff_button)

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.diffRequested.emit(self.files)

    def paintEvent(self, event):
        hovered = self.underMouse()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if not theme.paint_animation_surface(self, painter, self.rect(), 12, hover=hovered):
                fill_token = "artifact_hover" if hovered else "artifact_bg"
                border_token = "artifact_border_hover" if hovered else "artifact_border"
                theme.paint_surface(painter, self.rect(), 12, fill=fill_token, border=border_token)

    def _tooltip(self):
        lines = [f"{Path(item[0]).name}  +{item[1]} -{item[2]}" for item in self.files]
        return "\n".join(lines)

    def totals(self):
        return (sum(item[1] for item in self.files), sum(item[2] for item in self.files))


def summary_button(text, callback):
    button = QPushButton(text)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setFixedHeight(28)
    theme.style_widget(
        button,
        "QPushButton { border: 1px solid @artifact_border; border-radius: 8px; padding: 0 12px 2px 12px;"
        " font-size:13px; color: @ink; background: @artifact_pill_bg; }"
        "QPushButton:hover { background: @artifact_pill_hover; border-color: @artifact_border_hover; }"
    )
    button.clicked.connect(callback)
    return button


class ChatMessage(CodeCardMixin, QWidget):
    changed = Signal()
    editRequested = Signal(object)
    recallRequested = Signal(object)
    undoRequested = Signal()
    diffRequested = Signal(object)
    retryRequested = Signal(object)

    # 流式动效开关（设置里的「流式显示动效」）：默认开，窗口 `_restore_preferences`
    # 之后由 `apply_appearance` 覆盖。放在类属性上，构造完还没落外观的行也安全。
    stream_animation = True

    def __init__(self, role, heading, parent=None, *, created_at=None, history_index=None, historical=False,
                 literal=False, appearance=None, suppress_footer=False, clarification_reply=False,
                 with_recall=True):
        super().__init__(parent)
        self.role = role
        self._typography_scale = typography.ui_scale()
        # 行级 QSS 必须赶在子控件之前落下。`apply_appearance` 里的那一笔写在构造
        # 之后，等于让 9 个已经各自带样式表的子控件再整树重解析一次——实测
        # 3.9 ms/条，而在空行上写同一份 STYLE 只要 0.15 ms。差别不是样式表多大，
        # 而是「已经有自己 QSS 的子控件要重新 polish」。
        # 指纹记下来，随后的 `apply_appearance` 就不会再写第二遍（换主题时指纹
        # 变化，仍会照常重写）。
        if appearance is not None:
            from codepulse.glass.surface import STYLE
            theme.style_widget(self, STYLE)
            self._row_style_signature = message_appearance_signature(appearance)
        self._historical = historical
        self._generating = False
        # 执行中插话与外层「发起新一轮」的用户消息是同一种消息：同样的右对齐
        # 气泡、同样的页脚。它只是先落进对话、稍后才被模型读到。
        self.pending_message = None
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
        self._plain_labels = None
        # 项目内相对路径的落点：token -> (href, 问过磁盘的时刻)。见
        # `CodeCardMixin._relative_link`。
        self._link_cache = {}
        # 代码块范围扫描的续扫点与结果，按文档（正文 / 每帧的 scratch 文档）分槽。
        self._code_ranges_scan = {}
        self._code_ranges_cache = {}
        # 生成中根框架已经留出底部内边距（避免每穿过一次围栏边界就重排全文）。
        self._code_bottom_inset = False
        # 行内代码芯片的扫描进度（冻结前缀 + 活尾）。
        self._inline_scan = None
        self._inline_code_prefix_scan = None
        self._framed_prefix_cache = None
        self._sealed_fence_cache = None
        self._live_fence_memo = None
        self._live_fence_scan = None
        # 代码卡片几何（按排版键失效）。
        self._card_cache = None
        self._md_pending = False
        self._full_body_text = None
        self.body_expand_button = None
        if created_at is not None:
            self.created_at = created_at if _timestamp_moment(created_at) is not None else None
            self.clock = message_clock(created_at, heading, historical=historical)
        else:
            clock_match = re.search(r"\b(?:[01]\d|2[0-3]):[0-5]\d\b", heading or "")
            if clock_match:
                self.created_at = None
                self.clock = clock_match.group()
            elif historical:
                self.created_at = None
                self.clock = "--:--"
            else:
                self.created_at = time.time()
                self.clock = message_clock(self.created_at, heading, historical=False)
        self.activity = None
        self.turn_head = None
        self.turn_segments = []
        self.suppress_footer = bool(suppress_footer)
        self.clarification_reply = bool(clarification_reply)
        self.summary_card = None
        self.artifacts = None
        # 本轮还在跑时收到的交付物先记账（路径, 标注），收尾再建卡：卡片是这条
        # 回复的落点，运行中就摆出来会让人以为任务已经结束。
        self._deferred_artifacts = []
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
        self.file_strip = None
        self.file_cards = []
        self._file_row_signature = None
        row = QHBoxLayout(self)
        self.row_layout = row
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        self.column = QWidget()
        self.column_layout = QVBoxLayout(self.column)
        margins = (0, 0, 0, 0) if role == "user" else (8, 10, 8, 8)
        self.column_layout.setContentsMargins(*margins)
        self.column_layout.setSpacing(6)
        self._heading = None
        self.body = ChatTextBrowser()
        self.body.marker_backdrop = "user_bg" if role == "user" else "canvas"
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
        self.body.document().setIndentWidth(typography.list_indent_width(self.font_size))
        self.body.setFont(chat_font())
        self.body.setProperty("codepulseAbsoluteTypography", True)
        self._sync_body_stylesheet()
        cursor = self.body.textCursor()
        block = QTextBlockFormat()
        block.setAlignment(Qt.AlignmentFlag.AlignLeft)
        block.setLineHeight(typography.chat_line_height(self.font_size), QTextBlockFormat.LineHeightTypes.MinimumHeight.value)
        cursor.setBlockFormat(block)
        self.body.setTextCursor(cursor)
        self.body.document().documentLayout().documentSizeChanged.connect(self._fit_body)
        self._code_buttons = []
        self._hovered_code = -1
        # 「输入中」浮标只在流式生成未闭合代码块时显示，历史行与用户行按需再建。
        self._pending_code = None
        self.body.viewport().setMouseTracking(True)
        self.body.viewport().installEventFilter(self)
        # Rich-text edits emit synchronous size/resized and activity signals.
        # One render batch collects their width, footer, height and overlay
        # requests, then commits against the final content and reading width.
        self._defer_depth = 0
        self._width_dirty = False
        self._footer_dirty = False
        self._body_fit_dirty = False
        self._overlays_dirty = False
        self.body.document().documentLayout().documentSizeChanged.connect(self._refresh_code_overlays)
        self.body.resized.connect(self._refresh_code_overlays)
        self.user_bubble = UserBubble() if role == "user" else None
        if self.user_bubble is not None:
            bubble_layout = QVBoxLayout(self.user_bubble)
            bubble_layout.setContentsMargins(*USER_BUBBLE_MARGINS)
            bubble_layout.addWidget(self.body)
            # 普通气泡按内容收缩；列宽可能由日期页脚撑开，气泡仍贴右边缘。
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
        self.time_label.setToolTip("时间未记录" if self.clock == "--:--" else "")
        if role == "user":
            footer.addStretch()
        footer.setSpacing(0 if role == "user" else 8)
        if role == "user":
            footer.addWidget(self.time_label)
            footer.addSpacing(2)
        self.copy_button = MessageAction("copy")
        self.copy_button.clicked.connect(self._copy)
        footer.addWidget(self.copy_button)
        self.recall_button = None
        self.edit_button = None
        if role == "user":
            # 撤回/编辑都常驻页脚（时间 → 复制 → 撤回 → 编辑）：↩ 整条撤回该轮，
            # 铅笔才是改回草稿的编辑。用户消息的右键菜单已关掉，这是唯一入口。
            if with_recall:
                self.recall_button = MessageAction("recall")
                self.recall_button.clicked.connect(lambda: self.recallRequested.emit(self))
                self.recall_button.setParent(self.footer)
                footer.addWidget(self.recall_button)
            self.edit_button = MessageAction("edit")
            self.edit_button.clicked.connect(lambda: self.editRequested.emit(self))
            self.edit_button.setParent(self.footer)
            footer.addWidget(self.edit_button)
        # 未读取的执行中补充：模型读到之前还能整条撤回。
        self.withdraw_button = None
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

    @property
    def heading(self):
        """按需构造隐藏的行标题标签：常态永远隐藏，避免每条历史行白建 QLabel 与跑一次 QSS。"""
        label = self._heading
        if label is None:
            label = QLabel("你" if self.role == "user" else "CodePulse", self.column)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setProperty("_typographyBaseSize", 12.0)
            label.setFont(ui.ui_font(12, 500))
            theme.style_widget(label, "QLabel { color:@muted; font-size:12px; padding:2px 0; }")
            label.setAlignment(Qt.AlignmentFlag.AlignLeft)
            label.hide()
            self.column_layout.insertWidget(0, label)
            label.ensurePolished()
            self._heading = label
        return label

    def _ensure_pending_code(self):
        label = self._pending_code
        if label is None:
            label = QLabel('输入中', self.body.viewport())
            theme.style_widget(label, 'background:transparent; color:@muted; font-size:13px;')
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            label.hide()
            self._pending_code = label
        return label

    def _apply_layout(self):
        margins = (0, 0, 0, 0)
        self.column_layout.setContentsMargins(*margins)
        self.column_layout.setSpacing(6)
        self._refresh_footer()
        self.row_layout.setAlignment(Qt.AlignmentFlag.AlignTop | (
            Qt.AlignmentFlag.AlignRight if self.role == "user" else Qt.AlignmentFlag.AlignLeft))
        if self.user_bubble:
            self.user_bubble.layout().setContentsMargins(*USER_BUBBLE_MARGINS)
            self.user_bubble.update()
        if self.activity:
            self.activity.apply_layout()

    def refresh_edit_action(self, _busy):
        """页脚的撤回/编辑入口：未读取的补充随时可改回草稿；历史行在本轮进行中也开着。

        以前按 `busy` 整体禁用——用户正聊着，刚发的那句下面就点不动了。运行中
        点下去由窗口负责先停下本轮、等停稳再执行（`_defer_message_action`），
        所以这里不再看 `busy`，只看这行有没有可操作的历史记录。
        """
        if self.edit_button is None:
            return
        enabled = (
            self.pending_message is not None
            or (not self.suppress_footer and self.history_index is not None)
        )
        if self.recall_button is not None:
            self.recall_button.setEnabled(enabled)
        self.edit_button.setEnabled(enabled)

    def offer_withdraw(self, callback):
        """未读取的执行中补充：页脚多一个「撤回」，模型读过后再收走。"""
        if self.withdraw_button is not None:
            return
        button = QPushButton("撤回", self.footer)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        button.setAccessibleName("撤回这条补充")
        button.setToolTip("撤回补充")
        button.setFont(ui.ui_font(12))
        theme.style_widget(button, "QPushButton {background:transparent; border:none;"
                                   " color:@muted; font-size:12px; padding:0 6px 2px 6px;}"
                                   "QPushButton:hover {color:@ink;}")
        button.clicked.connect(callback)
        layout = self.footer.layout()
        layout.insertWidget(max(0, layout.indexOf(self.time_label)), button)
        self.withdraw_button = button
        self._refresh_footer()

    def clear_withdraw(self):
        button = self.withdraw_button
        self.withdraw_button = None
        if button is None:
            return
        self.footer.layout().removeWidget(button)
        button.hide()
        button.deleteLater()
        self._refresh_footer()
        if self._available_width and not self.defer_width:
            self.set_width(self._available_width)

    def set_images(self, images):
        if not images:
            return
        from codepulse.desktop.chat.desktop_attachments import image_pixmap, preview_image
        self.image_strip = QWidget()
        layout = QGridLayout(self.image_strip)
        layout.setContentsMargins(0, 0, 0, 2)
        layout.setSpacing(8)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop | (
            Qt.AlignmentFlag.AlignRight if self.role == "user" else Qt.AlignmentFlag.AlignLeft))
        for image in images:
            thumbnail = ImageThumbnail(image_pixmap(image))
            thumbnail.setToolTip(image.name)
            thumbnail.setCursor(Qt.CursorShape.PointingHandCursor)
            theme.style_widget(thumbnail, "border:none; padding:0; background:transparent;")
            thumbnail.clicked.connect(lambda _checked=False, image=image: preview_image(image, self))
            self.image_thumbnails.append(thumbnail)
            layout.addWidget(thumbnail, 0, len(self.image_thumbnails)-1)
        self.column_layout.insertWidget(0, self.image_strip)
        if self.user_bubble is not None:
            self.user_bubble.setVisible(not self.body.document().isEmpty() or self.file_strip is not None)
        if self._available_width:
            self.set_width(self._available_width)
        self.changed.emit()

    def set_files(self, paths):
        paths = [str(p).strip() for p in (paths or ()) if str(p).strip()]
        if not paths:
            return
        from codepulse.desktop.chat.desktop_attachments import SentFileChip
        if self.file_strip is not None:
            host_layout = self.user_bubble.layout() if self.user_bubble is not None else self.column_layout
            host_layout.removeWidget(self.file_strip)
            self.file_strip.deleteLater()
            self.file_strip = None
            self.file_cards = []
            self._file_row_signature = None
        host = self.user_bubble if self.user_bubble is not None else self.column
        self.file_strip = QWidget(host)
        self.file_strip.setStyleSheet("background:transparent; border:none;")
        layout = QVBoxLayout(self.file_strip)
        has_text = not self.body.document().isEmpty()
        layout.setContentsMargins(0, 7, 0, 4 if has_text else 7)
        layout.setSpacing(6)
        for raw_path in paths:
            chip = SentFileChip(Path(raw_path), parent=self.file_strip)
            self.file_cards.append(chip)
        if self.user_bubble is not None:
            bubble_layout = self.user_bubble.layout()
            bubble_layout.setSpacing(6)
            bubble_layout.insertWidget(0, self.file_strip)
            self.user_bubble.setProperty("hasFileStrip", True)
            self.user_bubble.setVisible(True)
            self.body.setVisible(has_text)
            self.user_bubble.update()
        else:
            insert_at = 1 if self.image_strip is not None else 0
            self.column_layout.insertWidget(insert_at, self.file_strip)
        self._reflow_files(max(1, (self._available_width or 420) - 32))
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

    def _sync_body_stylesheet(self) -> None:
        """样式表有变化才下发。

        构造时已经按同一份字号/字族设过一次，`apply_appearance` 紧接着又设一遍
        同样的字符串——Qt 收到相同的样式表仍会重排整个文档。恢复一页 48 条时这条
        路径要走 48 次，白付一次文档级重排。
        """
        sheet = self._body_stylesheet()
        if self.body.styleSheet() != sheet:
            self.body.setStyleSheet(sheet)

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
        for name in ("inline_code", "inline_code_accent", "code_ink", "code_comment",
                     "code_key", "code_string", "code_number", "code_keyword",
                     "code_method", "code_type", "link"):
            for mode in (theme.LIGHT, theme.DARK):
                mapping[theme.DESIGN_TOKENS[mode][name]] = theme.token(name)
        mapping["#e1e8f3"] = theme.token("code_ink")
        # QTextDocument keeps literal colours. Include animation colours when
        # restoring the original theme as well as when entering animation mode.
        for name in ('ink', 'ink_soft', 'muted', 'activity_ink', 'code_ink', 'inline_code', 'inline_code_accent'):
            for palette in (*theme.DESIGN_TOKENS.values(), *theme.ANIMATION_TOKENS.values()):
                target = (self._ink() if name == 'ink' else
                          theme.color(typography.MUTED).name() if name in {'muted', 'activity_ink'}
                          else theme.token(name))
                mapping[palette[name]] = target
        mapping[typography.LIGHT_INK] = mapping[typography.DARK_INK] = self._ink()
        mapping[typography.LIGHT_MUTED] = mapping[typography.DARK_MUTED] = theme.color(typography.MUTED).name()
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
        signature = message_appearance_signature(preferences)
        if getattr(self, '_appearance_signature', None) == signature:
            return
        self._appearance_signature = signature
        # 「流式显示动效」不属于外观排版，但它必须在下面那些 early-return 之前
        # 落到消息上：StreamRenderer 每帧都读它决定要不要逐字揭示。
        self.stream_animation = getattr(preferences, 'stream_animation', True)
        full = (fields is None or bool(fields & {"theme", "wallpaper_effects_enabled"})
                or previous_signature is None or previous_signature[0] != signature[0]
                or previous_signature[-1] != signature[-1])
        fonts = fields is None or bool(fields & {"chat_font_size", "chat_font_family"})
        if full:
            # 整套 QSS 挂在**行**上，而不是上提到内容区。
            # 试过把样式表提到 ChatTranscript.content 一层（消息行继承），
            # 像素完全一致，但实测只快 3%——收益不会凭空出现，只是从"事后
            # 重解析"挪到了"子控件创建时解析"。为它去改主题刷新边界
            # （refresh_widgets 会把窗口模板重新注入子控件）不划算。
            # 见 docs/desktop-perf-notes.md 第三、四节。
            from codepulse.glass.surface import STYLE
            # 构造时就带着同一份外观的行已经写过一次（见 `__init__`），
            # 这里只补布局与换色，别再让整棵子树重解析一遍样式。
            if getattr(self, '_row_style_signature', None) != signature:
                theme.style_widget(self, STYLE)
                self._row_style_signature = signature
            self._apply_layout()
            # 已有富文本片段带显式前景色；必须逐段换色，样式表本身不会
            # 改写它们。否则深色档渲染的回复切回浅色后仍是浅墨。
            # 用户消息走同一条路径，目标色是当前主题墨色（见 `_recolor_text`）。
            self._sync_body_stylesheet()
            self._recolor_text()
            self.body.viewport().update()
            for card in self.file_cards:
                card.refresh_theme()
        self._show_elapsed = preferences.show_elapsed
        if self.activity is not None:
            self.activity.set_show_elapsed(self._show_elapsed)
        if not fonts:
            return
        if self.font_size == preferences.chat_font_size and self.font_family == preferences.chat_font_family:
            return
        self.font_size = preferences.chat_font_size
        self.font_family = preferences.chat_font_family
        with self._render_batch():
            self.body.setFont(self._body_font())
            self._sync_body_stylesheet()
            cursor = QTextCursor(self.body.document())
            cursor.select(QTextCursor.SelectionType.Document)
            style = QTextCharFormat()
            style.setProperty(QTextFormat.Property.FontPixelSize, self.font_size)
            cursor.mergeCharFormat(style)
            # Keep code spans monospace and existing bold/italic/error colours.
            self._normalize_text_fonts(0, self.body.document().characterCount()-1)
            self.body.document().setIndentWidth(typography.list_indent_width(self.font_size))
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

    def _own_copy_text(self):
        if self._full_body_text is not None:
            return (plain_response_labels(self._full_body_text)
                    if self.role == 'assistant' else self._full_body_text)
        parts = [self.activity.sealed_text() if self.activity else "", self.body.toPlainText()]
        return "\n\n".join(part for part in parts if part)

    def copy_text(self):
        own = self._own_copy_text()
        if own or self.turn_head is None:
            return own
        # 尾段还没写出文字时，回溯同一回合早先段落已流出的文本，保证复制按钮可用。
        earlier = [self.turn_head, *self.turn_head.turn_segments]
        parts = [seg._own_copy_text() for seg in earlier if seg is not self]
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
        if self._defer_depth:
            self._footer_dirty = True
            return
        self._apply_footer()

    def _apply_footer(self):
        # 过程区还在跑，这一行就还在产出——两个标志必须同步：`seal()` / `finish()`
        # 都是先落 `running=False` 再走 `set_generating(False)`，所以"被切走的一段"
        # 不会单独卡在 running 上。别把这里改成只认 `_generating`：那会让直接操作
        # 过程区的路径（授权后继续、重试回放）看不见阶段行。
        generating = self.role == "assistant" and (
            self._generating or (self.activity is not None and self.activity.running))
        if self.role == "assistant" and self.suppress_footer:
            self.footer.setVisible(False)
            self.footer_slot.setVisible(False)
            if self.activity is not None:
                self.activity.phase_label.setVisible(False)
            return
        if self.role == "user" and self.suppress_footer:
            policy = self.time_label.sizePolicy()
            if policy.retainSizeWhenHidden():
                policy.setRetainSizeWhenHidden(False)
                self.time_label.setSizePolicy(policy)
            self.time_label.setVisible(False)
            self.copy_button.setVisible(False)
            self.copy_button.set_revealed(False)
            if self.recall_button is not None:
                self.recall_button.setVisible(False)
                self.recall_button.set_revealed(False)
            if self.edit_button is not None:
                self.edit_button.setVisible(False)
                self.edit_button.set_revealed(False)
            has_withdraw = self.withdraw_button is not None
            self.footer.setVisible(has_withdraw)
            self.footer_slot.setVisible(has_withdraw)
            if has_withdraw:
                self.withdraw_button.setVisible(True)
            return
        if (self.role == "assistant" and self.activity is not None
                and (self.activity._paused_for_input or self.activity._outcome == "已停止")
                and not self.body.toPlainText().strip() and self._full_body_text is None):
            self.footer.setVisible(False)
            self.footer_slot.setVisible(False)
            self.activity.phase_label.setVisible(False)
            return
        policy = self.time_label.sizePolicy()
        if not policy.retainSizeWhenHidden():
            policy.setRetainSizeWhenHidden(True)
            self.time_label.setSizePolicy(policy)
        self.footer_slot.setVisible(True)
        self.time_label.setText(self.clock)
        self.time_label.setToolTip("时间未记录" if self.clock == "--:--" else "")
        # 时间和复制入口都是消息的一部分，不再要求悬停或键盘聚焦。
        self.time_label.setVisible(True)
        self.copy_button.setVisible(True)
        self.copy_button.set_revealed(True)
        if self.recall_button is not None:
            self.recall_button.setVisible(True)
            self.recall_button.set_revealed(True)
        if self.edit_button is not None:
            self.edit_button.setVisible(True)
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
        # Live output cannot be copied yet. Avoid serializing the growing
        # document just to keep this action disabled; completion computes the
        # current content again, including deferred history and sealed runs.
        copyable = not generating and (any(block.kind == 'text' and block.buf for block in deferred.state.blocks)
                                      if deferred is not None else bool(self.copy_text()))
        self.copy_button.setEnabled(copyable)

    def set_generating(self, generating):
        if self._generating != generating:
            self._generating = generating
            if not generating and not self.suppress_footer and hasattr(self, 'stream'):
                if self.activity is None or not self.activity.running:
                    self.stream.finish()
            if not generating and not self.suppress_footer:
                # 这一轮已经过去：现在才把运行中收到的成品摆出来。
                self.reveal_artifacts()
            self._refresh_footer()
            if not generating:
                # 生成中根框架的底部内边距是“留住了就不再收回”的，收尾时必须按
                # 最终内容再算一次，否则代码块收尾的那几帧会让卡片超出浏览器。
                self._overlay_key = None
                self._refresh_code_overlays()

    def seal_activity(self, note=''):
        """这一行被切到后续消息里：封段 + 退出生成态，一步到位。

        两个动作必须成对：只关 `_generating` 会留下过程区继续 `running`（页脚收
        不回来、phase 行继续转）；只封段不关 `_generating` 则这一行仍算在打字。
        """
        if self.activity is not None:
            self.activity.seal(note)
        self.set_generating(False)

    def is_blank(self):
        """既没正文、也没过程记录的空壳——只可能是切段临时起的那一段。"""
        if self._md_text.strip() or self.body.toPlainText().strip():
            return False
        if (self.pending_message is not None
                or getattr(self, 'image_strip', None) is not None
                or getattr(self, 'file_strip', None) is not None):
            return False
        if self.activity is None:
            return True
        return (not self.activity._records and not self.activity._thought_rows
                and not self.activity.notices)

    def release_live_tools(self):
        """切段：把还在跑的工具行摘下来（交给下一段接着收结果）。

        摘完还要把这几条工具块从本段的流状态里摘掉：流对象下一次 flush 看见
        「已渲染过的工具块」还会照常调 `_render_tool_event`，旧面板会重新长出一
        条同名记录——页面上就是两行同 id 的工具，上面那行永远不结束。
        """
        if self.activity is None:
            return []
        live = self.activity.release_live_tools()
        if live:
            self._detach_stream_block({record.tool_id for record in live})
        return live

    def _detach_stream_block(self, tool_ids):
        """把指定工具的事件块从本段流里摘掉（切段搬走工具行时用）。"""
        stream = getattr(self, 'stream', None)
        state = getattr(stream, 'state', None)
        if state is None or not getattr(state, 'blocks', None):
            return
        def belongs(block):
            return any(block.id == tool_id or block.id.startswith(f'tool:{tool_id}:')
                       or block.id.startswith(f'{tool_id}:') for tool_id in tool_ids)
        kept = [block for block in state.blocks if not belongs(block)]
        if len(kept) == len(state.blocks):
            return
        from dataclasses import replace
        stream.state = replace(state, blocks=kept)
        for block in state.blocks:
            if belongs(block):
                stream.rendered.pop(block.id, None)
                stream.native_tools.pop(block.id, None)

    def adopt_live_tools(self, records):
        """接住上一段摘下来的工具行，这一段从「执行工具」接着走。"""
        if not records:
            return
        activity = self.add_activity()
        activity._stream_owner = self
        activity.adopt_live_tools(records)

    def set_timestamp(self, created_at):
        self.created_at = created_at if _timestamp_moment(created_at) is not None else None
        self.clock = message_clock(created_at, historical=True)
        self._refresh_footer()
        if self._available_width:
            self.set_width(self._available_width)
        transcript = getattr(self, 'artifact_transcript', None)
        if transcript is not None and transcript._restore_depth == 0:
            transcript.turnPreviewChanged.emit()

    def render_presentation(self, state):
        if state.phase == 'error':
            self.show_failure(state.error or {'code': 'request_error', 'message': '请求失败'})
        # Plans remain internal progress metadata, including restored history.
        # Do not insert a task checklist into the conversation.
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

    def _has_answer_body(self):
        return bool(
            self._md_text.strip()
            or self.body.toPlainText().strip()
            or (self._full_body_text and self._full_body_text.strip())
        )

    def _sync_failure_progress(self):
        if not hasattr(self, 'failure_card'):
            return
        head = self.turn_head or self
        segments = [head, *head.turn_segments]
        completed_ops = 0
        edited_paths = set()
        has_context = False
        for seg in segments:
            if seg._has_answer_body():
                has_context = True
            act = seg.activity
            if act is None:
                continue
            completed_ops += len(act._history_tool_names())
            for path, _added, _removed in act._completed_edited_files():
                edited_paths.add(path)
            if act.has_own_details():
                has_context = True
        parts = []
        if completed_ops:
            parts.append(f'已完成 {completed_ops} 次操作')
        if edited_paths:
            parts.append(f'修改了 {len(edited_paths)} 个文件')
        prefix = '，'.join(parts)
        self.failure_card.set_progress(prefix, has_progress=bool(parts or has_context))

    def show_failure(self, error):
        if not hasattr(self, 'failure_card'):
            self.failure_card = TurnFailureCard(self.column)
            self.column_layout.insertWidget(self.column_layout.indexOf(self.footer_slot), self.failure_card)
            self.failure_card.changed.connect(self._refresh_content_width)
            self.failure_card.retryRequested.connect(lambda: self.retryRequested.emit(self))
        self.failure_card.set_error(error)
        self._sync_failure_progress()
        transcript = getattr(self, 'artifact_transcript', None)
        if transcript is not None:
            self.failure_card.retry_button.setEnabled(not transcript.busy and transcript.messages[-1] is self)

    def set_width(self, available):
        self._available_width = available
        if self._defer_depth:
            self._width_dirty = True
            return
        self._apply_width(available)

    def _apply_width(self, available):
        if not self.row_layout.contentsMargins().isNull():
            self.row_layout.setContentsMargins(0, 0, 0, 0)
        # The row spans the composer; the content column only takes what it
        # needs. Keep long user bubbles narrower while retaining right alignment.
        available = max(1, available)
        user_limit = max(1, int(available * .60))
        column_margins = self.column_layout.contentsMargins()
        padding = column_margins.left()+column_margins.right()
        if self.user_bubble is not None:
            bubble_margins = self.user_bubble.layout().contentsMargins()
            padding += bubble_margins.left()+bubble_margins.right()
        # Assistant columns always occupy the full reading lane (`available`), so
        # measuring natural/button/footer widths only matters for user bubbles.
        if self.role == "user":
            footer_visible = not self.footer_slot.isHidden()
            footer_min_w = (max(self.footer.minimumSizeHint().width(), self.footer.sizeHint().width())
                            if footer_visible else 0)
            limit = min(available, max(user_limit, footer_min_w))
            width = (limit if self._generating else
                     max(40, natural_text_width(self.body) + padding))
            if self.activity is not None:
                width = max(width, self._activity_width() + column_margins.left() + column_margins.right())
                if self.activity.has_reasoning():
                    width = limit
            if self.summary_card is not None:
                width = max(width, self.summary_card.sizeHint().width())
            for button in self._code_buttons:
                if not button.isHidden():
                    width = max(width, button.sizeHint().width() + 60 + padding)
            # 页脚常驻日期后可能比短消息本身更宽。页脚只决定列的可用宽度，
            # 不能把用户气泡一起撑大，否则短句两侧会留下不对称的空白。
            content_width = width
            if self.file_strip is not None and self.file_cards:
                # 文件标签嵌在用户气泡顶部，按气泡可用宽度流式换行并自然撑开气泡。
                bubble_max = max(user_limit, min(available, 420))
                _, strip_inner_w = self._plan_file_rows(max(1, bubble_max - padding))
                content_width = max(content_width, strip_inner_w + padding)
                width = max(width, content_width)
            if self.image_strip is not None:
                count = len(self.image_thumbnails)
                width = max(width, count * ImageThumbnail.SIZE + max(0, count - 1) * 8
                            + column_margins.left() + column_margins.right())
            if not self.footer_slot.isHidden():
                width = max(width, self.footer.sizeHint().width())
            effective_limit = (max(limit, min(available, 420))
                               if (self.file_strip is not None and self.file_cards) else limit)
            width = min(effective_limit, width)
            bubble_limit = effective_limit if (self.file_strip is not None and self.file_cards) else user_limit
            bubble_width = (min(content_width, width, bubble_limit)
                            if self.user_bubble is not None else width)
        else:
            width = available
            bubble_width = width
        if self.body.lineWrapMode() != QTextBrowser.LineWrapMode.FixedPixelWidth:
            self.body.setLineWrapMode(QTextBrowser.LineWrapMode.FixedPixelWidth)
        wrap_width = max(1, bubble_width-padding)
        transcript = getattr(self, 'artifact_transcript', None)
        live_resize = bool(getattr(transcript, '_live_resize', False))
        doc = self.body.document()
        if live_resize:
            doc._codepulse_live_resize = True
        else:
            if getattr(doc, '_codepulse_live_resize', False):
                doc._codepulse_live_resize = False
                self.body._last_reflow_width = None
        if self.body.lineWrapColumnOrWidth() != wrap_width:
            self.body.setLineWrapColumnOrWidth(wrap_width)
        if not live_resize and self.body._last_reflow_width != wrap_width:
            self.body._last_reflow_width = wrap_width
            reflow_tables(doc, wrap_width, self.body.font())
        col_enabled = self.column_layout.isEnabled()
        row_enabled = self.row_layout.isEnabled()
        if col_enabled:
            self.column_layout.setEnabled(False)
        if row_enabled:
            self.row_layout.setEnabled(False)
        try:
            if (self.column.minimumWidth(), self.column.maximumWidth()) != (width, width):
                self.column.setFixedWidth(width)
            if self.user_bubble is not None:
                target_bubble = max(1, bubble_width)
                if (self.user_bubble.minimumWidth(), self.user_bubble.maximumWidth()) != (target_bubble, target_bubble):
                    self.user_bubble.setFixedWidth(target_bubble)
            if self.image_strip is not None:
                self._reflow_images(max(1, width - column_margins.left() - column_margins.right()))
            if self.file_strip is not None and self.file_cards:
                strip_w = (max(1, bubble_width - padding) if self.user_bubble is not None
                           else max(1, width - column_margins.left() - column_margins.right()))
                self._reflow_files(strip_w)
            self._fit_body()
        finally:
            if col_enabled:
                self.column_layout.setEnabled(True)
            if row_enabled:
                self.row_layout.setEnabled(True)


    def _reflow_images(self, width):
        columns = max(1, min(len(self.image_thumbnails), (width + 8) // (ImageThumbnail.SIZE + 8)))
        if columns == self._image_columns:
            return
        layout = self.image_strip.layout()
        for thumbnail in self.image_thumbnails:
            layout.removeWidget(thumbnail)
        for index, thumbnail in enumerate(self.image_thumbnails):
            layout.addWidget(thumbnail, index//columns, index%columns)
        self._image_columns = columns
        layout.invalidate()

    def _plan_file_rows(self, width):
        gap = 6
        rows = []
        current = []
        cur_w = 0
        widest = 0
        for card in self.file_cards:
            cw = card.sizeHint().width()
            if current and cur_w + gap + cw > width:
                rows.append(current)
                widest = max(widest, cur_w)
                current = [card]
                cur_w = cw
            else:
                cur_w = cw if not current else cur_w + gap + cw
                current.append(card)
        if current:
            rows.append(current)
            widest = max(widest, cur_w)
        return rows, widest

    def _reflow_files(self, width):
        rows, _ = self._plan_file_rows(width)
        signature = tuple(len(r) for r in rows)
        if signature == self._file_row_signature:
            return
        layout = self.file_strip.layout()
        # 先把所有 chip 从旧行布局摘下来，再释放空行容器，避免 deleteLater 误伤 chip。
        for card in self.file_cards:
            card.setParent(self.file_strip)
        while layout.count():
            item = layout.takeAt(0)
            sub = item.layout()
            if sub is not None:
                while sub.count():
                    sub.takeAt(0)
                sub.deleteLater()
        for row_cards in rows:
            row_layout = QHBoxLayout()
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(6)
            for card in row_cards:
                row_layout.addWidget(card, 0, Qt.AlignmentFlag.AlignVCenter)
            row_layout.addStretch(1)
            layout.addLayout(row_layout)
        self._file_row_signature = signature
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
                    if record._content is not None:
                        width = max(width, natural_text_width(record._content)+24)
                    elif record._card is not None:
                        width = max(width, record._card.sizeHint().width()+24)
        return width

    def _refresh_content_width(self, *_):
        if self._available_width and not self.defer_width:
            self.set_width(self._available_width)
        self.changed.emit()

    def _fit_body(self, *_):
        if self._defer_depth:
            self._body_fit_dirty = True
            return
        if self.user_bubble is not None and (self.image_strip is not None or self.file_strip is not None):
            has_text = not self.body.document().isEmpty()
            has_files = self.file_strip is not None and bool(self.file_cards)
            self.user_bubble.setVisible(has_text or has_files)
            if has_files:
                self.body.setVisible(has_text)
                self.file_strip.layout().setContentsMargins(0, 7, 0, 4 if has_text else 7)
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
        prev_body_h = self.body.height()
        prev_body_vis = self.body.isVisible()
        prev_footer_vis = self.footer_slot.isVisible()
        prev_act_vis = self.activity.isVisible() if self.activity is not None else False
        prev_act_hint = self.activity.sizeHint().height() if self.activity is not None else 0
        prev_summary = self.summary_card is not None
        prev_failure = hasattr(self, 'failure_card')
        geom_changed = True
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
                act_vis = self.activity.isVisible() if self.activity is not None else False
                act_hint = self.activity.sizeHint().height() if self.activity is not None else 0
                act_runs = len(self.activity._runs) if self.activity is not None else 0
                geom_changed = (
                    self.body.height() != prev_body_h
                    or self.body.isVisible() != prev_body_vis
                    or self.footer_slot.isVisible() != prev_footer_vis
                    or act_vis != prev_act_vis
                    or act_hint != prev_act_hint
                    or act_runs != sealed_runs
                    or (self.summary_card is not None) != prev_summary
                    or hasattr(self, 'failure_card') != prev_failure
                    or self._width_dirty
                    or self._footer_dirty
                )
                if geom_changed:
                    self.column_layout.activate()
                    self.row_layout.activate()
                    transcript._relayout_rows(changed=(self,))
                    if following:
                        bar = transcript.verticalScrollBar()
                        bar.setValue(bar.maximum())
                    else:
                        # A preamble moves to a sealed process browser at a tool
                        # boundary. Follow its cloned text, not the cleared body.
                        if (anchor is not None and anchor[0] is self.body and self.activity is not None
                                and act_runs > sealed_runs):
                            browser = self.activity._runs[sealed_runs]['browser']
                            anchor = browser, anchor[1], anchor[2]
                            transcript._reading_position = weakref.ref(browser), anchor[1], anchor[2]
                        transcript._restore_reading_anchor(anchor)
                transcript.follow_bottom = following
            finally:
                transcript._restore_depth -= 1
                if geom_changed:
                    transcript._update_edge_fade()

    @contextmanager
    def _render_batch(self):
        """Commit nested content changes once, using their final state.

        Width and footer requests can arrive through any child signal. Keep
        them pending until the outer batch finishes, then measure document
        height and overlays after the final footer and reading width exist.
        Cleanup also runs if the producer raises; no timer or stale snapshot
        is involved in publishing the partially received content.
        """
        self._defer_depth += 1
        try:
            yield
        finally:
            try:
                if self._defer_depth == 1:
                    if self._footer_dirty:
                        self._footer_dirty = False
                        self._apply_footer()
                    if self._width_dirty:
                        self._width_dirty = False
                        self._apply_width(self._available_width)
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
        with self._render_batch():
            self._append_markdown(text, done=done, live=live)
        self.body.show()

    def reset_body(self, *, keep_stream=False):
        """Drop the rendered text and the Markdown run it belonged to."""
        self.body.clear()
        self._full_body_text = None
        self._md_text = ""
        self._plain_labels = None
        # 文档内容已换，任何按位置记住的扫描结果都失效了。
        self._code_ranges_scan.clear()
        self._code_ranges_cache.clear()
        self._inline_scan = None
        self._inline_code_prefix_scan = None
        self._framed_prefix_cache = None
        self._sealed_fence_cache = None
        self._live_fence_memo = None
        self._live_fence_scan = None
        self._code_bottom_inset = False
        self._sealed_md_sources.clear()
        self._md_start = None
        self._md_end = None
        self._markdown_stream = None
        self._md_pending = False
        if self._pending_code is not None:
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
        self._plain_labels = None
        self._inline_scan = None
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
            # 与 `add_notice` 同一档：历史回放里的旁注也是内容，不是行元数据。
            style.setForeground(theme.token_color("ink_soft"))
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
        """产物卡片排在回复正文之后、失败卡片与页脚之前：成果是这条回复的落点。"""
        if hasattr(self, 'failure_card'):
            index = self.column_layout.indexOf(self.failure_card)
            if index >= 0:
                return index
        return self.column_layout.indexOf(self.footer_slot)

    def _artifact_panel(self):
        """产物区惰性建：没有交付物连容器都不建。"""
        if self.artifacts is None:
            from codepulse.desktop.workspace.desktop_artifacts import ArtifactPanel
            self.artifacts = ArtifactPanel(self.column)
            # 产物是用户要的成果，排在正文之后（对话最后），不插在回复上方。
            self.column_layout.insertWidget(self._artifact_slot(), self.artifacts)
            self.artifacts.changed.connect(self.changed)
        return self.artifacts

    def _tail_slot(self):
        """正文之后的普通尾卡（已编辑 N 个文件）落在产物卡片之前。"""
        if self.artifacts is not None and self.column_layout.indexOf(self.artifacts) >= 0:
            return self.column_layout.indexOf(self.artifacts)
        return self._artifact_slot()

    def _defer_artifact(self, path, note=''):
        """本轮还在跑：交付物先记账，收尾时一次落屏。

        卡片落在页脚正上方，是这条回复的「落点」。运行中就把它建出来，用户
        看到的画面是「正文结束 → 成品卡片 → 正在准备工具调用…」——成品像是
        已经定稿，底下却还挂着进行中的阶段行，分不清任务到底跑完没有。
        """
        for index, (known, old_note) in enumerate(self._deferred_artifacts):
            if known == path:
                self._deferred_artifacts[index] = (known, note or old_note)
                return
        self._deferred_artifacts.append((path, note))

    def note_artifact(self, path, note=''):
        """后续校验只更新已有产物（卡片或待建条目），绝不新造一个。

        返回是否命中：命中说明这条路径确实由本行交付过。
        """
        if self.artifacts is not None and path in self.artifacts.paths:
            self.artifacts.add_path(path, note)
            return True
        for index, (known, old_note) in enumerate(self._deferred_artifacts):
            if known == path:
                self._deferred_artifacts[index] = (known, note or old_note)
                return True
        return False

    def reveal_artifacts(self):
        """本轮结束：把攒下的交付物一次性建卡。

        正常结束、被用户停止、出错都算「这一轮过去了」——文件确实交付过，
        这时不亮卡片，用户就再也找不到入口了。
        """
        entries, self._deferred_artifacts = self._deferred_artifacts, []
        if not entries:
            return
        panel = self._artifact_panel()
        panel.show()
        for path, note in entries:
            panel.add_path(path, note)
        if self._available_width and not self.defer_width:
            self.set_width(self._available_width)
        self.changed.emit()

    def observe_artifact(self, event):
        from codepulse.artifacts import validation_updates
        from codepulse.desktop.workspace.desktop_artifacts import artifact_note, event_artifact
        if self.role == 'assistant' and event.phase == ToolPhase.END and event.result is not None:
            updates = validation_updates(event.name, event.arguments, event.result.content, self.artifact_root)
            for update in updates:
                owner = getattr(self, 'artifact_transcript', None)
                for row in reversed(owner.messages if owner is not None else [self]):
                    if row.note_artifact(*update):
                        break
            if updates:
                return
        path = event_artifact(event, self.artifact_root)
        if self.role != 'assistant' or path is None:
            return
        if self._generating:
            # 本轮的成品要等这一轮说完再出现，见 `reveal_artifacts`。
            self._defer_artifact(path, artifact_note(event))
            return
        self._artifact_panel().add_path(path, artifact_note(event))

    def set_artifacts(self, entries):
        """用已存下的 (路径, 标注) 重建产物区。

        定时任务的历史执行没有实时事件流：路径是跟着执行记录一起存下来的，
        但卡片必须是同一个组件，用户在这两处看到的东西才一致。
        """
        entries = [(Path(path), note) for path, note in entries if Path(path).is_file()]
        if self.artifacts is not None:
            self.artifacts.reset()
        if not entries:
            if self.artifacts is not None:
                self.artifacts.hide()
            return
        self._artifact_panel().show()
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
        with QPainter(self) as painter:
            self.paint_ground(painter)

    def paint_ground(self, painter):
        transcript = self.transcript
        if transcript is not None and transcript.isVisible():
            desktop_scrim.paint_reading_lane(transcript, painter)
        if self.composer is not None and self.composer.isVisible():
            origin = self.composer.mapTo(self, QPoint())
            self.composer.paint_composer_glow(painter, QRect(origin, self.composer.size()))


def paint_transcript_ground(transcript, target, painter):
    """Reproduce the fixed backdrop locally, without repainting the window tree."""
    from codepulse.glass.surface import paint_panel_surface
    panel = transcript.window().main_panel
    stage = transcript.parentWidget()
    painter.save()
    painter.fillRect(QRectF(0, 0, target.width() + 1, target.height() + 1), theme.token_color('canvas'))
    origin = target.mapTo(panel, QPoint())
    painter.translate(-origin)
    paint_panel_surface(panel, painter, 'mainGlass', divider=False)
    painter.translate(stage.mapTo(panel, QPoint()))
    stage.paint_ground(painter)
    painter.restore()


class TranscriptViewport(QWidget):
    _ground = None
    _ground_key = None

    def supports_ground(self):
        transcript = self.parentWidget()
        return (getattr(transcript.window(), 'main_panel', None) is not None
                and isinstance(transcript.parentWidget(), TranscriptStage))

    def invalidate_ground(self):
        self._ground_key = None
        self.update()

    def _signature(self):
        transcript = self.parentWidget()
        host = transcript.window()
        stage = transcript.parentWidget()
        origin = self.mapTo(host, QPoint())
        composer = stage.composer
        preferences = getattr(host, '_appearance_preferences', None) or host.preferences
        return (self.width(), self.height(), self.devicePixelRatioF(), origin.x(), origin.y(),
                composer.geometry().getRect() if composer is not None else None,
                host._background_pixmap.cacheKey(), host._background_cache_key,
                theme.current(), getattr(host, '_wallpaper_effects_active', False), preferences.glass_opacity)

    def ground(self):
        key = self._signature()
        if key != self._ground_key or self._ground is None:
            ratio = self.devicePixelRatioF()
            # Ceil physical pixels so fractional DPI (e.g. 150%) never leaves a
            # 1px unpainted column/row at the right/bottom edge of the viewport.
            image = QPixmap(max(1, math.ceil(self.width() * ratio)),
                            max(1, math.ceil(self.height() * ratio)))
            image.setDevicePixelRatio(ratio)
            with QPainter(image) as painter:
                paint_transcript_ground(self.parentWidget(), self, painter)
            self._ground = image
            # Painting may have committed the new wallpaper composition key.
            self._ground_key = self._signature()
        return self._ground

    def hideEvent(self, event):
        self._ground = self._ground_key = None
        super().hideEvent(event)

    def paintEvent(self, event):
        transcript = self.parentWidget()
        if getattr(transcript, '_local_backdrop', False):
            host = transcript.window()
            bg = getattr(host, '_background_pixmap', None)
            if getattr(transcript, '_live_resize', False) and bg is not None and bg.isNull():
                # 拖动中纯色背景无需每帧重分配视口级 QPixmap；松手后再由 end_live_resize 收口缓存。
                with QPainter(self) as painter:
                    painter.fillRect(event.rect(), theme.token_color('canvas'))
                    stage = transcript.parentWidget()
                    composer = getattr(stage, 'composer', None)
                    if composer is not None and composer.isVisible():
                        origin = composer.mapTo(self, QPoint())
                        if origin.y() - 8 < self.height():
                            composer.paint_composer_glow(painter, QRect(origin, composer.size()))
                return
            dirty = event.rect()
            if dirty.isEmpty():
                return
            ground = self.ground()
            ratio = ground.devicePixelRatioF() or 1.0
            with QPainter(self) as painter:
                src = QRectF(dirty.x() * ratio, dirty.y() * ratio,
                             dirty.width() * ratio, dirty.height() * ratio)
                painter.drawPixmap(QRectF(dirty), ground, src)
        else:
            super().paintEvent(event)


class TranscriptEdgeFade(QWidget):
    """Fade against the fixed ground using a small band, without rasterizing chat."""

    def __init__(self, parent, *, bottom=False):
        super().__init__(parent)
        self.bottom = bottom
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.hide()

    def paintEvent(self, event):
        color = theme.token_color('canvas')
        clear = QColor(color)
        clear.setAlpha(0)
        # Keep the same full-viewport gradient coordinates as the opacity-mask
        # fallback. Normalising to a short band changes Qt's gradient lookup
        # quantisation, making its bottom edge visibly darker on dark wallpaper.
        height = max(1, self.parentWidget().height())
        band = min(28., height / 3)
        gradient = QLinearGradient(0, -self.y(), 0, height - self.y())
        gradient.setColorAt(0, clear if self.bottom else color)
        gradient.setColorAt(band / height, clear)
        gradient.setColorAt(1 - band / height, clear)
        gradient.setColorAt(1, color if self.bottom else clear)
        with QPainter(self) as painter:
            transcript = self.parentWidget().parentWidget()
            if getattr(transcript, '_local_backdrop', False):
                host = transcript.window()
                bg = getattr(host, '_background_pixmap', None)
                if getattr(transcript, '_live_resize', False) and bg is not None and bg.isNull():
                    painter.fillRect(event.rect(), gradient)
                    return
                # Only these two 28px strips need alpha compositing. The message
                # viewport itself stays opaque and avoids a full-window repaint.
                ground = self.parentWidget().ground()
                ratio = self.devicePixelRatioF()
                key = (ground.cacheKey(), self.y(), self.width(), self.height(), ratio, self.bottom)
                if key != getattr(self, '_band_key', None):
                    image = QPixmap(max(1, math.ceil(self.width() * ratio)),
                                    max(1, math.ceil(self.height() * ratio)))
                    image.setDevicePixelRatio(ratio)
                    image.fill(Qt.GlobalColor.transparent)
                    with QPainter(image) as layer:
                        layer.drawPixmap(0, -self.y(), ground)
                        layer.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
                        layer.fillRect(QRectF(0, 0, self.width() + 1, self.height() + 1), gradient)
                    self._band_key, self._band = key, image
                painter.drawPixmap(0, 0, self._band)
            else:
                painter.fillRect(event.rect(), gradient)


class ChatTranscript(QScrollArea):
    SCROLL_GAP = 16
    editRequested = Signal(object)
    recallRequested = Signal(object)
    undoRequested = Signal()
    diffRequested = Signal(object)
    retryRequested = Signal(object)
    loadEarlierRequested = Signal()
    # The right-edge message navigator follows user prompts only. This fires
    # when that set changes, not for every streamed assistant token.
    navigationChanged = Signal()
    # Emitted when a turn's assistant preview or timestamp may have updated;
    # the navigator ignores it unless the hover card is currently open.
    turnPreviewChanged = Signal()

    # 可见把手固定这个宽度：跟参考界面一样，是一条贴着窗口右缘的细灰线，
    # 不是一条能看出厚度的"轨道"。把手右沿与滚动条右缘（即窗口右缘）之间
    # 留这条缝，圆角不至于顶到窗口边框上。
    HANDLE_WIDTH = RevealScrollBar.HANDLE_WIDTH
    HANDLE_RIGHT_GAP = RevealScrollBar.HANDLE_RIGHT_GAP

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
        # 分隔条拖动期间的过渡态：只排可见行，松手再全量收口（见 begin_live_resize）。
        self._live_resize = False
        self._live_stale = False
        self._has_frozen_live_rows = False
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
        self.setVerticalScrollBar(RevealScrollBar(self, thumb_length_scale=1.1))
        theme.style_widget(self.verticalScrollBar(), self._scrollbar_style(10))
        self._local_backdrop = False
        self.setViewport(TranscriptViewport(self))
        self.viewport().setAutoFillBackground(False)
        self.edge_fade = None
        self._edge_fade_key = None
        self._top_fade = TranscriptEdgeFade(self.viewport())
        self._bottom_fade = TranscriptEdgeFade(self.viewport(), bottom=True)
        self._solid_fade_key = None
        self.content = QWidget()
        self.content.setProperty('_codepulseDeferredTheme', True)
        self.content._typography_visible_children = lambda: list(self._visible_messages())
        self._appearance_slice_queue = None
        self._appearance_clean_key = None
        self._appearance_slice_timer = QTimer(self)
        self._appearance_slice_timer.setSingleShot(True)
        self._appearance_slice_timer.setInterval(0)
        self._appearance_slice_timer.timeout.connect(self._run_appearance_slice)
        self.rows = QVBoxLayout(self.content)
        self.rows.setContentsMargins(0, 16, 0, 10)
        self.rows.setSpacing(14)
        self.rows.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.rows.setSizeConstraint(QLayout.SizeConstraint.SetMinAndMaxSize)
        self._earlier_count = 0
        self._earlier_turn_count = 0
        self._earlier_scheduled = False
        self.setWidget(self.content)
        self.content.setAutoFillBackground(False)
        self.verticalScrollBar().valueChanged.connect(self._scroll_changed)
        self.verticalScrollBar().rangeChanged.connect(self._schedule_scroll)
        from codepulse.desktop.chat.desktop_chat_scroll import TranscriptWheelScroll
        self._wheel_scroll = TranscriptWheelScroll(self)
        self._apply_layout()

    def _apply_layout(self):
        self.rows.setContentsMargins(0, 16, 0, 10)
        self.rows.setSpacing(14)

    def _scroll_changed(self, value):
        if self._restore_depth:
            return
        self._reading_position = None
        wheel = getattr(self, '_wheel_scroll', None)
        leaving_bottom = (wheel is not None and wheel.applying
                          and wheel.target < wheel.start)
        # Early easing frames can still be inside the 24px bottom tolerance.
        # A streamed token must not pull an upward gesture back to the bottom.
        self.follow_bottom = value >= self.verticalScrollBar().maximum()-24 and not leaving_bottom
        if self._live_resize and any(getattr(m, '_live_frozen', False) for m in self._visible_messages()):
            self._relayout_rows(changed=(), transient=True)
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

    def is_scrolling(self) -> bool:
        """用户手正放在滚动上（滚轮缓动中或拖住滚动条）。

        历史分页要按这个让路：造一条消息约 20ms，正好落在读者往上滚的那几帧里，
        表现就是"滑到顶部附近卡一下"。
        """
        wheel = getattr(self, '_wheel_scroll', None)
        return self.verticalScrollBar().isSliderDown() or (wheel is not None and wheel.timer.isActive())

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
        if not self._wheel_scroll.wheel(event):
            super().wheelEvent(event)
        if event.angleDelta().y() > 0:
            self._check_earlier_history()

    def _sync_visible_appearance(self, *, smooth=False, slicer=None):
        if self.appearance is None or self._restore_depth or getattr(self, '_syncing_appearance', False):
            return
        if slicer is None and theme.is_restyle_active():
            return
        signature = message_appearance_signature(self.appearance)
        scale = typography.ui_scale()
        clean_key = (signature, scale)
        if not smooth and self._appearance_slice_queue is None and self._appearance_clean_key == clean_key:
            return
        self._syncing_appearance = True
        try:
            scaling = scaling_controller()
            # 进行中的一轮里，当前流式消息往往是最长的那条：逐条重贴照旧同步会
            # 把事件循环又独占十几到几十毫秒（见 `theme.refresh_widgets` 的
            # `yield_ms`）。主题切换期间（调用方传 smooth）逐条之间也 tick 一下
            # 切片阀——那把阀是整条重贴链（窗口 → 消息）共用的 8ms 节拍。
            yield_ms = 4 if smooth else None
            seen = 0
            for message in self._visible_messages():
                seen += 1
                if self._apply_message_appearance(
                        message, self.appearance, None, scale=scale, scaling=scaling,
                        signature=signature, full=True, yield_ms=yield_ms):
                    if slicer is not None:
                        slicer.tick()
            if not smooth and self._appearance_slice_queue is None and seen >= len(self.messages):
                self._appearance_clean_key = clean_key
        finally:
            self._syncing_appearance = False

    def _visible_messages(self):
        # Rows are laid out in message order. Read current geometry rather than
        # maintaining a second index that can go stale after streaming/reflow.
        top = self.verticalScrollBar().value()
        bottom = top + self.viewport().height()
        first = bisect_left(self.messages, top, key=lambda message: message.y() + message.height())
        for index in range(first, len(self.messages)):
            message = self.messages[index]
            if message.y() > bottom:
                break
            yield message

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
            try:
                p = message.get('params', {}) if isinstance(message, dict) else {}
                if not isinstance(p, dict) or p.get('threadId', thread_id) != thread_id:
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
                self.current.stream.notification(message)
                if method == 'turn/completed' or (method == 'error' and not p.get('willRetry')):
                    self.set_busy(False)
                    activity = self.current.activity
                    if activity:
                        error = self.current.stream.state.error
                        activity.finish(error['message'] if error else '', self.current.stream.state.phase == 'cancelled')
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                if self.current is not None:
                    self.current.stream.transport_error(f'Codex 通知无效：{exc}')

        def failure(message):
            for dialog in list(dialogs.values()):
                dialog.close()
            if self.current is None or self.current.role != 'assistant':
                self.start_message('assistant')
            self.current.stream.transport_error(message)
            self.set_busy(False)

        def approval(message):
            from codepulse.transport.codex_client import decline_result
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

    def paintEvent(self, event):
        if getattr(self, '_local_backdrop', False):
            dirty = event.rect()
            if dirty.isEmpty():
                return
            ground = self.viewport().ground()
            ratio = ground.devicePixelRatioF() or 1.0
            with QPainter(self.viewport()) as painter:
                src = QRectF(dirty.x() * ratio, dirty.y() * ratio,
                             dirty.width() * ratio, dirty.height() * ratio)
                painter.drawPixmap(QRectF(dirty), ground, src)
        else:
            super().paintEvent(event)

    def _ensure_edge_fade(self):
        if self.edge_fade is None or self.viewport().graphicsEffect() is not self.edge_fade:
            self.edge_fade = QGraphicsOpacityEffect(self.viewport())
            self.edge_fade.setOpacity(1.)
            self.viewport().setGraphicsEffect(self.edge_fade)
            self._edge_fade_key = None
        return self.edge_fade

    def _detach_edge_fade(self):
        if self.edge_fade is not None or self.viewport().graphicsEffect() is not None:
            self.viewport().setGraphicsEffect(None)
            self.edge_fade = None
            self._edge_fade_key = None

    def _apply_edge_fade_mask(self, height, top, bottom):
        effect = self._ensure_edge_fade()
        effect.setEnabled(top or bottom)
        if not (top or bottom):
            return
        key = (height, top, bottom)
        if key == self._edge_fade_key:
            return
        # Keep the middle fully opaque, including in a short viewport.
        band = min(28., height/3)
        mask = QLinearGradient(0, 0, 0, height)
        mask.setColorAt(0, Qt.GlobalColor.transparent if top else Qt.GlobalColor.black)
        mask.setColorAt(band/height, Qt.GlobalColor.black)
        mask.setColorAt(1-band/height, Qt.GlobalColor.black)
        mask.setColorAt(1, Qt.GlobalColor.transparent if bottom else Qt.GlobalColor.black)
        effect.setOpacityMask(QBrush(mask))
        self._edge_fade_key = key

    def _update_edge_fade(self):
        """Fade only edges with hidden content, leaving the wallpaper visible."""
        bar = self.verticalScrollBar()
        height = max(1, self.viewport().height())
        top = bar.value() > bar.minimum()
        bottom = bar.value() < bar.maximum()
        host = self.window()
        background = getattr(host, '_background_pixmap', None)
        solid = (getattr(host, 'main_panel', None) is not None
                 and background is not None and background.isNull())
        # 纯色档也要用本地缓存底：透明视口每滚动一像素，暴露出来的那一条都要
        # 从主面板玻璃（路径 + 圆角）到阅读栏薄纱、输入卡辉光整条链重画一遍，
        # 单帧 10–20ms。缓存底把这一条变成一次 `drawPixmap`，位块传输也回来了。
        # 纯色档的薄纱渐变本就为空（`reading_lane_stops` 无壁纸返回 None），
        # 所以两种档位画出来是同一张图。
        local = self.viewport().supports_ground()
        if local != self._local_backdrop:
            self._local_backdrop = local
            self.viewport().setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, local)
            self.viewport().update()
        # Both wallpaper and solid themes paint their own fixed ground. Only
        # standalone transcripts retain the original viewport opacity mask.
        overlays = solid or local
        if overlays:
            # Any attached QGraphicsEffect (even disabled) makes Qt's occlusion
            # culler treat the viewport as non-opaque and repaint ancestors.
            self._detach_edge_fade()
        else:
            self._apply_edge_fade_mask(height, top, bottom)
        solid_key = (overlays, local, top, bottom, self.viewport().size(), theme.current())
        if solid_key != self._solid_fade_key:
            band = min(28, height / 3)
            for overlay, visible, y in ((self._top_fade, top, 0),
                                         (self._bottom_fade, bottom, height - round(band))):
                overlay.setGeometry(0, y, self.viewport().width(), round(band))
                overlay.setVisible(overlays and visible)
                overlay.raise_()
                overlay.update()
            self._solid_fade_key = solid_key

    def _schedule_scroll(self, *_):
        if self._restore_depth:
            return
        if getattr(self, "_stream_batch", False):
            self._batch_scroll_dirty = True
            return
        self._update_edge_fade()
        if self.follow_bottom and not self._scroll_timer.isActive():
            self._scroll_timer.start(0)

    def _emit_turn_preview(self):
        if self._restore_depth != 0:
            return
        if getattr(self, "_stream_batch", False):
            self._batch_preview_dirty = True
            return
        self.turnPreviewChanged.emit()

    def end_stream_batch(self):
        if getattr(self, "_batch_scroll_dirty", False):
            self._batch_scroll_dirty = False
            self._schedule_scroll()
        if getattr(self, "_batch_preview_dirty", False):
            self._batch_preview_dirty = False
            self._emit_turn_preview()

    def follow_latest(self):
        """Follow the newest message, including after an asynchronous page swap."""
        self._wheel_scroll.stop()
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

    def _relayout_rows(self, *, force=False, changed=None, adopt_width=False, transient=False):
        """Commit wrapped row heights and the scroll range before painting.

        A QTextBrowser can update its document height immediately while its
        parent QLayouts still have a posted LayoutRequest. Letting that state
        paint exposes the old content height, then a second scroll correction.

        The second pass exists for **width changes**: rich documents rewrap and
        grow during the first pass, so their hints must settle once more. A
        row-local change (one streaming token, one inserted history page) does
        not rewrap anything, so it is measured once — running both passes
        unconditionally doubled the cost of every streamed frame.

        `transient` is the divider-drag frame: the width is an in-between value
        that will change again within 16ms, so only the rows inside the viewport
        are rewrapped (one pass). Offscreen rows keep their old heights and the
        width is **not** recorded as laid out — `end_live_resize` runs the full
        two-pass settle when the pointer is released.
        """
        available_width = max(150, self.viewport().width())
        if transient and not force:
            passes = 1
        else:
            passes = 2 if (force or available_width != self._laid_out_width) else 1
        for pass_index in range(passes):
            available = max(150, self.viewport().width())
            reflow_all = force or available != self._laid_out_width
            if reflow_all:
                # A width change can grow rich documents during the first
                # pass; settle all those row hints in the second pass too.
                changed = None
            # A streaming frame changes one row. Invalidating every historical
            # column twice per token makes cost grow with the whole transcript.
            # A real width change still reflows every row, including offscreen
            # ones, so scroll ranges and reading anchors remain exact.
            if transient and not force:
                reflow_all = False
                self._live_stale = True
                targets = list(self._visible_messages())
                for message in targets:
                    self._unfreeze_live_row(message)
                self._release_offscreen_widths(targets, available)
            else:
                self._unfreeze_all_live_rows()
                targets = self.messages if reflow_all or changed is None else changed
            any_row_changed = False
            rows_was_enabled = len(targets) > 1 and self.rows.isEnabled()
            if rows_was_enabled:
                self.rows.setEnabled(False)
            try:
                for message in targets:
                    # Older rows arrive from an offscreen page with its own viewport
                    # width. Reflow them even when this viewport has not resized.
                    row_changed = reflow_all or adopt_width or message._available_width != available
                    if row_changed:
                        any_row_changed = True
                        message.set_width(available)
                    elif transient and not force:
                        continue
                    # Rich documents can grow during the inner width/layout pass.
                    # Invalidate cached QWidgetItem hints from the column outward,
                    # even on the second pass where the width is already correct.
                    # 拖动帧里即便正文高度没变，也不能跳过下面的布局激活：
                    # `set_width` 改完固定宽后只投递异步 LayoutRequest，跳过就会让
                    # `row_layout` 缓存旧的宽 minimumSize，进而把 `content` 撑宽、
                    # 让气泡/页脚在当帧同步 `repaint()` 时被视口右缘裁切。
                    if message.user_bubble is not None:
                        message.user_bubble.layout().activate()
                    message.column_layout.invalidate()
                    message.column_layout.activate()
                    if not message.footer_slot.isHidden():
                        message.footer_slot.layout().activate()
                        message.footer.layout().activate()
                    message.column.updateGeometry()
                    message.row_layout.invalidate()
                    message.row_layout.activate()
                    message.updateGeometry()
            finally:
                if rows_was_enabled:
                    self.rows.setEnabled(True)
            # Perf probe: how much of the transcript this call re-measured.
            self._last_reflow = (len(targets), reflow_all)
            if not transient:
                # 过渡宽度不当真：记下来会让松手那次以为"宽度已经排好了"，
                # 于是跳过全量重排，离屏行永远停在旧宽度。
                self._laid_out_width = available
            force = False
            height_only = (changed is not None and len(changed) == 0
                           and not reflow_all and self._laid_out_width == available)
            if not height_only and (any_row_changed or not transient or not self._laid_out_width):
                self.rows.invalidate()
                self.rows.activate()
            minimum = self.rows.minimumSize()
            target_size = QSize(max(self.viewport().width(), minimum.width()),
                                max(self.viewport().height(), minimum.height()))
            if self.content.size() != target_size:
                self.content.resize(target_size)
                self.rows.activate()
            # `self.rows.activate()` 刚给每一行落了新宽度，只会给子行投递异步
            # LayoutRequest；拖动帧随后会同步 `repaint()`，必须当场激活右对齐
            # 用户行的 `row_layout`，气泡才不会停在旧的偏右坐标被视口裁掉。
            if any_row_changed or not transient:
                for message in (targets if transient else self._visible_messages()):
                    if message.role == "user" and message.row_layout.isEnabled():
                        message.row_layout.activate()
            if pass_index == 0 and passes > 1 and max(150, self.viewport().width()) == available:
                break

    def _freeze_live_row(self, message):
        if getattr(message, '_live_frozen', False):
            return
        height = message.height() if message.height() > 0 else message.sizeHint().height()
        column = message.column
        if column.minimumWidth() > 0:
            column.setMinimumWidth(0)
        bubble = message.user_bubble
        if bubble is not None and bubble.minimumWidth() > 0:
            bubble.setMinimumWidth(0)
        message.row_layout.setEnabled(False)
        message.column_layout.setEnabled(False)
        if bubble is not None:
            bubble.layout().setEnabled(False)
        message.setFixedHeight(max(1, height))
        message._live_frozen = True
        self._has_frozen_live_rows = True

    @staticmethod
    def _unfreeze_live_row(message):
        if not getattr(message, '_live_frozen', False):
            return
        message._live_frozen = False
        message.setMinimumHeight(0)
        message.setMaximumHeight(16777215)
        if message.user_bubble is not None:
            message.user_bubble.layout().setEnabled(True)
        message.column_layout.setEnabled(True)
        message.row_layout.setEnabled(True)

    def _unfreeze_all_live_rows(self):
        if not self._has_frozen_live_rows:
            return
        self._has_frozen_live_rows = False
        for message in self.messages:
            if getattr(message, '_live_frozen', False):
                self._unfreeze_live_row(message)

    def _release_offscreen_widths(self, visible, available):
        """过渡宽度下，别让离屏行把内容区撑宽或被 content.resize 逐条重排。

        离屏行在拖动中不换行（见 `begin_live_resize`）。若不锁住它们的内部布局并
        放开最小宽度，内容区每次改宽都会沿 `rows` 级联触发全部历史行（及内部
        `ChatTextBrowser`、代码块覆层、应用级事件过滤器）的缩放与布局计算；
        把离屏行临时定高并冻结内部布局，仅保留外层高度供滚动条计高，松手那次
        `_unfreeze_all_live_rows` + 全量 `set_width` 再统一收口。
        """
        shown = {id(message) for message in visible}
        for message in self.messages:
            if id(message) in shown:
                continue
            self._freeze_live_row(message)

    @staticmethod
    def _is_inner_scrollable(browser) -> bool:
        """Whether a child text widget scrolls independently inside a capped viewport.

        Its ``cursorRect().y()`` shifts as its own scrollbar moves; anchoring the
        outer transcript to such a cursor turns inner downward auto-scroll
        (for example, live reasoning) into outer upward scrolling.
        """
        bar = browser.verticalScrollBar()
        return (browser.verticalScrollBarPolicy() != Qt.ScrollBarPolicy.ScrollBarAlwaysOff
                or (bar is not None and (bar.maximum() > bar.minimum() or bar.value() != 0)))

    def _reading_anchor(self):
        """Keep the visible text, rather than a stale pixel scroll value."""
        if self._reading_position is not None:
            reference, position, offset = self._reading_position
            widget = reference()
            if (widget is not None and isValid(widget) and widget.isVisible()
                    and (position is None or not self._is_inner_scrollable(widget))):
                return widget, position, offset
            self._reading_position = None
        # Rows are ordered by y, so the first row that intersects the viewport
        # is a bisect away. Scanning from `messages[0]` mapped every historical
        # row into the viewport on each relayout — the same O(history) walk
        # `_visible_messages()` already replaced.
        viewport_top = self.verticalScrollBar().value()
        first = bisect_left(self.messages, viewport_top,
                            key=lambda message: message.y() + message.height())
        for message in self.messages[first:]:
            top = message.mapTo(self.viewport(), QPoint()).y()
            if message.activity is None or message.activity.process_content.isHidden():
                browsers = [message.body] if message.body.isVisible() else []
            else:
                browsers = message.findChildren(QTextBrowser) + message.findChildren(QPlainTextEdit)
                browsers = [browser for browser in browsers
                            if browser.isVisible() and not self._is_inner_scrollable(browser)]
                browsers.sort(key=lambda browser: browser.viewport().mapTo(self.viewport(), QPoint()).y())
            for browser in browsers:
                if self._is_inner_scrollable(browser):
                    continue
                origin = browser.viewport().mapTo(self.viewport(), QPoint()).y()
                if origin + browser.viewport().height() <= 0:
                    continue
                if origin > 0 and top < 0:
                    # The viewport top sits in non-document rows above this
                    # browser (such as tool records or live reasoning). Anchor
                    # the message row instead of jumping to a lower browser.
                    break
                cursor = browser.cursorForPosition(QPoint(0, max(0, -origin)))
                offset = origin + browser.cursorRect(cursor).y()
                self._reading_position = weakref.ref(browser), cursor.position(), offset
                return browser, cursor.position(), offset
            if top + message.height() > 0:
                self._reading_position = weakref.ref(message), None, top
                return message, None, top
        return None

    def _restore_reading_anchor(self, anchor):
        if anchor is None:
            return
        widget, position, offset = anchor
        if not isValid(widget) or not widget.isVisible():
            if self._reading_position is not None and self._reading_position[0]() is widget:
                self._reading_position = None
            return
        if position is None:
            y = widget.mapTo(self.content, QPoint()).y()
        else:
            if self._is_inner_scrollable(widget):
                if self._reading_position is not None and self._reading_position[0]() is widget:
                    self._reading_position = None
                return
            cursor = QTextCursor(widget.document())
            cursor.setPosition(min(position, widget.document().characterCount()-1))
            y = widget.viewport().mapTo(self.content, QPoint()).y() + widget.cursorRect(cursor).y()
        bar = self.verticalScrollBar()
        target = max(bar.minimum(), min(bar.maximum(), round(y - offset)))
        if bar.value() != target:
            bar.setValue(target)

    @contextmanager
    def relayout_batch(self, *, anchor=None, changed=None):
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
        resizable = self.widgetResizable()
        restored_resizable = False
        if resizable:
            self.setWidgetResizable(False)
        try:
            yield
        finally:
            try:
                transient = self._live_resize and not explicit_anchor
                self._relayout_rows(force=explicit_anchor, changed=changed,
                                    transient=transient)
                if transient:
                    available = max(150, self.viewport().width())
                    if any(getattr(m, '_live_frozen', False) or m._available_width != available
                           for m in self._visible_messages()):
                        self._relayout_rows(changed=(), transient=True)
                # Re-enable widgetResizable BEFORE committing scroll position so
                # QScrollArea applies sizeHint()-driven content height while updates
                # remain paused and bar.maximum()/anchor offsets match final geometry.
                if resizable:
                    self.setWidgetResizable(True)
                    restored_resizable = True
                if following:
                    self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())
                else:
                    self._restore_reading_anchor(anchor)
                self.follow_bottom = following
            finally:
                if resizable and not restored_resizable:
                    self.setWidgetResizable(True)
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
        # 一批几十条消息会各触发一轮 Polish/StyleChange，排版控制器逐事件缩放
        # 几乎全是白跑（见 TypographyController.hold）。同步批量构树期间也暂摘
        # 应用级 tooltip 与主窗过滤器，避免几十万次 C++→Python 事件空转；收尾
        # 全部挂回并对整页补一遍排版。
        scaling = scaling_controller()
        tooltip_mod = None
        host_window = None
        if outermost:
            if scaling is not None:
                scaling.hold()
            from codepulse.desktop.theme import desktop_tooltip as tooltip_mod
            tooltip_mod.suspend_tooltip_filter()
            candidate_win = self.window()
            if candidate_win is not None and callable(getattr(candidate_win, "suspend_app_filter", None)):
                host_window = candidate_win
                host_window.suspend_app_filter()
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
                    # 先按当前档位落一遍字号与样式，再让行参与下面这次同步布局：
                    # 反过来会让行按未缩放的字体量高度，最后一次 relayout 就白算了。
                    if scaling is not None:
                        scaling.release(self.content)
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
                    if host_window is not None:
                        host_window.resume_app_filter()
                    if tooltip_mod is not None:
                        tooltip_mod.resume_tooltip_filter()
                    try:
                        self._update_edge_fade()
                    finally:
                        if updates_enabled:
                            self.setUpdatesEnabled(True)
                    self.navigationChanged.emit()

    def start_message(self, role, text="", heading=None, supersede=True, continuation=False, turn_head=None, **metadata):
        # 所有"一条 assistant 消息接替上一条"的路径都在这里汇合：失败重发、重放、
        # Codex 新回合。如果属于同一连续回合（`continuation=True`），则保留上一段作为
        # 同一回合的一部分（只隐藏上一段的页脚，不封成「已完成」）。
        previous = self.current
        if (supersede and not continuation and role == 'assistant'
                and not metadata.get('historical') and not metadata.get('literal')
                and previous is not None
                and previous.role == 'assistant'
                and previous.activity is not None and previous.activity.running):
            previous.seal_activity()
        message = ChatMessage(role, heading, self.content,
                              appearance=self.appearance, **metadata)
        if continuation and role == 'assistant':
            head = turn_head if turn_head is not None else (
                (previous.turn_head or previous) if previous is not None and previous.role == 'assistant' else None)
            if head is not None and head is not message:
                message.turn_head = head
                head.turn_segments.append(message)
                if previous is not None and previous.role == 'assistant':
                    previous.suppress_footer = True
                    previous._refresh_footer()
        message.artifact_transcript = self
        root = getattr(self, 'artifact_root', None) if self._restore_depth > 0 else None
        owner = self
        while root is None and owner is not None:
            root = getattr(owner, 'project', None)
            owner = owner.parentWidget()
        raw_root = str(root or Path.cwd())
        cached_root = getattr(self, '_resolved_artifact_root_cache', None)
        if cached_root is not None and cached_root[0] == raw_root:
            message.artifact_root = cached_root[1]
        else:
            resolved_root = Path(raw_root).resolve()
            self._resolved_artifact_root_cache = (raw_root, resolved_root)
            message.artifact_root = resolved_root
        if self.busy and role == "assistant" and not message._historical and not message.literal:
            message.set_generating(True)
        # 恢复批次里的行不必逐条重算宽度：批次收尾会对整页算一次。
        message.defer_width = self._restore_depth > 0
        message.editRequested.connect(self.editRequested)
        message.recallRequested.connect(self.recallRequested)
        message.undoRequested.connect(self.undoRequested)
        message.diffRequested.connect(self.diffRequested)
        message.retryRequested.connect(self.retryRequested)
        if self.messages and hasattr(self.messages[-1], 'failure_card'):
            self.messages[-1].failure_card.retry_button.setEnabled(False)
        message.refresh_edit_action(self.busy)
        self.messages.append(message)
        self.current = message
        self.rows.addWidget(message)
        message.changed.connect(self._schedule_scroll)
        # 外观先落、正文后写：`apply_appearance` 的完整档会遍历整份文档重新上色
        # （`_recolor_text`），放在 `append` 之后等于把刚排好的富文本再扫一遍。
        # 先落外观还有一个好处——正文从一开始就按用户字号排版，不用事后重排。
        if self.appearance is not None:
            message.apply_appearance(self.appearance)
        if self.appearance is None or self._restore_depth > 0:
            self._appearance_clean_key = None
        message.append(text)
        if not message.defer_width:
            message.set_width(max(150, self.viewport().width()))
        if role == 'user':
            self.follow_bottom = True
        self._schedule_scroll()
        if role == 'user' and self._restore_depth == 0:
            self.navigationChanged.emit()
        elif self._restore_depth == 0:
            self.turnPreviewChanged.emit()
        return message

    def start_pending_message(self, text, *, created_at=None, images=None, files=None, pending=None):
        """把刚提交、模型还没读到的补充追加到对话末尾。

        它已经是对话的一部分（按提交时间排在最后），所以走普通用户气泡；但
        `current` 必须留在仍在输出的助手行上——抢走 `current` 会让工具事件在气泡
        下方另起一段，把正在写的回复从中间劈开。
        """
        streaming = self.current
        row = self.start_message('user', text, created_at=created_at, suppress_footer=True)
        self.current = streaming
        row.pending_message = pending
        if images:
            row.set_images(images)
        if files:
            row.set_files(files)
        row.refresh_edit_action(self.busy)
        if self._restore_depth == 0:
            self.turnPreviewChanged.emit()
        return row

    def start_message_before(self, anchor, role, text="", **kwargs):
        """把新行插在 `anchor` 之前——本轮回复要落在还没读到的补充之上。"""
        row = self.start_message(role, text, **kwargs)
        if anchor not in self.messages:
            return row
        self.messages.remove(row)
        self.messages.insert(self.messages.index(anchor), row)
        self.rows.removeWidget(row)
        self.rows.insertWidget(self.rows.indexOf(anchor), row)
        self.current = row
        row.show()
        self._schedule_scroll()
        if self._restore_depth == 0:
            self.turnPreviewChanged.emit()
        return row

    def remove_message(self, message):
        """摘掉一条没有进入历史的行（撤回或被策略拦截的补充）。"""
        if message not in self.messages:
            return
        if message.turn_head is not None and message in message.turn_head.turn_segments:
            message.turn_head.turn_segments.remove(message)
        self.messages.remove(message)
        self.rows.removeWidget(message)
        message.hide()
        message.deleteLater()
        if self.current is message:
            self.current = self.messages[-1] if self.messages else None
        self._schedule_scroll()
        if message.role == 'user':
            self.navigationChanged.emit()
        elif self._restore_depth == 0:
            self.turnPreviewChanged.emit()

    def _cancel_appearance_slice(self):
        self._appearance_slice_timer.stop()
        self._appearance_slice_queue = None

    def _apply_message_appearance(self, message, preferences, fields, *, scale=None, scaling=None,
                                  signature=None, full=False, yield_ms=None):
        if not isValid(message):
            return False
        scale = typography.ui_scale() if scale is None else scale
        scaling = scaling_controller() if scaling is None else scaling
        signature = message_appearance_signature(preferences) if signature is None else signature
        previous_sig = getattr(message, '_appearance_signature', None)
        needs_scale = scaling is not None and getattr(message, '_typography_scale', scale) != scale
        needs_msg = previous_sig != signature
        if not needs_scale and not needs_msg:
            return False
        if needs_scale:
            scaling.sync_deferred_subtree(message, message._typography_scale)
            message._typography_scale = scale
        if needs_msg:
            theme_changed = ((previous_sig is None and full)
                             or (previous_sig is not None
                                 and (previous_sig[0] != signature[0] or previous_sig[-1] != signature[-1])))
            if theme_changed:
                theme.refresh_widgets(message, yield_ms=yield_ms)
            apply_fields = fields
            if apply_fields is None and previous_sig is not None:
                font_changed = (message.font_size != preferences.chat_font_size
                                or message.font_family != preferences.chat_font_family)
                sync_fields = set()
                if theme_changed:
                    sync_fields.add('theme')
                if font_changed:
                    sync_fields.update(('chat_font_size', 'chat_font_family'))
                apply_fields = sync_fields
            if scaling is not None:
                scaling.hold()
            try:
                message.apply_appearance(preferences, apply_fields)
            finally:
                if scaling is not None:
                    scaling.release()
        return True

    def _apply_messages_held(self, messages, preferences, fields):
        scale = typography.ui_scale()
        scaling = scaling_controller()
        signature = message_appearance_signature(preferences)
        full = fields is None
        for message in messages:
            self._apply_message_appearance(
                message, preferences, fields, scale=scale, scaling=scaling,
                signature=signature, full=full)

    def _run_appearance_slice(self):
        queued = self._appearance_slice_queue
        if not queued:
            return
        preferences, fields, pending, index = queued
        signature = message_appearance_signature(preferences)
        scale = typography.ui_scale()
        scaling = scaling_controller()
        full = fields is None
        start = time.perf_counter()
        processed = 0
        while index < len(pending):
            message = pending[index]
            index += 1
            if not self._apply_message_appearance(
                    message, preferences, fields, scale=scale, scaling=scaling,
                    signature=signature, full=full):
                continue
            processed += 1
            if processed and (time.perf_counter() - start) * 1000 >= 8.0:
                break
        if index < len(pending):
            self._appearance_slice_queue = (preferences, fields, pending, index)
            self._appearance_slice_timer.start(0)
        else:
            self._appearance_slice_queue = None
            self._appearance_clean_key = (signature, scale)
            self._schedule_scroll()

    def apply_appearance(self, preferences, fields=None, *, live=False, smooth=False,
                         slicer=None):
        """`fields` 见 :meth:`ChatMessage.apply_appearance`。

        只有"消息真的会变"的字段才值得遍历消息树（每条消息都要重排一次富文本，
        消息一多就是 O(消息数 × 文档长度)）；像玻璃层不透明度这种只影响容器本身的
        调节，遍历一遍纯属白跑。

        `live=True` 是"用户正按着调节控件"的中间态：容器部分（滚动条、边距）照常
        当场生效——那是常量级的；但逐条重排消息整块跳过，留到松手后的完整落账。
        拖动时设置页正盖在对话区上，这些重排本来就看不见。

        `smooth=True` 把逐条消息的重贴也切成 ~8ms 的小片（见
        `theme.refresh_widgets`）：主题切换时窗口上还盖着旧帧遮罩、圆环和忙线
        还在跑，逐条重贴不能独占事件循环把它们堵死。`slicer` 是调用方
        （apply_theme）递进来的切片阀，让"窗口重贴 → 消息落账"这条接力全程共用
        一把 8ms 的刀；没传就自己造一个。默认 False 是同步全量。
        """
        previous = self.appearance
        self.appearance = preferences
        full = fields is None or bool(fields & {"theme", "wallpaper_effects_enabled"})
        touches_messages = fields is None or bool(fields & MESSAGE_APPEARANCE_FIELDS)
        if live or touches_messages:
            self._cancel_appearance_slice()
            self._appearance_clean_key = None
        self.viewport().invalidate_ground()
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
        if touches_messages:
            fonts_changed = previous is None or any(
                getattr(previous, name) != getattr(preferences, name)
                for name in ('chat_font_size', 'chat_font_family'))
            if fonts_changed or fields is not None and not full:
                msg_fields = None if full else fields
                top = self.window()
                if not self.messages:
                    self._appearance_clean_key = (message_appearance_signature(preferences), typography.ui_scale())
                elif (top is not None and not top.isVisible()) or len(self.messages) <= 4:
                    # 少量消息或无头测试：直接同步落完，即时可读且没有额外定时器开销。
                    self._apply_messages_held(self.messages, preferences, msg_fields)
                    self._appearance_clean_key = (message_appearance_signature(preferences), typography.ui_scale())
                elif self.isVisible():
                    visible = list(self._visible_messages())
                    self._apply_messages_held(visible, preferences, msg_fields)
                    visible_set = set(visible)
                    remaining = [m for m in self.messages if m not in visible_set]
                    if len(remaining) <= 4:
                        self._apply_messages_held(remaining, preferences, msg_fields)
                        self._appearance_clean_key = (message_appearance_signature(preferences), typography.ui_scale())
                    elif remaining:
                        self._appearance_slice_queue = (preferences, msg_fields, remaining, 0)
                        self._appearance_slice_timer.start(0)
                    else:
                        self._appearance_clean_key = (message_appearance_signature(preferences), typography.ui_scale())
                else:
                    # 对话区被设置页盖住时不再在点击那一帧同步重排整段长对话：
                    # 改成 8ms 分片在事件循环空闲时补齐，切回对话时 showEvent 优先补可见行。
                    self._appearance_slice_queue = (preferences, msg_fields, list(self.messages), 0)
                    self._appearance_slice_timer.start(0)
            else:
                if slicer is None and smooth:
                    slicer = theme.ThemeSlicer(4)
                self._sync_visible_appearance(smooth=smooth, slicer=slicer)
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
            if message.edit_button is not None:
                message.refresh_edit_action(busy)
            if hasattr(message, 'failure_card'):
                message.failure_card.retry_button.setEnabled(not busy and message is self.messages[-1])
        if not busy:
            # 成品的另一处落点：右栏的自动展开也等这一轮结束。挂在 `set_busy`
            # 上是把所有收尾路径（原生回合、Codex 传输、失败）一次盖住。
            self.reveal_workspace_output()
        if self._restore_depth == 0:
            self.turnPreviewChanged.emit()

    def reveal_workspace_output(self):
        """本轮结束：右栏把运行中攒下的自动展开落到实处。"""
        from codepulse.desktop.workspace.desktop_artifacts import workspace_for
        workspace = workspace_for(self)
        if workspace is not None:
            workspace.reveal_pending_output()

    def append_text(self, text, tag="assistant"):
        if self.current is None or (tag == 'assistant' and self.current.literal):
            self.start_message("assistant")
        self.current.append(text, tag)
        if not getattr(self, '_stream_batch', False) and not self.current._generating:
            self.current.stream.flush()
        self._emit_turn_preview()

    def start_activity(self, started, *, continuation=False):
        self.current.stream.feed(self.current.stream.adapter.start(started))
        activity = self.current.add_activity(started)
        if continuation or self.current.turn_head is not None:
            activity.suppress_header = True
            activity._refresh_summary(not activity.process_content.isHidden())
        self._schedule_scroll()
        self._emit_turn_preview()

    def activity(self):
        return self.current.activity if self.current is not None else None

    def tool_event(self, event):
        if self.current is None or self.current.role != "assistant" or self.current.literal:
            self.start_message("assistant")
        target = self.current
        head = target.turn_head or target
        for segment in (head, *head.turn_segments):
            if (segment.activity is not None and event.tool_id in segment.activity._records) or (
                    hasattr(segment, 'stream') and event.tool_id in segment.stream.native_tools):
                target = segment
                break
        target.stream.tool(event, immediate=not getattr(self, '_stream_batch', False) and not target._generating)
        if target is not self.current and self.current.activity is not None and target.activity is not None:
            if not any(r.state in {'requested', 'start', 'waiting'}
                       for seg in (head, *head.turn_segments)
                       if seg.activity is not None for r in seg.activity._records.values()):
                self.current.activity.begin_waiting()
        self._schedule_scroll()
        self._emit_turn_preview()

    def reasoning(self, text):
        """模型推理增量 → 当前回合过程区的"思考过程"栏。"""
        if self.current is None or self.current.role != "assistant" or self.current.literal:
            self.start_message("assistant")
        self.current.stream.thinking(text)
        if not getattr(self, '_stream_batch', False) and not self.current._generating:
            self.current.stream.flush()
        self._schedule_scroll()
        self._emit_turn_preview()

    def clear(self):
        self._cancel_appearance_slice()
        self._appearance_clean_key = None
        self._wheel_scroll.stop()
        self._scroll_timer.stop()
        self._reading_position = None
        for message in self.messages:
            self.rows.removeWidget(message)
            message.hide()
            message.deleteLater()
        self.messages.clear()
        self._earlier_turn_count = 0
        self.set_earlier_count(0)
        self.current = None
        self.follow_bottom = True
        self._update_edge_fade()
        self.navigationChanged.emit()

    def set_earlier_count(self, count, *, earlier_turns=None):
        self._earlier_count = max(0, count)
        turns_changed = False
        if earlier_turns is not None:
            turns = max(0, int(earlier_turns))
            turns_changed = turns != self._earlier_turn_count
            self._earlier_turn_count = turns
        QTimer.singleShot(0, self, self._check_earlier_history)
        if turns_changed and self._restore_depth == 0:
            self.navigationChanged.emit()

    def prepend_history(self, prefix, *, replace_leading=0):
        """Insert only the new older rows; retain the current page and reader."""
        bar = self.verticalScrollBar()
        value, maximum, following = bar.value(), bar.maximum(), self.follow_bottom
        # 每条行的 `setParent` 要 ~30ms，几乎全在重挂载引发的逐控件
        # Polish/StyleChange 上（一页 40 条 ≈ 1.2s）。字号缩放控制器与全局
        # tooltip/app 过滤器在此期间挂起，收尾再统一同步。
        self._appearance_clean_key = None
        scaling = scaling_controller()
        if scaling is not None:
            scaling.hold()
        from codepulse.desktop.theme import desktop_tooltip as tooltip_mod
        tooltip_mod.suspend_tooltip_filter()
        candidate_win = self.window()
        host_window = (
            candidate_win
            if candidate_win is not None and callable(getattr(candidate_win, "suspend_app_filter", None))
            else None
        )
        if host_window is not None:
            host_window.suspend_app_filter()
        self._restore_depth += 1
        self.setUpdatesEnabled(False)
        content_updates = self.content.updatesEnabled()
        if content_updates:
            self.content.setUpdatesEnabled(False)
        rows_was_enabled = self.rows.isEnabled()
        if rows_was_enabled:
            self.rows.setEnabled(False)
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
                    (message.recallRequested, prefix.recallRequested, self.recallRequested),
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
            if rows_was_enabled:
                self.rows.setEnabled(True)
                rows_was_enabled = False
            # Only the inserted page needs measuring. The already-loaded rows
            # keep valid height hints, and this runs while the reader is still
            # scrolling upward — re-invalidating hundreds of them here is what
            # made paging cost grow with history length.
            self._relayout_rows(changed=incoming, adopt_width=True)
            bar.setValue(bar.maximum() if following else value + bar.maximum() - maximum)
            self.follow_bottom = following
        finally:
            if rows_was_enabled:
                self.rows.setEnabled(True)
            if content_updates:
                self.content.setUpdatesEnabled(True)
            self._restore_depth -= 1
            if host_window is not None:
                host_window.resume_app_filter()
            tooltip_mod.resume_tooltip_filter()
            if scaling is not None:
                scaling.release(self.content)
            self.setUpdatesEnabled(True)
        self._sync_visible_appearance()
        self._update_edge_fade()

        if any(message.role == 'user' for message in incoming):
            # The navigator indexes user prompts only. A page of replies leaves
            # that list identical, so rebuilding it just walks the transcript.
            self.navigationChanged.emit()
        self._check_earlier_history()

    def toPlainText(self):
        return "\n".join(
            (("你" if message.role == "user" else "CodePulse") if message._heading is None else message._heading.text())
            + "\n"
            + (message.activity.toPlainText() + "\n" if message.activity else "")
            + message.body.toPlainText()
            for message in self.messages
        )

    def scroll_to_message(self, message) -> None:
        """Jump to one row without falling back to the live bottom.

        The right-edge navigator is a reading aid: picking an old prompt must
        leave ``follow_bottom`` off, otherwise the next streamed token would
        yank the reader away from the turn they just chose.
        """
        if message not in self.messages:
            return
        self._wheel_scroll.stop()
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
            # 拖动分隔条期间宽度是过渡态：只排视口里看得见的行，离屏行留给
            # `end_live_resize` 那一次全量收口。
            transient = self._live_resize and self.viewport().width() > 1
            self._relayout_rows(changed=(), transient=transient)
            if following:
                self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())
            else:
                self._restore_reading_anchor(anchor)
            if transient:
                available = max(150, self.viewport().width())
                if any(getattr(m, '_live_frozen', False) or m._available_width != available
                       for m in self._visible_messages()):
                    self._relayout_rows(changed=(), transient=True)
                    if following:
                        self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())
                    else:
                        self._restore_reading_anchor(anchor)
            self.follow_bottom = following
        finally:
            self._restore_depth -= 1
        self._sync_visible_appearance()
        self._update_edge_fade()

    def begin_live_resize(self) -> None:
        """分隔条拖动开始：宽度逐帧真变，但只排视口里看得见的行。

        一次真实的宽度变化要给整份已加载历史换行（40 条富文本消息实测 20~30ms），
        拖动中每帧都做，面板就会落后指针一整帧以上——用户要的是"拖的时候界面
        就在动"，所以过渡宽度只保证**看得见的部分**是对的：视口外的行留着旧
        高度，等 `end_live_resize` 一次算准。
        """
        self._live_resize = True

    def end_live_resize(self) -> None:
        """分隔条拖动结束：全量重排一次，把过渡态留下的旧几何收干净。"""
        if not self._live_resize:
            return
        self._live_resize = False
        for message in self.messages:
            doc = message.body.document()
            if getattr(doc, '_codepulse_live_resize', False):
                doc._codepulse_live_resize = False
                message.body._last_reflow_width = None
        self._unfreeze_all_live_rows()
        if self._local_backdrop:
            self.viewport().invalidate_ground()
        if not self._live_stale:
            return
        self._live_stale = False
        if self.viewport().width() <= 1:
            # 面板被收起、面页还没露出来：没有可用宽度可排，等下一次真正拿到
            # 宽度的 resizeEvent 自己全量收口。
            self._laid_out_width = None
            return
        following = self.follow_bottom
        anchor = None if following else self._reading_anchor()
        self._scroll_timer.stop()
        self._restore_depth += 1
        try:
            self._relayout_rows(force=True)
            if following:
                self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())
            else:
                self._restore_reading_anchor(anchor)
            self.follow_bottom = following
        finally:
            self._restore_depth -= 1
        self._update_edge_fade()

