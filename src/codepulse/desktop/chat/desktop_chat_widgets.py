"""对话区的富文本浏览器、操作按钮、图片缩略图与气泡卡片组件库。"""
from __future__ import annotations

from bisect import bisect_left
from datetime import datetime
import math
from pathlib import Path
import re
import weakref

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QAbstractTextDocumentLayout,
    QColor,
    QFont,
    QFontMetricsF,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QTextCursor,
    QTextDocument,
    QTextFormat,
    QTextLayout,
    QTextListFormat,
    QTextOption,
)
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTextBrowser,
    QWidget,
)
from shiboken6 import isValid

from codepulse.desktop.chat.desktop_chat_code import MAJOR_DIVIDER_PROP, PRIORITY_TIER_PROP
from codepulse.desktop.chat.desktop_chat_navigator import _timestamp_moment
from codepulse.desktop.chat.desktop_stream_widgets import span_text
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.svg_icon import render_svg, wrap_body
from codepulse.desktop.workspace.desktop_diff import DiffStatsLabel
from codepulse.desktop.workspace.desktop_tables import paint_tables, reflow_tables, table_clipboard
from codepulse.glass.editors import _SelectableEditor, show_text_context_popup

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
    target = url if isinstance(url, QUrl) else QUrl(str(url))
    if (target.scheme() or '').lower() not in {'http', 'https'}:
        return
    from PySide6.QtGui import QDesktopServices
    QDesktopServices.openUrl(target)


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

    def loadResource(self, resource_type, url):
        """Never auto-fetch remote or UNC/SMB resources referenced inside Markdown."""
        return None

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
        from codepulse.desktop.chat.desktop_chat import ChatMessage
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
            # 发丝边先铺在底下、图再裁进边内一格。描边环和图片裁切各有一条抗锯齿
            # 边，压在同一条半径上时两条半透明的边会叠在一起透出页面底色——
            # 150%/200% 下四角就是一圈灰白毛边（直边却是干净的一格）。
            theme.paint_outline(painter, self.rect(), self.RADIUS, "border")
            # width=2 表示「描边内侧那条线」：比 1 物理像素再往里收一格。
            target = theme.inside_stroke_rect(painter, self.rect(), 2.0)
            inset = (self.width() - target.width()) / 2.0
            radius = max(0.0, self.RADIUS - inset)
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
            path.addRoundedRect(target, radius, radius)
            painter.save()
            painter.setClipPath(path)
            painter.drawPixmap(target, self._pixmap, src)
            if self.underMouse():
                painter.fillRect(target, QColor(255, 255, 255, 18) if theme.is_dark() else QColor(0, 0, 0, 14))
            painter.restore()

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

