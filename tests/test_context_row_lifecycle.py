"""The project/computer header belongs to a conversation's unsent draft."""

import asyncio
from dataclasses import replace
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse import desktop_glass, desktop_loop
from codepulse.conversation import Conversation
from codepulse.hook import DispatchResult, Event as HookEvent
from codepulse.llm import StreamEnd, TextDelta
from codepulse.sessions import load_session, save_session


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


def settle(qapp):
    for _ in range(3):
        qapp.processEvents()
    QTest.qWait(25)
    qapp.processEvents()


def close_window(window, qapp):
    window.close()
    window.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="local", model="test-model")]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    client = desktop_glass.SilverDesktopApp(tmp_path)
    client.user_config_path = tmp_path / "user-config.yaml"
    client.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    client.resize(1280, 820)
    client.show()
    settle(qapp)
    yield client
    close_window(client, qapp)


class OfflineProvider:
    name = model = "offline"
    context_window = 100_000

    async def stream(self, _request):
        yield TextDelta("收到。")
        yield StreamEnd()


@pytest.fixture
def offline_provider(monkeypatch):
    monkeypatch.setattr(desktop_loop, "new_provider", lambda _cfg: OfflineProvider())


def wait_idle(window, qapp, timeout=6):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        window._drain()
        if not window.busy and window.loop is None:
            settle(qapp)
            return
        time.sleep(.01)
    raise AssertionError("offline turn did not finish")


def right_edge(widget, window):
    return widget.mapTo(window, QPoint(0, 0)).x() + widget.width()


def assert_header(window, visible):
    navigation = window.sidebar_navigation
    assert navigation.context_header.isHidden() is not visible
    assert navigation.context.isVisible() is visible
    assert window.composer.isVisible()


def test_rewind_to_empty_history_keeps_the_started_session_hidden(
    window, qapp, offline_provider, monkeypatch
):
    window.input.setPlainText("这轮已经正式开始。")
    window.send()
    wait_idle(window, qapp)
    session_id = window.session_id
    assert_header(window, False)
    monkeypatch.setattr(window, "_confirm", lambda *_args: True)
    window.file_history = SimpleNamespace(
        snapshots=[SimpleNamespace(label="before first prompt")],
        rewind=lambda _index, restore_files: ([], []),
    )
    window._rewind_command("0")
    settle(qapp)
    assert window.session_id == session_id
    assert window.conversation.history == []
    assert_header(window, False)
    assert load_session(str(window.project), session_id)[1].history == []

    window.new_chat()
    settle(qapp)
    assert_header(window, True)
    window._open_session_by_id(session_id)
    settle(qapp)
    assert window.conversation.history == []
    assert_header(window, False)


def test_draft_empty_input_project_selection_and_local_output_keep_the_header(window, qapp, tmp_path):
    assert_header(window, True)
    window.input.setPlainText("还没发送的草稿")
    settle(qapp)
    assert window.conversation.history == []
    assert_header(window, True)

    window.input.setPlainText("   \n")
    window.send()
    assert not window.busy
    assert_header(window, True)

    # Output from a local command can put the UI in chat mode without a user turn.
    window._set_chat_mode(True)
    window._command_output("本地命令结果")
    window._layout_stage()
    settle(qapp)
    assert window.transcript.messages
    assert window.conversation.history == []
    assert_header(window, True)

    window.clear_project_selection()
    settle(qapp)
    assert window.sidebar_navigation.context_project.text() == "选择项目"
    assert_header(window, True)
    window._set_project(tmp_path, opened=True)
    settle(qapp)
    assert window.selected_project == tmp_path
    assert_header(window, True)


@pytest.mark.parametrize("window_width", [940, 1280, 1920])
def test_first_submitted_message_releases_header_height_and_new_chat_restores_it(
    window, qapp, offline_provider, window_width
):
    window.resize(window_width, 880)
    window.navigation_splitter.moveSplitter(round(window_width * .4), 1)
    # Use the same chat mode before/after submission to isolate the released header.
    window._set_chat_mode(True)
    settle(qapp)
    assert_header(window, True)
    header_height = window.sidebar_navigation.context_header.height()
    group_height = window.compose_group.height()
    transcript_height = window.transcript.height()

    window.input.setPlainText("请检查布局。")
    window.send()
    assert_header(window, False)  # Hidden on submission, before the model finishes.
    wait_idle(window, qapp)

    assert window.compose_group.height() == group_height - header_height
    assert window.transcript.height() == transcript_height + header_height
    assert window.composer.mapTo(window.sidebar_navigation.surface, QPoint(0, 0)).y() == 0
    user = next(message for message in window.transcript.messages if message.role == "user")
    assert abs(right_edge(user.user_bubble, window) - right_edge(window.composer, window)) <= 2
    assert_header(window, False)

    window.sidebar_navigation.new_chat()
    settle(qapp)
    assert window.session_id is not None  # An empty saved chat still shows the header.
    assert window.conversation.history == []
    assert_header(window, True)


def test_prompt_gate_keeps_header_visible_while_pending_and_after_rejection(window, qapp):
    class RejectingGate:
        rules = [SimpleNamespace(event=HookEvent.USER_PROMPT_SUBMIT)]

        async def dispatch(self, event, _payload):
            if event is HookEvent.USER_PROMPT_SUBMIT:
                await asyncio.sleep(.08)
                return DispatchResult(blocked=True, reason="请修改输入", hook_name="draft-check")
            return DispatchResult()

    window.hook_engine = RejectingGate()
    window.input.setPlainText("被策略拦截的草稿")
    window.send()
    assert window.busy
    assert window.conversation.history == []
    assert_header(window, True)
    wait_idle(window, qapp)
    assert window.input.toPlainText() == "被策略拦截的草稿"
    assert window.conversation.history == []
    assert_header(window, True)


def test_failed_model_turn_and_retry_do_not_restore_the_header(window, qapp, monkeypatch):
    class FailingProvider(OfflineProvider):
        async def stream(self, request):
            raise RuntimeError("offline connection failed")
            yield  # Keep the provider's streaming protocol without contacting a server.

    monkeypatch.setattr(desktop_loop, "new_provider", lambda _cfg: FailingProvider())
    window.input.setPlainText("已提交的问题")
    window.send()
    wait_idle(window, qapp)
    assert window._last_error
    assert window._recovery_available
    assert_header(window, False)

    monkeypatch.setattr(desktop_loop, "new_provider", lambda _cfg: OfflineProvider())
    window._recover_turn()
    assert_header(window, False)
    wait_idle(window, qapp)
    assert not window._last_error
    assert sum(message.content == "已提交的问题" for message in window.conversation.history) == 1
    assert_header(window, False)


def test_switching_between_empty_and_started_history_restores_each_header_state(window, qapp):
    started = Conversation()
    started.add_user("历史问题")
    started.add_assistant("历史答案")
    save_session(str(window.project), "started-chat", started, title="历史对话")
    save_session(str(window.project), "empty-chat", Conversation(), title="空对话")
    window.project_registry.visit_session(window.project, "started-chat")
    window.project_registry.visit_session(window.project, "empty-chat")
    window._refresh_sessions()

    for session_id, visible in [("started-chat", False), ("empty-chat", True), ("started-chat", False)]:
        window._open_session_by_id(session_id)
        settle(qapp)
        assert window.session_id == session_id
        assert_header(window, visible)

    # The persisted active history is also the source of truth on a fresh window.
    window.close()
    restored = desktop_glass.SilverDesktopApp(window.project)
    restored.user_config_path = window.user_config_path
    restored.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    restored.show()
    try:
        settle(qapp)
        assert restored.session_id == "started-chat"
        assert_header(restored, False)
    finally:
        close_window(restored, qapp)


def test_tool_results_and_assistant_only_history_do_not_count_as_a_user_submission(window, qapp):
    window.conversation.add_assistant("工具工作记录")
    window.conversation.add_tool_result("read-1", "读取完成")
    window._render_conversation()
    window._set_chat_mode(True)
    settle(qapp)
    assert any(message.role == "user" for message in window.conversation.history)
    assert_header(window, True)


def test_file_only_submission_hides_the_header(window, qapp, offline_provider):
    window._attached_files["note.txt"] = "附件内容"
    window._refresh_attachments()
    window.send()
    assert_header(window, False)
    wait_idle(window, qapp)
    sent = next(message for message in window.conversation.history if message.role == "user")
    assert "附件内容" in sent.attachment_context
    assert_header(window, False)


def test_theme_refresh_resize_and_rerender_preserve_the_started_state(window, qapp, offline_provider):
    window.input.setPlainText("保持当前会话状态")
    window.send()
    wait_idle(window, qapp)
    for appearance in ("dark", "light", "dark"):
        assert window._apply_settings(replace(window.preferences, theme=appearance), changed_fields={"theme"})
        window._refresh_sessions()
        window._render_conversation()
        window.resize(window.width() + 20, window.height())
        settle(qapp)
        assert_header(window, False)

    window.new_chat()
    window._render_conversation()
    settle(qapp)
    assert_header(window, True)
