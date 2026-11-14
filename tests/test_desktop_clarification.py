"""Real ask_user turns reach a selectable UI and resume the same task."""
import asyncio
import time

import pytest
from PySide6.QtTest import QTest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from codepulse.agent import Agent
from codepulse.desktop.chat.desktop_clarification import pending_question, show_question
from codepulse.desktop.desktop_events import Finished, ModelEvent
from codepulse.llm import StreamEnd, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.sessions import load_session
from codepulse.tool import new_default_registry
from test_agent_decision import Provider
from test_desktop_model_settings import qapp, window  # noqa: F401


QUESTION = {
    'question': '要使用哪一种界面？',
    'missing_information': '界面形式',
    'reason': '现有需求未指定交互界面，需要据此选择入口。',
    'options': [
        {'label': 'Web 网页（推荐）', 'value': 'Web'},
        {'label': '命令行', 'value': 'CLI'},
        {'label': '桌面应用', 'value': 'GUI'},
    ],
}


def suspend(window, monkeypatch):
    monkeypatch.setattr(window, '_run_turn', lambda: None)
    window._begin_turn('帮我写一个图书管理系统，使用 Java')
    provider = Provider([[
        ToolCallComplete('question-1', 'ask_user', QUESTION),
        StreamEnd(stop_reason='tool_calls'),
    ]])
    agent = Agent(provider, new_default_registry(window.project), cwd=str(window.project),
                  permission_engine=PermissionEngine(window.project, user_dir=window.project/'user'))

    async def collect():
        return [event async for event in agent.run(window.conversation)]

    events = asyncio.run(collect())
    assert events[-1].outcome == 'needs_input'
    for event in events:
        window.messages.put(ModelEvent(event))
    window.messages.put(Finished())
    window._drain()
    deadline = time.monotonic() + 3
    while window.busy and time.monotonic() < deadline:
        QTest.qWait(10)
    assert not window.busy
    return window._clarification_card


def finish(window):
    window.messages.put(Finished())
    window._drain()
    QApplication.processEvents()


def test_real_tool_opens_three_options_and_free_text_after_cleanup(window, monkeypatch):
    dialog = suspend(window, monkeypatch)
    assert dialog.isVisible() and not dialog.isWindow()
    assert dialog.parentWidget() is window.compose_group
    # 卡片不顶掉输入框：它就在输入框正上方，输入框保持可见可用。
    assert window.composer.isVisible() and window.input.isVisible()
    assert dialog.geometry().bottom() < window.composer.geometry().top()
    assert not window.busy
    assert len(dialog.option_buttons) == 3
    assert '自由说明' in dialog.other.text()
    assert not dialog.submit_button.isEnabled()
    assert '等待你回答' in window.transcript.activity().summary_toggle.text()
    assert pending_question(window.conversation).question == QUESTION['question']
    dialog.dismiss()
    assert window._clarification_card is None
    assert window.composer.isVisible()
    assert window._clarification_reopen.isVisible()
    assert not window.busy


@pytest.mark.parametrize('choice,details', [(0, ''), (1, '只使用标准库'),
                                          (None, '做成局域网访问的网页')])
def test_selection_and_free_text_resume_same_conversation(window, monkeypatch, choice, details):
    dialog = suspend(window, monkeypatch)
    conversation, identity = window.conversation, window.session_id
    if choice is not None:
        dialog.option_buttons[choice].click()
    else:
        dialog.other.click()
        assert not dialog.submit_button.isEnabled()
    window.input.setPlainText(details)
    assert dialog.submit_button.isEnabled()
    dialog.submit_button.click()
    assert window._clarification_card is None
    assert window.busy
    assert window.conversation is conversation and window.session_id == identity
    assert conversation.history[0].content.endswith('使用 Java')
    answer = conversation.history[-1].content
    assert QUESTION['question'] in answer
    if choice is not None:
        assert QUESTION['options'][choice]['label'] in answer
    if details:
        assert details in answer
    assert pending_question(conversation) is None
    assert len([message for message in conversation.history if message.role == 'user'
                and not message.tool_results]) == 2
    finish(window)


def test_empty_or_later_answer_does_not_advance_the_model(window, monkeypatch):
    dialog = suspend(window, monkeypatch)
    length = len(window.conversation.history)
    dialog.other.click()
    window.input.setPlainText('   ')
    dialog.submit()
    assert len(window.conversation.history) == length
    assert not window.busy
    dialog.dismiss()
    window._clarification_reopen.click()
    assert window._clarification_card.isVisible()
    assert not window.busy


@pytest.mark.parametrize('width,mode', [(940, 'light'), (1280, 'dark')])
def test_card_stays_in_composer_bounds_and_keyboard_answer_resumes(window, monkeypatch, width, mode):
    card = suspend(window, monkeypatch)
    window.resize(width, 640)
    window.apply_theme(mode)
    QTest.qWait(30)
    assert card.parentWidget() is window.compose_group
    assert window.compose_group.geometry().bottom() < window.stage.height()
    assert card.width() <= window.stage.width()
    card.setFocus()
    QTest.keyClick(card, Qt.Key.Key_1)
    assert card.option_buttons[0].isChecked()
    QTest.keyClick(card, Qt.Key.Key_Return)
    assert window.busy and window.composer.isVisible()
    assert window._clarification_card is None
    finish(window)


def test_new_chat_closes_question_without_sending_it_to_other_task(window, monkeypatch):
    dialog = suspend(window, monkeypatch)
    dialog.option_buttons[0].click()
    window.new_chat()
    assert window._clarification_card is None
    assert not window.conversation.history
    assert not window.busy


def test_manual_message_closes_question_and_continues(window, monkeypatch):
    suspend(window, monkeypatch)
    window.input.setPlainText('Web，用 SQLite，继续实现')
    window.send()
    assert window._clarification_card is None
    assert window.busy
    assert window.conversation.history[-1].content == 'Web，用 SQLite，继续实现'
    finish(window)


def test_stale_turn_and_double_submission_are_rejected(window, monkeypatch):
    dialog = suspend(window, monkeypatch)
    dialog.option_buttons[0].click()
    window.session_controller.prepare_turn()
    length = len(window.conversation.history)
    dialog.submit()
    assert len(window.conversation.history) == length
    assert not window.busy
    assert '状态已改变' in dialog.hint.text()


def test_waiting_question_restores_from_saved_tool_history(window, monkeypatch):
    dialog = suspend(window, monkeypatch)
    identity = window.session_id
    window.session_controller.save()
    dialog.dismiss()
    _, restored = load_session(str(window.project), identity)
    assert pending_question(restored).options == pending_question(window.conversation).options
    window.new_chat()
    item = next(window.sessions_box.item(i) for i in range(window.sessions_box.count())
                if window.sessions_box.item(i).data(256) == identity)
    window._open_selected_session(item)
    QTest.qWait(50)
    assert window._clarification_card.isVisible()
    assert '等待你回答' in window.transcript.activity().summary_toggle.text()


def test_background_team_report_does_not_answer_the_question(window, monkeypatch):
    suspend(window, monkeypatch)
    window._queue_team_message('队员检查已完成')
    assert not window.busy
    assert window._pending_team_messages == ['队员检查已完成']
    assert window._clarification_card.isVisible()


def test_card_is_a_compact_note_that_keeps_the_input_box_in_place(window, monkeypatch):
    """卡片是输入框上方的一张便签：宽度封顶、居中，输入框照常在它下面且尺寸不变。"""
    from codepulse.desktop.chat.desktop_clarification import QUESTION_CARD_WIDTH
    from codepulse.desktop.theme.desktop_typography import ui_px

    placeholder = window.input.placeholderText()
    card = suspend(window, monkeypatch)
    group = window.compose_group.geometry()
    assert window.composer.isVisible() and window.input.isVisible()
    assert card.width() <= ui_px(QUESTION_CARD_WIDTH)
    # 便签不能长成第二块面板：高度也得收住（四个选项 + 页脚）。
    assert card.height() < ui_px(QUESTION_CARD_WIDTH) * .55
    assert card.geometry().bottom() + 1 + window.compose_layout.spacing() == \
        window.composer.geometry().top()
    assert abs(card.geometry().left() - (group.width() - card.geometry().right() - 1)) <= 1
    assert window.composer.width() == group.width()
    # 输入框不该被卡片挤矮：关掉卡片后高度一模一样。
    during = window.composer.height()
    card.dismiss()
    QApplication.processEvents()
    assert window.composer.height() == during
    assert window.input.placeholderText() == placeholder


def test_typing_on_the_card_hands_the_key_to_the_input_box(window, monkeypatch):
    """卡片拿着焦点时用户一开口打字，这一下必须落到下面的输入框里。"""
    card = suspend(window, monkeypatch)
    card.setFocus()
    QTest.keyClick(card, Qt.Key.Key_W)
    assert window.input.toPlainText() == 'w'
    assert card.submit_button.isEnabled()


def test_free_text_answer_comes_from_the_input_box_and_is_cleared(window, monkeypatch):
    card = suspend(window, monkeypatch)
    card.option_buttons[0].click()
    window.input.setPlainText('标准库就行')
    assert card.submit_button.isEnabled()
    card.submit()
    assert card.answer_field is window.input
    assert window.input.toPlainText() == ''
    answer = window.conversation.history[-1].content
    assert 'Web' in answer and '标准库就行' in answer
    assert window._clarification_card is None
    finish(window)
