"""Process activity timeline, tool records, and result cards for chat rows."""
from __future__ import annotations

import json
import math
import time
import weakref
from shiboken6 import isValid
from contextlib import nullcontext
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import (
    QCursor, QFont, QFontMetrics, QFontMetricsF,
    QPainter, QPen, QTextBlockFormat, QTextCharFormat,
    QTextCursor, QTextLayout, QTextOption,
)
from PySide6.QtWidgets import (
    QApplication, QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton,
    QSizePolicy, QTextBrowser, QToolTip, QVBoxLayout, QWidget,
)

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
from codepulse.desktop.theme.desktop_scaling import ABSOLUTE_TEXT
from codepulse.desktop.chat.desktop_stream import ReasoningMarkdown, regular_process_text
from codepulse.desktop.theme.desktop_scrollbars import ReasoningScrollBar
from codepulse.desktop.chat.desktop_stream_widgets import PhaseBar, span_text
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme import desktop_ui as ui
from codepulse.desktop.theme.desktop_typography import BODY_SIZE
from codepulse.glass.editors import (
    ChatLineEdit as ChatLineEdit,
    ChatPlainTextEdit,
    TextContextPopup as TextContextPopup,
    editors_with_selection as editors_with_selection,
    open_text_context_popup as open_text_context_popup,
)
from codepulse.desktop.chat.desktop_chat_code import (
    CODE_COLORS as CODE_COLORS,
    CODE_KEYWORDS as CODE_KEYWORDS,
    CODE_TOKEN_RE as CODE_TOKEN_RE,
    chat_font,
)
from codepulse.desktop.chat.desktop_chat_navigator import (
    NAV_CARD_WIDTH as NAV_CARD_WIDTH,
    NAV_RAIL_EDGE_GAP as NAV_RAIL_EDGE_GAP,
    NAV_SUMMARY_MAX_LINES as NAV_SUMMARY_MAX_LINES,
    MessageNavigator as MessageNavigator,
    _navigation_text as _navigation_text,
)


from codepulse.desktop.chat.desktop_chat import ChatTextBrowser, duration, open_workspace_link, short_duration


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
        from codepulse.desktop.chat.desktop_transcript import ChatTranscript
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
        self._typography_key = None
        self._last_tooltip = ""
        # Set font metrics and compact row height together after global scaling.
        self.setProperty(ABSOLUTE_TEXT, True)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.refresh_typography()

    def refresh_typography(self):
        # Timeline sentences use proportional UI text; monospace belongs in
        # the expanded command/code output, not in compact activity labels.
        owner = self.parentWidget()
        from codepulse.desktop.chat.desktop_chat import ChatMessage
        while owner is not None and not isinstance(owner, ChatMessage):
            owner = owner.parentWidget()
        family = owner.font_family if owner is not None else typography.FONT_FAMILY
        size = owner.font_size if owner is not None else typography.ui_px(BODY_SIZE)
        typo_key = (family, size)
        if typo_key == getattr(self, "_typography_key", None):
            return
        self._typography_key = typo_key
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
        target_h = max(20, self.fontMetrics().height() + 2, line_height + 2)
        if self.height() != target_h:
            self.setFixedHeight(target_h)
        parent = self.parentWidget()
        if isinstance(parent, ToolRecord):
            parent._sync_glyph_alignment()
        if self.verb or self.arguments or self.file_path or self.hover_path:
            self._fit_inline_suffix()
            self._sync_tooltip()
            self.updateGeometry()
            self.update()

    def set_row_state(self, verb, arguments="", opened=False, *, file_path="", hover_path=""):
        """Update row text, file link, and hover metadata in a single layout/tooltip pass."""
        self.hover_path = hover_path or ""
        self.file_path = file_path
        self.verb, self.arguments = verb, arguments or ""
        self.opened = bool(opened)
        full_text = verb + ("  " + self.arguments if self.arguments else "")
        if self.text() != full_text:
            self.setText(full_text)
        self._fit_inline_suffix()
        self._sync_tooltip()
        if self.underMouse():
            self._sync_content_hover(self.mapFromGlobal(QCursor.pos()))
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
        if not self.verb and not self.arguments and not self.file_path and not self.hover_path:
            if getattr(self, "_last_tooltip", ""):
                self._last_tooltip = ""
                self.setToolTip("")
            return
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
        if text != getattr(self, "_last_tooltip", None):
            self._last_tooltip = text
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
        transcript = getattr(win, "transcript", None) if win is not None else None
        if transcript is not None and hasattr(transcript, "is_scrolling") and transcript.is_scrolling():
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
        if self.kind.isVisible():
            self.kind.hide()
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
        if self.kind.isVisible():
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
        self.toggle.set_row_state(title, summary, self.toggle.isChecked(),
                                  file_path=file_path, hover_path=hover_path)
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
        visible = not self._quiet_activity and (not self._aggregated or self.revealed)
        if visible != (not self.isHidden()) or (
            not visible and not self.testAttribute(Qt.WidgetAttribute.WA_WState_ExplicitShowHide)
        ):
            self.setVisible(visible)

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

    def ensure_history_details(self, *, batch_limit=None):
        if self._deferred_stream is not None:
            self._deferred_stream.materialize_history(batch_limit=batch_limit)
            if self._deferred_stream is None:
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

    def _wrap_run(self, browser, width=None):
        """Wrap one sealed process run at the panel width only when its wrap state changed."""
        target = max(100, (self.width() if width is None else width) - 4)
        if browser.lineWrapMode() != QTextBrowser.LineWrapMode.FixedPixelWidth:
            browser.setLineWrapMode(QTextBrowser.LineWrapMode.FixedPixelWidth)
        if browser.lineWrapColumnOrWidth() != target:
            browser.setLineWrapColumnOrWidth(target)

    def _wrap_runs(self):
        """封存段落跟随过程区宽度换行（与正文同一套规则，只是宽度取面板的）。"""
        target = max(100, self.width() - 4)
        for run in self._runs:
            self._wrap_run(run["browser"], target)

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

    HISTORY_EXPAND_BATCH = 12

    def set_activities_expanded(self, expanded):
        expanded = bool(expanded)
        def change():
            try:
                if expanded:
                    self.ensure_history_details(batch_limit=self.HISTORY_EXPAND_BATCH)
            except Exception:
                self._sync_activities_expansion(not self.process_content.isHidden())
                raise
            self._sync_activities_expansion(expanded)
        self._change_disclosure(self.activities_toggle, change)

    def _change_disclosure(self, control, change):
        transcript = self.parentWidget()
        from codepulse.desktop.chat.desktop_transcript import ChatTranscript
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
            self._wrap_run(browser)
            self._fit_run(run)
        else:
            browser.hide()
            if run["button"] is not None:
                run["button"].show()
        self.changed.emit()

    def has_sealed_text(self):
        """Return whether this panel holds sealed prose without materializing deferred history."""
        if self._runs:
            return any(run.get("text") for run in self._runs)
        deferred = self._deferred_stream
        if deferred is not None:
            if deferred._pending_events and not deferred.replaying_history:
                deferred._drain_pending(track_deliveries=False)
            return any(
                block.kind == 'text' and block.buf
                and deferred.adapter.notices.get(block.id, block.name) not in {'meta', 'error', 'command'}
                for block in deferred.state.blocks
            )
        return False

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
            # Keep process_content as initial parent so tools.addWidget() does not
            # reparent the widget and clear Qt's WA_WState_ExplicitShowHide flag.
            record = ToolRecord(event, self.process_content)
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
        if owner is not None and not owner.stream.adapter.stopped:
            owner.stream.finish('error' if error else 'cancel' if stopped else 'end',
                                {'code': 'request_error', 'message': str(error)} if error else None)
        self.running = False
        self._waiting_for_response = self._streaming_response = False
        if not was_finished and elapsed_seconds is not None:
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


