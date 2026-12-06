"""Native chat rows with inline elapsed time and observable tool activity."""
from __future__ import annotations

import math
import re
import time
import weakref
from bisect import bisect_left
from shiboken6 import isValid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QAbstractTextDocumentLayout, QColor, QFont, QFontMetricsF,
    QPainter, QPixmap, QPainterPath, QPen, QTextBlockFormat, QTextCharFormat,
    QTextCursor, QTextDocument, QTextFormat, QTextLayout, QTextListFormat, QTextOption,
)
from PySide6.QtWidgets import (
    QApplication, QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton,
    QSizePolicy, QTextBrowser, QVBoxLayout, QWidget,
)

from codepulse.agent_events import ToolPhase
# 行数增减估算与终端版共用（终端也要在工具行 / 回合汇总里显示 +A -D）；
# 放在独立模块避免终端为了一个纯函数把 PySide6 拖进来。
from codepulse.desktop.workspace.desktop_diff import DiffStatsLabel
from codepulse.desktop.workspace.desktop_tables import paint_tables, reflow_tables, table_clipboard
from codepulse.desktop.theme.desktop_scrollbars import (
    ReasoningScrollBar as ReasoningScrollBar,
    RevealScrollBar as RevealScrollBar,
    reveal_scrollbar_style as reveal_scrollbar_style,
)
from codepulse.desktop.chat.desktop_stream import (
    ReasoningMarkdown as ReasoningMarkdown,
    StreamRenderer,
    regular_process_text,
)
from codepulse.desktop.chat.desktop_stream_widgets import (
    PhaseBar as PhaseBar,
    TurnFailureCard,
    span_text,
)
from codepulse.stream_markdown import plain_response_labels
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme import desktop_ui as ui
from codepulse.desktop.theme.desktop_typography import BODY_SIZE, UI_SIZE
from codepulse.desktop.theme.svg_icon import render_svg, wrap_body
from codepulse.glass.editors import (
    ChatLineEdit as ChatLineEdit,
    ChatPlainTextEdit as ChatPlainTextEdit,
    TextContextPopup as TextContextPopup,
    _SelectableEditor,
    editors_with_selection as editors_with_selection,
    open_text_context_popup as open_text_context_popup,
    show_text_context_popup,
)
from codepulse.desktop.chat.desktop_chat_code import (
    CODE_COLORS as CODE_COLORS,
    CODE_KEYWORDS as CODE_KEYWORDS,
    CODE_TOKEN_RE as CODE_TOKEN_RE,
    CodeCardMixin, MAJOR_DIVIDER_PROP, PRIORITY_TIER_PROP, chat_font,
)
from codepulse.desktop.chat.desktop_chat_navigator import (
    NAV_CARD_WIDTH as NAV_CARD_WIDTH,
    NAV_RAIL_EDGE_GAP as NAV_RAIL_EDGE_GAP,
    NAV_SUMMARY_MAX_LINES as NAV_SUMMARY_MAX_LINES,
    MessageNavigator as MessageNavigator,
    _navigation_text as _navigation_text,
    _timestamp_moment,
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


_CACHED_BROWSER_REFS: list[weakref.ref] = []
_MAX_CACHED_BROWSERS = 24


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

    def _can_use_paint_cache(self, doc) -> bool:
        if getattr(self, "_disable_paint_cache", False):
            return False
        if self.textCursor().hasSelection() or getattr(self, "_hover_link", None) is not None:
            return False
        if self.verticalScrollBar().maximum() > 0 or self.horizontalScrollBar().maximum() > 0:
            return False
        if doc.isEmpty():
            return False
        vp = self.viewport()
        w, h = vp.width(), vp.height()
        if w <= 0 or h <= 0 or w > 1600 or h > 2400:
            return False
        owner = self.parentWidget()
        while owner is not None and not isinstance(owner, ChatMessage):
            owner = owner.parentWidget()
        if owner is not None and getattr(owner, "_generating", False):
            return False
        return True

    def _paint_layers_onto(self, painter: QPainter, rect: QRect, *, draw_document: bool = False) -> None:
        doc = self.document()
        table_cache = getattr(doc, '_codepulse_table_paint_geometry', None)
        may_have_tables = (table_cache is None or table_cache.frames is None
                           or bool(table_cache.frames))
        if may_have_tables or self._code_cards or self._inline_codes:
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if may_have_tables:
                paint_tables(self, painter, rect)
            if self._inline_codes:
                self._paint_inline_code_pills(painter, rect)
            if self._code_cards:
                clip = QRectF(rect)
                first = bisect_left(self._code_cards, clip.top(), key=lambda r: r.bottom())
                fill = theme.token_color("code_bg")
                for index in range(first, len(self._code_cards)):
                    card_rect = self._code_cards[index]
                    if card_rect.top() > clip.bottom():
                        break
                    if card_rect.intersects(clip):
                        theme.paint_surface(painter, card_rect, 8, fill=fill, border="code_border")
            painter.restore()
        if draw_document:
            ctx = QAbstractTextDocumentLayout.PaintContext()
            ctx.palette = self.palette()
            ctx.clip = QRectF(rect)
            painter.save()
            painter.setClipRect(rect)
            doc.documentLayout().draw(painter, ctx)
            painter.restore()
            self._paint_block_accents(rect, painter=painter)

    def _cached_browser_pixmap(self) -> QPixmap | None:
        doc = self.document()
        if not self._can_use_paint_cache(doc):
            self._paint_cache = None
            return None
        vp = self.viewport()
        w, h = vp.width(), vp.height()
        ratio = vp.devicePixelRatioF() or 1.0
        table_cache = getattr(doc, '_codepulse_table_paint_geometry', None)
        table_sig = (len(table_cache.frames), id(table_cache)) if table_cache is not None and table_cache.frames is not None else 0
        font = self.font()
        font_sig = (font.family(), font.pixelSize(), font.pointSizeF(), font.weight())
        key = (
            w, h, ratio, doc.revision(), theme.current(), font_sig,
            self.palette().color(self.palette().ColorRole.Text).rgba(),
            len(self._code_cards), len(self._inline_codes), table_sig,
        )
        cached = getattr(self, "_paint_cache", None)
        if cached is not None and cached[0] == key:
            return cached[1]
        target_w = max(1, math.ceil(w * ratio))
        target_h = max(1, math.ceil(h * ratio))
        image = QPixmap(target_w, target_h)
        image.setDevicePixelRatio(ratio)
        image.fill(Qt.GlobalColor.transparent)
        full_rect = QRect(0, 0, w, h)
        with QPainter(image) as painter:
            self._paint_layers_onto(painter, full_rect, draw_document=True)
        self._paint_cache = (key, image)
        if not getattr(self, "_in_paint_cache_lru", False):
            self._in_paint_cache_lru = True
            _CACHED_BROWSER_REFS.append(weakref.ref(self))
            if len(_CACHED_BROWSER_REFS) > _MAX_CACHED_BROWSERS:
                live = []
                for ref in _CACHED_BROWSER_REFS:
                    obj = ref()
                    if obj is not None and isValid(obj) and getattr(obj, "_paint_cache", None) is not None:
                        live.append(ref)
                while len(live) > _MAX_CACHED_BROWSERS:
                    oldest = live.pop(0)()
                    if oldest is not None and isValid(oldest):
                        oldest._paint_cache = None
                        oldest._in_paint_cache_lru = False
                _CACHED_BROWSER_REFS[:] = live
        return image

    def paintEvent(self, event):
        doc = self.document()
        cached = self._cached_browser_pixmap()
        if cached is not None:
            dirty = event.rect()
            if not dirty.isEmpty():
                ratio = cached.devicePixelRatioF() or 1.0
                src = QRectF(dirty.x() * ratio, dirty.y() * ratio,
                             dirty.width() * ratio, dirty.height() * ratio)
                with QPainter(self.viewport()) as painter:
                    painter.drawPixmap(QRectF(dirty), cached, src)
            return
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

    def _paint_block_accents(self, dirty_rect, *, painter=None):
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
        owns_painter = painter is None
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
                        elif owns_painter:
                            pass
                        else:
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
            if owns_painter and painter is not None:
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


from codepulse.desktop.chat.desktop_activity import (
    MAX_SOURCE_ROWS as MAX_SOURCE_ROWS,
    ActivityDisclosure as ActivityDisclosure,
    ActivityPanel as ActivityPanel,
    ActivityThought as ActivityThought,
    ContentHitButton as ContentHitButton,
    ProcessHeader as ProcessHeader,
    ProcessSummary as ProcessSummary,
    ResultLink as ResultLink,
    RowTitle as RowTitle,
    SourceMark as SourceMark,
    ToolGlyph as ToolGlyph,
    ToolRecord as ToolRecord,
    ToolResultCard as ToolResultCard,
    _INTERRUPTED_CODES as _INTERRUPTED_CODES,
    _PENDING_STATUSES as _PENDING_STATUSES,
    _PULSING_TOOL_GLYPHS as _PULSING_TOOL_GLYPHS,
    _ROW_OPTICAL_CACHE as _ROW_OPTICAL_CACHE,
    _TOOL_PULSE_TIMER as _TOOL_PULSE_TIMER,
    _failure_entry as _failure_entry,
    _row_optical_center_y as _row_optical_center_y,
    _row_optical_metrics as _row_optical_metrics,
    _sync_tool_pulse_timer as _sync_tool_pulse_timer,
    _tick_pulsing_tool_glyphs as _tick_pulsing_tool_glyphs,
    aggregated_phrase as aggregated_phrase,
    aggregates_failure as aggregates_failure,
    card_label as card_label,
    pending_phrase as pending_phrase,
    search_card as search_card,
    source_mark as source_mark,
    tool_display as tool_display,
    weather_card as weather_card,
)


_EDIT_PENCIL_SVG = (
    '<path d="M4.2 19.8 5.2 15.1 16.3 4.0 20.0 7.7 8.9 18.8 Z"/>'
    '<path d="M13.8 6.5 16.3 4.0 20.0 7.7 17.5 10.2 Z" fill="currentColor" stroke="none"/>'
)


_ACTION_ICON_CACHE: dict[tuple, QPixmap] = {}


def _render_action_icon_pixmap(action: str, ink: str, copied: bool, checked: bool,
                               enabled: bool, ratio: float, width: int, height: int) -> QPixmap:
    ink_hex = theme.token(ink if enabled else "faint")
    key = (action, ink_hex, copied, checked, enabled, ratio, width, height)
    cached = _ACTION_ICON_CACHE.get(key)
    if cached is not None:
        return cached
    target_w = max(1, math.ceil(width * ratio))
    target_h = max(1, math.ceil(height * ratio))
    pixmap = QPixmap(target_w, target_h)
    pixmap.setDevicePixelRatio(ratio)
    pixmap.fill(Qt.GlobalColor.transparent)
    with QPainter(pixmap) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not copied and action == "edit":
            svg_pix = render_svg(
                wrap_body(_EDIT_PENCIL_SVG, ink_hex, stroke=1.6),
                dpr=ratio, width=15, height=15,
            )
            sw, sh = svg_pix.width() / ratio, svg_pix.height() / ratio
            origin = QPointF(
                round(((width - sw) / 2.0) * ratio) / ratio,
                round(((height - sh) / 2.0) * ratio) / ratio,
            )
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
            painter.drawPixmap(origin, svg_pix)
        else:
            painter.translate(width / 2.0, height / 2.0)
            scale = .6 if action == "pin" else .65
            painter.scale(scale, scale)
            painter.translate(-14, -14)
            pen = QPen(QColor(ink_hex), 1.65)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            if copied:
                painter.drawLine(QPointF(7, 14), QPointF(12, 19))
                painter.drawLine(QPointF(12, 19), QPointF(22, 9))
            elif action == "copy":
                painter.drawRoundedRect(QRectF(10.0, 6.0, 11.5, 11.5), 2.2, 2.2)
                back = QPainterPath()
                back.moveTo(6.5, 10.0)
                back.lineTo(6.5, 18.5)
                back.quadTo(6.5, 21.0, 9.0, 21.0)
                back.lineTo(17.5, 21.0)
                painter.drawPath(back)
            elif action == "pin":
                if checked:
                    painter.setBrush(theme.color(typography.INK))
                path = QPainterPath()
                path.moveTo(10, 5); path.lineTo(19, 5); path.lineTo(17, 8)
                path.lineTo(17, 13); path.lineTo(20, 16); path.lineTo(9, 16)
                path.lineTo(12, 13); path.lineTo(12, 8); path.closeSubpath()
                painter.drawPath(path)
                painter.drawLine(QPointF(14, 16), QPointF(14, 23))
            elif action == "edit":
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
    if len(_ACTION_ICON_CACHE) >= 128:
        _ACTION_ICON_CACHE.clear()
    _ACTION_ICON_CACHE[key] = pixmap
    return pixmap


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
            if self.underMouse() and self.isEnabled():
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover"))
                painter.drawRoundedRect(theme.inside_stroke_rect(painter, self.rect(), 2.0), 5, 5)
            ratio = painter.device().devicePixelRatioF() or 1.0
            pixmap = _render_action_icon_pixmap(
                self.action, self.ink, self.copied,
                self.isChecked() if self.action == "pin" else False,
                self.isEnabled(), ratio, self.width(), self.height(),
            )
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
            painter.drawPixmap(0, 0, pixmap)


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
                 with_recall=True, browser_factory=None, defer_body=False):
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
        self._body = None
        self._dehydrated = bool(defer_body)
        self._dehydrated_height = 0
        self._dehydrated_plain = ""
        self._dehydrated_md_text = ""
        self._dehydrated_body_visible = False
        self._has_styled_plain = False
        self._code_buttons = []
        self._hovered_code = -1
        # 「输入中」浮标只在流式生成未闭合代码块时显示，历史行与用户行按需再建。
        self._pending_code = None
        # Rich-text edits emit synchronous size/resized and activity signals.
        # One render batch collects their width, footer, height and overlay
        # requests, then commits against the final content and reading width.
        self._defer_depth = 0
        self._width_dirty = False
        self._footer_dirty = False
        self._body_fit_dirty = False
        self._overlays_dirty = False
        self.user_bubble = UserBubble() if role == "user" else None
        if defer_body:
            if self.user_bubble is not None:
                bubble_layout = QVBoxLayout(self.user_bubble)
                bubble_layout.setContentsMargins(*USER_BUBBLE_MARGINS)
                self.column_layout.addWidget(self.user_bubble, 0, Qt.AlignmentFlag.AlignRight)
            self.column.hide()
        else:
            browser = browser_factory() if callable(browser_factory) else ChatTextBrowser()
            self._configure_body_browser(browser)
            if self.user_bubble is not None:
                bubble_layout = QVBoxLayout(self.user_bubble)
                bubble_layout.setContentsMargins(*USER_BUBBLE_MARGINS)
                bubble_layout.addWidget(browser)
                # 普通气泡按内容收缩；列宽可能由日期页脚撑开，气泡仍贴右边缘。
                self.column_layout.addWidget(self.user_bubble, 0, Qt.AlignmentFlag.AlignRight)
            else:
                self.column_layout.addWidget(browser)
            browser.hide()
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
        theme.style_widget(
            self.time_label,
            "QLabel { color:@muted; font-size:12px; background:transparent; border:none; }",
        )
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
    def body(self):
        if self._body is None:
            self.ensure_hydrated()
        return self._body

    @body.setter
    def body(self, widget):
        self._body = widget

    @property
    def is_dehydrated(self) -> bool:
        return bool(self._dehydrated and self._body is None)

    def plain_text(self) -> str:
        if self._body is None:
            return self._dehydrated_plain
        return self._body.toPlainText()

    def _has_body_text(self) -> bool:
        if self._body is None:
            return bool(self._dehydrated_md_text or self._dehydrated_plain)
        return not self._body.document().isEmpty()

    def _estimate_dehydrated_height(self, available: int) -> int:
        text = self._dehydrated_plain or self._dehydrated_md_text
        lane_w = max(
            140,
            (int(available * 0.60) - 36) if self.role == "user" else (available - 16),
        )
        chars_per_line = max(16, int(lane_w // max(7.0, self.font_size * 0.58)))
        lines = text.splitlines() if text else [""]
        wrapped_lines = sum(max(1, (len(line) + chars_per_line - 1) // chars_per_line) for line in lines)
        line_h = max(20, int(self.font_size * 1.45))
        height = wrapped_lines * line_h + 24 + 28
        if self.activity is not None:
            height += 32
        if self.file_strip is not None:
            height += max(36, len(self.file_cards) * 38)
        if self.image_strip is not None:
            height += 96
        return max(58, height)

    def _configure_body_browser(self, browser: ChatTextBrowser) -> None:
        self._body = browser
        browser.marker_backdrop = "user_bg" if self.role == "user" else "canvas"
        browser.suppress_context_menu = self.role == "user"
        browser.setFrameShape(QFrame.Shape.NoFrame)
        browser.setOpenExternalLinks(False)
        browser.setOpenLinks(False)
        browser.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        browser.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        browser.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        browser.setLineWrapMode(QTextBrowser.LineWrapMode.FixedPixelWidth)
        browser.setMinimumWidth(0)
        browser.setMaximumHeight(16777215)
        browser.setMinimumHeight(0)
        browser.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        browser.viewport().setAutoFillBackground(False)
        browser.document().setDocumentMargin(0)
        browser.document().setIndentWidth(typography.list_indent_width(self.font_size))
        browser.setFont(self._body_font())
        browser.setProperty("codepulseAbsoluteTypography", True)
        self._sync_body_stylesheet()
        cursor = browser.textCursor()
        block = QTextBlockFormat()
        block.setAlignment(Qt.AlignmentFlag.AlignLeft)
        block.setLineHeight(
            typography.chat_line_height(self.font_size),
            QTextBlockFormat.LineHeightTypes.MinimumHeight.value,
        )
        cursor.setBlockFormat(block)
        browser.setTextCursor(cursor)
        browser.document().documentLayout().documentSizeChanged.connect(self._fit_body)
        browser.document().documentLayout().documentSizeChanged.connect(self._refresh_code_overlays)
        browser.resized.connect(self._refresh_code_overlays)
        browser.viewport().setMouseTracking(True)
        browser.viewport().installEventFilter(self)

    def can_dehydrate(self) -> bool:
        if self._body is None or self._generating:
            return False
        if self._available_width <= 0 or self.height() <= 0:
            return False
        if (self.pending_message is not None or self.turn_head is not None or self.turn_segments
                or self.body_expand_button is not None or self._sealed_md_sources):
            return False
        if self.activity is not None and self.activity.running:
            return False
        if self._body.textCursor().hasSelection():
            return False
        if (self.literal or self.role == "user") and not self._md_text and not self._has_styled_plain:
            return True
        return bool(self._md_text or self._body.document().isEmpty())

    def dehydrate(self, release_browser=None) -> bool:
        if not self.can_dehydrate():
            return False
        browser = self._body
        if browser is None:
            return False
        self._dehydrated_height = max(1, self.height())
        self._dehydrated_plain = browser.toPlainText()
        self._dehydrated_md_text = self._md_text
        self._dehydrated_body_visible = not browser.isHidden()
        self._dehydrated = True
        try:
            browser.document().documentLayout().documentSizeChanged.disconnect(self._fit_body)
        except (RuntimeError, TypeError):
            pass
        try:
            browser.document().documentLayout().documentSizeChanged.disconnect(self._refresh_code_overlays)
        except (RuntimeError, TypeError):
            pass
        try:
            browser.resized.disconnect(self._refresh_code_overlays)
        except (RuntimeError, TypeError):
            pass
        try:
            browser.viewport().removeEventFilter(self)
        except RuntimeError:
            pass
        host_layout = self.user_bubble.layout() if self.user_bubble is not None else self.column_layout
        host_layout.removeWidget(browser)
        for btn in self._code_buttons:
            btn.removeEventFilter(self)
            btn.hide()
            btn.setParent(None)
            btn.deleteLater()
        self._code_buttons.clear()
        self._hovered_code = -1
        if self._pending_code is not None:
            self._pending_code.removeEventFilter(self)
            self._pending_code.hide()
            self._pending_code.setParent(None)
            self._pending_code.deleteLater()
            self._pending_code = None
        self._code_ranges_scan.clear()
        self._code_ranges_cache.clear()
        self._inline_scan = None
        self._inline_code_prefix_scan = None
        self._framed_prefix_cache = None
        self._sealed_fence_cache = None
        self._live_fence_memo = None
        self._live_fence_scan = None
        self._card_cache = None
        self._inline_codes_cache = None
        self._link_cache.clear()
        self._plain_labels = None
        self._markdown_stream = None
        self._md_start = None
        self._md_end = None
        self._overlay_key = None
        self._navigation_text_cache = None
        self._plain_preview_cache = None
        self._body = None
        self.column.hide()
        if callable(release_browser):
            release_browser(browser)
        else:
            browser.hide()
            browser.setParent(None)
            browser.deleteLater()
        return True

    def ensure_hydrated(self, acquire_browser=None):
        if self._body is not None:
            return self._body
        if acquire_browser is None:
            transcript = getattr(self, "artifact_transcript", None)
            acquire_browser = getattr(transcript, "_acquire_browser", None)
        browser = acquire_browser() if callable(acquire_browser) else ChatTextBrowser()
        self._dehydrated = False
        self._configure_body_browser(browser)
        if self.user_bubble is not None:
            self.user_bubble.layout().addWidget(browser)
        else:
            self.column_layout.insertWidget(min(self._tail_slot(), self.column_layout.count()), browser)
        raw_md = self._dehydrated_md_text
        raw_plain = self._dehydrated_plain
        was_visible = self._dehydrated_body_visible
        self._dehydrated_md_text = ""
        self._dehydrated_body_visible = False
        self._has_styled_plain = False
        self._md_text = ""
        self._markdown_stream = None
        self._md_start = None
        self._md_end = None
        self._plain_labels = None
        self.column.show()
        if was_visible and raw_md:
            self._overlay_key = None
            with self._render_batch():
                self._append_markdown(raw_md, done=True)
                browser.show()
                self._body_fit_dirty = True
                self._overlays_dirty = True
                if self._available_width > 0:
                    self._width_dirty = True
        elif was_visible and raw_plain and (self.literal or self.role == "user"):
            with self._render_batch():
                self._append_plain(raw_plain, self.role)
                browser.show()
                self._body_fit_dirty = True
                if self._available_width > 0:
                    self._width_dirty = True
        else:
            browser.hide()
        self._dehydrated_plain = ""
        return browser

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
            insert_at = 0 if self.activity is None else self.column_layout.indexOf(self.activity.header) + 1
            self.column_layout.insertWidget(insert_at, label)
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
            self.user_bubble.setVisible(self._has_body_text() or self.file_strip is not None)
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
        has_text = self._has_body_text()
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
            if self._body is not None:
                self.body.setVisible(has_text)
            else:
                self._dehydrated_body_visible = has_text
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
        if self.is_dehydrated:
            self.font_size = preferences.chat_font_size
            self.font_family = preferences.chat_font_family
            self._appearance_signature = None
            self._synced_appearance_key = None
            self.stream_animation = getattr(preferences, 'stream_animation', True)
            self._show_elapsed = preferences.show_elapsed
            if self.activity is not None:
                self.activity.set_show_elapsed(self._show_elapsed)
            return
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

    def _has_own_copyable_text(self):
        if self._full_body_text is not None:
            text = (plain_response_labels(self._full_body_text)
                    if self.role == 'assistant' else self._full_body_text)
            return bool(text)
        if self.activity is not None and self.activity.has_sealed_text():
            return True
        if self.is_dehydrated:
            return bool(self._dehydrated_plain)
        return not self.body.document().isEmpty() and bool(self.body.toPlainText())

    def _is_copyable(self):
        if self._has_own_copyable_text():
            return True
        if self.turn_head is not None:
            earlier = [self.turn_head, *self.turn_head.turn_segments]
            return any(seg._has_own_copyable_text() for seg in earlier if seg is not self)
        return False

    def _own_copy_text(self):
        if self._full_body_text is not None:
            return (plain_response_labels(self._full_body_text)
                    if self.role == 'assistant' else self._full_body_text)
        parts = [self.activity.sealed_text() if self.activity else "", self.plain_text()]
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
        # Updating a footer must not construct the hidden process just to ask
        # whether its Copy action should be enabled.
        # Live output cannot be copied yet. Avoid serializing the growing
        # document just to keep this action disabled; completion computes the
        # current content again, including deferred history and sealed runs.
        copyable = not generating and self._is_copyable()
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
                flush_links = getattr(self, '_flush_deferred_links', None)
                if callable(flush_links):
                    flush_links()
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
        if self._md_text.strip() or self._dehydrated_md_text.strip() or self.plain_text().strip():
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
        if self.is_dehydrated:
            return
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
        from codepulse.desktop.chat.desktop_transcript import ChatTranscript

        transcript = self.parentWidget()
        while transcript is not None and not isinstance(transcript, ChatTranscript):
            transcript = transcript.parentWidget()
        if transcript is None or transcript._restore_depth:
            yield
            return
        following = transcript.follow_bottom
        bar = transcript.verticalScrollBar()
        vp_bottom = bar.value() + transcript.viewport().height()
        strictly_below = (not following) and self.height() > 0 and self.y() > vp_bottom
        anchor = None if (following or strictly_below) else transcript._reading_anchor()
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
        if self._body is None and self._dehydrated:
            if (not self.stream.replaying_history and not self.stream.defer_history_details
                    and not self.stream.state.blocks):
                if not self.literal and tag == 'assistant' and self.role == 'assistant':
                    if self.activity is not None:
                        self.activity._text_complete = False
                    self._dehydrated_md_text += text
                    self._dehydrated_plain += text
                    self._dehydrated_body_visible = True
                    return
                if (self.literal or self.role == "user") and tag in ("user", "assistant"):
                    self._dehydrated_plain += text
                    self._dehydrated_body_visible = True
                    return
            self.ensure_hydrated()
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
        self._has_styled_plain = False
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
            self._has_styled_plain = True
            style.setFont(chat_font(UI_SIZE, mono=True))
            style.setForeground(theme.color(typography.INK))
        elif tag == "meta":
            self._has_styled_plain = True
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
        if self._body is None and self._dehydrated:
            if not (self._dehydrated_plain or self._dehydrated_md_text).strip():
                return
            self.ensure_hydrated()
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




_TRANSCRIPT_EXPORTS = frozenset({
    "ChatTranscript",
    "TranscriptEdgeFade",
    "TranscriptStage",
    "TranscriptViewport",
    "_StagedTranscriptPage",
    "paint_transcript_ground",
})


def __getattr__(name: str):
    if name in _TRANSCRIPT_EXPORTS:
        from codepulse.desktop.chat import desktop_transcript

        return getattr(desktop_transcript, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
