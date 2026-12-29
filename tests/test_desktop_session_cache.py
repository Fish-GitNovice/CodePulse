"""Returning to an open chat reuses its data and widgets without stale state."""
from dataclasses import replace
from statistics import median
from time import perf_counter
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest

from codepulse.desktop.chat import desktop_conversations
from codepulse.desktop import desktop_glass
from codepulse.desktop.theme import desktop_theme as theme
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
    import time
    window.conversation_view._request_session_open(
        project or window.project, name, title=name, from_sidebar=True)
    deadline = time.monotonic() + 5.0
    while window.session_id != name and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.01)
    assert window.session_id == name


def test_unchanged_session_listing_skips_item_construction_and_tracks_edits(window, monkeypatch):
    from codepulse.desktop.shell.desktop_navigation import TIP_ROLE

    window._refresh_sessions()
    nav = window.sidebar_navigation
    row = session_item(window, "alpha")
    original = nav.item
    built = []

    def tracked(session, project):
        built.append(session.session_id)
        return original(session, project)

    monkeypatch.setattr(nav, "item", tracked)
    window._refresh_sessions()
    assert not built
    session_store.rename_session(str(window.project), "alpha", "External edit")
    window._refresh_sessions()
    assert session_item(window, "alpha") is row
    assert row.text() == row.data(TIP_ROLE)[0] == "External edit"
    nav.toggle_pin("alpha", window.project)
    assert window.sessions_box.item(0) is row


def test_dense_sidebar_page_stops_when_two_turns_fill_viewport(window):
    conv = Conversation()
    for index in range(20):
        conv.add_user(f"question {index}")
        conv.add_assistant(f"answer {index}\n" + "long line\n" * 60)
    save_session(str(window.project), "dense", conv)
    window._refresh_sessions()
    window.sessions_box.itemClicked.emit(session_item(window, "dense"))
    # 后台预读会顺带预热系统提示词（含 Windows PATH 上的 Shell 探测），冷缓存时
    # 在慢盘/杀软环境可能超过默认 4 秒；这里只关心打开结果，给足等待时间。
    assert wait_for(lambda: window.session_id == "dense", 20)
    view = window.conversation_view
    assert len(window.conversation.history) == 40
    assert view._history_start == 36
    assert len(window.transcript.messages) == 4
    assert window.transcript.verticalScrollBar().maximum() > 0
    last = window.transcript.messages[-1]
    view._load_earlier_messages()
    assert wait_for(lambda: view._history_start < 36)
    assert window.transcript.messages[-1] is last


def test_paging_keeps_hidden_rows_out_of_visible_layout_until_commit(window, monkeypatch):
    open_chat(window, "alpha")
    page = window.transcript
    view = window.conversation_view
    existing = tuple(page.messages)
    before = view._history_start
    relayout = page._relayout_rows
    premature = []
    samples = []

    def track(**kwargs):
        for row in kwargs.get("changed") or ():
            if row not in page.messages:
                premature.append(row)
        return relayout(**kwargs)

    def sample():
        job = view._earlier_restore
        if job is not None:
            samples.append((len(job["page"].messages), tuple(page.messages)))

    monkeypatch.setattr(page, "_relayout_rows", track)
    timer = QTimer(window)
    timer.timeout.connect(sample)
    timer.start(8)
    try:
        view._load_earlier_messages()
        assert wait_for(lambda: view._history_start < before)
    finally:
        timer.stop()
    assert not premature
    assert len({count for count, _ in samples}) > 1
    assert all(visible == existing for _, visible in samples)
    assert tuple(page.messages[-len(existing):]) == existing
    assert page.messages[0].history_index == view._history_start
    assert all(not row.defer_width for row in page.messages)


def test_first_open_reuses_the_measured_viewport_for_a_long_session(window, monkeypatch):
    conversation = Conversation()
    for index in range(150):
        conversation.add_user(f"问题 {index} " + "字" * 100)
        conversation.add_assistant(f"回答 {index} " + "文" * 500)
    save_session(str(window.project), "long", conversation)
    window._refresh_sessions()
    transcript = type(window.transcript)
    relayout = transcript._relayout_rows
    forced = []

    def track(page, **kwargs):
        if page._restore_depth and page.messages and kwargs.get("force"):
            forced.append(page)
        return relayout(page, **kwargs)

    monkeypatch.setattr(transcript, "_relayout_rows", track)
    window.sessions_box.itemClicked.emit(session_item(window, "long"))
    assert wait_for(lambda: window.session_id == "long", 20)
    page = window.transcript
    assert len(window.conversation.history) == 300
    assert [row.history_index for row in page.messages if row.role == "user"] == [296, 298]
    assert "回答 149" in page.messages[-1].body.toPlainText()
    assert forced == [page]
    assert all(row._available_width == page.viewport().width() for row in page.messages)
    assert page.verticalScrollBar().value() == page.verticalScrollBar().maximum() > 0


def test_short_sidebar_session_paints_after_parent_stage_resumes(window, qapp):
    from PySide6.QtCore import QObject

    conversation = Conversation()
    for question, answer in [("你现在可以生成视频吗", "可以通过已配置的工作流生成视频。"),
                             ("你好", "你好！")]:
        conversation.add_user(question)
        conversation.add_assistant(answer)
    save_session(str(window.project), "short", conversation, title="short")
    painted = []

    class PaintProbe(QObject):
        def eventFilter(self, watched, event):
            if event.type() == QEvent.Type.Paint and window.session_id == "short":
                if any(watched is row.body.viewport() for row in window.transcript.messages):
                    painted.append(watched)
            return False

    probe = PaintProbe(window)
    qapp.installEventFilter(probe)
    try:
        open_chat(window, "short")
        page = window.transcript
        assert window.stage.updatesEnabled()
        assert page.updatesEnabled()
        assert page.viewport().updatesEnabled()
        assert len(page.messages) == 4
        assert wait_for(lambda: painted)
        open_chat(window, "alpha")
        painted.clear()
        open_chat(window, "short")
        assert window.transcript is page
        assert page.updatesEnabled()
        assert wait_for(lambda: painted)
    finally:
        qapp.removeEventFilter(probe)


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
    from PySide6.QtGui import QColor, QImage
    from codepulse.desktop.chat.desktop_attachments import encode_image
    open_chat(window, "alpha")
    page = window.transcript
    bar = page.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    scroll = bar.value()
    assert not page.follow_bottom
    window.input.setPlainText("alpha unsent draft")
    window._attached_files["notes.txt"] = "not submitted"
    image = QImage(32, 24, QImage.Format.Format_RGB32)
    image.fill(QColor('#417bab'))
    window._attached_images['draft-image'] = encode_image(image, 'alpha.png')
    original_image = window._attached_images['draft-image'].data
    open_chat(window, "beta")
    assert window.input.toPlainText() == ""
    assert window._attached_files == {}
    assert window._attached_images == {}
    window.input.setPlainText("beta unsent draft")
    open_chat(window, "alpha")
    assert window.transcript is page
    assert bar.value() == scroll
    assert not page.follow_bottom
    assert window.input.toPlainText() == "alpha unsent draft"
    assert window._attached_files == {"notes.txt": "not submitted"}
    assert window._attached_images['draft-image'].data == original_image
    assert window._attached_images['draft-image'].name == 'alpha.png'
    open_chat(window, "beta")
    assert window.input.toPlainText() == "beta unsent draft"
    assert window._attached_images == {}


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
    assert wait_for(lambda: page._appearance_slice_queue is None)
    assert all(row.font_size == 18 for row in page.messages)
    assert theme.current() == theme.DARK
    assert page.rows.contentsMargins().top() == 40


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
    # 隐藏思考时，淘汰后仍要保留原始记录，但不能创建思考行。
    window.show_thinking = False
    conversation = Conversation()
    conversation.add_user("inspect the file")
    conversation.add_assistant("reading", tool_uses=[ToolUseBlock("read-delta", "read", {"path": "note.txt"})])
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
    assert not activity._thought_rows and not activity.has_reasoning()
    assert window.conversation.history[-1].thinking_blocks[0].thinking == '检查完成。'
    if fold_group:
        activity.summary_toggle.click()
    window.conversation_view.session_cache.max_pages = 0
    open_chat(window, "beta")
    window.sessions_box.itemClicked.emit(session_item(window, "delta"))
    assert wait_for(lambda: window.session_id == "delta")
    activity = window.transcript.messages[-1].activity
    assert activity.process_content.isHidden() == fold_group
    assert activity.activities_toggle.isChecked() == (not fold_group)
    assert activity.records["read-delta"].toggle.isChecked()
    assert "saved tool output" in activity.records["read-delta"].content.toPlainText()
    assert activity._history_expanded == (not fold_group)
    assert not activity._thought_rows and not activity.has_reasoning()
    assert window.conversation.history[-1].thinking_blocks[0].thinking == '检查完成。'


def test_incremental_render_yields_to_input_and_publishes_one_complete_page(window, monkeypatch):
    """Build the bounded first page in hidden slices; publish no partial transcript."""
    from time import sleep
    open_chat(window, "alpha")
    view = window.conversation_view
    original = view._iter_build_conversation

    def slow_records(*args, **kwargs):
        for record in original(*args, **kwargs):
            # Exceed the 14 ms slice even when the first viewport fits only
            # four rows. Otherwise two rows can share a single timer sample.
            sleep(.020)
            yield record

    monkeypatch.setattr(view, "_iter_build_conversation", slow_records)
    samples = []
    timer = QTimer(window)
    timer.setInterval(1)

    def sample():
        job = view._staged_restore
        if job is not None:
            samples.append((window.session_id, len(job["page"].messages), job['page'].isVisible()))

    timer.timeout.connect(sample)
    timer.start()
    try:
        window.sessions_box.itemClicked.emit(session_item(window, "beta"))
        assert wait_for(lambda: window.session_id == "beta")
        visible_rows = len(window.transcript.messages)
        assert 2 <= visible_rows <= 48
        assert view._staged_restore is None
        assert len(samples) >= 4
        assert all(session_id == "alpha" and not visible for session_id, _rows, visible in samples)
        assert len({rows for _session_id, rows, _visible in samples}) >= 3
        assert len(window.conversation.history) == 128
        assert len(window.transcript.messages) == visible_rows
        assert window.transcript.verticalScrollBar().maximum() > 0
        assert window.conversation.history[view._history_start].role == 'user'
    finally:
        timer.stop()


def _save_process_history(window, *, answer='**最终答复。**'):
    from codepulse.llm import ThinkingBlock, ToolUseBlock
    conversation = Conversation()
    conversation.add_user('检查项目')
    conversation.add_assistant('先读取项目文件。', thinking_blocks=[ThinkingBlock('先检查目录。')],
                               tool_uses=[ToolUseBlock('cold-read', 'read', {'path': 'note.txt'})])
    conversation.add_tool_result('cold-read', '1\t完整文件内容')
    conversation.add_assistant('再搜索调用。', thinking_blocks=[ThinkingBlock('核对依赖。')],
                               tool_uses=[ToolUseBlock('cold-search', 'search', {'pattern': 'sample'})])
    conversation.add_tool_result('cold-search', '命中 note.txt:1', is_error=True)
    conversation.add_assistant(answer)
    for index, message in enumerate(conversation.history):
        message.created_at = 1_700_000_000 + index * 5
    save_session(str(window.project), 'cold-process', conversation, title='cold-process')
    window.show_thinking = True
    window._refresh_sessions()
    return conversation


def test_failure_visibility_and_uncertain_status_survive_cold_session_reload(window):
    import json
    from codepulse.llm import ToolUseBlock, ToolResultBlock
    from codepulse.tool import Result
    cases = [
        ('run', {'command': 'pytest'}, 'nonzero_exit', 'uncertain', 'uncertain', '已运行 · 退出码 3'),
        ('read', {'path': 'missing'}, 'file_not_found', '', 'notice', '未完成'),
        ('browser', {'action': 'click'}, 'automation_error', 'uncertain', 'uncertain', '结果不确定'),
        ('browser', {'action': 'close'}, 'automation_error', '', 'uncertain', '结果不确定'),
        ('run', {'command': 'blocked'}, 'permission_denied', 'failed', 'failed', '执行失败'),
        ('run', {'command': 'large output'}, 'nonzero_exit', '', 'uncertain', '已运行 · 退出码 3'),
    ]
    conversation = Conversation()
    conversation.add_user('检查工具结果')
    conversation.add_assistant('', tool_uses=[ToolUseBlock(str(i), name, args)
                                              for i, (name, args, *_) in enumerate(cases)])
    blocks = []
    for i, (_, _, code, status, *_) in enumerate(cases):
        content = json.dumps({'stdout': 'x' * (40_000 if i == 5 else 10), 'stderr': 'diagnostic', 'exit_code': 3})
        blocks.append(ToolResultBlock(str(i), Result(content, True, code).to_content(), True,
                                       execution_status=status))
    conversation.add_tool_results(blocks)
    conversation.add_assistant('检查完毕。')
    save_session(str(window.project), 'failure-visibility', conversation)
    window.conversation_view.session_cache.max_pages = 0
    for _ in range(2):
        open_chat(window, 'failure-visibility')
        row = window.transcript.messages[-1]
        # 摘要只报有效操作：这一轮全是失败，所以一个都不报；
        # 但入口必须还在（逐条保留的失败仍占着行，折起来的那条也算细节）。
        assert row.activity._history_tool_names() == []
        assert row.activity.has_details()
        row.activity.ensure_history_details()
        if row.activity.timeline:
            for batch in row.activity.timeline.batches:
                if not batch.button.expanded:
                    batch.button.click()
        for i, (_, _, _code, _, state, title) in enumerate(cases):
            record = row.activity.records[str(i)]
            assert record.failed and record.state == state
            assert record.quiet_failure == (state == 'notice')
            # 只读尝试（read + file_not_found）折进计数，其余失败照旧逐条留。
            assert record.isHidden() == (i == 1)
            assert record.toggle.verb.startswith(title)
            assert record.output == json.loads(blocks[i].content)['content']
        assert row.activity.records['3'].execution_status == 'uncertain'
        assert row.activity._history_tool_names() == []
        open_chat(window, 'beta')


def test_recovered_failures_stay_hidden_after_restart_without_hiding_later_unresolved_turns(window):
    from codepulse.llm import ToolUseBlock, ToolResultBlock
    from codepulse.tool import Result
    conversation = Conversation()
    conversation.add_user('read file')
    def failure(key):
        conversation.add_assistant('', tool_uses=[ToolUseBlock(key, 'read', {'path': 'a.txt'})])
        conversation.add_tool_results([ToolResultBlock(key, Result('missing', True, 'file_not_found').to_content(),
                                                       True, execution_status='failed')])
    failure('first-failure')
    conversation.add_assistant('', tool_uses=[ToolUseBlock('retry', 'read', {'path': 'a.txt'})])
    conversation.add_tool_result('retry', 'content')
    conversation.add_assistant('read succeeded')
    conversation.add_user('read file again')
    failure('later-failure')
    conversation.add_assistant('file unavailable')
    save_session(str(window.project), 'recovered-failures', conversation)
    window.conversation_view.session_cache.max_pages = 0
    for _ in range(2):
        open_chat(window, 'recovered-failures')
        rows = [row for row in window.transcript.messages if row.role == 'assistant']
        assert len(rows) == 2
        assert rows[0].activity._history_tool_names() == ['read']
        assert rows[1].activity._history_tool_names() == []
        for row in rows:
            row.activity.ensure_history_details()
            if row.activity.timeline:
                for batch in row.activity.timeline.batches:
                    if not batch.button.expanded:
                        batch.button.click()
        assert rows[0].activity.records['first-failure'].isHidden()
        assert not rows[0].activity.records['retry'].isHidden()
        # 后一轮没被前一轮的"恢复"牵连：它是没恢复的失败，只被折进计数，不算已恢复。
        later = rows[1].activity.records['later-failure']
        assert later.isHidden() and later._aggregated and not later._recovered_failure
        open_chat(window, 'beta')


@pytest.mark.parametrize('retain_page', [True, False])
def test_activity_style_matches_live_across_chats_reload_and_theme(window, qapp, monkeypatch, retain_page):
    """Archived, lazy, and cached rows must use the live disclosure renderer."""
    from PySide6.QtCore import QPoint, QPointF
    from PySide6.QtGui import QEnterEvent
    from codepulse.desktop.theme import desktop_ui as ui
    from codepulse.agent import ToolPhase, ToolEvent
    from codepulse.desktop.chat.desktop_chat import ChatMessage
    from codepulse.llm import ToolUseBlock
    from codepulse.tool import Result

    operations = [
        ('read', {'path': 'src/main.py'}),
        ('find', {'pattern': 'src/**/*.py'}),
        ('run', {'command': 'python --version'}),
        ('edit', {'path': 'src/main.py', 'old_string': 'before', 'new_string': 'after\nmore'}),
        ('write', {'path': 'src/__harness.js', 'content': 'first\nsecond'}),
    ]
    conversation = Conversation()
    conversation.add_user('检查并修改项目')
    live = ChatMessage('assistant', '')
    live.apply_appearance(window.preferences)
    live.set_generating(True)
    live.add_activity(perf_counter()).begin_task('检查并修改项目')
    for index, (name, arguments) in enumerate(operations):
        key = f'style-{index}'
        conversation.add_assistant('', tool_uses=[ToolUseBlock(key, name, arguments)])
        conversation.add_tool_result(key, 'done')
        for phase in (ToolPhase.REQUESTED, ToolPhase.START, ToolPhase.END):
            live.stream.tool(ToolEvent(key, name, arguments, phase,
                                      Result('done', False) if phase == ToolPhase.END else None), immediate=True)
    conversation.add_assistant('检查完成。')
    live.set_generating(False)
    live.activity.finish()
    for name in ('style-alpha', 'style-beta'):
        save_session(str(window.project), name, conversation, title=name)
    if not retain_page:
        window.conversation_view.session_cache.max_pages = 0
    drawn = []
    original = ui.draw_chevron

    def capture(*args, **kwargs):
        drawn.append(kwargs['direction'])
        return original(*args, **kwargs)

    monkeypatch.setattr(ui, 'draw_chevron', capture)

    def fingerprint(record):
        title = record.toggle
        return (title.verb, title.arguments, title.verb_font.toString(),
                title.argument_font.toString(), title.font().toString(),
                record.stats.text(), record.stats.isHidden(), title.file_path)

    pages = {}
    try:
        # First open, a second chat, then both warm returns or fresh rebuilds.
        for name, mode in [('style-alpha', theme.LIGHT), ('style-beta', theme.DARK),
                           ('style-alpha', theme.DARK), ('style-beta', theme.LIGHT)]:
            open_chat(window, name)
            page = window.transcript
            if name in pages:
                assert (page is pages[name]) == retain_page
            pages[name] = page
            window.apply_theme(mode)
            row = page.messages[-1]
            activity = row.activity
            if not activity.summary_toggle.expanded:
                activity.summary_toggle.click()
            if not activity.activities_toggle.isChecked():
                activity.activities_toggle.click()
            if activity.timeline:
                for batch in activity.timeline.batches:
                    if not batch.button.expanded:
                        batch.button.click()
            qapp.processEvents()
            assert activity._deferred_stream is None
            for key, record in activity.records.items():
                assert fingerprint(record) == fingerprint(live.activity.records[key])
                title = record.toggle
                assert not title.verb_font.fixedPitch()
                title.clearFocus()
                title.setChecked(False)
                QApplication.sendEvent(title, QEvent(QEvent.Type.Leave))
                drawn.clear()
                title.grab()
                assert drawn == (['right'] if title.property('persistentDisclosure') else [])
                point = QPoint(12, title.height() // 2)
                for expanded, direction in [(False, 'right'), (True, 'down')]:
                    title.setChecked(expanded)
                    QApplication.sendEvent(title, QEnterEvent(QPointF(point), QPointF(point),
                                                              QPointF(title.mapToGlobal(point))))
                    drawn.clear()
                    title.grab()
                    assert drawn == [direction]
                title.setChecked(False)
    finally:
        live.close()
        live.deleteLater()


def test_cold_open_leaves_process_unmounted_through_theme_changes_and_cache_switches(window):
    conversation = _save_process_history(window)
    window.sessions_box.itemClicked.emit(session_item(window, 'cold-process'))
    assert wait_for(lambda: window.session_id == 'cold-process')
    row = window.transcript.messages[-1]
    activity = row.activity
    assert row.body.toPlainText() == '最终答复。'
    assert row.copy_button.isEnabled() and activity.summary_toggle.isEnabled()
    assert activity.elapsed == (conversation.history[-1].created_at - conversation.history[0].created_at)
    assert activity.has_reasoning() and activity.has_details()
    assert '读取文件' in activity.activities_toggle.text()
    # 失败的搜索不再被摘要当成"搜索了文件内容"，只留一句计数（那一行仍在过程区）。
    assert '另有 1 项未成功' in activity.activities_toggle.text()
    assert not activity._records and not activity._thought_rows and not activity._runs
    for mode in (theme.DARK, theme.LIGHT):
        window.apply_theme(mode)
        QApplication.processEvents()
        assert activity._deferred_stream is row.stream
        assert not activity._records and not activity._thought_rows and not activity._runs
    open_chat(window, 'beta')
    open_chat(window, 'cold-process')
    assert window.transcript.messages[-1] is row
    assert activity._deferred_stream is row.stream and not activity._records
    assert len(window.conversation.history) == len(conversation.history)


@pytest.mark.parametrize('mode', [theme.LIGHT, theme.DARK])
def test_opening_historical_process_materializes_exact_order_and_preserves_answer(window, mode):
    _save_process_history(window)
    open_chat(window, 'cold-process')
    row = window.transcript.messages[-1]
    window.apply_theme(mode)
    before = row.body.toPlainText(), row.clock, row.activity.elapsed
    activity = row.activity
    assert not activity._records, 'Collapsed history must keep inner details deferred'
    activity.summary_toggle.click()
    QApplication.processEvents()
    assert activity._deferred_stream is None
    assert activity.activities_toggle.isHidden()
    assert not activity.process_content.isHidden()
    assert (row.body.toPlainText(), row.clock, activity.elapsed) == before
    widgets = [activity.tools.itemAt(i).widget() for i in range(activity.tools.count())]
    assert activity.has_reasoning()
    first, second = activity._thought_rows.values()
    assert (first.text, second.text) == ('先检查目录。', '核对依赖。')
    intro_batch, work_batch = activity.timeline.batches
    assert widgets == [
        intro_batch.button, first,
        activity._runs[0]['browser'], work_batch.button,
        activity.records['cold-read'], second, activity._runs[1]['browser'],
        activity.records['cold-search'],
    ]
    # Match the live timeline: retain the first thought in history, but start
    # the visible timeline with the author's opening prose, without a wrapper.
    assert intro_batch.button.isHidden() and first.isHidden() and first._suppress_initial
    assert activity._runs[0]['browser'].isVisible()
    assert second.isHidden() and not second._suppress_initial
    assert activity.records['cold-read'].isHidden() and activity.records['cold-search'].isHidden()
    assert activity._runs[1]['browser'].isHidden()
    work_batch.button.click()
    assert second.isVisible() and activity._runs[1]['browser'].isVisible()
    assert activity.records['cold-read'].isVisible() and activity.records['cold-search'].isVisible()
    assert [r['text'] for r in activity._runs] == ['先读取项目文件。', '再搜索调用。']
    record = activity.records['cold-read']
    record.toggle.setChecked(True)
    assert '完整文件内容' in record.content.toPlainText()
    assert activity.records['cold-search'].failed
    assert '执行失败 · 搜索 · 命中 note.txt:1' in activity.records['cold-search'].toggle.text()
    assert '先检查目录。' in activity.toPlainText()
    assert '核对依赖。' in activity.toPlainText()
    materialized = tuple(widgets)
    activity.summary_toggle.click()
    activity.summary_toggle.click()
    assert tuple(activity.tools.itemAt(i).widget() for i in range(activity.tools.count())) == materialized
    # Eviction rebuilds the page from saved conversation results, as on reopening.
    window.conversation_view.session_cache.max_pages = 0
    open_chat(window, 'beta')
    open_chat(window, 'cold-process')
    restored = window.transcript.messages[-1].activity
    restored.ensure_history_details()
    assert restored.timeline.expanded_ids() == ('cold-read',)
    assert restored._runs[1]['browser'].isVisible()
    assert [t.text for t in restored._thought_rows.values()] == ['先检查目录。', '核对依赖。']
    assert '命中 note.txt:1' in restored.records['cold-search'].toggle.text()
    assert not restored.records['cold-search'].toggle.isChecked()


@pytest.mark.parametrize('failed', [False, True])
@pytest.mark.parametrize('with_reasoning', [False, True])
def test_first_mouse_click_after_restart_opens_historical_activities(window, qapp, failed, with_reasoning):
    from PySide6.QtCore import QPoint
    from codepulse.llm import ToolUseBlock
    conversation = _save_process_history(window)
    final = conversation.history.pop()
    for index in range(30):
        conversation.add_assistant('', tool_uses=[ToolUseBlock(f'extra-{index}', 'read', {'path': 'note.txt'})])
        conversation.add_tool_result(f'extra-{index}', 'file contents')
    conversation.history.append(final)
    if not with_reasoning:
        for message in conversation.history[1:-1]:
            if message.role == 'assistant':
                message.content = ''
                message.thinking_blocks = []
    if failed:
        conversation.history[-1].turn_status = 'failed'
        conversation.history[-1].turn_error = '网络连接失败'
        conversation.history[-1].content = '已输出部分排查结论。'
    save_session(str(window.project), 'cold-process', conversation, title='cold-process')
    reopened = desktop_glass.SilverDesktopApp(window.project)
    reopened.user_config_path = window.user_config_path
    reopened.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    reopened.resize(1200, 900)
    reopened.show()
    qapp.processEvents()
    try:
        open_chat(reopened, 'cold-process')
        row = reopened.transcript.messages[-1]
        activity = row.activity
        assert activity._deferred_stream is row.stream
        reopened.transcript.follow_bottom = True
        before_y = activity.header.mapTo(reopened.transcript.viewport(), QPoint()).y()
        QTest.mouseClick(activity.summary_toggle, Qt.MouseButton.LeftButton, pos=QPoint(20, 12))
        assert activity.isVisible() and activity.activities_toggle.isHidden()
        assert activity.process_content.isVisible()
        assert activity.process_content.height() >= activity.process_content.minimumSizeHint().height() > 0
        import time
        deadline = time.monotonic() + 2.0
        while activity._deferred_stream is not None and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        assert activity.isVisible() and activity.process_content.isVisible()
        assert activity._deferred_stream is None
        first_record = activity._records['cold-read']
        if activity.timeline:
            first_batch = activity.timeline.by_id['cold-read']
            assert first_batch.button.isVisible() and first_record.isHidden()
            QTest.mouseClick(first_batch.button, Qt.MouseButton.LeftButton, pos=QPoint(20, 12))
            qapp.processEvents()
            sub = first_batch._record_group.get('cold-read')
            if sub is not None and not sub.expanded:
                QTest.mouseClick(sub.button, Qt.MouseButton.LeftButton, pos=QPoint(20, 12))
                qapp.processEvents()
        assert first_record.isVisible()
        assert activity.process_content.height() >= activity.process_content.minimumSizeHint().height() > 0
        assert activity.process_content.rect().contains(first_record.mapTo(activity.process_content, QPoint(0, 0)))
        assert abs(activity.header.mapTo(reopened.transcript.viewport(), QPoint()).y() - before_y) <= 1
        assert not reopened.transcript.follow_bottom
        read = activity._records['cold-read']
        reopened.transcript.follow_bottom = True
        before_y = read.toggle.mapTo(reopened.transcript.viewport(), QPoint()).y()
        QTest.mouseClick(read.toggle, Qt.MouseButton.LeftButton, pos=QPoint(20, 12))
        qapp.processEvents()
        assert read.details.isVisible()
        assert abs(read.toggle.mapTo(reopened.transcript.viewport(), QPoint()).y() - before_y) <= 1
        assert not reopened.transcript.follow_bottom
        QTest.mouseClick(activity.summary_toggle, Qt.MouseButton.LeftButton, pos=QPoint(20, 12))
        qapp.processEvents()
        assert activity.process_content.isHidden()
        assert activity.isHidden()
        assert activity._collapsed_opening is None or activity._collapsed_opening.isHidden()
    finally:
        reopened.close()
        reopened.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()


def test_first_history_expansion_keeps_details_during_reentrant_layout_queries(window, monkeypatch):
    _save_process_history(window)
    open_chat(window, 'cold-process')
    row = window.transcript.messages[-1]
    activity = row.activity
    before = row.body.toPlainText(), activity.elapsed
    original = row.stream.flush
    calls = []

    def replay():
        calls.append(True)
        # Widget/document changes synchronously query summaries and copyability
        # before the first deferred tool/reasoning widget has been constructed.
        assert activity.has_details()
        activity._refresh_summary()
        assert not activity.isHidden()
        assert activity._history_tool_names() == ['read']
        assert activity.records == {}  # A query must not recursively replay.
        original()

    monkeypatch.setattr(row.stream, 'flush', replay)
    activity.summary_toggle.click()
    assert len(calls) == 1
    assert activity._history_expanded and activity.process_content.isVisible()
    assert activity.process_content.height() >= activity.process_content.minimumSizeHint().height() > 0
    assert (row.body.toPlainText(), activity.elapsed) == before


def test_copying_and_expanding_long_answer_keeps_deferred_process_available(window):
    from codepulse.desktop.chat.desktop_chat import ChatMessage
    _save_process_history(window, answer='完整答复。' * 3500)
    open_chat(window, 'cold-process')
    row = window.transcript.messages[-1]
    assert isinstance(row, ChatMessage) and row._full_body_text is not None
    assert row.copy_text() == '先读取项目文件。\n\n再搜索调用。\n\n' + '完整答复。' * 3500
    assert not row.activity._records
    row.expand_body()
    assert row.body.toPlainText() == '完整答复。' * 3500
    assert row.activity.records['cold-read'].output == '1\t完整文件内容'
    assert '先读取项目文件。' in row.activity.sealed_text()


@pytest.mark.parametrize('with_tools', [False, True])
def test_first_sidebar_open_after_relaunch_paints_a_complete_stable_page(window, qapp, monkeypatch, with_tools):
    from PySide6.QtCore import QObject
    window.close()
    if with_tools:
        from codepulse.llm import ToolUseBlock
        conversation = Conversation()
        for index in range(10):
            conversation.add_user(f'earlier question {index}')
            conversation.add_assistant(f'earlier answer {index}\n' + '正文。' * 60)
        conversation.add_user('你好')
        for index in range(8):
            conversation.add_assistant('', tool_uses=[ToolUseBlock(f'read-{index}', 'read', {'path': 'note.txt'})])
            conversation.add_tool_result(f'read-{index}', 'file contents')
        conversation.add_assistant('你好！先检查当前缺失的文件。')
        for index, message in enumerate(conversation.history):
            message.created_at = 1_700_000_000 + index * 5
        save_session(str(window.project), 'alpha', conversation, title='alpha')
    reopened = desktop_glass.SilverDesktopApp(window.project)
    reopened.user_config_path = window.user_config_path
    reopened.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    frames, commits = [], []

    class PaintProbe(QObject):
        def eventFilter(self, watched, event):
            page = reopened.transcript
            if (event.type() == QEvent.Type.Paint and watched in (page.viewport(), page.content)
                    and reopened.session_id == 'alpha'):
                bar = page.verticalScrollBar()
                frames.append((page, len(page.messages), bar.value(), bar.maximum(),
                               reopened.conversation_view._history_start))
            return False

    probe = PaintProbe(reopened)
    qapp.installEventFilter(probe)
    view = reopened.conversation_view
    commit = view._commit_loaded_session
    def record_commit(*args, **kwargs):
        result = commit(*args, **kwargs)
        if result:
            commits.append((reopened.transcript, len(reopened.transcript.messages)))
        return result
    monkeypatch.setattr(view, '_commit_loaded_session', record_commit)
    try:
        reopened.show()
        qapp.processEvents()
        assert reopened.session_id is None and not reopened.showing_chat
        reopened.sessions_box.itemClicked.emit(session_item(reopened, 'alpha'))
        assert wait_for(lambda: reopened.session_id == 'alpha')
        page = reopened.transcript
        page.content.repaint()
        page.viewport().repaint()
        expected_rows, expected_start = len(page.messages), view._history_start
        assert 2 <= expected_rows <= 48
        assert reopened.conversation.history[expected_start].role == 'user'
        assert len(reopened.conversation.history) == (len(conversation.history) if with_tools else 128)
        assert commits == [(page, expected_rows)]
        assert wait_for(lambda: frames)
        QTest.qWait(200)
        assert view._staged_restore is None
        assert reopened.transcript is page
        assert all(frame_page is page and rows == expected_rows and scroll == maximum and maximum > 0
                   and start == expected_start for frame_page, rows, scroll, maximum, start in frames)
        if with_tools:
            from codepulse.desktop.chat.desktop_chat import message_clock
            row = page.messages[-1]
            assert row.clock == message_clock(conversation.history[21].created_at, historical=True)
            assert row.activity.elapsed == 85
            assert '你好！先检查当前缺失的文件。' in row.body.toPlainText()
        else:
            assert 'alpha answer 63' in page.toPlainText()
    finally:
        qapp.removeEventFilter(probe)
        reopened.close()
        reopened.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()


@pytest.mark.parametrize('opening', ['sidebar', 'resume', 'background'])
def test_cold_open_fills_viewport_before_publishing_a_tool_heavy_tail(window, qapp, monkeypatch, opening):
    """48 archive records can collapse into one short, incomplete assistant row."""
    from PySide6.QtCore import QObject
    from codepulse.desktop.chat.desktop_chat import message_clock
    from codepulse.llm import ToolUseBlock

    window.close()
    conversation = Conversation()
    for index in range(6):
        conversation.add_user(f'earlier question {index}')
        answer = (f'earlier answer {index}\n\n' + '正文。' * 60 + '\n\n') * 4
        if index == 0:
            answer = '## 项目文件\n\n'
            for section in range(7):
                answer += f'### 模块 {section}\n\n| 路径 | 说明 |\n|---|---|\n'
                answer += ''.join(f'| `src/main/module{section}/component{item}.py` | 配置和运行结果 |\n'
                                  for item in range(3)) + '\n'
            answer += '---\n\n**所有文件已准备好。**\n\n```bash\npython main.py\n```\n'
        conversation.add_assistant(answer)
    conversation.add_user('你好')
    first_reply = len(conversation.history)
    for index in range(30):
        conversation.add_assistant('', tool_uses=[ToolUseBlock(f'read-{index}', 'read', {'path': 'note.txt'})])
        conversation.add_tool_result(f'read-{index}', 'file contents')
    conversation.add_assistant('你好！先检查当前缺失的文件。')
    for index, message in enumerate(conversation.history):
        message.created_at = 1_700_000_000 + index * 5
    save_session(str(window.project), 'alpha', conversation, title='alpha')
    reopened = desktop_glass.SilverDesktopApp(window.project)
    reopened.user_config_path = window.user_config_path
    reopened.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    reopened.resize(1560, 1000)
    frames = []

    class PaintProbe(QObject):
        def eventFilter(self, watched, event):
            page = reopened.transcript
            if event.type() == QEvent.Type.Paint and watched in (page.viewport(), page.content) and reopened.session_id == 'alpha':
                bar = page.verticalScrollBar()
                frames.append((len(page.messages), bar.value(), bar.maximum(),
                               page.messages[-1].clock, page.messages[-1].activity.elapsed,
                               reopened.conversation_view._history_start,
                               tuple((row.y(), row.height(), row.row_layout.minimumSize().height())
                                     for row in page.messages)))
            return False

    probe = PaintProbe(reopened)
    qapp.installEventFilter(probe)
    try:
        reopened.show()
        qapp.processEvents()
        if opening == 'sidebar':
            reopened.sessions_box.itemClicked.emit(session_item(reopened, 'alpha'))
        else:
            monkeypatch.setattr(reopened.conversation_view, '_requires_background_load',
                                lambda *_: opening == 'background')
            reopened.conversation_view._request_session_open(
                reopened.project, 'alpha', title='alpha', from_sidebar=False)
        assert wait_for(lambda: reopened.session_id == 'alpha')
        page = reopened.transcript
        page.content.repaint()
        page.viewport().repaint()
        assert wait_for(lambda: frames)
        QTest.qWait(500)
        assert frames[0][0] == 14, 'first painted page must already include the older visible turns'
        assert all(frame == frames[0] for frame in frames), 'history must not jump after its first paint'
        rows, scroll, maximum, clock, elapsed, start, geometry = frames[0]
        assert scroll == maximum and maximum > 0 and start == 0
        assert all(height >= minimum for _y, height, minimum in geometry)
        assert clock == message_clock(conversation.history[first_reply].created_at, historical=True)
        assert elapsed == conversation.history[-1].created_at - conversation.history[first_reply-1].created_at
        assert reopened.conversation_view._earlier_restore is None
        assert '你好！先检查当前缺失的文件。' in page.messages[-1].body.toPlainText()
    finally:
        qapp.removeEventFilter(probe)
        reopened.close()
        reopened.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()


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


@pytest.mark.parametrize('failed', [False, True])
@pytest.mark.parametrize('name,arguments', [
    ('browser', {'action': 'close'}),
    ('open_preview', {'url': 'http://localhost:8765/plane-war.html'}),
    ('deliver', {'path': 'plane-war.html'}),
])
def test_browser_cleanup_visibility_survives_lazy_history_and_theme(window, failed, name, arguments):
    from codepulse.llm import ToolUseBlock

    conversation = Conversation()
    conversation.add_user('检查完成后关闭浏览器')
    conversation.add_assistant('', tool_uses=[ToolUseBlock('cleanup', name, arguments)])
    conversation.add_tool_result('cleanup', '浏览器关闭失败' if failed else '{"status":"ok","closed":true}',
                                 is_error=failed)
    conversation.add_assistant('检查结束。')
    save_session(str(window.project), 'cleanup-history', conversation, title='cleanup-history')
    open_chat(window, 'cleanup-history')
    row = window.transcript.messages[-1]
    activity = row.activity
    assert activity._deferred_stream is row.stream
    assert activity.has_details() == failed
    # 摘要不把失败报成"关闭了浏览器 / 交付了产物"：那是没做到的事。
    assert activity._history_tool_names() == []
    activity.ensure_history_details()
    record = activity.records['cleanup']
    assert record.isHidden() == (not failed)
    for mode in (theme.DARK, theme.LIGHT):
        window.apply_theme(mode)
        QApplication.processEvents()
        assert record.isHidden() == (not failed)
        assert activity.has_details() == failed
    open_chat(window, 'beta')
    open_chat(window, 'cleanup-history')
    assert activity.records['cleanup'].isHidden() == (not failed)


def test_the_acceptance_record_lands_in_the_process_area_after_reload(window):
    """验收记录在实时与回放里必须同一个位置：过程区末尾的旁注，不是正文的一段。

    实时路径走 `Event(notice=..)` → `add_notice`；回放若把它拼进正文，
    用户重开会话会看到同一句话从过程区跳进答复里，还会排在失败行之前。
    """
    from codepulse.llm import ToolResultBlock, ToolUseBlock
    from codepulse.tool import Result
    conversation = Conversation()
    conversation.add_user('改一下配置')
    conversation.add_assistant('', tool_uses=[ToolUseBlock('w1', 'write', {'path': 'src/app.py'})])
    conversation.add_tool_results([ToolResultBlock(
        'w1', Result('磁盘写入失败', True, 'read_error').to_content(), True, execution_status='failed')])
    conversation.add_assistant('改好了。', completion_report={
        'status': 'partial',
        'delivery': {'artifacts': [], 'verified_operations': []},
        'failed_operations': [{'tool': 'write', 'target': 'src/app.py', 'failed': True,
                               'code': 'read_error'}],
    })
    save_session(str(window.project), 'acceptance-record', conversation)
    window.conversation_view.session_cache.max_pages = 0
    open_chat(window, 'acceptance-record')
    row = window.transcript.messages[-1]
    activity = row.activity
    assert any(text.startswith('验收记录') for text in activity.notices.values())
    assert activity._notices_label is not None
    # 旁注在过程区里，正文里不能再出现一份。
    assert activity._notices_label.parentWidget() is activity.process_content
    assert '验收记录' not in row.body.toPlainText()
    # 失败行照旧逐条留着；旁注排在它后面，而不是顶到过程区第一行。
    row = activity.records['w1']
    assert not row.isHidden()
    layout = activity._process_layout
    assert layout.indexOf(row) < layout.indexOf(activity._notices_label)
    assert layout.itemAt(layout.count() - 1).widget() is activity._notices_label


def test_live_verification_and_multiple_repair_notices_stay_in_process_area(window, monkeypatch):
    """实时路径的验收记录也必须进过程区而非正文；多次 repair_retry 不能互相覆盖。"""
    from codepulse.agent import Event
    from codepulse.desktop.desktop_events import Finished

    monkeypatch.setattr(window, '_run_turn', lambda: None)
    window._begin_turn('修一个页面')
    window.busy = True
    row = window.transcript.current
    view = window.conversation_view
    view._handle_model_event(Event(iteration=1))
    view._handle_model_event(Event(notice='正在继续完成剩余步骤。', notice_kind='repair_retry'))
    view._handle_model_event(Event(notice='正在补充交互成品验收：截图缺失。', notice_kind='repair_retry'))
    view._handle_model_event(Event(text='已修复完成。'))
    view._handle_model_event(Event(notice='验收记录\n· 尚未完成验收：截图缺失。', notice_kind='verification'))
    view._handle_model_event(Event(done=True, outcome='answered', task_status='partial', stop_reason='stop'))
    window.messages.put(Finished())
    QApplication.processEvents()

    body = row.body.toPlainText()
    assert '已修复完成。' in body
    assert '验收记录' not in body
    assert '正在继续完成剩余步骤' not in body
    assert '正在补充交互成品验收' not in body
    notice_values = list(row.activity.notices.values())
    assert any('正在继续完成剩余步骤' in t for t in notice_values)
    assert any('正在补充交互成品验收' in t for t in notice_values)
    assert any(t.startswith('验收记录') for t in notice_values)
    assert row.activity._outcome == '已完成'



def test_sidebar_staged_switch_and_new_chat_isolate_composer_draft_and_attachments(window):
    """切到其他会话或新建任务时，共用输入框的草稿与图片/文件附件必须按会话隔离，不得串台。"""
    from PySide6.QtGui import QColor, QImage

    open_chat(window, "alpha")
    window.input.setPlainText("alpha 专属草稿")
    window._attached_files["alpha.txt"] = "alpha-file"
    image = QImage(32, 32, QImage.Format.Format_RGB32)
    image.fill(QColor("#339966"))
    window._paste_image(image)
    assert len(window._attached_images) == 1
    assert window.attachment_strip.isVisible()

    # 通过真实侧栏点击路径（interactive=True → staged restore）切到首次打开的 beta
    window._queue_selected_session(session_item(window, "beta"))
    assert wait_for(lambda: window.session_id == "beta")
    assert window.input.toPlainText() == ""
    assert not window._attached_files
    assert not window._attached_images
    assert not window.attachment_strip.isVisible()

    # 在 beta 写独立草稿，再切回 alpha 确认各自保留
    window.input.setPlainText("beta 专属草稿")
    window._queue_selected_session(session_item(window, "alpha"))
    assert wait_for(lambda: window.session_id == "alpha")
    assert window.input.toPlainText() == "alpha 专属草稿"
    assert window._attached_files == {"alpha.txt": "alpha-file"}
    assert len(window._attached_images) == 1
    assert window.attachment_strip.isVisible()

    # 新建任务同样必须清空上一会话的附件与草稿
    window.new_chat()
    assert window.input.toPlainText() == ""
    assert not window._attached_files
    assert not window._attached_images
    assert not window.attachment_strip.isVisible()


def test_unsent_draft_survives_logical_and_page_eviction(window):
    view = window.conversation_view
    view._max_session_states = 1
    view.session_cache.max_pages = 0
    open_chat(window, "alpha")
    window.input.setPlainText("unsent draft")
    window._attached_files["draft.txt"] = "unsent attachment"
    for name in ("beta", "gamma"):
        open_chat(window, name)
        assert not window.input.toPlainText() and not window._attached_files
    open_chat(window, "alpha")
    assert window.input.toPlainText() == "unsent draft"
    assert window._attached_files == {"draft.txt": "unsent attachment"}


def test_usage_anchor_includes_request_overhead_after_rebuild(window):
    window.conversation_view.session_cache.max_pages = 0
    open_chat(window, "alpha")
    original = window.conversation
    original.update_usage(13000, request_overhead_tokens=4000, model="offline",
                          provider="local", window_tokens=128000)
    open_chat(window, "beta")
    open_chat(window, "alpha")
    assert window.conversation is not original
    assert window.conversation.estimate_tokens(overhead_tokens=4000) == 13000


def test_large_request_log_moves_short_chat_to_worker(window):
    from codepulse.sessions import get_session_file_path

    open_chat(window, "alpha")
    path = get_session_file_path(str(window.project), "alpha")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.with_name("requests.jsonl").write_bytes(b"{}\n" * 100000)
    assert window.conversation_view._requires_background_load(window.project, "alpha")


def test_image_only_draft_and_attachment_budget(window, monkeypatch):
    from PySide6.QtGui import QImage
    from codepulse.desktop.chat import desktop_session_cache as cache
    from codepulse.desktop.chat.desktop_attachments import encode_image

    view = window.conversation_view
    view.session_cache.max_pages = 0
    view._max_session_states = 1
    open_chat(window, "alpha")
    image = QImage(8, 8, QImage.Format.Format_RGB32)
    image.fill(0)
    block = encode_image(image, "draft.png")
    window._attached_images["image"] = block
    open_chat(window, "beta")
    open_chat(window, "gamma")
    assert not window._attached_images
    monkeypatch.setattr(cache, "DRAFT_ATTACHMENT_BUDGET", 192_000)
    path = window.project / "new.txt"
    path.write_text("another attachment")
    outcome = window._add_files([path])
    assert not outcome["added"] and "草稿附件" in outcome["errors"][0]
    monkeypatch.setattr(cache, "DRAFT_ATTACHMENT_BUDGET", len(block.data))
    window.file_workspace._attach_text("selection", "text")
    assert not window._attached_files
    open_chat(window, "alpha")
    assert window._attached_images["image"].data == block.data


def test_completed_image_encoding_updates_only_its_own_inactive_draft(window):
    from codepulse.desktop.chat.desktop_session_cache import ComposerDraft, session_key
    from codepulse.llm import ImageBlock

    view = window.conversation_view
    pending = object()
    finished = ImageBlock("image/png", "YWJj", "image")
    draft = ComposerDraft("", {}, {"same": pending}, (0, 0))
    view._evicted_drafts[session_key(window.project, "alpha")] = draft
    other = ImageBlock("image/png", "ZGVm", "image")
    window._attached_images["same"] = other
    window._on_image_encoded("same", pending, finished, None)
    assert draft.images["same"] is finished
    assert window._attached_images["same"] is other
    window._attached_images.clear()
