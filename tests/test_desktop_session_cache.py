"""Returning to an open chat reuses its data and widgets without stale state."""
from dataclasses import replace
from statistics import median
from time import perf_counter
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest

from codepulse import desktop_conversations, desktop_glass, desktop_theme as theme
from codepulse import sessions as session_store
from codepulse.conversation import Conversation
from codepulse.sessions import save_session


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    monkeypatch.setattr(desktop_glass, "load", lambda _: SimpleNamespace(
        providers=[SimpleNamespace(name="local", model="offline")]))
    # 预置的档案必须写进**桌面端**的存储根（`sessions/desktop/`）：两端会话记录
    # 现在互不可见，按默认（终端）作用域写下的会话，桌面端列表里根本不会出现。
    session_store.set_client(session_store.CLIENT_DESKTOP)
    for name in ("alpha", "beta", "gamma"):
        conversation = Conversation()
        for index in range(64):
            conversation.add_user(f"{name} question {index}")
            conversation.add_assistant(f"{name} answer {index}\n" + "正文。" * 60)
        save_session(str(tmp_path), name, conversation, title=name)
    client = desktop_glass.SilverDesktopApp(tmp_path)
    client.user_config_path = tmp_path / "unused-config.yaml"
    client.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    client.show()
    qapp.processEvents()
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
    theme.set_theme(theme.LIGHT)


def open_chat(window, name, project=None):
    window.conversation_view._request_session_open(
        project or window.project, name, title=name, from_sidebar=True)
    QApplication.processEvents()
    assert window.session_id == name


def test_warm_switch_does_no_archive_read_probe_or_widget_replay(window, monkeypatch):
    open_chat(window, "alpha")
    first_page, first_model = window.transcript, window.conversation
    first_rows = tuple(window.transcript.messages)
    open_chat(window, "beta")

    def forbidden(*args, **kwargs):
        pytest.fail("A warm switch must not reload or replay the conversation")

    monkeypatch.setattr(desktop_conversations, "load_session", forbidden)
    monkeypatch.setattr(window.conversation_view, "_requires_background_load", forbidden)
    monkeypatch.setattr(window.conversation_view, "_build_conversation", forbidden)
    samples = []
    for _ in range(4):
        started = perf_counter()
        open_chat(window, "alpha")
        samples.append(perf_counter() - started)
        assert window.transcript is first_page
        assert window.conversation is first_model
        assert tuple(window.transcript.messages) == first_rows
        assert len(window.conversation.history) == 128
        open_chat(window, "beta")
    assert median(samples) < .25


def test_cached_page_preserves_reader_position_draft_and_attachments(window):
    open_chat(window, "alpha")
    page = window.transcript
    bar = page.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    scroll = bar.value()
    assert not page.follow_bottom
    window.input.setPlainText("alpha unsent draft")
    window._attached_files["notes.txt"] = "not submitted"
    open_chat(window, "beta")
    assert window.input.toPlainText() == ""
    assert window._attached_files == {}
    window.input.setPlainText("beta unsent draft")
    open_chat(window, "alpha")
    assert window.transcript is page
    assert bar.value() == scroll
    assert not page.follow_bottom
    assert window.input.toPlainText() == "alpha unsent draft"
    assert window._attached_files == {"notes.txt": "not submitted"}
    open_chat(window, "beta")
    assert window.input.toPlainText() == "beta unsent draft"


@pytest.mark.parametrize("modify_active", [False, True])
def test_external_archive_update_invalidates_cached_data(window, modify_active):
    open_chat(window, "alpha")
    old_model = window.conversation
    if not modify_active:
        open_chat(window, "beta")
    replacement = Conversation()
    replacement.add_user("externally changed")
    replacement.add_assistant("new response")
    save_session(str(window.project), "alpha", replacement, title="updated")
    if modify_active:
        open_chat(window, "beta")
    open_chat(window, "alpha")
    assert window.conversation is not old_model
    assert window.conversation.history[0].content == "externally changed"
    assert "new response" in window.transcript.toPlainText()


def test_cached_page_updates_font_and_theme_on_reactivation(window):
    open_chat(window, "alpha")
    page = window.transcript
    open_chat(window, "beta")
    window._apply_settings(replace(window.preferences, theme=theme.DARK, chat_font_size=18),
                           changed_fields={"theme", "chat_font_size"})
    open_chat(window, "alpha")
    assert window.transcript is page
    assert all(row.font_size == 18 for row in page.messages)
    assert theme.current() == theme.DARK
    assert page.rows.contentsMargins().top() == 16


def test_lru_and_byte_budgets_release_inactive_pages(window):
    cache = window.conversation_view.session_cache
    cache.max_pages = 1
    open_chat(window, "alpha")
    old_model = window.conversation
    open_chat(window, "beta")
    open_chat(window, "gamma")
    assert len(cache.pages) == 1
    open_chat(window, "alpha")
    assert window.conversation is not old_model
    cache.max_bytes = 1
    open_chat(window, "beta")
    assert not cache.pages


def test_cross_project_cache_uses_project_and_session_identity(window, tmp_path):
    original_project = window.project
    open_chat(window, "alpha")
    first_page = window.transcript
    other = tmp_path / "other-project"
    conversation = Conversation()
    conversation.add_user("same ID in another project")
    conversation.add_assistant("other project reply")
    save_session(str(other), "alpha", conversation, title="other")
    open_chat(window, "alpha", other)
    second_page = window.transcript
    assert second_page is not first_page
    open_chat(window, "alpha", original_project)
    assert window.transcript is first_page
    assert window.conversation.history[0].content.startswith("alpha question")
    open_chat(window, "alpha", other)
    assert window.transcript is second_page
    assert window.conversation.history[0].content == "same ID in another project"


def test_new_chat_keeps_existing_page_but_deleted_archive_cannot_reappear(window):
    open_chat(window, "alpha")
    page = window.transcript
    window.new_chat()
    assert not window.transcript.messages
    assert window.transcript is not page
    open_chat(window, "alpha")
    assert window.transcript is page
    open_chat(window, "beta")
    from codepulse.sessions import delete_session
    delete_session(window.project, "alpha")
    open_before = window.conversation
    window.conversation_view._request_session_open(
        window.project, "alpha", title="alpha", from_sidebar=True)
    assert window.conversation is open_before
    assert window.session_id == "beta"
    assert "无法打开" in window.status.text()


def test_returned_conversation_writes_to_its_own_archive(window):
    from codepulse.sessions import load_session
    open_chat(window, "alpha")
    open_chat(window, "beta")
    open_chat(window, "alpha")
    window.conversation.add_user("persist after cached return")
    window._render_conversation()
    open_chat(window, "beta")
    _, alpha = load_session(str(window.project), "alpha")
    _, beta = load_session(str(window.project), "beta")
    assert alpha.history[-1].content == "persist after cached return"
    assert "persist after cached return" not in [message.content for message in beta.history]
    open_chat(window, "alpha")
    assert window.transcript.messages[-1].body.toPlainText() == "persist after cached return"


def test_window_close_releases_cached_pages(window):
    open_chat(window, "alpha")
    open_chat(window, "beta")
    assert window.conversation_view.session_cache.pages
    window.close()
    assert not window.conversation_view.session_cache.pages


def test_compacted_history_does_not_reuse_a_stale_unreplayed_page(window):
    from codepulse.llm import Message
    open_chat(window, "alpha")
    previous = window.transcript
    window.conversation.replace_messages([Message("user", "compacted summary")])
    open_chat(window, "beta")
    open_chat(window, "alpha")
    assert window.transcript is not previous
    assert len(window.conversation.history) == 1
    assert window.transcript.messages[0].body.toPlainText() == "compacted summary"


@pytest.mark.parametrize("retain_page", [True, False])
def test_logical_context_and_usage_survive_page_eviction(window, retain_page):
    open_chat(window, "alpha")
    if not retain_page:
        window.conversation_view.session_cache.max_pages = 0
    runtime = window.context_runtime
    runtime.recovery.record_file("note.txt", "recovery content")
    runtime.replacements.replacements["tool-1"] = "replacement"
    runtime.auto_compact.failed()
    runtime.append_reminders(["alpha reminder"])
    window.active_skills.activate("alpha-skill", "alpha SOP")
    window.conversation.update_usage(23111, 733)
    used = window.conversation.estimate_tokens()
    window.context_ring.refresh()
    assert window.context_ring.used == used
    window.total_input_tokens, window.total_output_tokens = 23111, 733
    window._last_error = "alpha failure"
    window._turn_stage = "alpha stopped stage"
    window._stopped = True
    generation = window.session_controller.generation
    open_chat(window, "beta")
    assert window._last_error == ""
    assert "alpha-skill" not in window.active_skills.names()
    window.context_runtime.append_reminders(["beta reminder"])
    open_chat(window, "alpha")
    assert window.context_runtime is runtime
    assert window.session_controller.generation != generation
    assert window.context_runtime.recovery.recent_files()[0].content == "recovery content"
    assert window.context_runtime.replacements.replacements == {"tool-1": "replacement"}
    assert window.context_runtime.auto_compact.consecutive_failures == 1
    assert window.context_runtime.pending_reminders == ["alpha reminder"]
    assert window.active_skills.names() == ["alpha-skill"]
    assert window.total_input_tokens == 23111 and window.total_output_tokens == 733
    assert window.conversation.estimate_tokens() == used
    assert window.context_ring.used == used
    assert window._last_error == "alpha failure"
    assert window._turn_stage == "alpha stopped stage" and window._stopped
    assert len(window.conversation.history) == 128


def test_eviction_keeps_loaded_history_reader_position_and_draft(window):
    open_chat(window, "alpha")
    from test_session_switch_performance import _scroll_earlier
    _scroll_earlier(window, QApplication.instance())
    expected_start = window.conversation_view._history_start
    expected_rows = len(window.transcript.messages)
    page = window.transcript
    bar = page.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    scroll = bar.value()
    window.input.setPlainText("draft survives eviction")
    window._attached_files["draft.txt"] = "unsent attachment"
    window.conversation_view.session_cache.max_pages = 0
    open_chat(window, "beta")
    open_chat(window, "alpha")
    assert window.transcript is not page
    assert len(window.transcript.messages) == expected_rows
    assert window.conversation_view._history_start == expected_start
    assert window.input.toPlainText() == "draft survives eviction"
    assert window._attached_files == {"draft.txt": "unsent attachment"}
    assert window.transcript.verticalScrollBar().value() == scroll
    assert not window.transcript.follow_bottom


def wait_for(predicate, seconds=4):
    from time import monotonic
    deadline = monotonic() + seconds
    while monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        QTest.qWait(5)
    return False


def session_item(window, name):
    return next(window.sessions_box.item(index) for index in range(window.sessions_box.count())
                if window.sessions_box.item(index).data(Qt.ItemDataRole.UserRole) == name)


def test_sidebar_burst_only_loads_and_commits_final_selection(window, monkeypatch):
    open_chat(window, "alpha")
    loads, commits = [], []
    load = desktop_conversations.load_session
    commit = window.conversation_view._commit_loaded_session
    monkeypatch.setattr(desktop_conversations, "load_session", lambda project, name:
                        (loads.append(name), load(project, name))[1])
    monkeypatch.setattr(window.conversation_view, "_commit_loaded_session", lambda *args, **kwargs:
                        (commits.append(args[1]), commit(*args, **kwargs))[1])
    for index in range(60):
        window.sessions_box.itemClicked.emit(session_item(window, "beta" if index % 2 else "gamma"))
    assert window.session_id == "alpha"
    assert loads == [] and commits == []
    assert wait_for(lambda: window.session_id == "beta")
    assert loads == ["beta"] and commits == ["beta"]
    assert len(window.conversation.history) == 128
    assert "beta answer 63" in window.transcript.toPlainText()


def test_new_click_cancels_partial_render_without_losing_source_context(window):
    open_chat(window, "alpha")
    original = window.transcript
    window.input.setPlainText("still typing during load")
    window._queue_selected_session(session_item(window, "beta"))
    assert wait_for(lambda: window.conversation_view._staged_restore is not None)
    assert window.session_id == "alpha"
    window._queue_selected_session(session_item(window, "gamma"))
    assert window.conversation_view._staged_restore is None
    assert window.transcript is original
    assert wait_for(lambda: window.session_id == "gamma")
    open_chat(window, "alpha")
    assert window.transcript is original
    assert window.input.toPlainText() == "still typing during load"


def test_close_cancels_navigation_rendering_and_logical_states(window):
    open_chat(window, "alpha")
    open_chat(window, "beta")
    window._queue_selected_session(session_item(window, "gamma"))
    window.close()
    view = window.conversation_view
    assert not view._navigation_timer.isActive()
    assert view._pending_selection is None and view._staged_restore is None
    assert view.session_states == {} and not view.session_cache.pages


@pytest.mark.parametrize('fold_group', [False, True])
def test_evicted_tool_details_are_restored_through_real_sidebar_navigation(window, fold_group):
    from codepulse.llm import ThinkingBlock, ToolUseBlock
    window.show_thinking = True
    conversation = Conversation()
    conversation.add_user("inspect the file")
    conversation.add_assistant("reading", tool_uses=[ToolUseBlock("read-delta", "read_file", {"path": "note.txt"})])
    conversation.add_tool_result("read-delta", "saved tool output")
    conversation.add_assistant("done", thinking_blocks=[ThinkingBlock('检查完成。')])
    save_session(str(window.project), "delta", conversation, title="delta")
    window._refresh_sessions()
    open_chat(window, "delta")
    activity = window.transcript.messages[-1].activity
    activity.summary_toggle.click()
    if activity.process_content.isHidden():
        activity.activities_toggle.click()
    activity.records["read-delta"].toggle.setChecked(True)
    thought = next(iter(activity._thought_rows.values()))
    thought.toggle.setChecked(True)
    if fold_group:
        activity.summary_toggle.click()
    window.conversation_view.session_cache.max_pages = 0
    open_chat(window, "beta")
    window.sessions_box.itemClicked.emit(session_item(window, "delta"))
    assert wait_for(lambda: window.session_id == "delta")
    activity = window.transcript.messages[-1].activity
    assert not activity.process_content.isHidden()
    assert activity.records["read-delta"].toggle.isChecked()
    assert "saved tool output" in activity.records["read-delta"].content.toPlainText()
    assert activity._history_expanded == (not fold_group)
    thought = next(iter(activity._thought_rows.values()))
    assert thought.toggle.isChecked() and thought.browser.toPlainText() == '检查完成。'


def test_incremental_render_yields_to_input_and_publishes_the_newest_rows_first(window, monkeypatch):
    """首屏分两步：先上屏最新几条，整页随后在切片里补齐并原地换页。

    以前这条用例断言"整页建完才发布"（切会话期间 `session_id` 一直是 alpha）。
    那正是"第一次点开大会话要对着旧会话等一秒"的来源：一页 60 K 字符在真实
    档案上要 0.6–1.2 s。现在第一步只画最新几条就提交，第二步把完整那页建好再
    整页换上去——所以这里改成断言：过程中**两种** session 都能被观察到（说明
    先发布、后补齐），行数一路增长（说明仍在切片里让出事件循环），最终页面
    与整页行数一致（说明换页没丢内容）。
    """
    from time import sleep
    open_chat(window, "alpha")
    view = window.conversation_view
    original = view._iter_build_conversation

    def slow_records(*args, **kwargs):
        for record in original(*args, **kwargs):
            sleep(.004)
            yield record

    monkeypatch.setattr(view, "_iter_build_conversation", slow_records)
    samples = []
    timer = QTimer(window)
    timer.setInterval(1)

    def sample():
        job = view._staged_restore
        if job is not None:
            samples.append((window.session_id, len(job["page"].messages)))

    timer.timeout.connect(sample)
    timer.start()
    try:
        window.sessions_box.itemClicked.emit(session_item(window, "beta"))
        assert wait_for(lambda: window.session_id == "beta")
        assert wait_for(lambda: len(window.transcript.messages) == 48)
        assert len(samples) >= 4
        assert any(session_id == "alpha" for session_id, _rows in samples)
        assert any(session_id == "beta" for session_id, _rows in samples)
        assert len({rows for _session_id, rows in samples}) >= 3
        assert len(window.conversation.history) == 128
        assert len(window.transcript.messages) == 48
    finally:
        timer.stop()


def test_cached_context_keeps_loaded_checkpoints_without_reparsing(window, monkeypatch):
    from codepulse.session import controller
    open_chat(window, "alpha")
    history = window.file_history
    open_chat(window, "beta")

    def forbidden(*args, **kwargs):
        pytest.fail("Returning to a cached page reparsed its loaded checkpoints")

    monkeypatch.setattr(controller, "FileHistory", forbidden)
    open_chat(window, "alpha")
    assert window.file_history is history


def test_old_cached_hook_tuple_is_reloaded_as_an_engine(window, monkeypatch):
    import asyncio
    from codepulse.hook import Engine, Event
    open_chat(window, 'alpha')
    runtime = window.context_runtime
    open_chat(window, 'beta')
    runtime.hook_engine = (runtime.hook_engine, [])
    repaired = Engine()
    calls = []

    def reload_hooks():
        calls.append(True)
        return repaired, []

    monkeypatch.setattr(window, '_load_session_hooks', reload_hooks)
    open_chat(window, 'alpha')
    assert calls == [True]
    assert window.hook_engine is repaired and window.context_runtime.hook_engine is repaired
    result = asyncio.run(window.hook_engine.dispatch(Event.PRE_TOOL_USE, {'tool_name': 'get_weather'}))
    assert not result.blocked
