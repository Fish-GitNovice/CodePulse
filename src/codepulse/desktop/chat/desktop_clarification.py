"""An inline question card above the composer; answering resumes the same task.

布局口径（改这里之前先读）：

- 卡片是输入卡上方的一张**便签**，不是第二块面板：宽度封顶
  `QUESTION_CARD_WIDTH`，横向居中，下方始终留着正常的输入框。
- 它**不隐藏、不改高、不改样式**输入框：输入框仍是那个 `LiquidPanel`
  输入卡，自由说明就写在里面（`submit()` 从 `window.input` 取文本）。
- 卡片与输入框之间的间距就是 `compose_layout.spacing()`（6px），不加额外留白。
"""
from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QKeyEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QFrame, QHBoxLayout, QLabel, QPushButton,
    QSizePolicy, QVBoxLayout,
)

from codepulse.agent.decision import Clarification
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import ui_px
from codepulse.font_catalog import UI_FONT_STACK_CSS


# 卡片宽度封顶（设计像素）。输入卡是 780–900，这张便签 560，一眼就能看出
# 它是"输入框上方的小卡片"而不是又一块内容面板。
QUESTION_CARD_WIDTH = 560
QUESTION_INPUT_HINT = '写下你的回答，或补充所选项的要求…'

QUESTION_STYLE = """
QWidget { font-family:__QUESTION_FONT__; }
QFrame#clarificationCard { background:@sheet; border:1px solid @border; border-radius:12px; }
QLabel { background:transparent; border:none; color:@ink; font-size:13px; }
QLabel#clarificationHeading, QLabel#clarificationHint { color:@muted; font-size:11px; }
QLabel#clarificationQuestion { font-size:14px; font-weight:500; }
QPushButton[questionOption="true"] { text-align:left; color:@ink; background:transparent;
    border:1px solid @border; border-radius:7px; padding:5px 9px; font-size:13px; }
QPushButton[questionOption="true"]:hover { background:@hover; }
QPushButton[questionOption="true"]:checked { background:@selected; border-color:@ink_soft; }
QPushButton[questionOption="true"]:focus { border-color:@ink_soft; }
QPushButton#clarificationSubmit { background:@ink; color:@canvas;
    border:none; border-radius:7px; padding:5px 12px; font-size:12px; }
QPushButton#clarificationSubmit:disabled { background:@selected; color:@muted; }
QPushButton#clarificationDismiss { color:@muted; background:transparent; border:none;
    padding:0; font-size:13px; }
""".replace('__QUESTION_FONT__', UI_FONT_STACK_CSS)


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
            if question.render() == history[-1].content:
                return question
    return None


def close_question(window):
    changed = False
    for name in ('_clarification_card', '_clarification_reopen'):
        widget = getattr(window, name, None)
        if widget is not None:
            changed = True
            setattr(window, name, None)
            window.compose_layout.removeWidget(widget)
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
    # 输入框的占位提示临时换成"写答案"，关掉卡片后原样还回去。
    window._clarification_placeholder = window.input.placeholderText()
    window.input.setPlaceholderText(QUESTION_INPUT_HINT)
    layout = window.compose_layout
    layout.insertWidget(layout.indexOf(window.composer), card)
    layout.setAlignment(card, Qt.AlignmentFlag.AlignHCenter)
    # 输入框**不隐藏**：它就在卡片正下方，是自由说明的落点，也随时能改成
    # 普通的一条消息发出去（那条路径由 `send()` → `close_question` 兜住）。
    window.composer.show()
    card.show()
    layout.invalidate()
    window._layout_stage()
    if window._settings_dialog is None:
        card.setFocus()


class ClarificationCard(QFrame):
    def __init__(self, window, question):
        super().__init__(window.compose_group)
        self.owner = window
        self.question = question
        self.conversation = window.conversation
        self.identity = window.session_controller.identity
        self.message = window.conversation.history[-1]
        self._submitted = False
        self.setObjectName('clarificationCard')
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        # `_layout_stage` 按这个上限给固定宽度（窗口更窄时跟着变窄）。
        self.setMaximumWidth(ui_px(QUESTION_CARD_WIDTH))
        # 纵向必须"吃掉"布局里的余量：外层 `compose_layout` 的 sizeHint 比实际
        # 排版多出几像素，默认策略下这点余量会被**输入卡**吃掉，输入框凭空高 4px。
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        theme.style_widget(self, QUESTION_STYLE)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(6)
        header = QHBoxLayout()
        header.setSpacing(6)
        heading = QLabel('需要你的输入 · 1/1', self)
        heading.setObjectName('clarificationHeading')
        header.addWidget(heading)
        header.addStretch()
        later = QPushButton('×', self)
        later.setObjectName('clarificationDismiss')
        later.setFixedSize(18, 18)
        later.setToolTip('稍后回答')
        later.setAccessibleName('稍后回答')
        later.clicked.connect(self.dismiss)
        header.addWidget(later)
        layout.addLayout(header)
        title = QLabel(question.question, self)
        title.setObjectName('clarificationQuestion')
        title.setTextFormat(Qt.TextFormat.PlainText)
        title.setWordWrap(True)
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
        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.hint = QLabel('选择一项，或在下方输入框补充说明', self)
        self.hint.setObjectName('clarificationHint')
        self.hint.setWordWrap(True)
        actions.addWidget(self.hint, 1)
        self.submit_button = QPushButton('提交 ↑', self)
        self.submit_button.setObjectName('clarificationSubmit')
        self.submit_button.setEnabled(False)
        self.submit_button.clicked.connect(self.submit)
        actions.addWidget(self.submit_button)
        layout.addLayout(actions)
        self.options.buttonToggled.connect(self.update_submit)
        # 自由说明写在下面的输入框里，所以它一有字就让"提交"可用。
        window.input.textChanged.connect(self.update_submit)
        shortcut = QShortcut(QKeySequence('Ctrl+Return'), self)
        shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        shortcut.activated.connect(self.submit)

    def make_option(self, text, index):
        button = QPushButton(text, self)
        button.setProperty('questionOption', True)
        button.setCheckable(True)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.options.addButton(button, index)
        return button

    def sizeHint(self):
        """按内容实际需要报高度。

        `QFrame` 的默认 `sizeHint()` 在这张卡上比实际排版多出 4px（样式表边框被
        算了两遍）。多出来的高度会变成外层 `compose_layout` 的余量，被**输入卡**
        吃掉——卡片一出现，输入框就凭空高 4px。这里按内层布局的真实高度来报。
        """
        layout = self.layout()
        if layout is None:
            return super().sizeHint()
        size, frame = layout.sizeHint(), 2 * self.frameWidth()
        return QSize(size.width() + frame, size.height() + frame)

    @property
    def answer_field(self):
        """自由说明的落点：始终是下方那个正式的输入框。"""
        return self.owner.input

    def details_focus(self):
        self.answer_field.setFocus(Qt.FocusReason.OtherFocusReason)

    def update_submit(self, *_):
        typed = bool(self.answer_field.toPlainText().strip())
        self.submit_button.setEnabled(self.options.checkedId() >= 0 or typed)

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
        """卡片拿到焦点时，用户一开口打字就把这一下转给输入框。

        否则卡片占着焦点、`QPlainTextEdit` 收不到按键，用户会以为输入框坏了。
        """
        text = event.text()
        blocked = (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier
                   | Qt.KeyboardModifier.MetaModifier)
        if not text or not text.strip() or event.modifiers() & blocked:
            return False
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

    def submit(self):
        w = self.owner
        if self._submitted:
            return
        # A stale card must never send an answer into another task or turn.
        if (w.busy or w._input_locked or w.conversation is not self.conversation
                or w.session_controller.identity != self.identity
                or not w.conversation.history or w.conversation.history[-1] is not self.message):
            self.hint.setText('当前会话状态已改变，请回到对应会话后再回答。')
            return
        selected = self.options.checkedId()
        details = self.answer_field.toPlainText().strip()
        if selected < 0 and not details:
            return
        parts = [f'关于“{self.question.question}”：']
        if selected >= 0:
            option = self.question.options[selected]
            choice = option['label']
            if option['value'] != choice:
                choice += f"（{option['value']}）"
            parts.append(f'我的选择：{choice}')
        if details:
            parts.append(f'补充说明：{details}')
        self._submitted = True
        self.submit_button.setEnabled(False)
        # 这段文字已经变成答案，别让它在输入框里再被发一次。
        self.answer_field.clear()
        close_question(w)
        w._submit('\n'.join(parts))
