"""An inline question card in the composer; answering resumes the same task."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QButtonGroup, QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton,
    QVBoxLayout,
)

from codepulse.agent.decision import Clarification
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.font_catalog import UI_FONT_STACK_CSS


QUESTION_STYLE = """
QWidget { font-family:__QUESTION_FONT__; }
QFrame#clarificationCard { background:@sheet; border:1px solid @border; border-radius:16px; }
QLabel { background:transparent; border:none; color:@ink; font-size:14px; }
QLabel#clarificationHeading, QLabel#clarificationHint { color:@muted; font-size:12px; }
QLabel#clarificationQuestion { font-size:15px; font-weight:500; }
QPushButton[questionOption="true"] { text-align:left; color:@ink; background:transparent;
    border:1px solid @border; border-radius:8px; padding:7px 10px; font-size:14px; }
QPushButton[questionOption="true"]:hover { background:@hover; }
QPushButton[questionOption="true"]:checked { background:@selected; border-color:@ink_soft; }
QPushButton[questionOption="true"]:focus { border-color:@ink_soft; }
QPlainTextEdit#clarificationDetails { background:@field; color:@ink; font-size:14px;
    border:1px solid @border; border-radius:8px; padding:7px; }
QPlainTextEdit#clarificationDetails:focus { border-color:@ink_soft; }
QPushButton#clarificationSubmit { background:@ink; color:@canvas;
    border:none; border-radius:8px; padding:7px 14px; font-size:13px; }
QPushButton#clarificationSubmit:disabled { background:@selected; color:@muted; }
QPushButton#clarificationDismiss { color:@muted; background:transparent; border:none; padding:0; }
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
    window.compose_layout.insertWidget(window.compose_layout.indexOf(window.composer), card)
    window.composer.hide()
    card.show()
    window.compose_layout.invalidate()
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
        theme.style_widget(self, QUESTION_STYLE)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(7)
        header = QHBoxLayout()
        heading = QLabel('需要你的输入 · 1/1', self)
        heading.setObjectName('clarificationHeading')
        header.addWidget(heading)
        header.addStretch()
        later = QPushButton('×', self)
        later.setObjectName('clarificationDismiss')
        later.setFixedSize(22, 22)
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
        self.details = QPlainTextEdit(self)
        self.details.setObjectName('clarificationDetails')
        self.details.setPlaceholderText('告诉我你的想法，或补充所选项的要求…')
        self.details.setFixedHeight(55)
        layout.addWidget(self.details)
        actions = QHBoxLayout()
        self.hint = QLabel('选择选项或自由说明，提交后继续', self)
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
        self.details.textChanged.connect(self.update_submit)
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

    def details_focus(self):
        self.details.setFocus()

    def update_submit(self, *_):
        selected = self.options.checkedId()
        self.submit_button.setEnabled(selected >= 0 or bool(self.details.toPlainText().strip()))

    def keyPressEvent(self, event):
        index = event.key() - Qt.Key.Key_1
        if 0 <= index < len(self.option_buttons):
            self.option_buttons[index].click()
        elif index == len(self.option_buttons):
            self.other.click()
        elif event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self.submit_button.isEnabled():
            self.submit()
        else:
            super().keyPressEvent(event)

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
        details = self.details.toPlainText().strip()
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
        close_question(w)
        w._submit('\n'.join(parts))
