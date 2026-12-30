"""A question card that pops out of the composer; answering resumes the same task.

布局口径（改这里之前先读）：

- 卡片是**从输入框顶上长出来的一层**，不是对话区与输入框之间的第三条内容带：
  它挂在 `window.stage` 上（与工具授权卡 `ApprovalCard` 同一层），宽度恒等于
  输入卡宽度，左右边缘与输入卡对齐，下沿离输入卡上沿 `CARD_GAP`。
- 因为它不占 `compose_layout` 的空间，对话区不会被它挤动，输入框也不会上下跳；
  每次 `_layout_stage()` 都会调 `relayout()` 重新贴一次输入卡上沿。
- 自由说明在选项行内独立编辑，主输入卡保持原有的高度、样式和草稿。
- 高度按内容量，但绝不超过输入卡上方的可用空间：放不下时卡片内部滚动，
  而不是去压输入框。
"""
from __future__ import annotations

import math

from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, QVariantAnimation, Signal
from PySide6.QtGui import (
    QColor, QFontMetricsF, QGuiApplication, QImage, QKeyEvent, QKeySequence,
    QPainter, QPalette, QPen, QShortcut, QTextCursor,
)
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton,
    QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from codepulse.agent.contracts import Clarification, pending_choice
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import draw_text_centred, ui_px, visual_centre_shift
from codepulse.desktop.theme.desktop_ui import ui_font
from codepulse.font_catalog import UI_FONT_STACK_CSS
from codepulse.glass.chrome import PromptEdit
from codepulse.glass.controls import composer_outline_brush


# 卡片下沿与输入卡上沿的间距（设计像素）。参考工具授权卡：留一点缝，
# 一眼能看出它是"从输入框弹出来的"，又不至于像另一块面板。
CARD_GAP = 8
# 生长动效：高度从 0 长到最终值、同时往上抬 CARD_GAP，看起来像从输入框里抽出来。
REVEAL_MS = 200
# 问题行最多显示这么多字：模型的背景叙述不该把卡片撑成一篇文章，全文留在 tooltip。
QUESTION_TEXT_CHARS = 90
QUESTION_HINT = ''
QUESTION_FREE_TEXT_HINT = '输入后按 Enter 提交'
SKIP_REPLY_TEXT = '跳过，按推荐默认值继续'


def _clarification_items(question) -> tuple:
    """Return all sub-questions in order (works for Clarification and test stubs)."""
    nested = getattr(question, 'questions', None)
    if nested:
        return tuple(nested)
    return (question,)


def format_clarification_prompt_text(question) -> str:
    """Format the assistant's structured clarification question(s) for inline transcript display."""
    if question is None:
        return ''
    items = _clarification_items(question)
    lines = []
    for item in items:
        text = ' '.join(str(getattr(item, 'question', '') or '').split())
        if text:
            lines.append(text)
    if not lines:
        return ''
    if len(lines) == 1:
        return lines[0]
    return '\n'.join(f'{idx}. {line}' for idx, line in enumerate(lines, 1))


def clarification_prompt_from_tool_args(arguments) -> str:
    """Extract readable question text from an ``ask_user`` tool call's arguments."""
    if not isinstance(arguments, dict) or not arguments:
        return ''
    try:
        return format_clarification_prompt_text(Clarification.parse(arguments))
    except (ValueError, TypeError):
        pass
    raw_items = arguments.get('questions')
    if isinstance(raw_items, list) and raw_items:
        lines = []
        for entry in raw_items:
            if isinstance(entry, dict):
                q = ' '.join(str(entry.get('question') or '').split())
                if q:
                    lines.append(q)
        if len(lines) == 1:
            return lines[0]
        if lines:
            return '\n'.join(f'{idx}. {line}' for idx, line in enumerate(lines, 1))
    q = ' '.join(str(arguments.get('question') or '').split())
    return q


def extract_clarification_questions(attachment_context: str) -> str:
    """Recover quoted clarification question(s) from a reply's ``[追问回复]`` metadata."""
    text = str(attachment_context or '')
    if '[追问回复]' not in text:
        return ''
    questions: list[str] = []
    in_block = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line == '[追问回复]':
            in_block = True
            continue
        if not in_block:
            continue
        if not line:
            continue
        if line.startswith('问题：'):
            q = ' '.join(line[len('问题：'):].split())
            if q:
                questions.append(q)
        elif line.startswith('问题 ') and '：' in line:
            head, _, rest = line.partition('：')
            if head[len('问题 '):].strip().isdigit():
                q = ' '.join(rest.split())
                if q:
                    questions.append(q)
    if not questions:
        return ''
    if len(questions) == 1:
        return questions[0]
    return '\n'.join(f'{idx}. {q}' for idx, q in enumerate(questions, 1))


def _format_single_reply(question, *, choice_index: int | None = None,
                         details: str = '') -> tuple[str, list[str]]:
    question_text = ' '.join(str(question.question).split())
    context_lines = [f'问题：{question_text}']
    details = str(details or '').strip()
    visible_parts = []
    if choice_index is not None and 0 <= choice_index < len(question.options):
        option = question.options[choice_index]
        label = option['label']
        value = option['value']
        visible_parts.append(label)
        if value != label:
            context_lines.append(f'选择：{label}（value: {value}）')
        else:
            context_lines.append(f'选择：{label}')
        if details:
            visible_parts.append(f'补充：{details}')
            context_lines.append(f'补充说明：{details}')
    elif details:
        visible_parts.append(details)
        context_lines.append(f'回答：{details}')
    return '；'.join(visible_parts) if len(visible_parts) > 1 else ''.join(visible_parts), context_lines


def format_clarification_reply(question: Clarification, *, choice_index: int | None = None,
                               details: str = '', skipped: bool = False,
                               answers: list[tuple[int | None, str]] | None = None,
                               skipped_indices: frozenset[int] = frozenset()) -> tuple[str, str]:
    """Return ``(visible_reply, model_context)`` for single or batched clarification responses.

    The chat bubble shows only what the user actually chose or typed—without
    echoing the full question or exposing internal option ``value`` tokens.
    Full question/value metadata travels in ``attachment_context`` so the
    model retains unambiguous context across turns and protocols.
    """
    items = _clarification_items(question)
    if skipped:
        context_lines = ['[追问回复]']
        for idx, item in enumerate(items, 1):
            prefix = f'问题 {idx}：' if len(items) > 1 else '问题：'
            context_lines.append(prefix + ' '.join(str(item.question).split()))
        context_lines.append('操作：跳过此问题，按推荐默认值继续。')
        return SKIP_REPLY_TEXT, '\n'.join(context_lines)

    if answers is not None and len(items) > 1:
        visible_lines = []
        context_lines = ['[追问回复]']
        for idx, (item, (sub_choice, sub_details)) in enumerate(zip(items, answers), 1):
            if idx - 1 in skipped_indices:
                visible_lines.append(f'{idx}. {SKIP_REPLY_TEXT}')
                context_lines.append(f'问题 {idx}：' + ' '.join(str(item.question).split()))
                context_lines.append('操作：仅跳过此问题，按推荐默认值继续。')
                continue
            sub_visible, sub_ctx = _format_single_reply(item, choice_index=sub_choice, details=sub_details)
            if sub_visible:
                visible_lines.append(f'{idx}. {sub_visible}')
            for line_idx, line in enumerate(sub_ctx):
                if line_idx == 0 and line.startswith('问题：'):
                    context_lines.append(f'问题 {idx}：' + line[len('问题：'):])
                else:
                    context_lines.append(line)
        return '\n'.join(visible_lines), '\n'.join(context_lines)

    details = str(details or '').strip()
    target = items[0]
    visible_parts = []
    context_lines = ['[追问回复]', f'问题：{" ".join(str(target.question).split())}']
    if choice_index is not None and 0 <= choice_index < len(target.options):
        option = target.options[choice_index]
        label = option['label']
        value = option['value']
        visible_parts.append(label)
        if value != label:
            context_lines.append(f'选择：{label}（value: {value}）')
        else:
            context_lines.append(f'选择：{label}')
        if details:
            visible_parts.append(f'补充：{details}')
            context_lines.append(f'补充说明：{details}')
    elif details:
        visible_parts.append(details)
        context_lines.append(f'回答：{details}')

    return '\n'.join(visible_parts), '\n'.join(context_lines)

QUESTION_STYLE = """
QWidget { font-family:__QUESTION_FONT__; }
QFrame#clarificationCard { background:transparent; border:none; }
QLabel { background:transparent; border:none; color:@ink; font-size:13px; }
QLabel#clarificationPager { color:@muted; font-size:11px; font-weight:500; }
QLabel#clarificationHint { color:@faint; font-size:11px; }
QLabel#clarificationQuestion { color:@ink; font-size:14px; font-weight:500; }
QPlainTextEdit#clarificationOtherInput { color:@ink; background:transparent;
    border:none; padding:0; font-size:13px; font-weight:400; }
QPushButton#clarificationSkip { color:@muted; background:transparent;
    border:1px solid @line; border-radius:7px; padding:0 11px 2px 11px; min-height:26px; font-size:12px; font-weight:500; }
QPushButton#clarificationSkip:hover { color:@ink; background:@hover; border-color:@line_strong; }
QPushButton#clarificationSubmit { background:@ink; color:@canvas;
    border:none; border-radius:7px; padding:0 13px 2px 13px; min-height:26px; font-size:12px; font-weight:500; }
QPushButton#clarificationSubmit:hover { background:@ink_soft; }
QPushButton#clarificationSubmit:disabled { background:@hover; color:@faint; }
QScrollArea#clarificationScroll, QScrollArea#clarificationScroll > QWidget > QWidget {
    background:transparent; border:none; }
QScrollArea#clarificationScroll QScrollBar:vertical { width:6px; background:transparent; margin:6px 2px; padding:0; border:none; }
QScrollArea#clarificationScroll QScrollBar::handle:vertical {
    background:@line_strong; min-height:20px; border-radius:3px; margin:0; border:none; }
QScrollArea#clarificationScroll QScrollBar::handle:vertical:hover { background:@muted; }
QScrollArea#clarificationScroll QScrollBar::add-line:vertical,
QScrollArea#clarificationScroll QScrollBar::sub-line:vertical { height:0; border:none; }
QScrollArea#clarificationScroll QScrollBar::add-page:vertical,
QScrollArea#clarificationScroll QScrollBar::sub-page:vertical { background:transparent; }
""".replace('__QUESTION_FONT__', UI_FONT_STACK_CSS)


def short_question(text, limit=QUESTION_TEXT_CHARS):
    """问题行只留一句话的长度；完整的题干与理由在 tooltip 里。

    模型偶尔会把整段背景（"这一轮我需要确认三件事，逐条回答即可…"）塞进
    `question`，卡片就成了文章。这里先按字数额度截，尽量在标点处断开。
    """
    lines = [' '.join(line.split()) for line in str(text).splitlines() if line.strip()]
    whole = ' '.join(lines)
    if len(whole) <= limit:
        return '\n'.join(lines)
    head = whole[:limit]
    cut = max(head.rfind(mark) for mark in '。；！？;!?')
    if cut >= limit // 2:
        return head[:cut + 1] + '…'
    return head.rstrip('，,、：:；; ') + '…'


def pending_question(conversation):
    history = conversation.history
    if not history or history[-1].role != 'assistant' or history[-1].turn_status != 'needs_input':
        return None
    for message in reversed(history[:-1]):
        if message.role == 'user' and not message.tool_results:
            break
        for call in reversed(message.tool_uses):
            if call.name != 'ask_user':
                continue
            try:
                question = Clarification.parse(call.input)
            except (ValueError, TypeError):
                continue
            if not history[-1].content or question.render() == history[-1].content:
                return question
    # 模型没调 ask_user，直接在正文里写了问题加编号候选（运行时由
    # `agent.pending_question` 认出来并停在等待态）。同一件事，卡片照样得给，
    # 否则这一轮只有「等待你补充信息」而没有任何可点的地方。
    return pending_choice(history[-1].content)


def chain_position(conversation):
    """这是本任务里的第几个问题，以及上限（抬头显示成 `1/2`）。

    追问次数由 `tool/ask_user.py` 的 `MAX_QUESTION_CHAIN` 卡着，界面不能永远写
    `1/1`——用户看到"还会再问一个"和看到"最后一个"的反应不一样。
    """
    from codepulse.tool.ask_user import MAX_QUESTION_CHAIN, asked_rounds_in_chain
    asked = asked_rounds_in_chain(conversation.history)
    return max(1, min(asked, MAX_QUESTION_CHAIN)), MAX_QUESTION_CHAIN


def close_question(window):
    changed = False
    for name in ('_clarification_card', '_clarification_reopen'):
        widget = getattr(window, name, None)
        if widget is not None:
            changed = True
            setattr(window, name, None)
            window.compose_layout.removeWidget(widget)
            dispose = getattr(widget, 'dispose', None)
            if dispose is not None:
                dispose()
            else:
                widget.hide()
                widget.deleteLater()
    if not changed:
        return
    placeholder = getattr(window, '_clarification_placeholder', None)
    if placeholder is not None:
        window.input.setPlaceholderText(placeholder)
        window._clarification_placeholder = None
    window.composer.show()
    if hasattr(window, '_sync_retry_notice'):
        window._sync_retry_notice()
    window.compose_layout.invalidate()
    window._layout_stage()


def show_question(window):
    question = pending_question(window.conversation)
    if window.busy or question is None:
        return
    approvals = getattr(window, '_approvals', None)
    if approvals is not None and approvals.current is not None and not approvals.current._disposed:
        return
    current = getattr(window, '_clarification_card', None)
    if current is not None:
        return
    close_question(window)
    card = ClarificationCard(window, question)
    window._clarification_card = card
    window._clarification_placeholder = None
    if hasattr(window, '_sync_retry_notice'):
        window._sync_retry_notice()
    window.composer.show()
    # 先按最终尺寸定宽再播生长，否则问题行会按 0 宽折行、量出离谱的高度。
    card.relayout()
    card.show()
    card.reveal()
    if window._settings_dialog is None:
        card.setFocus()


class _ClarificationSurface(QFrame):
    """Floating composer-anchored card frame matching the composer surface and outline."""

    def paintEvent(self, event):
        with QPainter(self) as painter:
            radius = ui_px(12)
            if not theme.paint_animation_surface(self, painter, self.rect(), radius, backdrop=True):
                theme.paint_surface(
                    painter,
                    self.rect(),
                    radius,
                    fill='sidebar' if theme.is_dark() else 'sheet',
                    border=composer_outline_brush(QRectF(self.rect())),
                )


class _HoverButton(QPushButton):
    """QPushButton base that tracks clean hover state across hide and window changes."""

    def __init__(self, text: str = '', parent=None):
        super().__init__(text, parent)
        self._hovered = False
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)

    def enterEvent(self, event):
        if not self._hovered:
            self._hovered = True
            self.update()
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        if not self._hovered and self.rect().contains(event.position().toPoint()):
            self._hovered = True
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        if self._hovered:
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
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate) and self._hovered:
            self._hovered = False
            self.update()
        return super().event(event)


class _DismissButton(_HoverButton):
    """Subtle circular close button drawing a crisp vector hairline cross."""

    def __init__(self, parent=None):
        super().__init__('', parent)
        self.setObjectName('clarificationDismiss')
        self.setFixedSize(ui_px(20), ui_px(20))
        self.setToolTip('稍后回答')
        self.setAccessibleName('稍后回答')

    def paintEvent(self, event):
        hovered = self._hovered and self.isEnabled()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if hovered:
                theme.paint_surface(painter, self.rect(), self.width() / 2.0, fill='hover', border=None)
            cx = self.width() / 2.0
            cy = self.height() / 2.0
            half = ui_px(3.5)
            pen = QPen(theme.token_color('ink' if hovered else 'faint'), 1.3)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.drawLine(QPointF(cx - half, cy - half), QPointF(cx + half, cy + half))
            painter.drawLine(QPointF(cx + half, cy - half), QPointF(cx - half, cy + half))


class _StepButton(_HoverButton):
    """Compact circular prev/next chevron button for multi-question cards."""

    def __init__(self, direction: int, parent=None):
        super().__init__('', parent)
        self._direction = -1 if direction < 0 else 1
        self.setObjectName('clarificationPrev' if self._direction < 0 else 'clarificationNext')
        self.setFixedSize(ui_px(20), ui_px(20))
        tip = '上一题' if self._direction < 0 else '下一题'
        self.setToolTip(tip)
        self.setAccessibleName(tip)

    def changeEvent(self, event):
        if event.type() == QEvent.Type.EnabledChange:
            self.setCursor(Qt.CursorShape.PointingHandCursor if self.isEnabled() else Qt.CursorShape.ArrowCursor)
            self.update()
        super().changeEvent(event)

    def paintEvent(self, event):
        enabled = self.isEnabled()
        hovered = self._hovered and enabled
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if hovered:
                theme.paint_surface(painter, self.rect(), self.width() / 2.0, fill='hover', border=None)
            color = theme.token_color('ink' if hovered else ('muted' if enabled else 'faint'))
            if not enabled:
                color = QColor(color)
                color.setAlpha(110)
            cx = self.width() / 2.0
            cy = self.height() / 2.0
            dx = ui_px(2.0) * self._direction
            dy = ui_px(3.5)
            pen = QPen(color, 1.35)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.drawLine(QPointF(cx - dx, cy - dy), QPointF(cx + dx, cy))
            painter.drawLine(QPointF(cx + dx, cy), QPointF(cx - dx, cy + dy))


def _split_recommended_tag(label: str) -> tuple[str, str]:
    """Split a trailing/leading ``（推荐）`` or ``(Recommended)`` marker into a soft pill tag."""
    text = str(label).strip()
    for suffix in ('（推荐）', '(推荐)', '（Recommended）', '(Recommended)'):
        if text.endswith(suffix) and len(text) > len(suffix):
            return text[:-len(suffix)].rstrip(), '推荐'
    for prefix in ('(Recommended) ', '(推荐) ', '（推荐）'):
        if text.startswith(prefix) and len(text) > len(prefix):
            return text[len(prefix):].lstrip(), '推荐'
    return text, ''


_TAG_PILL_CACHE: dict[tuple, tuple[int, int, float, float]] = {}


def _ink_bounds_2d(image: QImage, threshold: int = 48) -> tuple[int, int, int, int] | None:
    width = image.width()
    height = image.height()
    if width <= 0 or height <= 0:
        return None
    min_x, min_y = width, height
    max_x, max_y = -1, -1
    for y in range(height):
        for x in range(width):
            if image.pixelColor(x, y).alpha() > threshold:
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y
    if max_x < min_x:
        return None
    return min_x, min_y, max_x, max_y


def _measure_tag_pill(font, text: str, dpr: float, pad_x: int, pad_y: int) -> tuple[int, int, float, float]:
    """Measure physical pill dimensions and draw offset so visible ink has symmetric padding."""
    scale = dpr if dpr > 0 else 1.0
    key = (font.key(), text, round(scale, 2), pad_x, pad_y)
    cached = _TAG_PILL_CACHE.get(key)
    if cached is not None:
        return cached

    pad_x_phys = max(2, round(pad_x * scale))
    pad_y_phys = max(2, round(pad_y * scale))
    if QGuiApplication.instance() is not None:
        ox_phys = round(20 * scale)
        oy_phys = round(25 * scale)
        probe_w = max(48, round(120 * scale))
        probe_h = max(24, round(50 * scale))
        image = QImage(probe_w, probe_h, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        with QPainter(image) as probe:
            probe.scale(scale, scale)
            probe.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            probe.setFont(font)
            probe.setPen(QColor(255, 255, 255))
            probe.drawText(QPointF(ox_phys / scale, oy_phys / scale), text)
        # Ignore faint antialiasing fringes when centring the muted badge label.
        bounds = _ink_bounds_2d(image, 96)
        if bounds is not None:
            ink_w = bounds[2] - bounds[0] + 1
            ink_h = bounds[3] - bounds[1] + 1
            pill_w_phys = ink_w + 2 * pad_x_phys
            pill_h_phys = ink_h + 2 * pad_y_phys
            draw_x_rel = (pad_x_phys - (bounds[0] - ox_phys)) / scale
            draw_y_rel = (pad_y_phys - (bounds[1] - oy_phys)) / scale
            result = (pill_w_phys, pill_h_phys, draw_x_rel, draw_y_rel)
            if len(_TAG_PILL_CACHE) > 64:
                _TAG_PILL_CACHE.clear()
            _TAG_PILL_CACHE[key] = result
            return result

    fm = QFontMetricsF(font)
    tight = fm.tightBoundingRect(text)
    pill_w_phys = max(1, round((tight.width() + 2 * pad_x) * scale))
    pill_h_phys = max(1, round((tight.height() + 2 * pad_y) * scale))
    draw_x_rel = (pill_w_phys / scale) / 2.0 - tight.center().x()
    draw_y_rel = (pill_h_phys / scale) / 2.0 - tight.center().y()
    result = (pill_w_phys, pill_h_phys, draw_x_rel, draw_y_rel)
    if len(_TAG_PILL_CACHE) > 64:
        _TAG_PILL_CACHE.clear()
    _TAG_PILL_CACHE[key] = result
    return result


class _InlinePromptEdit(PromptEdit):
    """Single-line inline editor reusing PromptEdit's CaretLayer style and text spacing."""

    returnPressed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent, auto_height=False)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setAcceptDrops(False)
        self.viewport().setAcceptDrops(False)
        self.setTabChangesFocus(True)

    def _set_app_filter(self, active: bool):
        return

    def text(self) -> str:
        return self.toPlainText()

    def setText(self, value: str) -> None:
        clean = ' '.join(str(value or '').splitlines())
        if clean != self.toPlainText():
            self.setPlainText(clean)
            cursor = self.textCursor()
            cursor.movePosition(QTextCursor.MoveOperation.End)
            self.setTextCursor(cursor)

    def cursorPosition(self) -> int:
        return self.textCursor().position()

    def setCursorPosition(self, pos: int) -> None:
        cursor = self.textCursor()
        cursor.setPosition(max(0, min(int(pos), self.document().characterCount() - 1)))
        self.setTextCursor(cursor)

    def hasSelectedText(self) -> bool:
        return self.textCursor().hasSelection()

    def insertFromMimeData(self, source):
        if source.hasText():
            clean = ' '.join(source.text().splitlines())
            if clean:
                self.insertPlainText(clean)
            return
        super().insertFromMimeData(source)

    def _sync_placeholder(self):
        # Suppress Qt's built-in placeholder paint so paintEvent can leave a clean
        # gap after the 1.5x/2x CaretLayer bar without shifting documentMargin().
        QPlainTextEdit.setPlaceholderText(self, '')
        self.viewport().update()

    def placeholderText(self) -> str:
        if self._is_composing or not self.document().isEmpty():
            return ''
        return self._idle_placeholder

    def paintEvent(self, event):
        super().paintEvent(event)
        placeholder = self.placeholderText()
        if not placeholder:
            return
        vp = self.viewport()
        margin = float(self.document().documentMargin())
        left = margin + float(ui_px(1))
        painter = QPainter(vp)
        if not painter.isActive():
            return
        try:
            painter.setFont(self.font())
            painter.setPen(self.palette().color(QPalette.ColorRole.PlaceholderText))
            # Use the option row's centre, independent of the empty document's
            # (often Latin-only) line height and CJK fallback font metrics.
            draw_text_centred(
                painter,
                QRectF(left, -float(vp.y()), max(1.0, vp.width() - left - margin), float(self.height())),
                placeholder,
            )
        finally:
            painter.end()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            event.accept()
            self.returnPressed.emit()
            self._restart_caret()
            return
        if event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            QPlainTextEdit.keyPressEvent(self, event)
            self._restart_caret()
            return
        super().keyPressEvent(event)


class ClarificationOptionButton(_HoverButton):
    """Compact monochrome option row with pill numeral, optional 推荐 badge, and inline editor."""

    def __init__(self, badge: str, label: str, parent=None, *, subdued: bool = False):
        super().__init__(f'{badge}   {label}', parent)
        self._badge = str(badge)
        self._label = str(label)
        self._display_label, self._tag = _split_recommended_tag(self._label)
        self._subdued = subdued
        self._inline_editor: _InlinePromptEdit | None = None
        self._sized_by_layout = False
        self.setProperty('questionOption', True)
        self.setCheckable(True)
        self.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled, True)
        self.setFont(ui_font(13, 400))
        policy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)

    def attach_inline_editor(self, editor: _InlinePromptEdit):
        """Host ``editor`` directly inside this option row's text region."""
        self._inline_editor = editor
        editor.setParent(self)
        editor.hide()
        self._layout_inline_editor()

    def _owning_card(self):
        parent = self.parentWidget()
        while parent is not None:
            if isinstance(parent, ClarificationCard):
                return parent
            parent = parent.parentWidget()
        return None

    def inputMethodQuery(self, query):
        card = self._owning_card()
        if card is not None:
            result = card.inputMethodQuery(query)
            if query == Qt.InputMethodQuery.ImCursorRectangle and isinstance(result, (QRect, QRectF)):
                offset = card.mapTo(self, QPoint(0, 0))
                return QRectF(
                    result.x() + offset.x(),
                    result.y() + offset.y(),
                    float(result.width()),
                    float(result.height()),
                )
            return result
        return super().inputMethodQuery(query)

    def inputMethodEvent(self, event):
        card = self._owning_card()
        if card is not None:
            card.inputMethodEvent(event)
            return
        super().inputMethodEvent(event)

    def _layout_inline_editor(self):
        if self._inline_editor is None:
            return
        # Qt's document margin is already in logical pixels.
        left = ui_px(12) + ui_px(14) + ui_px(10) - round(self._inline_editor.document().documentMargin())
        right = ui_px(12)
        self._inline_editor.setGeometry(
            int(left),
            0,
            max(1, int(self.width() - left - right)),
            self.height(),
        )

    def resizeEvent(self, event):
        self._sized_by_layout = True
        super().resizeEvent(event)
        self._layout_inline_editor()

    def _tag_reserve(self) -> int:
        if not self._tag:
            return 0
        dpr = self.devicePixelRatioF() or 1.0
        pw_phys, _, _, _ = _measure_tag_pill(ui_font(10, 500), self._tag, dpr, ui_px(6), ui_px(4))
        return max(ui_px(42), math.ceil(pw_phys / dpr) + ui_px(8))

    def _text_width(self, total_width: int) -> int:
        # Match paintEvent(): left pad (12) + radio (14) + gap (10) + right pad (12) + optional tag pill reserve.
        text_left = ui_px(12) + ui_px(14) + ui_px(10)
        return max(20, int(total_width - text_left - ui_px(12) - self._tag_reserve()))

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width: int) -> int:
        # Measure with the heavier checked weight (500) using QFontMetricsF to match paintEvent
        # so selecting an option never changes row height or clips wrapped lines.
        metrics = QFontMetricsF(ui_font(13, 500))
        rect = metrics.boundingRect(
            QRectF(0.0, 0.0, float(self._text_width(width)), 1000.0),
            Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignLeft,
            self._display_label,
        )
        return max(ui_px(30), math.ceil(rect.height()) + ui_px(10))

    def sizeHint(self):
        if self._sized_by_layout and self.width() > 40:
            width = self.width()
        else:
            parent = self.parentWidget()
            parent_w = parent.width() if parent is not None else 0
            width = max(ui_px(420), parent_w - ui_px(32)) if parent_w > ui_px(120) else ui_px(420)
        return QSize(width, self.heightForWidth(width))

    def minimumSizeHint(self):
        return QSize(ui_px(140), ui_px(30))

    def paintEvent(self, event):
        checked = self.isChecked()
        hovered = self._hovered and self.isEnabled()
        editing = self._inline_editor is not None and self._inline_editor.isVisible()
        editor_focused = editing and self._inline_editor.hasFocus()
        focused = self.hasFocus() or editor_focused
        if editing and editor_focused:
            fill = 'sheet'
            border = 'focus'
        elif checked:
            fill = 'selected'
            border = 'line_strong'
        elif editing:
            fill = 'sheet_alt'
            border = 'line'
        elif hovered:
            fill = 'sheet_alt'
            border = 'focus' if focused else None
        elif focused:
            fill = None
            border = 'line_strong'
        else:
            fill = None
            border = None

        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if fill is not None or border is not None:
                theme.paint_surface(painter, self.rect(), ui_px(8), fill=fill, border=border)

            # Antigravity-style circular radio indicator on the left.
            ring = ui_px(14)
            rx = ui_px(12)
            ry = (self.height() - ring) / 2.0
            ring_rect = QRectF(rx, ry, ring, ring)
            # A focused note can supplement another selected option. Focus
            # belongs to the outline, only the checked button gets a dot.
            active_ring = checked
            ring_color = theme.token_color('ink' if active_ring else ('muted' if hovered else 'faint'))
            pen = QPen(ring_color, 1.45 if active_ring else 1.25)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(ring_rect)
            if active_ring:
                dot = ui_px(6)
                dx = rx + (ring - dot) / 2.0
                dy = ry + (ring - dot) / 2.0
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color('ink'))
                painter.drawEllipse(QRectF(dx, dy, dot, dot))

            # Wrapped option label + soft 推荐 pill (skipped while inline editor renders inside this row).
            if not editing:
                text_left = rx + ring + ui_px(10)
                text_right = self.width() - ui_px(12) - self._tag_reserve()
                avail_w = max(20, int(text_right - text_left))
                label_font = ui_font(13, 500 if checked else 400)
                painter.setFont(label_font)
                text_token = 'ink' if (checked or hovered or not self._subdued) else 'ink_soft'
                painter.setPen(theme.token_color(text_token))
                fm = QFontMetricsF(label_font)
                single_line = ('\n' not in self._display_label) and (fm.horizontalAdvance(self._display_label) <= avail_w + 1.0)
                if single_line:
                    draw_text_centred(
                        painter,
                        QRectF(text_left, 0.0, float(avail_w), float(self.height())),
                        self._display_label,
                        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    )
                else:
                    text_rect = QRectF(
                        text_left,
                        float(ui_px(3)),
                        float(avail_w),
                        float(max(18, self.height() - ui_px(6))),
                    )
                    painter.save()
                    painter.translate(0.0, -visual_centre_shift(label_font))
                    painter.drawText(
                        text_rect,
                        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap,
                        self._display_label,
                    )
                    painter.restore()

                if self._tag:
                    # QWidget.render() can target a different scale from the widget's display.
                    dpr = abs(painter.deviceTransform().m11()) or painter.device().devicePixelRatioF() or 1.0
                    tag_font = ui_font(10, 500)
                    pw_phys, ph_phys, draw_x_rel, draw_y_rel = _measure_tag_pill(
                        tag_font, self._tag, dpr, ui_px(6), ui_px(4),
                    )
                    tag_w = pw_phys / dpr
                    text_w = fm.horizontalAdvance(self._display_label)
                    if single_line and text_w + ui_px(8) + tag_w <= self.width() - text_left - ui_px(12):
                        raw_x = text_left + text_w + ui_px(8)
                    else:
                        raw_x = self.width() - ui_px(12) - tag_w
                    tx_phys = round(raw_x * dpr)
                    ty_phys = math.floor((round(self.height() * dpr) - ph_phys) / 2.0 + 0.5)
                    tag_rect = QRectF(tx_phys / dpr, ty_phys / dpr, pw_phys / dpr, ph_phys / dpr)
                    theme.paint_surface(
                        painter, tag_rect, ui_px(5),
                        fill='canvas' if (checked or hovered) else 'hover',
                        border=None,
                    )
                    painter.setFont(tag_font)
                    painter.setPen(theme.token_color('muted'))
                    painter.drawText(
                        QPointF(tag_rect.left() + draw_x_rel, tag_rect.top() + draw_y_rel),
                        self._tag,
                    )


class ClarificationCard(QWidget):
    def __init__(self, window, question):
        super().__init__(window.stage)
        self.owner = window
        self.question = question
        self._items = _clarification_items(question)
        self.current_index = 0
        self._answers = [{'choice': None, 'details': ''} for _ in self._items]
        self._restoring = False
        self.conversation = window.conversation
        self.identity = window.session_controller.identity
        self.message = window.conversation.history[-1]
        self._skipped = set()
        draft = getattr(self.conversation, '_clarification_draft', None)
        if draft and draft[0] is self.message and draft[1] == question:
            self.current_index, answers, skipped = draft[2:]
            self._answers = [dict(answer) for answer in answers]
            self._skipped.update(skipped)
        self.conversation._clarification_draft = None
        self._submitted = False
        self._disposed = False
        self._progress = 0.0
        self._anchor = QPoint(0, 0)
        self._width = 1
        self._height = 1
        self._content_width = 1
        self._content_height = 1
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled, True)
        # 外层只是个"剪窗口"：它按进度长高，把定好尺寸的卡片一点点让出来。
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.body = _ClarificationSurface(self)
        self.body.setObjectName('clarificationCard')
        theme.style_widget(self.body, QUESTION_STYLE)
        body_layout = QVBoxLayout(self.body)
        body_layout.setContentsMargins(1, 1, 1, 1)
        body_layout.setSpacing(0)
        # 高度被上方的可用空间卡住时，内容在里面滚，绝不去压输入框。
        self.scroll = QScrollArea(self.body)
        self.scroll.setObjectName('clarificationScroll')
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.viewport().setAutoFillBackground(False)
        self.scroll.installEventFilter(self)
        self.content = QWidget()
        self.scroll.setWidget(self.content)
        body_layout.addWidget(self.scroll)
        layout = QVBoxLayout(self.content)
        layout.setContentsMargins(ui_px(16), ui_px(13), ui_px(16), ui_px(11))
        layout.setSpacing(ui_px(2))
        header = QHBoxLayout()
        header.setSpacing(ui_px(4))
        self.question_label = QLabel('', self.content)
        self.question_label.setObjectName('clarificationQuestion')
        self.question_label.setFont(ui_font(14, 500))
        self.question_label.setTextFormat(Qt.TextFormat.PlainText)
        self.question_label.setWordWrap(True)
        self.question_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self.heading = self.question_label
        header.addWidget(self.question_label, 1)
        header.addSpacing(ui_px(8))
        self.prev_button = _StepButton(-1, self.content)
        self.prev_button.clicked.connect(self.go_previous)
        self.page_label = QLabel('', self.content)
        self.page_label.setObjectName('clarificationPager')
        self.page_label.setFont(ui_font(11, 500))
        self.page_label.setFixedHeight(ui_px(20))
        self.page_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.next_button = _StepButton(1, self.content)
        self.next_button.clicked.connect(self.go_next)
        later = _DismissButton(self.content)
        later.clicked.connect(self.dismiss)
        for widget in (self.prev_button, self.page_label, self.next_button):
            header.addWidget(widget, 0, Qt.AlignmentFlag.AlignTop)
        header.addSpacing(ui_px(2))
        header.addWidget(later, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(header)
        layout.addSpacing(ui_px(6))
        self.options = QButtonGroup(self)
        self.option_buttons = []
        self.other = None
        self._options_layout = QVBoxLayout()
        self._options_layout.setContentsMargins(0, 0, 0, 0)
        self._options_layout.setSpacing(ui_px(2))
        layout.addLayout(self._options_layout)
        self.other_input = _InlinePromptEdit(self.content)
        self.other_input.setObjectName('clarificationOtherInput')
        self.other_input.setFont(ui_font(13, 400))
        self.other_input.setPlaceholderText('输入其他或补充说明…')
        self.other_input.installEventFilter(self)
        self.other_input.textChanged.connect(self._on_other_text_changed)
        self.other_input.returnPressed.connect(self._on_primary_clicked)
        self.other_input.hide()
        layout.addSpacing(ui_px(5))
        actions = QHBoxLayout()
        actions.setSpacing(ui_px(6))
        self.hint = QLabel(QUESTION_HINT, self.content)
        self.hint.setObjectName('clarificationHint')
        self.hint.setFont(ui_font(11, 400))
        self.hint.setWordWrap(True)
        self.hint.hide()
        actions.addWidget(self.hint, 1)
        actions.addStretch()
        self.skip_button = QPushButton('跳过', self.content)
        self.skip_button.setObjectName('clarificationSkip')
        self.skip_button.setFont(ui_font(12, 500))
        self.skip_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.skip_button.clicked.connect(self.skip)
        actions.addWidget(self.skip_button)
        self.submit_button = QPushButton('提交', self.content)
        self.submit_button.setObjectName('clarificationSubmit')
        self.submit_button.setFont(ui_font(12, 500))
        self.submit_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.submit_button.setEnabled(False)
        self.submit_button.clicked.connect(self._on_primary_clicked)
        actions.addWidget(self.submit_button)
        layout.addLayout(actions)
        if len(self._items) > 1:
            self.skip_button.setText('跳过本题')
        self._populate_question(self.current_index)
        self._refresh_theme_palette()
        # 内容多时卡片内部滚动；宽度由 `relayout()` 跟着输入框走。
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.options.buttonToggled.connect(self.update_submit)
        for seq, slot in (('Ctrl+Return', self.submit),
                          ('Alt+Left', self.go_previous),
                          ('Alt+Right', self.go_next)):
            shortcut = QShortcut(QKeySequence(seq), self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(slot)
        self.animation = QVariantAnimation(self)
        self.animation.setStartValue(0.0)
        self.animation.setEndValue(1.0)
        self.animation.setDuration(REVEAL_MS)
        self.animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.animation.valueChanged.connect(self._frame)

    def _refresh_theme_palette(self):
        palette = self.other_input.palette()
        palette.setColor(QPalette.ColorRole.PlaceholderText, theme.token_color('faint'))
        palette.setColor(QPalette.ColorRole.Text, theme.token_color('ink'))
        self.other_input.setPalette(palette)
        self.body.update()

    def _populate_question(self, index: int):
        total = len(self._items)
        index = max(0, min(index, total - 1))
        self.current_index = index
        item = self._items[index]

        multi = total > 1
        self.prev_button.setVisible(multi)
        self.page_label.setVisible(multi)
        self.next_button.setVisible(multi)
        if multi:
            self.page_label.setText(f'{index + 1}/{total}')
            self.prev_button.setEnabled(index > 0)
            self.next_button.setEnabled(index < total - 1)

        shown_question = short_question(item.question)
        self.question_label.setText(shown_question)
        if shown_question != item.question and item.reason:
            self.question_label.setToolTip(item.question + '\n\n' + item.reason)
        elif shown_question != item.question:
            self.question_label.setToolTip(item.question)
        elif item.reason:
            self.question_label.setToolTip(item.reason)
        else:
            self.question_label.setToolTip('')

        self._restoring = True
        try:
            self.other_input.hide()
            self.other_input.setParent(self.content)
            old_buttons = list(self.option_buttons) + ([self.other] if self.other is not None else [])
            for btn in old_buttons:
                self.options.removeButton(btn)
                self._options_layout.removeWidget(btn)
                btn.setParent(None)
                btn.deleteLater()
            self.option_buttons = []

            for opt_idx, option in enumerate(item.options):
                button = self.make_option(option['label'], opt_idx, badge=str(opt_idx + 1))
                self.option_buttons.append(button)
                self._options_layout.addWidget(button)
                button.show()
            self.other = self.make_option('其他 / 自由说明', -2, badge=str(len(item.options) + 1), subdued=True)
            self.other.clicked.connect(self.details_focus)
            self._options_layout.addWidget(self.other)
            self.other.show()
            self.other.attach_inline_editor(self.other_input)

            saved = self._answers[index]
            self.other_input.setText(saved['details'])
            choice = saved['choice']
            if choice is not None:
                target = self.options.button(choice)
                if target is not None:
                    target.setChecked(True)
        finally:
            self._restoring = False
        self.update_submit()

    def _sync_current_answer(self):
        selected = self.options.checkedId()
        choice = selected if selected in range(len(self.option_buttons)) or selected == -2 else None
        answer = {'choice': choice, 'details': self.other_input.text()}
        if answer != self._answers[self.current_index]:
            self._skipped.discard(self.current_index)
        self._answers[self.current_index] = answer

    def _is_answered(self, index: int) -> bool:
        if index in self._skipped:
            return True
        entry = self._answers[index]
        choice = entry['choice']
        details = entry['details'].strip()
        return (choice is not None and choice >= 0) or bool(details)

    def _all_answered(self) -> bool:
        return all(self._is_answered(i) for i in range(len(self._items)))

    def go_to(self, index: int):
        """Switch the visible card page to question ``index`` while preserving answers."""
        if self._disposed or not (0 <= index < len(self._items)) or index == self.current_index:
            return
        was_enabled = self.updatesEnabled()
        self.setUpdatesEnabled(False)
        try:
            self._sync_current_answer()
            self._populate_question(index)
            self.scroll.verticalScrollBar().setValue(0)
            self.relayout()
        finally:
            self.setUpdatesEnabled(was_enabled)
        if was_enabled:
            self.update()

    def go_previous(self):
        self.go_to(self.current_index - 1)

    def go_next(self):
        self.go_to(self.current_index + 1)

    def make_option(self, text, index, *, badge=None, subdued=False):
        if badge is None:
            badge = str(index + 1 if index >= 0 else len(self.option_buttons) + 1)
        button = ClarificationOptionButton(badge, text, self.content, subdued=subdued)
        self.options.addButton(button, index)
        return button

    # ---- 几何：贴着输入卡上沿、同宽、不超过上方可用空间 -------------------

    def relayout(self):
        """跟着输入卡重贴一次：宽度、可用高度、内部内容宽度都在这里定。"""
        if self._disposed:
            return
        composer = self.owner.composer
        stage = self.parentWidget() or self.owner.stage
        anchor = composer.mapTo(stage, QPoint(0, 0))
        width = max(1, composer.width())
        body_margins = self.body.layout().contentsMargins()
        frame_h = 2 * self.body.frameWidth() + body_margins.left() + body_margins.right()
        frame_v = 2 * self.body.frameWidth() + body_margins.top() + body_margins.bottom()
        available = max(ui_px(96), anchor.y() - ui_px(CARD_GAP))
        # 先量"不出现滚动条"的那种宽度；放不下才把竖向滚动条的宽度也让出来
        # （宽度一变问题行就多折几行，所以顺序只能是这样，反过来会来回抖）。
        inner = max(40, width - frame_h)
        content_h = self._measure(inner)
        needed = content_h + frame_v
        scrolls = needed > available
        if scrolls:
            inner = max(40, inner - self.scroll.verticalScrollBar().sizeHint().width())
            content_h = self._measure(inner)
            needed = content_h + frame_v
        # 刚好放得下时把滚动条钉死为"不出现"：像素取整偶尔差一行，
        # AsNeeded 会让滚动条闪一下、顺带把正文挤窄。
        policy = (Qt.ScrollBarPolicy.ScrollBarAsNeeded if scrolls
                  else Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        if self.scroll.verticalScrollBarPolicy() != policy:
            self.scroll.setVerticalScrollBarPolicy(policy)
        self._anchor = anchor
        self._width = width
        self._height = min(needed, available)
        self._content_width = inner
        self._content_height = content_h
        self._place()

    def _measure(self, inner):
        """内容在 `inner` 宽度下的自然高度（问题行会折行，所以必须按宽重量）。

        `QLabel` 开了 `wordWrap` 之后 `sizeHint().height()` 报的是**上次排版**
        那一版的行数——比真实需要少一行多（实测 322 vs 344）。按宽度要高度
        只能走 `heightForWidth`。
        """
        if self.content.width() != inner:
            self.content.setFixedWidth(inner)
        self._options_layout.invalidate()
        self._options_layout.activate()
        layout = self.content.layout()
        layout.invalidate()
        layout.activate()
        if layout.hasHeightForWidth():
            return max(1, layout.heightForWidth(inner))
        return max(1, layout.sizeHint().height())

    def _place(self):
        if self._disposed:
            return
        shown = max(0, round(self._height * self._progress))
        gap = round(ui_px(CARD_GAP) * self._progress)
        if self.body.width() != self._width:
            self.body.setFixedWidth(self._width)
        if self.body.height() != shown:
            self.body.setGeometry(0, 0, self._width, shown)
        self.setGeometry(self._anchor.x(), self._anchor.y() - gap - shown, self._width, shown)
        if shown > 0:
            # 同步把 body -> scroll -> content 的最终几何落定，避免切页第一帧
            # `self.content` 仍停留在旧高度或虚高 sizeHint 上而闪出一帧错位字迹。
            body_layout = self.body.layout()
            if body_layout is not None:
                body_layout.activate()
            vp_h = max(0, self.scroll.viewport().height())
            target_h = max(self._content_height, vp_h)
            if self.content.width() != self._content_width or self.content.height() != target_h:
                self.content.resize(self._content_width, target_h)
            self._options_layout.activate()
            content_layout = self.content.layout()
            if content_layout is not None:
                content_layout.activate()
        self.raise_()

    def reveal(self):
        self._progress = 0.0
        self._place()
        self.animation.stop()
        self.animation.start()

    def _frame(self, value):
        self._progress = float(value)
        self._place()

    def dispose(self):
        if self._disposed:
            return
        if not self._submitted:
            self._save_draft()
        self._disposed = True
        self.animation.stop()
        self.hide()
        self.deleteLater()

    @property
    def answer_field(self):
        """自由说明和补充说明共用选项末行的输入框。"""
        return self.other_input

    def _sync_other_inline(self, *, focus_requested=False):
        if focus_requested and self.options.checkedId() < 0:
            self.other.setChecked(True)
        # Deleting the last character of a note must not remove the editor
        # under the user's cursor while they are still typing.
        active = self.other.isChecked() or bool(self.other_input.text().strip()) or self.other_input.hasFocus()
        if active == self.other_input.isHidden():
            self.other_input.setVisible(active)
        if active:
            self.other._layout_inline_editor()
        self.other.update()

    def eventFilter(self, watched, event):
        if watched is self.scroll and event.type() == QEvent.Type.KeyPress and len(self._items) > 1:
            if event.key() == Qt.Key.Key_Left:
                self.go_previous()
                return True
            if event.key() == Qt.Key.Key_Right:
                self.go_next()
                return True
        if (watched is self.other_input and not self._disposed and not self._restoring
                and event.type() in (QEvent.Type.FocusIn, QEvent.Type.FocusOut)):
            if event.type() == QEvent.Type.FocusIn:
                if self.options.checkedId() < 0:
                    self.other.setChecked(True)
            self._sync_other_inline()
        return super().eventFilter(watched, event)

    def _on_other_text_changed(self, text=None):
        if self._restoring:
            return
        if text is None:
            text = self.other_input.text()
        if text.strip() and self.options.checkedId() < 0:
            self.other.setChecked(True)
        self.update_submit()

    def _first_unanswered_after(self, start: int) -> int | None:
        total = len(self._items)
        for offset in range(1, total):
            candidate = (start + offset) % total
            if not self._is_answered(candidate):
                return candidate
        return None

    def _on_primary_clicked(self):
        if self._all_answered():
            self.submit()
            return
        if len(self._items) > 1 and self._is_answered(self.current_index):
            target = self._first_unanswered_after(self.current_index)
            if target is not None:
                self.go_to(target)

    def details_focus(self):
        """点「其他 / 自由说明」后直接在该行内聚焦输入。"""
        self._sync_other_inline(focus_requested=True)
        field = self.answer_field
        field.setFocus(Qt.FocusReason.OtherFocusReason)
        field.moveCursor(QTextCursor.MoveOperation.End)

    def update_submit(self, *_):
        if self._disposed:
            return
        self._sync_other_inline()
        if not self._restoring:
            self._sync_current_answer()
        all_done = self._all_answered()
        total = len(self._items)
        if all_done:
            self.submit_button.setText('提交')
            self.submit_button.setEnabled(True)
        elif total > 1 and (self.current_index < total - 1 or self._is_answered(self.current_index)):
            self.submit_button.setText('下一步' if self.current_index < total - 1 else '返回未答题')
            self.submit_button.setEnabled(self._is_answered(self.current_index))
        else:
            self.submit_button.setText('提交')
            self.submit_button.setEnabled(False)
        hint = QUESTION_HINT
        if self.current_index in self._skipped:
            hint = '本题已跳过，重新作答可更改'
        elif self.other.isChecked():
            hint = QUESTION_FREE_TEXT_HINT if total == 1 or all_done else '输入后按 Enter 继续'
        elif self.options.checkedId() >= 0 and self.other_input.text().strip():
            hint = '补充说明会随所选项一起提交'
        if self.hint.text() != hint:
            self.hint.setText(hint)
            self.hint.setVisible(bool(hint))
            if not self._restoring:
                self.relayout()

    def keyPressEvent(self, event):
        index = event.key() - Qt.Key.Key_1
        if 0 <= index < len(self.option_buttons):
            self.option_buttons[index].click()
        elif index == len(self.option_buttons):
            self.other.click()
        elif event.key() == Qt.Key.Key_Left and len(self._items) > 1:
            self.go_previous()
        elif event.key() == Qt.Key.Key_Right and len(self._items) > 1:
            self.go_next()
        elif event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._on_primary_clicked()
        elif self.forward_typing(event):
            return
        else:
            super().keyPressEvent(event)

    def inputMethodQuery(self, query):
        if query == Qt.InputMethodQuery.ImEnabled:
            return True
        if query == Qt.InputMethodQuery.ImCursorRectangle:
            if self.other_input.isVisible():
                rect = self.other_input.inputMethodQuery(query)
                if isinstance(rect, (QRect, QRectF)):
                    offset = self.other_input.mapTo(self, QPoint(0, 0))
                    return QRectF(
                        rect.x() + offset.x(),
                        rect.y() + offset.y(),
                        max(1.0, float(rect.width())),
                        max(1.0, float(rect.height())),
                    )
            if self.other is not None:
                pos = self.other.mapTo(self, QPoint(ui_px(32), 0))
                return QRectF(float(pos.x()), float(pos.y()), 1.0, float(max(16, self.other.height())))
        return self.other_input.inputMethodQuery(query)

    def _prepare_typing(self):
        """已有具体选择时直接打字是补充说明，只有点选「其他」才替换选择。"""
        if self.options.checkedId() < 0:
            self.other.setChecked(True)
        self.other._layout_inline_editor()
        field = self.answer_field
        field.show()
        field.setFocus(Qt.FocusReason.OtherFocusReason)
        return field

    def inputMethodEvent(self, event):
        if not (event.preeditString() or event.commitString() or event.replacementLength() > 0):
            super().inputMethodEvent(event)
            return
        field = self._prepare_typing()
        QApplication.sendEvent(field, event)
        if (method := QGuiApplication.inputMethod()) is not None:
            method.update(Qt.InputMethodQuery.ImCursorRectangle | Qt.InputMethodQuery.ImEnabled)

    def forward_typing(self, event):
        """卡片拿到焦点时，直接打字进入行内编辑。"""
        text = event.text()
        blocked = (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier
                   | Qt.KeyboardModifier.MetaModifier)
        if not text or not text.strip() or event.modifiers() & blocked:
            return False
        field = self._prepare_typing()
        QApplication.sendEvent(field, QKeyEvent(event.type(), event.key(), event.modifiers(), text))
        event.accept()
        return True

    def _save_draft(self):
        if not self.conversation.history or self.conversation.history[-1] is not self.message:
            return
        self._sync_current_answer()
        self.conversation._clarification_draft = (
            self.message, self.question, self.current_index,
            tuple(dict(item) for item in self._answers), frozenset(self._skipped))

    def dismiss(self):
        w = self.owner
        close_question(w)
        reopen = QPushButton('回答问题并继续 ›', w.compose_group)
        theme.style_widget(reopen, 'QPushButton { color:@muted; background:transparent; border:none; padding:3px; text-align:left; font-size:13px; }')
        w._clarification_reopen = reopen
        reopen.clicked.connect(lambda: show_question(w))
        w.compose_layout.insertWidget(w.compose_layout.indexOf(w.composer), reopen)
        reopen.show()
        w.compose_layout.invalidate()
        w._layout_stage()
        w.input.setFocus()

    def _can_submit(self):
        w = self.owner
        if self._submitted:
            return False
        if (w.busy or w._input_locked or w.conversation is not self.conversation
                or w.session_controller.identity != self.identity
                or not w.conversation.history or w.conversation.history[-1] is not self.message):
            self.hint.setText('当前会话状态已改变，请回到对应会话后再回答。')
            self.hint.show()
            self.relayout()
            return False
        return True

    def _restore_after_failed_submit(self):
        w = self.owner
        self._submitted = False
        if not self._disposed:
            self.skip_button.setEnabled(True)
            self.update_submit()
        if (getattr(w, '_clarification_card', None) is None
                and getattr(w, '_clarification_reopen', None) is None
                and not getattr(w, 'busy', False)):
            show_question(w)

    def skip(self):
        if not self._can_submit():
            return
        if len(self._items) > 1:
            self._sync_current_answer()
            # Revisiting a skipped page must not still show a selected answer.
            self._skipped.add(self.current_index)
            self._answers[self.current_index] = {'choice': None, 'details': ''}
            self._populate_question(self.current_index)
            self._on_primary_clicked()
            return
        reply, context = format_clarification_reply(self.question, skipped=True)
        self._send_reply(reply, context)

    def _send_reply(self, reply, context):
        w = self.owner
        self._save_draft()
        self._submitted = True
        self.submit_button.setEnabled(False)
        self.skip_button.setEnabled(False)
        result = w._submit(reply, extra_context=context)
        if result in (False, None):
            self._restore_after_failed_submit()
            return
        self.conversation._clarification_draft = None
        try:
            self.answer_field.clear()
        except RuntimeError:
            pass
        if not self._disposed:
            close_question(w)

    def submit(self):
        if not self._can_submit():
            return
        self._sync_current_answer()
        if not self._all_answered():
            return
        if len(self._items) > 1:
            pairs = [
                (
                    entry['choice'] if entry['choice'] is not None and entry['choice'] >= 0 else None,
                    entry['details'].strip(),
                )
                for entry in self._answers
            ]
            reply, context = format_clarification_reply(
                self.question, answers=pairs, skipped_indices=frozenset(self._skipped))
        else:
            selected = self.options.checkedId()
            details = self.answer_field.text().strip()
            reply, context = format_clarification_reply(
                self.question,
                choice_index=selected if selected >= 0 else None,
                details=details,
            )
        self._send_reply(reply, context)
