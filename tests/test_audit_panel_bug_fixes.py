"""Regression tests for chat, sidebar, right-panel, and status-toast bug fixes."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QInputMethodEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.agent.decision import Clarification
from codepulse.conversation import Conversation
from codepulse.desktop import desktop_glass
from codepulse.desktop.chat.desktop_activity import ActivityThought, RowTitle
from codepulse.desktop.chat.desktop_chat import ChatMessage
from codepulse.desktop.chat.desktop_clarification import ClarificationCard
from codepulse.desktop.chat.desktop_pending_messages import PendingMessage
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.workspace.desktop_artifacts import open_artifact
from codepulse.hook import Event as HookEvent
from codepulse.sessions import new_session_id, rename_session, save_session


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    providers = [
        SimpleNamespace(name="local", model="test-model"),
        SimpleNamespace(name="other", model="other-model"),
    ]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    monkeypatch.setattr("codepulse.skills.catalog.Path.home", lambda: tmp_path / "home")
    client = desktop_glass.SilverDesktopApp(tmp_path)
    client.show()
    qapp.processEvents()
    QTest.qWait(40)
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()


def test_history_navigation_resets_after_send_and_on_edit(window, monkeypatch):
    monkeypatch.setattr(window, "_launch_turn", lambda *a, **k: None)
    window.input.setPlainText("第一条消息")
    window.send()
    window.busy = False

    # Recall history[0], then send it again (previously left _history_index == 0).
    QTest.keyClick(window.input, Qt.Key.Key_Up)
    assert window.input.toPlainText() == "第一条消息"
    window.send()
    window.busy = False

    # Type a brand-new draft and press Up: must recall history AND keep the new draft on Down.
    window.input.setPlainText("新输入的问题")
    QTest.keyClick(window.input, Qt.Key.Key_Up)
    assert window.input.toPlainText() == "第一条消息"
    QTest.keyClick(window.input, Qt.Key.Key_Down)
    assert window.input.toPlainText() == "新输入的问题"


def test_clarification_submit_and_skip_keep_card_when_submit_fails(window, monkeypatch):
    window.conversation.add_assistant("1. 选 A\n2. 选 B")
    question = Clarification.parse({
        "question": "用哪个方案？",
        "missing_information": "具体方案",
        "reason": "需要先确定方向",
        "options": [
            {"label": "方案 A", "value": "a"},
            {"label": "方案 B", "value": "b"},
        ],
    })
    window._clarification_card = None
    card = ClarificationCard(window, question)
    window._clarification_card = card
    card.show()
    card.other.setChecked(True)
    card._sync_other_inline()
    card.other_input.setText("自定义说明")

    monkeypatch.setattr(window, "_submit", lambda *a, **k: False)
    card.submit()
    assert window._clarification_card is card
    assert not card._disposed
    assert card.other_input.text() == "自定义说明"
    assert card.submit_button.isEnabled()
    assert card.skip_button.isEnabled()

    card.skip()
    assert window._clarification_card is card
    assert not card._disposed
    assert card.skip_button.isEnabled()


def test_prompt_gate_shows_toast_and_preserves_typing_during_wait(window, monkeypatch):
    monkeypatch.setattr(window.session_runs, "start_gate", lambda *a, **k: None)
    monkeypatch.setattr(window.session_runs, "current", lambda: None)
    monkeypatch.setattr(window.session_runs, "finished", lambda: None)
    monkeypatch.setattr(window, "_prompt_gate_events", lambda: (HookEvent.USER_PROMPT_SUBMIT,))

    window.input.setPlainText("旧草稿")
    window.send()
    assert window.status_toast.isVisible()
    assert "正在检查提示词策略" in window.status_toast._text

    # User continues typing while policy check runs.
    window.input.setPlainText("等待期间新打的字")
    window._finish_prompt_gate(SimpleNamespace(blocked_result=lambda: "Blocked by policy"))
    assert window.input.toPlainText() == "等待期间新打的字"
    assert any(m.text == "旧草稿" and m.kind == "held" for m in window._pending_prompt_queue)
    assert not window.status_toast.isVisible()


def test_prompt_gate_staged_branch_preserves_extra_context_and_include_attachments(window, monkeypatch):
    staged = PendingMessage("staged", {"a.txt": "alpha"}, {})
    gate = SimpleNamespace(gate={"staged_message": staged})
    monkeypatch.setattr(window.session_runs, "current", lambda: gate)
    monkeypatch.setattr(window.session_runs, "finished", lambda: None)
    window._pending_prompt = ("clarify", "", False, "结构化回答上下文", {}, {})

    calls = []
    monkeypatch.setattr(
        window,
        "_begin_turn",
        lambda prompt, **kwargs: calls.append((prompt, kwargs)) or True,
    )
    window._finish_prompt_gate(None)
    assert calls == [(
        "clarify",
        {"include_attachments": False, "extra_context": "结构化回答上下文"},
    )]


def test_slash_paths_and_spaced_slash_send_as_normal_messages(window, monkeypatch):
    submitted = []
    dispatched = []
    monkeypatch.setattr(window, "_submit", lambda prompt, **k: submitted.append(prompt) or True)
    monkeypatch.setattr(window, "_dispatch_command", lambda prompt: dispatched.append(prompt))

    for text in ("/etc/hosts 是什么", "/usr/local/bin 这个路径", "/ 空格开头", "// 注释"):
        window.input.setPlainText(text)
        window.send()

    assert submitted == ["/etc/hosts 是什么", "/usr/local/bin 这个路径", "/ 空格开头", "// 注释"]
    assert dispatched == []

    window.input.setPlainText("/nope")
    window.send()
    assert dispatched == ["/nope"]


def test_tab_completion_only_replaces_leading_slash_token(window):
    # Single bare token completes even if setPlainText left cursor at 0
    window.input.setPlainText("/comp")
    assert window.input._complete_command() is True
    assert window.input.toPlainText() == "/compact "

    # With trailing text, cursor mid-word or at end of prose must not overwrite
    window.input.setPlainText("/comp 保留这段正文")
    cursor = window.input.textCursor()
    cursor.setPosition(2)  # mid-word "/co|mp 保留这段正文"
    window.input.setTextCursor(cursor)
    assert window.input._complete_command() is False
    assert window.input.toPlainText() == "/comp 保留这段正文"

    cursor.setPosition(len("/comp 保留这段正文"))
    window.input.setTextCursor(cursor)
    assert window.input._complete_command() is False
    assert window.input.toPlainText() == "/comp 保留这段正文"

    # Cursor right after "/comp" completes only the slash token, keeping trailing text
    cursor.setPosition(5)
    window.input.setTextCursor(cursor)
    assert window.input._complete_command() is True
    assert window.input.toPlainText() == "/compact 保留这段正文"


def test_clarification_card_and_option_forward_ime_composition(window):
    window.conversation.add_assistant("1. 选 A")
    question = Clarification.parse({
        "question": "选哪个？",
        "missing_information": "选项",
        "reason": "确认输入法可用",
        "options": [
            {"label": "A", "value": "a"},
            {"label": "B", "value": "b"},
        ],
    })
    card = ClarificationCard(window, question)
    window._clarification_card = card
    card.show()
    QApplication.processEvents()

    assert card.testAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled)
    assert card.inputMethodQuery(Qt.InputMethodQuery.ImEnabled) is True
    assert card.inputMethodQuery(Qt.InputMethodQuery.ImCursorRectangle) is not None

    event = QInputMethodEvent("", [])
    event.setCommitString("中文说明")
    QApplication.sendEvent(card.option_buttons[0], event)
    assert card.other.isChecked()
    assert card.other_input.isVisible()
    assert card.other_input.text() == "中文说明"


def test_send_pending_message_failure_preserves_draft_and_handles_none(window, monkeypatch):
    msg = PendingMessage("待发消息", {}, {}, kind="queued")
    window._pending_prompt_queue.append(msg)
    window._sync_pending_messages()
    window.input.setPlainText("")

    # _submit returns None (e.g. unexpected guard) -> message must return to queue
    with monkeypatch.context() as m:
        m.setattr(window, "_submit", lambda *a, **k: None)
        window._send_pending_message(msg)
    assert msg in window._pending_prompt_queue
    assert window.input.toPlainText() == ""

    # Real _submit fails due to missing provider -> message returns to queue, old draft stays intact
    window.providers = []
    window.input.setPlainText("正在输入的草稿")
    monkeypatch.setattr(window, "open_settings", lambda *a, **k: None)
    window._send_pending_message(msg)
    assert msg in window._pending_prompt_queue
    assert window.input.toPlainText() == "正在输入的草稿"


def test_send_pending_message_failure_preserves_queue_order(window, monkeypatch):
    m1 = PendingMessage("第一条", {}, {}, kind="queued")
    m2 = PendingMessage("第二条", {}, {}, kind="queued")
    m3 = PendingMessage("第三条", {}, {}, kind="queued")
    window._pending_prompt_queue.extend([m1, m2, m3])
    window._sync_pending_messages()

    monkeypatch.setattr(window, "_submit", lambda *a, **k: False)
    window._send_pending_message(m2)
    assert list(window._pending_prompt_queue) == [m1, m2, m3]

    window._send_pending_message(m3)
    assert list(window._pending_prompt_queue) == [m1, m2, m3]


def test_edit_probe_finished_checks_expected_conv_before_history_lookup(window):
    conv_old = Conversation()
    conv_old.add_user("first")
    conv_old.add_assistant("reply")
    conv_old.add_user("third")
    conv_short = Conversation()
    window.conversation = conv_short

    window._edit_probe = (object(), 2, "third", [], "recall", conv_old)
    window._edit_probe_finished(("edit_probe", 0, (None, []), None))
    assert window.conversation is conv_short


def test_edit_pending_message_preserves_active_message_edit_draft(window):
    window.conversation.add_user("历史第一条")
    row = window._start_message("user", "历史第一条", history_index=0)
    window.input.setPlainText("原输入框草稿")
    window._attached_files["orig.txt"] = "orig"
    window._enter_message_edit(row, "历史第一条", [])
    window.input.setPlainText("改到一半的历史消息")

    queued = PendingMessage("队列里的消息", {}, {}, kind="queued")
    window._pending_prompt_queue.append(queued)
    window._sync_pending_messages()

    window._edit_pending_message(queued)
    assert window.input.toPlainText() == "队列里的消息"
    held_texts = [m.text for m in window._pending_prompt_queue if m.kind == "held"]
    assert "原输入框草稿" in held_texts
    assert "改到一半的历史消息" in held_texts


def test_begin_turn_with_missing_provider_leaves_no_empty_assistant_row(window, monkeypatch):
    window.providers = []
    monkeypatch.setattr(window, "open_settings", lambda *a, **k: None)
    before_hist = len(window.conversation.history)
    before_rows = len(window.transcript.messages)
    assert window._begin_turn("你好") is False
    assert len(window.conversation.history) == before_hist
    assert len(window.transcript.messages) == before_rows


def test_sidebar_updates_projects_in_place_without_rebuilding(window, monkeypatch):
    conv = Conversation()
    conv.add_user("hello")
    sid = new_session_id()
    save_session(str(window.project), sid, conv, title="原标题")
    window._refresh_sessions()

    nav = window.sidebar_navigation
    listing = nav.project_lists[window.project]
    monkeypatch.setattr(nav, "_rebuild_projects", lambda *a, **k: pytest.fail("should update in place"))
    rename_session(window.project, sid, "新标题")
    window._refresh_sessions()
    assert nav.project_lists[window.project] is listing
    assert listing.item(0).text() == "新标题"


def test_new_chat_in_project_skips_restoring_previous_session(window, monkeypatch, tmp_path):
    other = tmp_path / "other-proj"
    other.mkdir()
    window.project_registry.add(other)
    restored = []
    monkeypatch.setattr(window._project_switch, "_restore_project_view", lambda: restored.append(True))
    window.sidebar_navigation.new_chat_in_project(other)
    assert restored == []
    assert window.project == other.resolve()
    assert window.conversation.history == []


def test_changes_empty_state_shows_header_when_requested(window):
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.show_changes()
    QApplication.processEvents()
    workspace.change_prompt.set_state("暂无文件变更", show_header=True)
    assert not workspace.change_prompt.header.isHidden()
    workspace.change_prompt.set_state("从左侧选择文件查看差异", show_header=False)
    assert workspace.change_prompt.header.isHidden()


def test_missing_artifact_and_deleted_change_show_status_toast(window, tmp_path):
    missing = tmp_path / "gone.txt"
    open_artifact(window.file_workspace, missing)
    assert window.status_toast.isVisible()
    assert "文件已移动或删除" in window.status_toast._text

    window.status_toast.hide()
    window.file_workspace.set_open(True)
    window.file_workspace.change_rows = [("deleted.py", 0, 1, "")]
    window.file_workspace._open_change_row(0)
    assert window.status_toast.isVisible()
    assert "该文件已删除" in window.status_toast._text


def test_terminal_clears_worker_on_finish_and_restarts_on_reshow(window, monkeypatch):
    workspace = window.file_workspace
    workspace.set_open(True)
    terminal = workspace.terminal_page
    started = []
    monkeypatch.setattr(terminal, "start", lambda: started.append(True))
    workspace.open_terminal()
    QTest.qWait(30)
    assert len(started) == 1

    fake_worker = SimpleNamespace(cleanup_done=SimpleNamespace(is_set=lambda: True))
    terminal.worker = fake_worker
    terminal.process = object()
    terminal._finished(fake_worker, "")
    assert terminal.worker is None
    assert terminal.process is None

    workspace.show_changes()
    QTest.qWait(20)
    workspace.open_terminal()
    QTest.qWait(30)
    assert len(started) == 2


def test_single_arg_set_status_shows_toast_for_non_ambient_notices(window):
    window._set_status("请至少保留或配置一个模型提供商。")
    assert window.status_toast.isVisible()
    assert "模型提供商" in window.status_toast._text

    window.status_toast.hide()
    window._set_status("回复已结束，正在收尾")
    assert window.status_toast.isVisible()
    window.total_input_tokens = 100
    window.total_output_tokens = 20
    window._set_status("")
    assert not window.status_toast.isVisible()
    window._set_status(window._usage_text())
    assert not window.status_toast.isVisible()


def test_activity_thought_toggle_matches_row_title_typography(qapp):
    for sz in (14, 16):
        typography.set_ui_font_size(sz)
        prefs = SimpleNamespace(
            chat_font_size=sz, chat_font_family="", show_elapsed=True,
            stream_animation=False, theme="dark", wallpaper_effects_enabled=False,
        )
        msg = ChatMessage("assistant", "CodePulse", appearance=prefs)
        msg.apply_appearance(prefs)
        activity = msg.add_activity()
        thought = ActivityThought(activity.process_content, font=activity._reasoning_font)
        row_title = RowTitle(activity.process_content)
        expected = sz - 1
        assert row_title.verb_font.pixelSize() == expected
        assert thought.toggle.label_font.pixelSize() == expected
        assert thought.toggle._preview_font().pixelSize() == expected
    typography.set_ui_font_size(14)


def test_user_bubble_has_balanced_vertical_ink_padding(qapp):
    typography.set_ui_font_size(14)
    prefs = SimpleNamespace(
        chat_font_size=14, chat_font_family="", show_elapsed=True,
        stream_animation=False, theme="dark", wallpaper_effects_enabled=False,
    )
    msg = ChatMessage("user", "你", appearance=prefs)
    msg.apply_appearance(prefs)
    msg.append("这个项目怎么样", "user")
    msg.set_width(700)
    msg.show()
    qapp.processEvents()

    bubble = msg.user_bubble
    assert 30 <= bubble.height() <= 38
    img = bubble.grab().toImage()
    dpr = img.devicePixelRatio() or 1.0
    bg = img.pixelColor(int(bubble.width() * dpr // 2), int(2 * dpr))
    ink_rows = [
        y for y in range(img.height())
        if any(
            abs(img.pixelColor(x, y).red() - bg.red()) > 20
            for x in range(int(24 * dpr), int((bubble.width() - 24) * dpr))
        )
    ]
    assert ink_rows
    top_gap = min(ink_rows) / dpr
    bot_gap = (img.height() - 1 - max(ink_rows)) / dpr
    assert abs(top_gap - bot_gap) <= 1.5, (top_gap, bot_gap)
