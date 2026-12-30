"""Timeline row widgets, tool record cards, and reasoning disclosure items for :mod:`desktop_activity`."""
from __future__ import annotations

import math
import time
import weakref
from shiboken6 import isValid

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QCursor, QFont, QFontMetrics, QFontMetricsF,
    QPainter, QPainterPath, QPen, QTextLayout, QTextOption,
)
from PySide6.QtWidgets import (
    QApplication, QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton,
    QSizePolicy, QToolTip, QVBoxLayout, QWidget,
)

# 行数增减估算与终端版共用（终端也要在工具行 / 回合汇总里显示 +A -D）；
# 放在独立模块避免终端为了一个纯函数把 PySide6 拖进来。
from codepulse.failure_visibility import (
    failure_presentation,
)
from codepulse.toolnames import canonical_tool_name
from codepulse.desktop.theme.desktop_scaling import ABSOLUTE_TEXT
from codepulse.desktop.chat.desktop_stream import ReasoningMarkdown
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme import desktop_ui as ui
from codepulse.desktop.theme.desktop_typography import BODY_SIZE
from codepulse.glass.editors import (
    ChatLineEdit as ChatLineEdit,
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


from codepulse.desktop.chat.desktop_chat import open_workspace_link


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
        from codepulse.desktop.chat.desktop_activity import ActivityPanel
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
    if len(_ROW_OPTICAL_CACHE) >= 128:
        _ROW_OPTICAL_CACHE.clear()
    _ROW_OPTICAL_CACHE[key] = result
    return result


def _row_optical_center_y(font: QFont, height: float) -> float:
    """Visual vertical midpoint of text painted by ``draw_text_centred`` inside ``height``."""
    line_height, ascent, glyph_mid, shift = _row_optical_metrics(font)
    box_top = max(0.0, (height - line_height) / 2.0)
    return box_top + ascent - shift + glyph_mid


_STATUS_BADGE_PREFIXES = (
    ('执行失败 · ', '执行失败', 'danger'),
    ('结果不确定 · ', '结果不确定', 'warning'),
    ('未完成 · ', '未完成', 'neutral'),
    ('等待授权 · ', '等待授权', 'accent'),
    ('已停止 · ', '已停止', 'neutral'),
)


def _split_status_badge(verb: str) -> tuple[str, str, str]:
    """Split a known status prefix out of ``verb`` for compact pill rendering."""
    for prefix, label, tone in _STATUS_BADGE_PREFIXES:
        if verb.startswith(prefix):
            return label, tone, verb[len(prefix):]
    return '', '', verb


def paint_activity_row_pill(painter: QPainter, rect: QRectF, radius: float = 6.0) -> None:
    """Activity 行悬停/聚焦底框：纯实色抬起面，不画边框线。

    旧画法拿通用 `hover` 叠 alpha 140：压在 #08090c 页底上实测只剩 RGB(19,20,26)，
    与背景仅差 11 级亮度，肉眼几乎看不见。改用 `composer_hover` 纯实色填充且无描边，
    底框在冷黑曜石底上清晰可辨又保持轻盈。
    """
    theme.paint_surface(painter, rect, radius, fill="composer_hover", border=None)


class RowTitle(ContentHitButton):
    """工具行标题：动作与目标分层排版，异常状态以柔和胶囊提示。

    整行自绘；`setText()` 仍然写完整文案，供读屏、工具提示与测试使用。
    箭头画在文字尾部而不是行尾：行宽可能上千像素，箭头飘到最右边就和这一行
    脱开了。
    """

    TEXT_LEFT = 6
    CHEVRON_ROOM = 18
    BADGE_PAD_X = 6
    BADGE_GAP = 6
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
        self._mono_arguments = False
        self._typography_key = None
        self._last_tooltip = ""
        # Set font metrics and compact row height together after global scaling.
        self.setProperty(ABSOLUTE_TEXT, True)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.refresh_typography()

    def set_mono_arguments(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if enabled == self._mono_arguments:
            return
        self._mono_arguments = enabled
        self.argument_font = self._mono_argument_font if enabled else self._regular_argument_font
        self._layout_cache = None
        self._fit_inline_suffix()
        self._sync_tooltip()
        self.updateGeometry()
        self.update()

    def refresh_typography(self):
        # Match timeline text size to the conversation body so outer batches,
        # inner rows, and prose read at one consistent visual scale.
        owner = self.parentWidget()
        from codepulse.desktop.chat.desktop_chat import ChatMessage
        while owner is not None and not isinstance(owner, ChatMessage):
            owner = owner.parentWidget()
        family = owner.font_family if owner is not None else None
        base_size = owner.font_size if owner is not None else typography.ui_px(BODY_SIZE)
        size = max(12, base_size)
        typo_key = (family, size)
        if typo_key == getattr(self, "_typography_key", None):
            return
        self._typography_key = typo_key
        self._layout_cache = None
        self.verb_font = chat_font(size, family=family)
        self.verb_font.setWeight(QFont.Weight.Normal)
        self.verb_font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 100.)
        self._regular_argument_font = chat_font(size, family=family)
        self._regular_argument_font.setWeight(QFont.Weight.Normal)
        self._regular_argument_font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 100.)
        self._mono_argument_font = chat_font(max(12, round(size * 0.93)), mono=True)
        self._mono_argument_font.setWeight(QFont.Weight.Normal)
        self._mono_argument_font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 100.)
        self.argument_font = self._mono_argument_font if self._mono_arguments else self._regular_argument_font
        self.badge_font = chat_font(max(11, size - 1), family=family)
        self.badge_font.setWeight(QFont.Weight.Medium)
        self.badge_font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 100.)
        self.setFont(self.verb_font)
        # Archived and cached transcripts acquire window button rules when
        # polished. Keep their native metrics aligned with the painted text.
        theme.style_widget(self,
            "QPushButton { text-align:left; padding:0; border:none; background:transparent;"
            f" font-family:{typography.font_css(family)}; font-size:{size}px; font-weight:400; }}")
        line_height = math.ceil(_row_optical_metrics(self.verb_font)[0])
        target_h = max(24, self.fontMetrics().height() + 4, line_height + 4)
        if self.height() != target_h:
            self.setFixedHeight(target_h)
        parent = self.parentWidget()
        sync_glyph = getattr(parent, "_sync_glyph_alignment", None)
        if callable(sync_glyph):
            sync_glyph()
        if self.verb or self.arguments or self.file_path or self.hover_path:
            self._fit_inline_suffix()
            self._sync_tooltip()
            self.updateGeometry()
            self.update()

    def set_row_state(self, verb, arguments="", opened=False, *, file_path="", hover_path=""):
        """Update row text, file link, and hover metadata in a single layout/tooltip pass."""
        arguments = arguments or ""
        hover_path = hover_path or ""
        opened = bool(opened)
        if (
            self.verb == verb
            and self.arguments == arguments
            and self.opened == opened
            and self.file_path == file_path
            and self.hover_path == hover_path
        ):
            return
        self.hover_path = hover_path
        self.file_path = file_path
        self.verb, self.arguments = verb, arguments
        self.opened = opened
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

    def _text_left(self) -> int:
        return self.TEXT_LEFT

    def _chevron_gap(self, shown: str, shown_rest: str) -> int:
        last_char = (shown or shown_rest)[-1:] if (shown or shown_rest) else ''
        return 6 if (not self._suffix_room() and last_char in '）」』】') else 10

    def _fit_inline_suffix(self):
        width = 16777215
        if self._inline_suffix:
            badge_label, _, rest_verb = _split_status_badge(self.verb)
            badge_room = (
                QFontMetrics(self.badge_font).horizontalAdvance(badge_label)
                + self.BADGE_PAD_X * 2 + self.BADGE_GAP
                if badge_label else 0
            )
            width = (
                self.TEXT_LEFT
                + badge_room
                + QFontMetrics(self.verb_font).horizontalAdvance(rest_verb)
                + self.CHEVRON_ROOM + self._suffix_room()
            )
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
               self.verb_font.key(), self.argument_font.key(), self.badge_font.key())
        cached = getattr(self, '_layout_cache', None)
        if cached is not None and cached[0] == key:
            return cached[1]
        badge_label, badge_tone, rest_verb = _split_status_badge(self.verb)
        text_left = self.TEXT_LEFT
        avail = max(0, self.width() - text_left - self.CHEVRON_ROOM - suffix_room)
        badge_w = 0
        verb_x = text_left
        if badge_label:
            badge_w = QFontMetrics(self.badge_font).horizontalAdvance(badge_label) + self.BADGE_PAD_X * 2
            if badge_w + self.BADGE_GAP < avail:
                verb_x = text_left + badge_w + self.BADGE_GAP
            else:
                badge_label, badge_tone, rest_verb, badge_w = '', '', self.verb, 0
        verb_room = max(0, self.width() - verb_x - self.CHEVRON_ROOM - suffix_room)
        shown_verb = QFontMetrics(self.verb_font).elidedText(
            rest_verb, Qt.TextElideMode.ElideRight, verb_room)
        verb_width = verb_x + QFontMetrics(self.verb_font).horizontalAdvance(shown_verb)
        left, tail, shown = verb_width + gap, verb_width, ''
        room = max(0, self.width() - left - self.CHEVRON_ROOM - suffix_room)
        if self.arguments and room > 12:
            metrics = QFontMetrics(self.argument_font)
            shown = metrics.elidedText(self.arguments, Qt.TextElideMode.ElideRight, room)
            tail = left + metrics.horizontalAdvance(shown)
        full_shown_verb = (f'{badge_label} · {shown_verb}' if badge_label and shown_verb else
                           badge_label or shown_verb)
        result = (full_shown_verb, verb_width, left, room, shown, tail,
                  badge_label, badge_tone, badge_w, verb_x, shown_verb)
        self._layout_cache = (key, result)
        return result

    def _shown_verb(self):
        return self._cached_layout()[0]

    def _text_layout(self):
        return self._cached_layout()[1:6]

    def interactive_rect(self):
        (_, _, _, _, shown, tail, _, _, _, _, shown_rest) = self._cached_layout()
        chevron_room = self._chevron_gap(shown, shown_rest) + 8
        return QRect(0, 0, min(self.width(), tail + self._suffix_room() + chevron_room), self.height())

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
        if self.hover_path and not self.opened:
            text = self.hover_path
        elif verb_clipped and not self.opened:
            width = max(1, min(typography.ui_px(TIP_MAX_WIDTH) - 24, self.width()))
            text = wrap_tip_text(self.verb, ui.ui_font(TOOLTIP_FONT_SIZE), width, max_lines=2)
        elif self.file_path:
            text = self.file_path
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
            (_, verb_width, left, room, shown, tail,
             badge_label, badge_tone, badge_w, verb_x, shown_rest) = self._cached_layout()
            hover = self._content_hover or self.paints_keyboard_focus()
            center_y = _row_optical_center_y(self.verb_font, self.height())
            if hover:
                pill = self.interactive_rect().adjusted(0, 2, 0, -2).intersected(self.rect())
                if pill.width() > 4 and pill.height() > 4:
                    paint_activity_row_pill(painter, QRectF(pill))

            if badge_label and badge_w > 0:
                bg_token, fg_token = {
                    'danger': ('danger_soft', 'danger'),
                    'warning': ('warning_soft', 'warning'),
                    'accent': ('accent_soft', 'link'),
                    'neutral': ('wash', 'muted'),
                }.get(badge_tone, ('wash', 'muted'))
                badge_h = max(16, min(self.height() - 4, math.ceil(QFontMetricsF(self.badge_font).height()) + 2))
                badge_rect = QRectF(float(self.TEXT_LEFT), center_y - badge_h / 2.0, float(badge_w), float(badge_h))
                path = QPainterPath()
                path.addRoundedRect(badge_rect, 4.0, 4.0)
                painter.fillPath(path, theme.token_color(bg_token))
                painter.setFont(self.badge_font)
                painter.setPen(theme.token_color(fg_token))
                typography.draw_text_centred(
                    painter,
                    QRectF(float(self.TEXT_LEFT + self.BADGE_PAD_X), badge_rect.top(),
                           float(badge_w - self.BADGE_PAD_X * 2 + 2), badge_rect.height()),
                    badge_label,
                )

            verb_ink = theme.token_color('ink_soft' if hover else 'activity_ink')
            arg_ink = theme.token_color('ink_soft' if hover else 'activity_ink')
            meta_ink = theme.token_color('activity_ink' if hover else 'faint')

            if shown_rest:
                painter.setFont(self.verb_font)
                painter.setPen(verb_ink)
                typography.draw_text_centred(
                    painter,
                    QRect(verb_x, 0, max(0, verb_width - verb_x + 2), self.height()),
                    shown_rest,
                )
            if shown:
                painter.setFont(self.argument_font)
                sep_idx = shown.find(' · ')
                if sep_idx > 0:
                    head_text = shown[:sep_idx]
                    tail_text = shown[sep_idx:]
                    fm = QFontMetrics(self.argument_font)
                    head_w = fm.horizontalAdvance(head_text)
                    painter.setPen(arg_ink)
                    typography.draw_text_centred(
                        painter, QRect(left, 0, min(room, head_w + 2), self.height()), head_text,
                    )
                    rem_x = left + head_w
                    rem_w = max(0, room - head_w)
                    if rem_w > 0:
                        painter.setPen(meta_ink)
                        typography.draw_text_centred(
                            painter, QRect(rem_x, 0, rem_w, self.height()), tail_text,
                        )
                else:
                    painter.setPen(arg_ink)
                    typography.draw_text_centred(painter, QRect(left, 0, room, self.height()), shown)
            if self.property('persistentDisclosure') or self._content_hover or self.paints_keyboard_focus():
                chevron_ink = theme.token_color('ink_soft' if hover else 'faint')
                chevron_gap = self._chevron_gap(shown, shown_rest)
                ui.draw_chevron(painter, QPointF(min(tail + self._suffix_room() + chevron_gap, self.width()-6), center_y), size=3.1,
                                color=chevron_ink,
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
    if all(name == 'web_search' and code in {'search_irrelevant', 'search_empty'} for name, code, _ in items):
        return f'{total} 次检索未命中'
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
            import sys

            app = QApplication.instance()
            if app is None:
                return
            _TOOL_PULSE_TIMER = QTimer(app)
            _TOOL_PULSE_TIMER.setTimerType(Qt.TimerType.CoarseTimer)
            _TOOL_PULSE_TIMER.setInterval(40)
            _TOOL_PULSE_TIMER.timeout.connect(_tick_pulsing_tool_glyphs)
            for mod_name in (
                "codepulse.desktop.chat.desktop_activity",
                "codepulse.desktop.chat.desktop_chat",
            ):
                mod = sys.modules.get(mod_name)
                if mod is not None and "_TOOL_PULSE_TIMER" in mod.__dict__:
                    mod._TOOL_PULSE_TIMER = _TOOL_PULSE_TIMER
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
            self.setPixmap(icon_pixmap(*key, size=15))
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


