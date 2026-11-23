"""A question card that pops out of the composer; answering resumes the same task.

布局口径（改这里之前先读）：

- 卡片是**从输入框顶上长出来的一层**，不是对话区与输入框之间的第三条内容带：
  它挂在 `window.stage` 上（与工具授权卡 `ApprovalCard` 同一层），宽度恒等于
  输入卡宽度，左右边缘与输入卡对齐，下沿离输入卡上沿 `CARD_GAP`。
- 因为它不占 `compose_layout` 的空间，对话区不会被它挤动，输入框也不会上下跳；
  每次 `_layout_stage()` 都会调 `relayout()` 重新贴一次输入卡上沿。
- 它**不隐藏、不改高、不改样式**输入框：输入框仍是那个 `LiquidPanel`
  输入卡，自由说明就写在里面（`submit()` 从 `window.input` 取文本）。
- 高度按内容量，但绝不超过输入卡上方的可用空间：放不下时卡片内部滚动，
  而不是去压输入框。
"""
from __future__ import annotations

from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QSize, Qt, QVariantAnimation
from PySide6.QtGui import QKeyEvent, QKeySequence, QShortcut, QTextCursor
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from codepulse.agent.decision import Clarification
from codepulse.agent.pending_question import pending_choice
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import ui_px
from codepulse.font_catalog import UI_FONT_STACK_CSS


# 卡片下沿与输入卡上沿的间距（设计像素）。参考工具授权卡：留一点缝，
# 一眼能看出它是"从输入框弹出来的"，又不至于像另一块面板。
CARD_GAP = 8
# 生长动效：高度从 0 长到最终值、同时往上抬 CARD_GAP，看起来像从输入框里抽出来。
REVEAL_MS = 200
# 问题行最多显示这么多字：模型的背景叙述不该把卡片撑成一篇文章，全文留在 tooltip。
QUESTION_TEXT_CHARS = 90
QUESTION_HINT = '选择一项，或在下方自由说明中直接输入'
QUESTION_FREE_TEXT_HINT = '输入自由说明后按 Enter 或点提交'
SKIP_REPLY_TEXT = '跳过，按推荐默认值继续'


def format_clarification_reply(question: Clarification, *, choice_index: int | None = None,
                               details: str = '', skipped: bool = False) -> tuple[str, str]:
    """Return ``(visible_reply, model_context)`` for a clarification response.

    The chat bubble shows only what the user actually chose or typed—without
    echoing the full question or exposing internal option ``value`` tokens.
    Full question/value metadata travels in ``attachment_context`` so the
    model retains unambiguous context across turns and protocols.
    """
    question_text = ' '.join(str(question.question).split())
    context_lines = ['[追问回复]', f'问题：{question_text}']
    if skipped:
        context_lines.append('操作：跳过此问题，按推荐默认值继续。')
        return SKIP_REPLY_TEXT, '\n'.join(context_lines)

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

    return '\n'.join(visible_parts), '\n'.join(context_lines)

QUESTION_STYLE = """
QWidget { font-family:__QUESTION_FONT__; }
QFrame#clarificationCard { background:@sheet; border:1px solid @line; border-radius:14px; }
QLabel { background:transparent; border:none; color:@ink; font-size:13px; }
QLabel#clarificationHeading, QLabel#clarificationHint { color:@muted; font-size:11px; }
QLabel#clarificationQuestion { font-size:14px; font-weight:500; }
QPushButton[questionOption="true"] { text-align:left; color:@ink; background:transparent;
    border:1px solid @border; border-radius:7px; padding:5px 9px; font-size:13px; }
QPushButton[questionOption="true"]:hover { background:@hover; }
QPushButton[questionOption="true"]:checked { background:@selected; border-color:@ink_soft; }
QPushButton[questionOption="true"]:focus { border-color:@ink_soft; }
QLineEdit#clarificationOtherInput { color:@ink; background:transparent;
    border:1px solid @border; border-radius:7px; padding:5px 9px; font-size:13px; }
QLineEdit#clarificationOtherInput:focus { border-color:@ink_soft; }
QPushButton#clarificationSkip { color:@muted; background:transparent;
    border:1px solid @border; border-radius:7px; padding:5px 10px; font-size:12px; }
QPushButton#clarificationSkip:hover { color:@ink; background:@hover; }
QPushButton#clarificationSubmit { background:@ink; color:@canvas;
    border:none; border-radius:7px; padding:5px 12px; font-size:12px; }
QPushButton#clarificationSubmit:disabled { background:@selected; color:@muted; }
QPushButton#clarificationDismiss { color:@muted; background:transparent; border:none;
    padding:0; font-size:13px; }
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
    from codepulse.tool.ask_user import MAX_QUESTION_CHAIN, asked_in_chain
    asked = len(asked_in_chain(conversation.history))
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
    window.compose_layout.invalidate()
    window._layout_stage()


def show_question(window):
    question = pending_question(window.conversation)
    if window.busy or question is None:
        return
    current = getattr(window, '_clarification_card', None)
    if current is not None:
        return
    close_question(window)
    card = ClarificationCard(window, question)
    window._clarification_card = card
    window._clarification_placeholder = None
    window.composer.show()
    # 先按最终尺寸定宽再播生长，否则问题行会按 0 宽折行、量出离谱的高度。
    card.relayout()
    card.show()
    card.reveal()
    if window._settings_dialog is None:
        card.setFocus()


class ClarificationCard(QWidget):
    def __init__(self, window, question):
        super().__init__(window.stage)
        self.owner = window
        self.question = question
        self.conversation = window.conversation
        self.identity = window.session_controller.identity
        self.message = window.conversation.history[-1]
        self._submitted = False
        self._disposed = False
        self._progress = 0.0
        self._anchor = QPoint(0, 0)
        self._width = 1
        self._height = 1
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        # 外层只是个"剪窗口"：它按进度长高，把定好尺寸的卡片一点点让出来。
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.body = QFrame(self)
        self.body.setObjectName('clarificationCard')
        theme.style_widget(self.body, QUESTION_STYLE)
        body_layout = QVBoxLayout(self.body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)
        # 高度被上方的可用空间卡住时，内容在里面滚，绝不去压输入框。
        self.scroll = QScrollArea(self.body)
        self.scroll.setObjectName('clarificationScroll')
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        theme.style_widget(self.scroll,
            'QScrollArea, QScrollArea > QWidget > QWidget { background:transparent; border:none; }')
        self.content = QWidget()
        self.scroll.setWidget(self.content)
        body_layout.addWidget(self.scroll)
        layout = QVBoxLayout(self.content)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(6)
        header = QHBoxLayout()
        header.setSpacing(6)
        heading = QLabel('需要你的输入 · %d/%d' % chain_position(window.conversation), self.content)
        heading.setObjectName('clarificationHeading')
        self.heading = heading
        header.addWidget(heading)
        header.addStretch()
        later = QPushButton('×', self.content)
        later.setObjectName('clarificationDismiss')
        later.setFixedSize(18, 18)
        later.setToolTip('稍后回答')
        later.setAccessibleName('稍后回答')
        later.clicked.connect(self.dismiss)
        header.addWidget(later)
        layout.addLayout(header)
        shown_question = short_question(question.question)
        title = QLabel(shown_question, self.content)
        title.setObjectName('clarificationQuestion')
        title.setTextFormat(Qt.TextFormat.PlainText)
        title.setWordWrap(True)
        if shown_question != question.question and question.reason:
            title.setToolTip(question.question + '\n\n' + question.reason)
        elif shown_question != question.question:
            title.setToolTip(question.question)
        elif question.reason:
            title.setToolTip(question.reason)
        layout.addWidget(title)
        self.options = QButtonGroup(self)
        self.option_buttons = []
        for index, option in enumerate(question.options):
            button = self.make_option(f"{index + 1}   {option['label']}", index)
            self.option_buttons.append(button)
            layout.addWidget(button)
        self.other = self.make_option(f'{len(question.options) + 1}   其他 / 自由说明', -2)
        self.other.clicked.connect(self.details_focus)
        layout.addWidget(self.other)
        self.other_input = QLineEdit(self.content)
        self.other_input.setObjectName('clarificationOtherInput')
        self.other_input.setPlaceholderText('输入其他或补充说明…')
        self.other_input.installEventFilter(self)
        self.other_input.textChanged.connect(self._on_other_text_changed)
        self.other_input.returnPressed.connect(self.submit)
        layout.addWidget(self.other_input)
        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.hint = QLabel(QUESTION_HINT, self.content)
        self.hint.setObjectName('clarificationHint')
        self.hint.setWordWrap(True)
        actions.addWidget(self.hint, 1)
        self.skip_button = QPushButton('跳过', self.content)
        self.skip_button.setObjectName('clarificationSkip')
        self.skip_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.skip_button.clicked.connect(self.skip)
        actions.addWidget(self.skip_button)
        self.submit_button = QPushButton('提交 ↑', self.content)
        self.submit_button.setObjectName('clarificationSubmit')
        self.submit_button.setEnabled(False)
        self.submit_button.clicked.connect(self.submit)
        actions.addWidget(self.submit_button)
        layout.addLayout(actions)
        # 内容多时卡片内部滚动；宽度由 `relayout()` 跟着输入框走。
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.options.buttonToggled.connect(self.update_submit)
        shortcut = QShortcut(QKeySequence('Ctrl+Return'), self)
        shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        shortcut.activated.connect(self.submit)
        self.animation = QVariantAnimation(self)
        self.animation.setStartValue(0.0)
        self.animation.setEndValue(1.0)
        self.animation.setDuration(REVEAL_MS)
        self.animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.animation.valueChanged.connect(self._frame)

    def make_option(self, text, index):
        button = QPushButton(text, self.content)
        button.setProperty('questionOption', True)
        button.setCheckable(True)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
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
        frame = 2 * self.body.frameWidth()
        available = max(ui_px(96), anchor.y() - CARD_GAP)
        # 先量"不出现滚动条"的那种宽度；放不下才把竖向滚动条的宽度也让出来
        # （宽度一变问题行就多折几行，所以顺序只能是这样，反过来会来回抖）。
        inner = max(40, width - frame)
        needed = self._measure(inner) + frame
        scrolls = needed > available
        if scrolls:
            inner = max(40, inner - self.scroll.verticalScrollBar().sizeHint().width())
            needed = self._measure(inner) + frame
        # 刚好放得下时把滚动条钉死为"不出现"：像素取整偶尔差一行，
        # AsNeeded 会让滚动条闪一下、顺带把正文挤窄。
        policy = (Qt.ScrollBarPolicy.ScrollBarAsNeeded if scrolls
                  else Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        if self.scroll.verticalScrollBarPolicy() != policy:
            self.scroll.setVerticalScrollBarPolicy(policy)
        self._anchor = anchor
        self._width = width
        self._height = min(needed, available)
        self._place()

    def _measure(self, inner):
        """内容在 `inner` 宽度下的自然高度（问题行会折行，所以必须按宽重量）。

        `QLabel` 开了 `wordWrap` 之后 `sizeHint().height()` 报的是**上次排版**
        那一版的行数——比真实需要少一行多（实测 322 vs 344）。按宽度要高度
        只能走 `heightForWidth`。
        """
        if self.content.width() != inner:
            self.content.setFixedWidth(inner)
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
        gap = round(CARD_GAP * self._progress)
        if self.body.width() != self._width:
            self.body.setFixedWidth(self._width)
        if self.body.height() != shown:
            self.body.setGeometry(0, 0, self._width, shown)
        self.setGeometry(self._anchor.x(), self._anchor.y() - gap - shown, self._width, shown)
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
        self._disposed = True
        self.animation.stop()
        self.hide()
        self.deleteLater()

    @property
    def answer_field(self):
        """自由说明的落点：直接内嵌在提问卡第四个选项下方。"""
        return self.other_input

    def eventFilter(self, watched, event):
        if watched is self.other_input and event.type() == QEvent.Type.FocusIn:
            if self.options.checkedId() < 0:
                self.other.setChecked(True)
            if self.options.checkedId() == -2:
                self.hint.setText(QUESTION_FREE_TEXT_HINT)
        return super().eventFilter(watched, event)

    def _on_other_text_changed(self, text):
        if text.strip() and self.options.checkedId() < 0:
            self.other.setChecked(True)
        self.update_submit()

    def details_focus(self):
        """点「其他 / 自由说明」后直接把光标交给卡片内的输入框。"""
        self.hint.setText(QUESTION_FREE_TEXT_HINT)
        field = self.answer_field
        field.setFocus(Qt.FocusReason.OtherFocusReason)
        field.setCursorPosition(len(field.text()))

    def update_submit(self, *_):
        if self._disposed:
            return
        typed = bool(self.answer_field.text().strip())
        self.submit_button.setEnabled(self.options.checkedId() >= 0 or typed)
        # 选了具体选项后，页脚回到"选择一项"的说法；只有"其他"才提示在卡片内输入。
        if self.options.checkedId() != -2:
            self.hint.setText(QUESTION_HINT)

    def keyPressEvent(self, event):
        index = event.key() - Qt.Key.Key_1
        if 0 <= index < len(self.option_buttons):
            self.option_buttons[index].click()
        elif index == len(self.option_buttons):
            self.other.click()
        elif event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self.submit_button.isEnabled():
            self.submit()
        elif self.forward_typing(event):
            return
        else:
            super().keyPressEvent(event)

    def forward_typing(self, event):
        """卡片拿到焦点时，直接打字就自动切到「其他 / 自由说明」并落在卡片内输入框。"""
        text = event.text()
        blocked = (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier
                   | Qt.KeyboardModifier.MetaModifier)
        if not text or not text.strip() or event.modifiers() & blocked:
            return False
        self.other.setChecked(True)
        field = self.answer_field
        field.setFocus(Qt.FocusReason.OtherFocusReason)
        QApplication.sendEvent(field, QKeyEvent(event.type(), event.key(), event.modifiers(), text))
        event.accept()
        return True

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
            return False
        return True

    def skip(self):
        w = self.owner
        if not self._can_submit():
            return
        reply, context = format_clarification_reply(self.question, skipped=True)
        self._submitted = True
        self.submit_button.setEnabled(False)
        self.skip_button.setEnabled(False)
        self.answer_field.clear()
        close_question(w)
        w._submit(reply, extra_context=context)

    def submit(self):
        w = self.owner
        if not self._can_submit():
            return
        selected = self.options.checkedId()
        details = self.answer_field.text().strip()
        if selected < 0 and not details:
            return
        reply, context = format_clarification_reply(
            self.question,
            choice_index=selected if selected >= 0 else None,
            details=details,
        )
        self._submitted = True
        self.submit_button.setEnabled(False)
        self.skip_button.setEnabled(False)
        self.answer_field.clear()
        close_question(w)
        w._submit(reply, extra_context=context)
