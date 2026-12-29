"""Real ask_user turns reach a selectable UI and resume the same task."""
import asyncio
import time

import pytest
from PySide6.QtTest import QTest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QApplication

from codepulse.agent import Agent
from codepulse.desktop.chat.desktop_clarification import (
    CARD_GAP, pending_question)
from codepulse.desktop.desktop_events import Finished, ModelEvent
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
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
    QApplication.processEvents()
    return window._clarification_card


def finish(window):
    window.messages.put(Finished())
    window._drain()
    QApplication.processEvents()


def settle(card):
    """等生长动效播完，几何才是最终值。"""
    deadline = time.monotonic() + 2
    while card.animation.state() == card.animation.State.Running and time.monotonic() < deadline:
        QTest.qWait(10)
    QApplication.processEvents()


def test_real_tool_opens_three_options_and_free_text_after_cleanup(window, monkeypatch):
    dialog = suspend(window, monkeypatch)
    assert dialog.isVisible() and not dialog.isWindow()
    # 卡片是浮在输入卡上方的一层，不是 `compose_layout` 里的第三条内容带。
    assert dialog.parentWidget() is window.stage
    # 卡片不顶掉输入框：它就在输入框正上方，输入框保持可见可用。
    assert window.composer.isVisible() and window.input.isVisible()
    settle(dialog)
    anchor = window.composer.mapTo(window.stage, QPoint(0, 0))
    assert dialog.geometry().bottom() < anchor.y()
    assert not window.busy
    assert len(dialog.option_buttons) == 3
    assert '自由说明' in dialog.other.text()
    assert not dialog.submit_button.isEnabled()
    assert dialog.skip_button.isVisible() and dialog.skip_button.text() == '跳过'
    assert not window.transcript.activity().header.isVisible()
    assert '等待你回答' not in window.transcript.activity().summary_toggle.text()
    assert not window.transcript.messages[-1].body.toPlainText().strip()
    assert pending_question(window.conversation).question == QUESTION['question']
    dialog.dismiss()
    assert window._clarification_card is None
    assert window.composer.isVisible()
    assert window._clarification_reopen.isVisible()
    assert not window.busy


# 模型没调 ask_user，直接在正文里写问题加编号候选（2026-11-18 用户那次「我还没
# 回复，对话就已经结束了」）。这一轮同样要停在等待态，卡片照样得给。
PROSE_QUESTION = ('先确认你想要的方向，再动手：\n\n'
                  'v7 的声音具体哪里不对？\n\n'
                  '1. 台词内容不对：说的不是那三句（推荐先确认）\n'
                  '2. 内容和语速基本对，但声音太小/含糊听不清\n'
                  '3. 声音听着不像画里的人，像外面配的旁白')


def suspend_in_prose(window, monkeypatch):
    monkeypatch.setattr(window, '_run_turn', lambda: None)
    window._begin_turn('v7 的声音不太对，帮我调一版')
    provider = Provider([[TextDelta(PROSE_QUESTION), StreamEnd()]])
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
    QApplication.processEvents()
    return window._clarification_card


def test_question_asked_in_prose_still_opens_the_card(window, monkeypatch):
    card = suspend_in_prose(window, monkeypatch)
    assert card is not None and card.isVisible()
    settle(card)
    assert not window.transcript.activity().header.isVisible()
    assert [message.role for message in window.conversation.history] == ['user', 'assistant']
    assert window.conversation.history[-1].content == PROSE_QUESTION
    assert len(card.option_buttons) == 3
    assert '台词内容不对' in card.option_buttons[0].text()
    card.option_buttons[0].click()
    assert card.submit_button.isEnabled()
    card.submit_button.click()
    assert window._clarification_card is None
    answer = window.conversation.history[-1].content
    assert answer.startswith('台词内容不对')
    assert '我的选择' not in answer
    assert 'v7 的声音具体哪里不对？' in window.conversation.history[-1].attachment_context
    assert pending_question(window.conversation) is None
    finish(window)


@pytest.mark.parametrize('choice,details', [(0, ''), (1, '只使用标准库'),
                                          (None, '做成局域网访问的网页')])
def test_selection_and_free_text_resume_same_conversation(window, monkeypatch, choice, details):
    dialog = suspend(window, monkeypatch)
    first_assistant = window.transcript.messages[-1]
    conversation, identity = window.conversation, window.session_id
    if choice is not None:
        dialog.option_buttons[choice].click()
    else:
        dialog.other.click()
        assert not dialog.submit_button.isEnabled()
    dialog.other_input.setText(details)
    assert dialog.submit_button.isEnabled()
    dialog.submit_button.click()
    assert window._clarification_card is None
    assert window.busy
    assert window.conversation is conversation and window.session_id == identity
    assert window.transcript.current.turn_head is first_assistant
    assert conversation.history[0].content.endswith('使用 Java')
    submitted = conversation.history[-1]
    answer = submitted.content
    assert QUESTION['question'] not in answer
    assert '我的选择' not in answer
    assert QUESTION['question'] in submitted.attachment_context
    if choice is not None:
        assert QUESTION['options'][choice]['label'] in answer
        assert QUESTION['options'][choice]['value'] in submitted.attachment_context
        if choice == 1:
            assert '(CLI)' not in answer and '（CLI）' not in answer
    else:
        assert answer == details
    if details:
        assert details in answer
    assert pending_question(conversation) is None
    assert len([message for message in conversation.history if message.role == 'user'
                and not message.tool_results]) == 2
    finish(window)
    assert first_assistant.activity.header.isVisible()
    assert not window.transcript.current.activity.header.isVisible()


def test_empty_or_later_answer_does_not_advance_the_model(window, monkeypatch):
    dialog = suspend(window, monkeypatch)
    length = len(window.conversation.history)
    dialog.other.click()
    dialog.other_input.setText('   ')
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
    settle(card)
    assert card.parentWidget() is window.stage
    assert window.compose_group.geometry().bottom() < window.stage.height()
    # 同宽、左右对齐、整张卡都在输入卡上方的可用空间里。
    anchor = window.composer.mapTo(window.stage, QPoint(0, 0))
    assert card.width() == window.composer.width()
    assert card.geometry().left() == anchor.x()
    assert card.geometry().top() >= 0
    assert anchor.y() - card.geometry().bottom() - 1 == CARD_GAP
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
    assert not window.transcript.activity().header.isVisible()


def test_background_team_report_does_not_answer_the_question(window, monkeypatch):
    suspend(window, monkeypatch)
    window._queue_team_message('队员检查已完成')
    assert not window.busy
    assert window._pending_team_messages == ['队员检查已完成']
    assert window._clarification_card.isVisible()


def test_card_matches_the_input_box_and_floats_above_it(window, monkeypatch):
    """卡片与输入框同宽、贴着输入框上沿长出来，且不占对话区的排版。"""
    placeholder = window.input.placeholderText()
    card = suspend(window, monkeypatch)
    # 浮层不占 `compose_layout` 的份额：输入卡自己就是整个输入区的全部高度。
    assert window.compose_group.height() == window.composer.height()
    settle(card)
    anchor = window.composer.mapTo(window.stage, QPoint(0, 0))
    assert card.width() == window.composer.width()
    assert card.geometry().left() == anchor.x()
    assert anchor.y() - card.geometry().bottom() - 1 == CARD_GAP
    assert card.height() > 0
    # 输入框不该被卡片挤矮：关掉卡片后高度一模一样。
    during = window.composer.height()
    card.dismiss()
    QApplication.processEvents()
    assert window.composer.height() == during
    assert window.input.placeholderText() == placeholder


def test_typing_on_the_card_hands_the_key_to_the_inline_other_input(window, monkeypatch):
    """卡片拿着焦点时用户一开口打字，自动选中第四项并落进卡片内输入框，不占底部主输入框。"""
    card = suspend(window, monkeypatch)
    card.setFocus()
    QTest.keyClick(card, Qt.Key.Key_W)
    assert card.other.isChecked()
    assert card.other_input.text() == 'w'
    assert window.input.toPlainText() == ''
    assert card.submit_button.isEnabled()


def test_free_text_option_puts_the_caret_straight_into_the_card_input(window, monkeypatch):
    """点「其他 / 自由说明」之后直接在卡片内打字，不动底部主输入框。"""
    from codepulse.desktop.chat.desktop_clarification import QUESTION_FREE_TEXT_HINT

    card = suspend(window, monkeypatch)
    QTest.mouseClick(card.other, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert QApplication.focusWidget() is card.other_input
    assert card.hint.text() == QUESTION_FREE_TEXT_HINT
    QTest.keyClick(card.other_input, Qt.Key.Key_W)
    assert card.other_input.text() == 'w'
    assert window.input.toPlainText() == ''
    # 换成具体选项后，页脚回到"选择一项"的说法。
    card.option_buttons[0].click()
    assert card.hint.text() != QUESTION_FREE_TEXT_HINT


def test_editing_a_note_keeps_exactly_one_selected_radio_and_submits_both(window, monkeypatch):
    from PySide6.QtGui import QInputMethodEvent
    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.desktop.theme.desktop_typography import ui_px

    card = suspend(window, monkeypatch)
    settle(card)
    choice = card.option_buttons[2]
    choice.click()
    choice.setFocus()
    event = QInputMethodEvent('', [])
    event.setCommitString('兼容旧系统')
    QApplication.sendEvent(choice, event)
    QApplication.processEvents()
    editor = card.other_input
    assert editor.hasFocus() and editor.text() == '兼容旧系统'
    assert card.options.checkedId() == 2 and not card.other.isChecked()
    assert '补充说明' in card.hint.text()

    # Verify the dots as painted, not only the logical QButtonGroup selection.
    def dot_color(row):
        image = row.grab().toImage()
        ratio = image.devicePixelRatio()
        return image.pixelColor(round((ui_px(12) + ui_px(14) / 2) * ratio), image.height() // 2)

    assert dot_color(choice) == theme.token_color('ink')
    assert dot_color(card.other) != theme.token_color('ink')
    editor.clear()
    QApplication.processEvents()
    assert editor.hasFocus() and card.options.checkedId() == 2
    QTest.keyClicks(editor, 'Windows')
    QTest.keyClick(editor, Qt.Key.Key_Return)
    assert window._clarification_card is None
    submitted = window.conversation.history[-1]
    assert '桌面应用' in submitted.content and 'Windows' in submitted.content
    assert 'GUI' in submitted.attachment_context and '兼容旧系统' not in submitted.attachment_context
    finish(window)


def test_inline_editor_stays_within_row_when_font_scale_changes(window, monkeypatch):
    from codepulse.desktop.theme import desktop_scaling, desktop_typography

    card = suspend(window, monkeypatch)
    settle(card)
    card.other.click()
    editor = card.other_input
    original = desktop_typography.ui_px(desktop_typography.BODY_SIZE)
    try:
        for size in (original, 18, original):
            desktop_scaling.apply_font_size(window, size)
            card.relayout()
            for text in ('', '希望支持 Windows 和 macOS', '桌面应用' * 100):
                editor.setText(text)
                QTest.qWait(20)
                assert editor.geometry().top() == 0
                assert editor.height() == card.other.height()
                cursor = editor.cursorRect().translated(editor.viewport().pos())
                assert 0 < cursor.top() and cursor.bottom() < card.other.height() - 1
                assert abs(cursor.center().y() - card.other.rect().center().y()) <= 2
                assert card.submit_button.isEnabled() == bool(text)
    finally:
        desktop_scaling.apply_font_size(window, original)


def test_heading_shows_where_this_question_sits_in_the_chain(window, monkeypatch):
    """单题追问直接以问题作抬头、不显示多余前缀和翻页控件，链式上限仍由 chain_position 追踪。"""
    from codepulse.desktop.chat.desktop_clarification import chain_position

    card = suspend(window, monkeypatch)
    assert card.heading.text() == QUESTION['question']
    assert not card.prev_button.isVisible()
    assert not card.page_label.isVisible()
    assert not card.next_button.isVisible()
    assert chain_position(window.conversation) == (1, 2)


def test_a_long_question_is_shortened_for_the_card():
    """模型把整段背景塞进 question 时，卡片只显示一句话，全文留在 tooltip。"""
    from codepulse.desktop.chat.desktop_clarification import QUESTION_TEXT_CHARS, short_question

    long = ('这一轮我需要确认三件事，逐条回答即可：1）视频要生成成多大的尺寸，横屏 1920×1080 '
            '还是竖屏 1080×1920；2）帧率用 24 还是 30；3）首帧图片已经在附件里，是否要作为固定首帧传入。')
    short = short_question(long)
    assert len(short) <= QUESTION_TEXT_CHARS + 1
    assert short.endswith('…')
    assert short_question('用哪个模型？') == '用哪个模型？'


def test_free_text_answer_comes_from_the_card_input_and_leaves_composer_alone(window, monkeypatch):
    window.input.setPlainText('主输入框里的草稿')
    card = suspend(window, monkeypatch)
    card.option_buttons[0].click()
    card.other_input.setText('标准库就行')
    assert card.submit_button.isEnabled()
    card.submit()
    assert card.answer_field is card.other_input
    assert card.other_input.text() == ''
    assert window.input.toPlainText() == '主输入框里的草稿'
    answer = window.conversation.history[-1].content
    assert 'Web' in answer and '标准库就行' in answer
    assert window._clarification_card is None
    finish(window)


def test_skip_button_submits_skip_and_keeps_same_turn(window, monkeypatch):
    card = suspend(window, monkeypatch)
    head = window.transcript.messages[-1]
    card.skip_button.click()
    assert window._clarification_card is None
    assert window.busy
    assert window.transcript.current.turn_head is head
    submitted = window.conversation.history[-1]
    assert submitted.content == '跳过，按推荐默认值继续'
    assert QUESTION['question'] not in submitted.content
    assert QUESTION['question'] in submitted.attachment_context
    finish(window)


def test_format_clarification_reply_keeps_bubble_clean_and_preserves_model_value():
    from codepulse.agent.decision import Clarification
    from codepulse.desktop.chat.desktop_clarification import format_clarification_reply

    question = Clarification.parse({
        'question': '请在弹出的浏览器窗口里登录你的头歌账号（账号密码由你本人输入）',
        'missing_information': '登录状态',
        'reason': '需要登录后继续访问作业页面',
        'options': [
            {'label': '我已完成登录，继续', 'value': 'logged_in'},
            {'label': '暂时取消任务', 'value': 'cancel'},
        ],
    })
    visible, context = format_clarification_reply(question, choice_index=0)
    assert visible == '我已完成登录，继续'
    assert 'logged_in' not in visible
    assert '我的选择' not in visible
    assert question.question in context
    assert 'value: logged_in' in context

    skip_visible, skip_context = format_clarification_reply(question, skipped=True)
    assert skip_visible == '跳过，按推荐默认值继续'
    assert question.question in skip_context


def test_clarification_reply_omits_time_edit_and_copy_footer(window, monkeypatch):
    """回答模型提问的用户气泡不显示时间、编辑、复制，只有发起该轮的首条消息保留页脚。"""
    card = suspend(window, monkeypatch)
    initial_user = window.transcript.messages[0]
    assert initial_user.footer.isVisible()
    assert initial_user.time_label.isVisible()
    assert initial_user.edit_button.isVisible()
    assert initial_user.copy_button.isVisible()

    card.option_buttons[0].click()
    card.submit_button.click()
    QApplication.processEvents()
    reply_user = [m for m in window.transcript.messages if m.role == 'user'][-1]
    assert reply_user is not initial_user
    assert not reply_user.footer_slot.isVisible()
    assert not reply_user.footer.isVisible()
    assert not reply_user.time_label.isVisible()
    assert not reply_user.edit_button.isVisible()
    assert not reply_user.copy_button.isVisible()
    finish(window)

    # 下一轮重新发起提问时，新的首条用户消息恢复显示时间、编辑、复制。
    window._begin_turn('开启新一轮任务')
    QApplication.processEvents()
    next_user = [m for m in window.transcript.messages if m.role == 'user'][-1]
    assert next_user is not reply_user
    assert next_user.footer_slot.isVisible()
    assert next_user.footer.isVisible()
    assert next_user.time_label.isVisible()
    assert next_user.edit_button.isVisible()
    assert next_user.copy_button.isVisible()
    finish(window)


def test_multi_question_card_switches_back_and_forth_and_submits_all_answers(window, monkeypatch):
    """一次多题追问在抬头显示 ‹ 1/2 ›，支持前后翻页调整各题回答后一次提交。"""
    batch = {
        'questions': [
            {
                'question': '用哪套语言方案？',
                'missing_information': '技术栈',
                'reason': '决定工程脚手架与构建方式。',
                'options': [
                    {'label': 'Java 17（推荐）', 'value': 'java17'},
                    {'label': 'Kotlin', 'value': 'kotlin'},
                ],
            },
            {
                'question': '数据持久化用什么？',
                'missing_information': '存储方案',
                'reason': '决定本地或数据库依赖。',
                'options': [
                    {'label': 'SQLite（推荐）', 'value': 'sqlite'},
                    {'label': 'JSON 文件', 'value': 'json'},
                ],
            },
        ],
    }
    monkeypatch.setattr(window, '_run_turn', lambda: None)
    window._begin_turn('帮我写一个图书管理系统')
    provider = Provider([[
        ToolCallComplete('question-batch', 'ask_user', batch),
        StreamEnd(stop_reason='tool_calls'),
    ]])
    agent = Agent(provider, new_default_registry(window.project), cwd=str(window.project),
                  permission_engine=PermissionEngine(window.project, user_dir=window.project / 'user'))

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

    card = window._clarification_card
    settle(card)
    assert card.heading is card.question_label
    assert card.prev_button.isVisible() and not card.prev_button.isEnabled()
    assert card.page_label.isVisible() and card.page_label.text() == '1/2'
    assert card.next_button.isVisible() and card.next_button.isEnabled()
    assert card.question_label.text() == '用哪套语言方案？'

    # Jumping over an unanswered item must leave a working route back to it.
    card.next_button.click()
    card.other.click()
    card.other_input.setText('临时答案')
    assert card.submit_button.isEnabled() and card.submit_button.text() == '返回未答题'
    card.submit_button.click()
    assert card.current_index == 0 and not card.hint.isVisible()
    card.next_button.click()
    assert card.other_input.text() == '临时答案' and card.hint.isVisible()
    card.other_input.clear()
    card.prev_button.click()

    # 选完第 1 题后主按钮变为「下一步」，点击直达第 2 题。
    card.option_buttons[0].click()
    assert card.submit_button.text() == '下一步'
    assert card.submit_button.isEnabled()
    card.submit_button.click()
    QApplication.processEvents()
    assert card.page_label.text() == '2/2'
    assert card.prev_button.isEnabled() and not card.next_button.isEnabled()
    assert card.submit_button.text() == '提交'
    assert not card.submit_button.isEnabled()
    assert card.question_label.text() == '数据持久化用什么？'

    # 第 2 题选「其他 / 自由说明」并输入；再切回第 1 题改选第 2 项。
    card.other.click()
    card.other_input.setText('内存存储即可')
    assert card.submit_button.isEnabled()
    card.prev_button.click()
    QApplication.processEvents()
    assert card.page_label.text() == '1/2'
    assert card.option_buttons[0].isChecked()
    card.option_buttons[1].click()

    # 切到第 2 题确认此前输入的自由说明完整保留，随后一次提交。
    card.next_button.click()
    QApplication.processEvents()
    assert card.other.isChecked()
    assert card.other_input.text() == '内存存储即可'
    assert card.submit_button.isEnabled()
    card.submit_button.click()

    assert window._clarification_card is None
    assert window.busy
    submitted = window.conversation.history[-1]
    assert 'Kotlin' in submitted.content and '内存存储即可' in submitted.content
    assert '问题 1：用哪套语言方案？' in submitted.attachment_context
    assert 'value: kotlin' in submitted.attachment_context
    assert '问题 2：数据持久化用什么？' in submitted.attachment_context
    assert '内存存储即可' in submitted.attachment_context
    finish(window)


@pytest.mark.parametrize('mode', ['dark', 'light'])
def test_clarification_card_surface_matches_composer_colors(qapp, mode):
    """弹窗底色与外框描边必须与输入框（composer）保持完全一致。"""
    from codepulse.desktop.chat.desktop_clarification import _ClarificationSurface
    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.glass.controls import LiquidPanel

    theme.set_theme(mode, app=qapp)
    surface = _ClarificationSurface()
    surface.resize(300, 120)
    composer = LiquidPanel(radius=22, strength=.8)
    composer.setObjectName('composer')
    composer.resize(300, 120)

    s_img = surface.grab().toImage()
    c_img = composer.grab().toImage()
    assert s_img.pixelColor(s_img.width() // 2, s_img.height() // 2) == c_img.pixelColor(c_img.width() // 2, c_img.height() // 2)
    assert s_img.pixelColor(s_img.width() // 2, 0) == c_img.pixelColor(c_img.width() // 2, 0)


@pytest.mark.parametrize('dpr', [1.0, 1.5])
def test_recommended_pill_is_symmetric_and_aligned_with_option_text(qapp, dpr):
    """「推荐」徽标上下左右留白对称，且与选项文本垂直对齐。"""
    from PySide6.QtGui import QColor, QImage, QPainter
    from codepulse.desktop.chat.desktop_clarification import ClarificationOptionButton
    from codepulse.desktop.theme import desktop_theme as theme

    theme.set_theme(theme.DARK, app=qapp)
    btn = ClarificationOptionButton('1', '粘在下面，你写成明文，立即生效（推荐）')
    btn.setChecked(True)
    w, h = 500, btn.heightForWidth(500)
    btn.resize(w, h)

    image = QImage(round(w * dpr), round(h * dpr), QImage.Format.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(dpr)
    image.fill(QColor('#1b1b1c'))
    with QPainter(image) as painter:
        btn.render(painter, QPoint(0, 0))

    # 选中行底色为 #2d2d2e，推荐胶囊底色为 canvas (#0e0e10)，边界内即胶囊范围。
    pill_xs = [x for x in range(round(200 * dpr), round(340 * dpr))
               if any(image.pixelColor(x, y).red() < 25 for y in range(2, image.height() - 2))]
    pill_ys = [y for y in range(2, image.height() - 2)
               if any(image.pixelColor(x, y).red() < 25 for x in range(min(pill_xs), max(pill_xs) + 1))]
    ink_xs = [x for x in range(min(pill_xs), max(pill_xs) + 1)
              if any(image.pixelColor(x, y).red() > 70 for y in range(min(pill_ys), max(pill_ys) + 1))]
    ink_ys = [y for y in range(min(pill_ys), max(pill_ys) + 1)
              if any(image.pixelColor(x, y).red() > 70 for x in range(min(pill_xs), max(pill_xs) + 1))]

    left_pad = min(ink_xs) - min(pill_xs)
    right_pad = max(pill_xs) - max(ink_xs)
    top_pad = min(ink_ys) - min(pill_ys)
    bottom_pad = max(pill_ys) - max(ink_ys)
    assert abs(left_pad - right_pad) <= 1
    assert abs(top_pad - bottom_pad) <= 1

    opt_ys = [y for y in range(2, image.height() - 2)
              if any(image.pixelColor(x, y).red() > 100 for x in range(round(38 * dpr), min(pill_xs) - 2))]
    opt_mid = (opt_ys[0] + opt_ys[-1]) / 2.0
    pill_mid = (min(pill_ys) + max(pill_ys)) / 2.0
    assert abs(opt_mid - pill_mid) <= 1.0 * dpr


def test_inline_other_input_caret_matches_prompt_edit_style_and_position(window, monkeypatch):
    """自由说明行内输入框复用了 PromptEdit 的 CaretLayer 光标样式与占位间距。"""
    from dataclasses import replace
    from PySide6.QtGui import QColor, QImage, QPainter

    orig_theme = window.preferences.theme
    window._apply_settings(replace(window.preferences, theme='dark'))
    try:
        card = suspend(window, monkeypatch)
        settle(card)
        card.other.click()
        QApplication.processEvents()
        editor = card.other_input
        editor.setFocus()
        editor._sync_content_inset()
        editor._measure_placeholder_ink()
        editor._restart_caret()
        QApplication.processEvents()

        assert editor.CARET_WIDTH == window.input.CARET_WIDTH
        assert editor.document().documentMargin() == window.input.document().documentMargin()
        dpr = max(1.0, editor.devicePixelRatioF() or 1.0)
        image = QImage(round(editor.width() * dpr), round(editor.height() * dpr),
                       QImage.Format.Format_ARGB32_Premultiplied)
        image.setDevicePixelRatio(dpr)
        image.fill(QColor('#1b1b1c'))
        with QPainter(image) as painter:
            editor.render(painter, QPoint(0, 0))

        caret_xs = sorted({x for y in range(image.height()) for x in range(round(12 * dpr))
                           if image.pixelColor(x, y).red() > 200})
        caret_ys = [y for y in range(image.height())
                    if any(image.pixelColor(x, y).red() > 200 for x in caret_xs)]
        text_xs = [x for y in range(image.height()) for x in range(max(caret_xs) + 1, round(24 * dpr))
                   if image.pixelColor(x, y).red() > 70]
        stroke_xs = [x for y in range(image.height()) for x in range(max(caret_xs) + 1, round(24 * dpr))
                     if image.pixelColor(x, y).red() > 90]
        text_ys = [y for y in range(image.height())
                   if any(image.pixelColor(x, y).red() > 70 for x in range(max(caret_xs) + 1, round(40 * dpr)))]

        # 光标条右侧不贴字，且与主笔画之间保留清晰间距，同时围绕文字垂直中线对称伸展。
        assert min(text_xs) > max(caret_xs)
        assert min(stroke_xs) - max(caret_xs) >= 2
        caret_mid = (caret_ys[0] + caret_ys[-1] + 1) / 2.0
        text_mid = (text_ys[0] + text_ys[-1] + 1) / 2.0
        assert abs(caret_mid - text_mid) <= 1.5 * dpr
        assert abs(text_mid - card.other.height() * dpr / 2) <= 1.5 * dpr
        assert caret_ys[0] > 0 and caret_ys[-1] < card.other.height() * dpr - 1
        assert caret_ys[0] < text_ys[0] and caret_ys[-1] > text_ys[-1]
    finally:
        window._apply_settings(replace(window.preferences, theme=orig_theme))


def test_multi_question_page_switch_paints_settled_geometry_without_flicker(window, qapp):
    """多题来回切换时首帧绘制就必须落在最终几何，禁止先画一帧虚高错位的字迹。"""
    from types import SimpleNamespace
    from PySide6.QtCore import QEvent, QObject
    from codepulse.desktop.chat.desktop_clarification import ClarificationCard, ClarificationOptionButton
    from codepulse.desktop.theme.desktop_typography import ui_px

    window.resize(1100, 720)
    window.show()
    QApplication.processEvents()

    question = SimpleNamespace(
        question='GitHub 配置就绪，PAT 怎么给？',
        reason='',
        options=[],
        questions=[
            SimpleNamespace(
                question='GitHub 配置就绪，PAT 怎么给？',
                reason='',
                options=[
                    {'label': '粘在下面，你写成明文，立即生效（推荐）'},
                    {'label': '我自己 setx GITHUB_PAT，然后重启 CodePulse'},
                    {'label': '先保持现状，以后再说'},
                ],
            ),
            SimpleNamespace(
                question='同步写入哪种默认权限范围？',
                reason='',
                options=[
                    {'label': '仅读取公开与当前项目仓库（推荐）'},
                    {'label': '允许读写当前项目 PR 与 Issue'},
                ],
            ),
        ],
    )
    window.conversation.history.append(SimpleNamespace(role='assistant', content=''))
    card = ClarificationCard(window, question)
    card._progress = 1.0
    card.relayout()
    card.show()
    QTest.qWait(30)
    QApplication.processEvents()

    bad_paints = []
    label_paints = []

    class PaintWatch(QObject):
        def eventFilter(self, obj, event):
            if event.type() != QEvent.Type.Paint:
                return False
            if obj is card.question_label:
                label_paints.append((card.current_index, obj.y(), card.content.height(), card.height()))
                if obj.y() > ui_px(18) or card.content.height() > card.height():
                    bad_paints.append(('question_label', obj.y(), card.content.height(), card.height()))
            elif isinstance(obj, ClarificationOptionButton) and card.isAncestorOf(obj):
                if obj.width() < card.content.width() - ui_px(64) or obj.geometry().bottom() > card.content.height():
                    bad_paints.append(('option', obj.geometry().getRect(), card.content.height()))
            return False

    watch = PaintWatch()
    qapp.installEventFilter(watch)
    try:
        for action in (card.next_button.click, card.prev_button.click, card.next_button.click, card.prev_button.click):
            action()
            QApplication.processEvents()
            QTest.qWait(30)
            QApplication.processEvents()
    finally:
        qapp.removeEventFilter(watch)
        card.dispose()
        QApplication.processEvents()

    assert label_paints, '切页期间未捕获到任何标题绘制事件'
    assert not bad_paints, f'切页首帧出现未落定的错位绘制: {bad_paints}'


def test_ask_user_keeps_preceding_checklist_visible_and_preserves_full_text_on_restore(window, monkeypatch):
    """模型在工具轮后先输出清单再同条消息调 ask_user 时，清单必须留在正文里可见，且历史恢复不丢失全文。"""
    from codepulse.conversation import Conversation
    from codepulse.history_window import ASSISTANT_PREVIEW_CHARS
    from codepulse.llm import ToolResultBlock, ToolUseBlock
    from codepulse.sessions import save_session

    monkeypatch.setattr(window, '_run_turn', lambda: None)
    window._begin_turn('把空间中的测试文件都给我清理了')
    (window.project / 'sample_test.py').write_text('# test\n', encoding='utf-8')
    checklist = (
        '扫描完成，以下是待清理清单：\n\n'
        '- sample_test.py（7 B）\n'
        '- shots_tmp/（10 个文件）\n\n'
        '确认后将逐项移入回收站。'
    )
    provider = Provider([
        [
            TextDelta('我先查看工作空间里的文件。'),
            ToolCallComplete('scan-1', 'find', {'pattern': '*.py', 'path': str(window.project)}),
            StreamEnd(stop_reason='tool_calls'),
        ],
        [
            TextDelta(checklist),
            ToolCallComplete('question-list', 'ask_user', {
                'question': '确认按上面清单把测试文件移入回收站吗？',
                'missing_information': '是否确认按清单清理',
                'reason': '删除操作需先确认清单。',
                'options': [
                    {'label': '确认，按清单全部清理（推荐）', 'value': '全部清理'},
                    {'label': '暂不清理', 'value': '暂不清理'},
                ],
            }),
            StreamEnd(stop_reason='tool_calls'),
        ],
    ])
    agent = Agent(provider, new_default_registry(window.project), cwd=str(window.project),
                  permission_engine=PermissionEngine(window.project, user_dir=window.project / 'user'))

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
    QApplication.processEvents()

    row = window.transcript.messages[-1]
    assert window._clarification_card is not None and window._clarification_card.isVisible()
    assert row.body.isVisible()
    assert '待清理清单' in row.body.toPlainText()
    assert 'sample_test.py' in row.body.toPlainText()
    assert not row.activity.header.isVisible()
    assert '我先查看工作空间里的文件' in row.activity.sealed_text()
    assert '待清理清单' not in row.activity.sealed_text()

    # 历史恢复（含超长清单超过 ASSISTANT_PREVIEW_CHARS）：正文仍可见且「查看全文」完整保留。
    long_checklist = '扫描完成，长清单开始。\n\n' + ('- tmp_item.png 123 B\n' * 700) + '\n长清单结尾确认。'
    assert len(long_checklist) > ASSISTANT_PREVIEW_CHARS
    conv = Conversation()
    conv.add_user('把空间中的测试文件都给我清理了')
    conv.add_assistant('先扫描目录。', tool_uses=[ToolUseBlock('scan-2', 'find', {'pattern': '*.png'})])
    conv.add_tool_results([ToolResultBlock('scan-2', 'tmp_item.png', False)])
    conv.add_assistant(long_checklist, tool_uses=[ToolUseBlock('ask-2', 'ask_user', {
        'question': '确认按上面清单清理吗？',
        'missing_information': '确认清理',
        'reason': '需确认清单。',
        'options': [{'label': '确认（推荐）', 'value': 'yes'}, {'label': '取消', 'value': 'no'}],
    })])
    conv.add_tool_results([ToolResultBlock('ask-2', '{"status":"needs_input"}', False)])
    conv.add_assistant('', turn_status='needs_input')
    sid = 'ask-user-long-checklist'
    save_session(str(window.project), sid, conv)
    window.new_chat()
    window._open_session_by_id(sid)
    QApplication.processEvents()

    restored_row = window.transcript.messages[-1]
    assert restored_row.body.isVisible()
    assert '长清单开始' in restored_row.body.toPlainText()
    assert restored_row.body_expand_button is not None
    assert restored_row._full_body_text == long_checklist
    assert '先扫描目录' in restored_row.activity.sealed_text()
    assert '长清单开始' not in restored_row.activity.sealed_text()
    assert restored_row.activity.has_sealed_text()
    assert '长清单结尾确认' in restored_row.copy_text()
    assert not restored_row.activity.header.isVisible()
    assert window._clarification_card is not None and window._clarification_card.isVisible()


def test_ask_user_prose_stays_visible_in_deferred_cold_history(window):
    """冷启动延迟渲染的历史回合中，ask_user 前置正文仍留在正文区，不计入过程封存。"""
    from codepulse.conversation import Conversation
    from codepulse.llm import ToolResultBlock, ToolUseBlock
    from codepulse.sessions import save_session

    conv = Conversation()
    conv.add_user('帮我清理测试文件')
    conv.add_assistant('先查一遍目录。', tool_uses=[ToolUseBlock('scan-0', 'find', {'pattern': '*'})])
    conv.add_tool_results([ToolResultBlock('scan-0', 'a.py', False)])
    conv.add_assistant('待确认清单：\n- a.py', tool_uses=[ToolUseBlock('ask-0', 'ask_user', {
        'question': '确认清理吗？',
        'missing_information': '确认清理',
        'reason': '需确认清单。',
        'options': [{'label': '确认（推荐）', 'value': 'yes'}, {'label': '取消', 'value': 'no'}],
    })])
    conv.add_tool_results([ToolResultBlock('ask-0', '{"status":"needs_input"}', False)])
    conv.add_assistant('', turn_status='needs_input')
    conv.add_user('确认（推荐）')
    # 追加足够多的后续消息，使第一轮落入 defer_before 冷历史区。
    for idx in range(10):
        conv.add_assistant(f'第 {idx} 步完成', tool_uses=[ToolUseBlock(f'run-{idx}', 'run', {'command': 'echo ok'})])
        conv.add_tool_results([ToolResultBlock(f'run-{idx}', '{"stdout":"ok","exit_code":0}', False)])
    conv.add_assistant('全部清理完成。')

    sid = 'ask-user-cold-history'
    save_session(str(window.project), sid, conv)
    window.new_chat()
    window._open_session_by_id(sid)
    QApplication.processEvents()

    first_assistant = next(m for m in window.transcript.messages if m.role == 'assistant')
    assert first_assistant.activity is not None
    assert first_assistant.activity._deferred_stream is not None
    assert first_assistant.body.isVisible()
    assert '待确认清单' in first_assistant.body.toPlainText()
    assert '先查一遍目录' in first_assistant.activity.sealed_text()
    assert '待确认清单' not in first_assistant.activity.sealed_text()
    assert first_assistant.activity.has_sealed_text()


def test_ask_user_keeps_opening_prompt_and_reply_quote_visible_live_and_restored(window, monkeypatch):
    """Multi-segment ask_user turns keep opening prose, muted question prompt + clock, and quoted user reply bubble."""
    from codepulse.agent import Event, ToolEvent, ToolPhase
    from codepulse.sessions import save_session
    from codepulse.tool import Result

    batch = {
        'questions': [
            {
                'question': '要清理哪些测试空间？',
                'missing_information': '清理范围',
                'reason': '区分全部测试空间与仅当前附带目录。',
                'options': [
                    {'label': '全部测试空间（推荐：Temp 24 个 + cpws_ 15 个）', 'value': 'all_test_spaces'},
                    {'label': '仅清理附带的 5 个目录', 'value': 'attached_only'},
                ],
            },
            {
                'question': '怎么处理这些测试空间？',
                'missing_information': '移除方式',
                'reason': '区分仅移出列表与删除磁盘文件。',
                'options': [
                    {'label': '只从空间列表移除（推荐，保留文件夹和聊天记录）', 'value': 'unlink_only'},
                    {'label': '连同磁盘目录一起移入回收站', 'value': 'trash_all'},
                ],
            },
        ],
    }
    opening = '我会先检查空间列表与这些测试目录的归属，确认清理范围后再向你核对处理方式。'
    monkeypatch.setattr(window, '_run_turn', lambda: None)
    window._begin_turn('帮我把这些测试空间去掉')
    (window.project / 'dummy.txt').write_text('x', encoding='utf-8')
    provider = Provider([[
        TextDelta(opening),
        ToolCallComplete('scan-1', 'find', {'pattern': '*.txt', 'path': str(window.project)}),
        ToolCallComplete('ask-batch', 'ask_user', batch),
        StreamEnd(stop_reason='tool_calls'),
    ]])
    agent = Agent(provider, new_default_registry(window.project), cwd=str(window.project),
                  permission_engine=PermissionEngine(window.project, user_dir=window.project / 'user'))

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
    QApplication.processEvents()

    first_assistant = window.transcript.messages[-1]
    assert first_assistant.activity is not None
    assert first_assistant.activity.sealed_text() == opening
    assert not first_assistant.body.toPlainText().strip()
    assert first_assistant.clarification_prompt is not None and first_assistant.clarification_prompt.isVisible()
    assert '1. 要清理哪些测试空间？' in first_assistant._clarification_prompt_text
    assert '2. 怎么处理这些测试空间？' in first_assistant._clarification_prompt_text
    assert first_assistant.clarification_prompt.toPlainText() == first_assistant._clarification_prompt_text

    card = window._clarification_card
    settle(card)
    card.option_buttons[0].click()
    card.submit_button.click()
    QApplication.processEvents()
    card.option_buttons[0].click()
    card.submit_button.click()
    QApplication.processEvents()

    reply_user = [m for m in window.transcript.messages if m.role == 'user'][-1]
    assert reply_user.clarification_quote is not None and reply_user.clarification_quote.isVisible()
    assert '1. 要清理哪些测试空间？' in reply_user.clarification_quote.text()
    assert '2. 怎么处理这些测试空间？' in reply_user.clarification_quote.text()
    assert '全部测试空间' in reply_user.body.toPlainText()
    assert first_assistant.clarification_prompt.isVisible()

    # Second segment runs after user answer and finishes the turn.
    resumed_opening = '已按你的选择只从空间列表移除全部测试空间，保留磁盘文件与聊天记录。'
    window.messages.put(ModelEvent(Event(text=resumed_opening)))
    window.messages.put(ModelEvent(Event(tool=ToolEvent('run-1', 'read', {'path': 'dummy.txt'}, ToolPhase.START))))
    window.messages.put(ModelEvent(Event(tool=ToolEvent('run-1', 'read', {'path': 'dummy.txt'}, ToolPhase.END, Result('x')))))
    window.messages.put(ModelEvent(Event(text='已从空间列表移除全部测试空间。', done=True, outcome='answered', stop_reason='end_turn')))
    window.conversation.add_assistant(resumed_opening, tool_uses=[])
    window.conversation.add_assistant('已从空间列表移除全部测试空间。', turn_status='answered')
    window.messages.put(Finished())
    window._drain()
    deadline = time.monotonic() + 3
    while window.busy and time.monotonic() < deadline:
        QTest.qWait(10)
    QApplication.processEvents()

    # Collapsed finished multi-segment turn still displays header, opening sentence, muted question, and quoted reply.
    assert first_assistant.activity.header.isVisible()
    assert first_assistant.activity.process_content.isHidden()
    assert first_assistant.activity._collapsed_opening is not None and first_assistant.activity._collapsed_opening.isVisible()
    assert first_assistant.activity._collapsed_opening.text() == opening
    assert first_assistant.clarification_prompt.isVisible()
    assert reply_user.clarification_quote.isVisible()

    # Expanding header shows full opening + tool batches while keeping question & quote visible.
    first_assistant.activity.summary_toggle.click()
    QApplication.processEvents()
    assert first_assistant.activity.process_content.isVisible()
    assert first_assistant.activity.timeline.batches[0].button.text() == '已完成 1 项操作'
    assert first_assistant.clarification_prompt.isVisible()
    assert reply_user.clarification_quote.isVisible()
    first_assistant.activity.summary_toggle.click()
    QApplication.processEvents()

    # Switching light -> dark keeps collapsed opening laid out & bright, and aligns clarification views at 0px margin.
    window.apply_theme('light')
    QApplication.processEvents()
    window.apply_theme('dark')
    QApplication.processEvents()
    collapsed = first_assistant.activity._collapsed_opening
    assert collapsed is not None and collapsed.isVisible()
    first_block = collapsed.document().firstBlock()
    assert first_block.layout().lineCount() >= 1
    first_frag = first_block.begin().fragment()
    assert first_frag.isValid() and first_frag.charFormat().foreground().color().lightness() > 180
    pm = collapsed._cached_browser_pixmap()
    assert pm is not None
    pm_img = pm.toImage()
    assert any(
        pm_img.pixelColor(x, y).alpha() > 20 and pm_img.pixelColor(x, y).lightness() > 180
        for y in range(pm_img.height()) for x in range(pm_img.width())
    )
    assert first_assistant.clarification_prompt.document().documentMargin() == 0
    assert reply_user.clarification_quote.document().documentMargin() == 0
    assert (
        first_assistant.clarification_prompt.mapTo(first_assistant.column, QPoint(0, 0)).x()
        == collapsed.mapTo(first_assistant.column, QPoint(0, 0)).x()
    )
    assert (
        reply_user.clarification_quote.mapTo(reply_user.user_bubble, QPoint(0, 0)).x()
        == reply_user.body.mapTo(reply_user.user_bubble, QPoint(0, 0)).x()
    )

    # Save & reopen restores opening, muted question prompt, and quoted user reply bubble.
    sid = 'clarification-full-flow-restore'
    save_session(str(window.project), sid, window.conversation)
    window.new_chat()
    window._open_session_by_id(sid)
    QApplication.processEvents()

    restored_head = next(m for m in window.transcript.messages if m.role == 'assistant')
    restored_reply = [m for m in window.transcript.messages if m.role == 'user'][-1]
    assert restored_head.activity is not None
    assert restored_head.activity._collapsed_opening is not None and restored_head.activity._collapsed_opening.isVisible()
    assert restored_head.activity._collapsed_opening.text() == opening
    assert restored_head.clarification_prompt is not None and restored_head.clarification_prompt.isVisible()
    assert '1. 要清理哪些测试空间？' in restored_head._clarification_prompt_text
    assert restored_reply.clarification_quote is not None and restored_reply.clarification_quote.isVisible()
    assert '1. 要清理哪些测试空间？' in restored_reply.clarification_quote.text()
    assert '2. 怎么处理这些测试空间？' in restored_reply.clarification_quote.text()


def test_inline_confirmation_prose_opens_clarification_card_and_resumes(window, monkeypatch):
    """模型在清单末尾仅用正文写「请回复确认：是 A，还是 B？确认后我会立刻处理。」时也应弹卡片等待确认。"""
    prose = (
        '核对完成，共找到 11 条测试会话。目前还没有删任何文件，删除属于不可逆操作。\n\n'
        '请回复确认：是直接永久删除，还是移入回收站（可恢复，更稳妥）？确认后我会立刻处理。'
    )
    monkeypatch.setattr(window, '_run_turn', lambda: None)
    window._begin_turn('帮我把这些测试会话都删了')
    provider = Provider([[TextDelta(prose), StreamEnd()]])
    agent = Agent(
        provider,
        new_default_registry(window.project),
        cwd=str(window.project),
        permission_engine=PermissionEngine(window.project, user_dir=window.project / 'user'),
    )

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
    QApplication.processEvents()

    card = window._clarification_card
    assert card is not None and card.isVisible()
    settle(card)
    assert len(card.option_buttons) == 2
    assert '直接永久删除' in card.option_buttons[0].text()
    assert '移入回收站（可恢复，更稳妥）' in card.option_buttons[1].text()
    card.option_buttons[1].click()
    card.submit_button.click()
    QApplication.processEvents()
    assert window._clarification_card is None
    assert window.busy
    reply_user = [m for m in window.transcript.messages if m.role == 'user'][-1]
    assert reply_user.clarification_quote is not None and reply_user.clarification_quote.isVisible()
    assert '移入回收站' in reply_user.body.toPlainText()
    finish(window)



